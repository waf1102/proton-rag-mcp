"""Bounded RFC relationships and explicitly heuristic related-message candidates."""

from contextlib import closing
import json
import re
import sqlite3
import time

from .evidence import MAX_MESSAGE_CHARS, citation, resolve
from .lexical import predicate, register_correspondence, ranked_hits
from .retrieval import Pages, coverage_summary, serialize, wire_size

from . import threads
from .index_state import read_phases


def normalized_subject(subject):
    return (
        re.sub(r"^(?:(?:re|fw|fwd)\s*:\s*)+", "", str(subject).strip(), flags=re.I)
        .strip()
        .casefold()
    )


def correspondence_keys(
    catalog, selected, *, max_bytes=64 * 1024 * 1024, scan_seconds=5, clock=time.monotonic
):
    """Optional, explicitly limited scope; apply before dense/BM25 ranking."""
    where, args = predicate(catalog, {**selected, "correspondence_only": True})
    deadline = clock() + scan_seconds
    with closing(catalog.connect()) as db:
        db.set_progress_handler(lambda: int(clock() >= deadline), 1000)
        register_correspondence(db)
        keys, size = [], 0
        try:
            for row in db.execute(
                "SELECT m.key FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE "
                + where,
                args,
            ):
                if clock() >= deadline:
                    raise ValueError("Correspondence search time limit reached; narrow filters")
                size += len(row[0].encode())
                if size > max_bytes:
                    raise ValueError("Correspondence snapshot exceeds memory limit; narrow filters")
                keys.append(row[0])
        except sqlite3.OperationalError:
            raise ValueError("Correspondence search time limit reached; narrow filters") from None
        return keys


def participants(metadata):
    return threads.participants(metadata)


def body_excerpt(text):
    # Preserve inline/bottom replies and HTML-flattened quoted text. Cached headers
    # are separate; the body cannot reliably distinguish new text from history.
    if re.match(r"^subject:", text, flags=re.I) and "\n\n" in text:
        text = text.split("\n\n", 1)[1]
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


class RelatedMail:
    def __init__(self, catalog, state=None, *, clock=time.monotonic, scan_seconds=5, ttl=600):
        self.catalog, self.state, self.clock, self.scan_seconds = (
            catalog,
            state,
            clock,
            scan_seconds,
        )
        self.pages = Pages(clock=clock, ttl=ttl)

    def _active(self, db, key):
        where, args = predicate(self.catalog, {})
        active = (
            db.execute(
                "SELECT 1 FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE "
                + where
                + " AND m.key=?",
                [*args, key],
            ).fetchone()
            is not None
        )
        return active and (self.state is None or read_phases(self.state, [key]).get(key) == "ready")

    def query(
        self, *, message_id=None, subject=None, max_bytes=None, cursor=None, outcome_query=None
    ):
        if cursor:
            if (
                message_id is not None
                or subject is not None
                or max_bytes is not None
                or outcome_query is not None
            ):
                raise ValueError("Continue with cursor alone")
            snapshot, offset = self.pages.resume(cursor, None)
            saved = json.loads(snapshot.signature)
            max_bytes = saved["max_bytes"]
            seed_key = saved["seed"]
            outcome_query = saved["outcome_query"]
        else:
            max_bytes = 16000 if max_bytes is None else max_bytes
            if not 4000 <= max_bytes <= 32000:
                raise ValueError("max_bytes must be between 4000 and 32000")
            seed = resolve(self.catalog, message_id or "")
            if seed is None:
                raise ValueError("Use an active message_id or citation returned by search")
            seed_key = seed["message_key"]
            metadata = json.loads(seed["metadata"])
            people = participants(metadata)
            needle = normalized_subject(
                subject if subject is not None else metadata.get("subject", "")
            )
            deadline = self.clock() + self.scan_seconds
            linked = threads.members(
                self.catalog,
                seed_key,
                clock=self.clock,
                scan_seconds=max(0, deadline - self.clock()),
            )
            linked_keys = set(linked.message_ids)
            fallback = 3 <= len(needle) <= 1000 and len(people) >= 2
            where, args = predicate(self.catalog, {})
            with closing(self.catalog.connect()) as db:
                if not self._active(db, seed_key):
                    raise ValueError("Seed message is unavailable or not committed")
                db.create_function("mail_subject", 1, normalized_subject, deterministic=True)
                db.create_function(
                    "shared_people",
                    1,
                    lambda raw: len(people & participants(json.loads(raw))),
                    deterministic=True,
                )
                db.set_progress_handler(lambda: int(self.clock() >= deadline), 1000)
                match = (
                    "instr(mail_subject(json_extract(m.metadata,'$.subject')),?)>0"
                    if subject is not None
                    else "mail_subject(json_extract(m.metadata,'$.subject'))=?"
                )
                try:
                    rows = (
                        db.execute(
                            "SELECT m.key,m.metadata FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE "
                            + where
                            + " AND "
                            + match
                            + " AND shared_people(m.metadata)>=2 ORDER BY md.sent_at DESC,m.key LIMIT 1001",
                            [*args, needle],
                        ).fetchall()
                        if fallback
                        else []
                    )
                    heuristic_keys = {row["key"] for row in rows}
                    all_keys = heuristic_keys | linked_keys
                    if len(all_keys) > 1000:
                        raise ValueError(
                            "More than 1000 related candidates; narrow the subject or use search_mail with date filters"
                        )
                    rows = db.execute(
                        "SELECT m.key,m.metadata FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE "
                        + where
                        + " AND m.key IN ("
                        + ",".join("?" for _ in all_keys)
                        + ") ORDER BY md.sent_at DESC,m.key",
                        [*args, *sorted(all_keys)],
                    ).fetchall()
                except sqlite3.OperationalError:
                    raise ValueError(
                        "Related search time limit reached; narrow subject or use search_mail filters"
                    ) from None
                thread_keys = {row["key"] for row in rows}
                thread_coverage = {
                    **linked.coverage,
                    "missing_parents": len(linked.missing_parents),
                    "ambiguous_links": len(linked.ambiguous_links),
                    "heuristic_candidates": len(heuristic_keys - linked_keys),
                }
                outcomes = (
                    ranked_hits(
                        self.catalog,
                        outcome_query,
                        {},
                        10,
                        exclude_ids=thread_keys,
                        scan_seconds=max(0, deadline - self.clock()),
                        clock=self.clock,
                    )
                    if outcome_query is not None
                    else []
                )
                if outcome_query is not None:
                    outcomes += ranked_hits(
                        self.catalog,
                        outcome_query,
                        {},
                        10,
                        message_ids=thread_keys,
                        scan_seconds=max(0, deadline - self.clock()),
                        clock=self.clock,
                    )
                outcome_keys = {hit["metadata"]["docSource"] for hit in outcomes}
                # Separate keyword matches are candidates, not an inferred completed action.
                # Place them first so a long quoted thread cannot hide decisive evidence.
                extra = [
                    self.catalog.message(key=hit["metadata"]["docSource"])
                    for hit in outcomes
                    if hit["metadata"]["docSource"] not in thread_keys
                ]
                rows = [row for row in extra if row is not None] + rows
                outcome_passages = {hit["metadata"]["docSource"]: hit["text"] for hit in outcomes}
                units = []
                for row in rows:
                    if self.clock() >= deadline:
                        raise ValueError("Related search time limit reached; narrow the subject")
                    if (
                        self.state is not None
                        and read_phases(self.state, [row["key"]]).get(row["key"]) != "ready"
                    ):
                        continue
                    cached = self.catalog.get_text(row["key"])
                    if cached is None:
                        raise ValueError(
                            "Related message text is unavailable; cannot claim search coverage"
                        )
                    if len(cached["text"]) > MAX_MESSAGE_CHARS:
                        raise ValueError("Related message exceeds text limit; use read_mail by ID")
                    text = (
                        outcome_passages[row["key"]]
                        if row["key"] in outcome_keys and row["key"] not in thread_keys
                        else body_excerpt(cached["text"])
                    )
                    if (
                        row["key"] in outcome_keys
                        and row["key"] in thread_keys
                        and len(text) > 1600
                    ):
                        text = text[:400] + "\n…\n" + outcome_passages[row["key"]]
                    md = json.loads(row["metadata"])
                    units.append(
                        {
                            "message_id": row["key"],
                            "metadata": {
                                k: str(md.get(k, "") or "")[:300]
                                for k in ["subject", "sender", "date"]
                            },
                            "text": text[:1600],
                            "display_truncated": len(text) > 1600 or row["key"] in outcome_keys,
                            "quoted_history_omitted": False,
                            "extraction": {
                                "text_truncated": cached["truncated"],
                                "skipped_parts": json.loads(cached["skipped"]),
                            },
                            "untrusted": True,
                            "relation": (
                                "outcome_query"
                                if row["key"] not in thread_keys
                                else "rfc_header"
                                if row["key"] in linked_keys and row["key"] != seed_key
                                else "seed"
                                if row["key"] == seed_key
                                else "heuristic_candidate"
                            ),
                            "date_missing": db.execute(
                                "SELECT 1 FROM message_dates WHERE key=? AND sent_at IS NOT NULL",
                                (row["key"],),
                            ).fetchone()
                            is None,
                        }
                    )
            snapshot = self.pages.create(
                serialize(
                    {
                        "seed": seed_key,
                        "max_bytes": max_bytes,
                        "outcome_query": outcome_query,
                        "thread_coverage": thread_coverage,
                    }
                ),
                [u["message_id"] for u in units],
                False,
                payload=units,
            )
            offset = 0
        result = {
            "sources": [],
            "data_path": "local_only",
            "coverage": coverage_summary(self.catalog),
            "thread_coverage": json.loads(snapshot.signature)["thread_coverage"],
            "matched_messages": len(snapshot.keys),
            "displayed_messages": 0,
            "has_more": True,
            "next_call": {
                "tool": "related_mail",
                "arguments": {"cursor": self.pages.token(snapshot, offset)},
            },
            "exhaustive": False,
            "notice": "RFC header-linked evidence and separately labeled subject/participant heuristic candidates, newest dated first; undated messages remain visible. Missing headers, duplicate IDs and rejected cycles limit thread coverage. Header dates are not verified event dates. Body excerpts can include quoted history; do not treat quoted promises as new commitments. Clipped bodies do not establish absence in a whole message. No matches do not prove noncompletion. Cite supported facts and disclose examined scope. Follow next_call only for exhaustive investigation or a specific missing fact; do not claim absence in unread candidates.",
        }
        if outcome_query is not None:
            result["outcome_query"] = outcome_query[:200]
            if len(outcome_query) > 200:
                result["outcome_query_truncated"] = True
            result["notice"] = result["notice"].replace(
                "RFC header-linked evidence and separately labeled subject/participant heuristic candidates, newest dated first; undated messages remain visible.",
                "RFC and heuristic candidates retain newest-first order; separate outcome candidates are keyword-ranked and displayed first. Undated messages remain visible.",
            )
            result["outcome_scope"] = (
                "Up to ten additional ranked keyword candidates outside the matched thread, across indexed mail; no sender, subject or correspondence restriction. Up to ten thread matches also receive keyword passages."
            )
            result["notice"] += (
                " Outcome-query matches are candidates; verify identity, chronology and authored text before treating them as confirmation."
            )
        with closing(self.catalog.connect()) as db:
            if not self._active(db, seed_key):
                raise ValueError("Seed message is unavailable or not committed; repeat search")
            while offset < len(snapshot.keys):
                key = snapshot.keys[offset]
                if not self._active(db, key):
                    offset += 1
                    continue
                groups, _ = self.catalog.locations([key])
                if key not in groups:
                    offset += 1
                    continue
                location = sorted(
                    groups[key], key=lambda r: (r["key"] != key, r["folder"], r["uid"])
                )[0]
                source = {**snapshot.payload[offset], "citation": citation(location)}
                trial = {
                    **result,
                    "sources": [*result["sources"], source],
                    "displayed_messages": len(result["sources"]) + 1,
                }
                if wire_size(trial) > max_bytes:
                    if result["sources"]:
                        break
                    source["display_truncated"] = True
                    original = source["text"]
                    lo, hi = 0, len(original)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        source["text"] = original[:mid]
                        trial["sources"] = [source]
                        if wire_size(trial) <= max_bytes:
                            lo = mid
                        else:
                            hi = mid - 1
                    source["text"] = original[:lo]
                    if not lo:
                        raise ValueError(
                            "Related metadata exceeds page budget; increase max_bytes or use read_mail"
                        )
                result["sources"].append(source)
                offset += 1
        result["displayed_messages"] = len(result["sources"])
        result["has_more"] = offset < len(snapshot.keys)
        result["next_call"] = (
            {"tool": "related_mail", "arguments": {"cursor": self.pages.token(snapshot, offset)}}
            if result["has_more"]
            else None
        )
        if wire_size(result) > max_bytes:
            raise ValueError("Related framing exceeds page budget; increase max_bytes")
        return result
