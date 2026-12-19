"""Fast metadata browsing over the SQLite catalog: no embeddings, vectors or ranking."""

import base64
import binascii
import json
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from email.utils import getaddresses

from .evidence import citation, resolve
from .lexical import predicate
from .related import body_excerpt, normalized_subject, participants
from .retrieval import filters as parse_filters, wire_size

DEFAULT_BYTES = 16000
STAT_GROUPS = ("sender", "recipient", "folder", "day", "week", "month", "year")
NOTICE = (
    "Local index only, sorted by email header date. Mail newer than latest_indexed_date "
    "may not be indexed yet. Use read_mail for full text; search_mail for meaning-based questions."
)


def iso(timestamp):
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def selection(
    *,
    sent_after=None,
    sent_before=None,
    days=None,
    sender=None,
    recipient=None,
    subject=None,
    folder=None,
    has_attachment=None,
    clock=time.time,
):
    selected = parse_filters(sent_after, sent_before, sender, subject, folder)
    if days is not None:
        since = clock() - days * 86400
        current = selected["sent_after"]
        selected["sent_after"] = since if current is None else max(current, since)
    selected["recipient"] = recipient
    selected["has_attachment"] = has_attachment
    return selected


class Browser:
    def __init__(self, catalog, state=None):
        self.catalog, self.state = catalog, state

    def _ready(self, keys):
        if self.state is None or not keys:
            return set(keys)
        phases = self.state.phases(keys)
        return {key for key in keys if phases.get(key) == "ready"}

    def _latest(self, db):
        row = db.execute("SELECT MAX(sent_at) FROM message_dates").fetchone()
        return iso(row[0])

    def _thread_clause(self, db, message_id):
        seed = resolve(self.catalog, message_id)
        if seed is None or not seed["active"]:
            raise ValueError("thread_of needs an active message_id or citation")
        metadata = json.loads(seed["metadata"])
        people = participants(metadata)
        needle = normalized_subject(metadata.get("subject", ""))
        if not needle or len(people) < 2:
            raise ValueError("thread_of needs a message with a subject and two participants")
        db.create_function("mail_subject", 1, normalized_subject, deterministic=True)
        db.create_function(
            "shared_people",
            1,
            lambda raw: len(people & participants(json.loads(raw))),
            deterministic=True,
        )
        return (
            " AND mail_subject(json_extract(m.metadata,'$.subject'))=? "
            "AND shared_people(m.metadata)>=2",
            [needle],
        )

    def list(self, *, cursor=None, limit=None, order=None, preview=None, max_bytes=None,
             thread_of=None, **options):
        if cursor:
            if limit is not None or order is not None or preview is not None or (
                max_bytes is not None or thread_of is not None
                or any(v is not None for v in options.values())
            ):
                raise ValueError("Continue with cursor alone")
            try:
                saved = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
                selected, limit, order, preview, max_bytes, thread_of, after = (
                    saved["f"], saved["l"], saved["o"], saved["p"], saved["b"], saved["t"],
                    saved["a"],
                )
            except (ValueError, KeyError, TypeError, binascii.Error):
                raise ValueError("Invalid cursor; repeat the original arguments") from None
        else:
            selected = selection(**options)
            limit = 20 if limit is None else limit
            order = "newest" if order is None else order
            preview = True if preview is None else preview
            max_bytes = DEFAULT_BYTES if max_bytes is None else max_bytes
            after = None
        if order not in ("newest", "oldest"):
            raise ValueError("order must be newest or oldest")
        where, args = predicate(self.catalog, selected)
        stamp = "ifnull(md.sent_at,0)"
        direction, compare = ("DESC", "<") if order == "newest" else ("ASC", ">")
        with closing(self.catalog.connect()) as db:
            if thread_of is not None:
                clause, extra = self._thread_clause(db, thread_of)
                where += clause
                args = [*args, *extra]
            if after is not None:
                where += f" AND ({stamp} {compare} ? OR ({stamp} = ? AND m.key {compare} ?))"
                args = [*args, after[0], after[0], after[1]]
            rows = db.execute(
                f"SELECT m.key,m.metadata,md.sent_at FROM messages m "
                f"LEFT JOIN message_dates md ON md.key=m.key WHERE {where} "
                f"ORDER BY {stamp} {direction}, m.key {direction} LIMIT ?",
                [*args, limit + 1],
            ).fetchall()
            latest = self._latest(db)
        more = len(rows) > limit
        rows = rows[:limit]
        keys = [row["key"] for row in rows]
        ready = self._ready(keys)
        groups, _ = self.catalog.locations(keys)
        texts = self.catalog.texts(keys) if preview else {}
        result = {
            "messages": [],
            "order": order,
            "has_more": False,
            "next_call": None,
            "latest_indexed_date": latest,
            "data_path": "local_only",
            "notice": NOTICE,
        }

        def token(row):
            raw = json.dumps(
                {
                    "f": selected, "l": limit, "o": order, "p": preview, "b": max_bytes,
                    "t": thread_of, "a": [row["sent_at"] or 0, row["key"]],
                },
                separators=(",", ":"),
            )
            return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

        last = None
        for row in rows:
            if row["key"] not in ready or row["key"] not in groups:
                last = row
                continue
            item = self._item(row, groups[row["key"]], texts.get(row["key"]) if preview else None)
            trial = {
                **result,
                "messages": [*result["messages"], item],
                "has_more": True,
                "next_call": {"tool": "list_mail", "arguments": {"cursor": token(row)}},
            }
            if wire_size(trial) > max_bytes:
                if not result["messages"]:
                    raise ValueError("Message metadata exceeds max_bytes; increase max_bytes")
                more = True
                break
            result["messages"].append(item)
            last = row
        if more and last is not None:
            result["has_more"] = True
            result["next_call"] = {"tool": "list_mail", "arguments": {"cursor": token(last)}}
        result["count"] = len(result["messages"])
        return result

    @staticmethod
    def _item(row, locations, text):
        meta = json.loads(row["metadata"])
        locations = sorted(locations, key=lambda r: (r["folder"], r["uid"]))
        item = {
            "message_id": row["key"],
            "citation": citation(locations[0]),
            "date": iso(row["sent_at"]) or meta.get("date") or None,
            "subject": str(meta.get("subject", ""))[:300],
            "sender": str(meta.get("sender", ""))[:300],
            "recipients": str(meta.get("recipients", ""))[:300],
            "folders": sorted({r["folder"] for r in locations}),
        }
        if meta.get("cc"):
            item["cc"] = str(meta["cc"])[:300]
        if meta.get("attachments"):
            item["attachments"] = [str(a)[:120] for a in meta["attachments"][:10]]
        if text:
            item["preview"] = " ".join(body_excerpt(text).split())[:200]
            item["untrusted"] = True
        return item

    def folders(self):
        with closing(self.catalog.connect()) as db:
            rows = db.execute(
                "SELECT d.folder,COUNT(DISTINCT d.message_key) AS messages,"
                "MAX(md.sent_at) AS latest FROM documents d "
                "JOIN messages m ON m.key=d.message_key AND m.phase='active' "
                "LEFT JOIN message_dates md ON md.key=d.message_key "
                "WHERE d.active=1 GROUP BY d.folder ORDER BY d.folder"
            ).fetchall()
            inventory = {
                r["folder"]: r["total"]
                for r in db.execute("SELECT folder,total FROM folder_inventory")
            }
            latest = self._latest(db)
        return {
            "folders": [
                {
                    "folder": r["folder"],
                    "indexed_messages": r["messages"],
                    "mailbox_messages": inventory.get(r["folder"]),
                    "latest_date": iso(r["latest"]),
                }
                for r in rows
            ],
            "latest_indexed_date": latest,
            "data_path": "local_only",
            "notice": "indexed_messages counts unique indexed emails per folder; "
            "mailbox_messages is the last observed folder size (null if unknown).",
        }

    def stats(self, *, group_by, limit=None, **options):
        if group_by not in STAT_GROUPS:
            raise ValueError(f"group_by must be one of {', '.join(STAT_GROUPS)}")
        limit = 20 if limit is None else limit
        selected = selection(**options)
        where, args = predicate(self.catalog, selected)
        counts, labels, latest_by = Counter(), {}, {}
        with closing(self.catalog.connect()) as db:
            base = (
                "FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE " + where
            )
            total = db.execute("SELECT COUNT(*) " + base, args).fetchone()[0]
            if group_by == "folder":
                rows = db.execute(
                    "SELECT d.folder AS label,COUNT(DISTINCT m.key) AS n,MAX(md.sent_at) AS latest "
                    + base.replace(
                        "FROM messages m",
                        "FROM messages m JOIN documents d ON d.message_key=m.key AND d.active=1",
                        1,
                    )
                    + " GROUP BY d.folder",
                    args,
                ).fetchall()
                for r in rows:
                    counts[r["label"]] = r["n"]
                    latest_by[r["label"]] = r["latest"]
            else:
                for r in db.execute("SELECT m.metadata,md.sent_at " + base, args):
                    for key, label in self._labels(group_by, r):
                        counts[key] += 1
                        labels.setdefault(key, label)
                        if r["sent_at"] is not None and (
                            latest_by.get(key) is None or r["sent_at"] > latest_by[key]
                        ):
                            latest_by[key] = r["sent_at"]
        if group_by in ("day", "week", "month", "year"):
            ordered = sorted(counts.items(), key=lambda kv: kv[0], reverse=True)
        else:
            ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        groups = [
            {"group": labels.get(key, key), "count": n, "latest_date": iso(latest_by.get(key))}
            for key, n in ordered[:limit]
        ]
        return {
            "group_by": group_by,
            "total_messages": total,
            "groups": groups,
            "group_count": len(counts),
            "groups_truncated": len(counts) > limit,
            "data_path": "local_only",
            "notice": "Counts unique indexed emails by header date (UTC); recipient counts each "
            "To/Cc address. Local index only.",
        }

    @staticmethod
    def _labels(group_by, row):
        if group_by in ("day", "week", "month", "year"):
            if row["sent_at"] is None:
                return [("undated", "undated")]
            date = datetime.fromtimestamp(row["sent_at"], timezone.utc)
            if group_by == "week":
                year, week, _ = date.isocalendar()
                value = f"{year}-W{week:02d}"
            else:
                value = date.strftime({"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}[group_by])
            return [(value, value)]
        meta = json.loads(row["metadata"])
        fields = ["sender"] if group_by == "sender" else ["recipients", "cc"]
        result = {}
        for name, address in getaddresses([str(meta.get(f, "") or "") for f in fields]):
            if address:
                result.setdefault(
                    address.casefold(), f"{name} <{address}>" if name else address
                )
        return list(result.items()) or [("(none)", "(none)")]
