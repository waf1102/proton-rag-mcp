"""Read-only, current-source RFC candidates; subjects never establish a link.

Graphs are discovered through indexed retained headers from requested seeds only.
Late arrivals, revised source headers, index commits and deletion need no cached edges.
References provide ancestor candidates, not proof of a direct authored reply.
"""

from collections import defaultdict, deque
from contextlib import closing
from dataclasses import dataclass
from email.utils import getaddresses
import json
import sqlite3
import time

from . import extraction_state, lexical

MAX_HEADER_BYTES = 16 * 1024 * 1024
MAX_LINKS = 50_000
MAX_MEMBERS = 256


@dataclass(frozen=True)
class ThreadCandidates:
    message_ids: list[str]
    edges: list[dict]
    missing_parents: list[dict]
    ambiguous_links: list[dict]
    coverage: dict


def participants(metadata):
    """Exact mailbox addresses only; keep local-part case, normalize DNS case.

    Display names, bare domains, plus tags and aliases are never identities.
    Invalid/ambiguous address syntax is ignored rather than guessed.
    """
    values = []
    for field in ("sender", "recipients", "cc", "from", "to", "bcc"):
        value = metadata.get(field)
        if isinstance(value, str):
            values.append(value)
    result = set()
    for _, address in getaddresses(values):
        if address.count("@") != 1 or any(char.isspace() for char in address):
            continue
        local, domain = address.rsplit("@", 1)
        if local and domain:
            result.add(local + "@" + domain.lower())
    return result


def _components(nodes, outgoing, incoming, check):
    """Iterative strongly connected components, bounded without recursion."""
    visited, finished = set(), []
    for root in nodes:
        check()
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, iter(outgoing[root]))]
        while stack:
            check()
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                finished.append(node)
                stack.pop()
            elif child not in visited:
                visited.add(child)
                stack.append((child, iter(outgoing[child])))
    components, sizes = {}, {}
    for root in reversed(finished):
        if root in components:
            continue
        component = len(sizes)
        sizes[component] = 0
        components[root] = component
        pending = [root]
        while pending:
            check()
            node = pending.pop()
            sizes[component] += 1
            for parent in incoming[node]:
                if parent not in components:
                    components[parent] = component
                    pending.append(parent)
    return components, sizes


def _graph(catalog, seeds, clock, scan_seconds):
    """Discover one bounded candidate component, never materialize the mailbox."""
    deadline = clock() + scan_seconds

    def check():
        if clock() >= deadline:
            raise ValueError("RFC thread discovery exceeded time budget")

    check()
    predicate, args = lexical.predicate(catalog, {})
    version = extraction_state.HEADER_VERSION
    rows, owners = {}, {}
    links, missing, ambiguous = [], [], []
    outgoing, incoming = defaultdict(list), defaultdict(list)
    pending, scheduled = deque(), set()
    header_bytes = link_count = 0

    def schedule(key):
        if key not in scheduled:
            if len(scheduled) >= MAX_MEMBERS:
                raise ValueError("RFC thread member limit exceeded")
            scheduled.add(key)
            pending.append(key)

    for seed in seeds:
        schedule(seed)

    with closing(catalog.connect()) as db:
        # Every uniqueness check and reverse lookup sees the same source revision.
        db.execute("BEGIN")
        db.set_progress_handler(lambda: int(clock() >= deadline), 1000)
        current = (
            " FROM message_headers h JOIN messages m ON m.key=h.message_key "
            "JOIN extraction_sources s ON s.message_key=m.key "
            "WHERE s.source_digest=m.digest AND h.version=? AND s.header_version=? AND " + predicate
        )
        current_args = [version, version, *args]

        def identity_owners(header_id):
            check()
            if header_id not in owners:
                candidates = [
                    row[0]
                    for row in db.execute(
                        "SELECT h.message_key"
                        + current
                        + " AND h.rfc_message_id=? ORDER BY h.message_key LIMIT ?",
                        [*current_args, header_id, MAX_MEMBERS + 1],
                    )
                ]
                if len(candidates) > MAX_MEMBERS:
                    raise ValueError("RFC duplicate parent candidate limit exceeded")
                owners[header_id] = candidates
            return owners[header_id]

        try:
            while pending:
                check()
                key = pending.popleft()
                row = db.execute(
                    "SELECT m.key,h.rfc_message_id,h.references_json,h.in_reply_to_json "
                    "FROM messages m LEFT JOIN extraction_sources s ON s.message_key=m.key "
                    "LEFT JOIN message_headers h ON h.message_key=m.key "
                    "AND s.source_digest=m.digest AND h.version=? AND s.header_version=? "
                    "WHERE " + predicate + " AND m.key=?",
                    [version, version, *args, key],
                ).fetchone()
                if row is None:
                    continue
                rows[key] = dict(row)
                header_bytes += sum(
                    len((row[field] or "").encode("utf-8"))
                    for field in ("rfc_message_id", "references_json", "in_reply_to_json")
                )
                if header_bytes > MAX_HEADER_BYTES:
                    raise ValueError("RFC thread header discovery limit exceeded")
                references = []
                for field in ("references_json", "in_reply_to_json"):
                    if row[field]:
                        decoded = json.loads(row[field])
                        if not isinstance(decoded, list) or any(
                            not isinstance(item, str) for item in decoded
                        ):
                            raise ValueError("Invalid retained RFC header IDs")
                        references.extend(decoded)
                for header_id in dict.fromkeys(references):
                    check()
                    link_count += 1
                    if link_count > MAX_LINKS:
                        raise ValueError("RFC thread link discovery limit exceeded")
                    targets = identity_owners(header_id)
                    record = {"child_message_id": key, "rfc_message_id": header_id}
                    if not targets:
                        missing.append(record)
                    elif len(targets) != 1:
                        ambiguous.append(
                            {
                                **record,
                                "reason": "duplicate_message_id",
                                "candidate_message_ids": targets,
                            }
                        )
                    else:
                        parent = targets[0]
                        links.append((parent, key, header_id))
                        outgoing[parent].append(key)
                        incoming[key].append(parent)
                        schedule(parent)
                # A duplicated identity must not connect its alleged children to
                # either owner. Uniqueness is checked across all eligible headers.
                own_id = row["rfc_message_id"]
                if own_id and identity_owners(own_id) == [key]:
                    children = db.execute(
                        "SELECT r.message_key FROM message_header_references r "
                        "JOIN message_headers h ON h.message_key=r.message_key "
                        "JOIN messages m ON m.key=h.message_key "
                        "JOIN extraction_sources s ON s.message_key=m.key "
                        "WHERE r.rfc_message_id=? AND s.source_digest=m.digest "
                        "AND h.version=? AND s.header_version=? AND "
                        + predicate
                        + " ORDER BY r.message_key LIMIT ?",
                        [own_id, version, version, *args, MAX_MEMBERS + 1],
                    )
                    for child in children:
                        check()
                        schedule(child[0])
        except sqlite3.OperationalError as error:
            if clock() >= deadline:
                raise ValueError("RFC thread discovery exceeded time budget") from error
            raise
        finally:
            db.set_progress_handler(None, 0)

    components, sizes = _components(rows, outgoing, incoming, check)
    edges, neighbours, cycles = [], defaultdict(set), 0
    for parent, child, header_id in links:
        check()
        if components[parent] == components[child] and (
            parent == child or sizes[components[parent]] > 1
        ):
            cycles += 1
            ambiguous.append(
                {
                    "child_message_id": child,
                    "rfc_message_id": header_id,
                    "reason": "cycle",
                    "candidate_message_ids": [parent],
                }
            )
            continue
        edges.append(
            {"parent_message_id": parent, "child_message_id": child, "relation": "rfc_header"}
        )
        neighbours[parent].add(child)
        neighbours[child].add(parent)
    coverage = {
        "scope": "rfc_candidate_component",
        "scanned_messages": len(rows),
        "missing_headers": sum(row["references_json"] is None for row in rows.values()),
        "cycles_blocked": cycles,
        "scan_truncated": False,
        "member_limit_reached": False,
    }
    return rows, neighbours, edges, missing, ambiguous, coverage, check


def _members(graph, seed):
    rows, neighbours, edges, missing, ambiguous, coverage, check = graph
    selected, found = [], set()
    if seed in rows:
        pending = deque([seed])
        found.add(seed)
        while pending:
            check()
            node = pending.popleft()
            selected.append(node)
            for neighbour in sorted(neighbours[node]):
                if neighbour not in found:
                    if len(found) >= MAX_MEMBERS:
                        raise ValueError("RFC thread member limit exceeded")
                    found.add(neighbour)
                    pending.append(neighbour)
    selected_missing = [item for item in missing if item["child_message_id"] in found]
    selected_ambiguous = [item for item in ambiguous if item["child_message_id"] in found]
    return ThreadCandidates(
        selected,
        [
            edge
            for edge in edges
            if edge["parent_message_id"] in found and edge["child_message_id"] in found
        ],
        selected_missing,
        selected_ambiguous,
        {
            **coverage,
            "complete": not (coverage["missing_headers"] or selected_missing or selected_ambiguous),
            "missing_parents": len(selected_missing),
            "ambiguous_links": len(selected_ambiguous),
        },
    )


def members(catalog, message_id, *, clock=time.monotonic, scan_seconds=10):
    """Return indexed active/committed RFC candidates for the requested seed.

    Mailbox size is unrestricted. Component, header, edge and time budgets fail
    closed without guessing uniqueness from a truncated mailbox scan.
    Undated retained mail can supply RFC parents.
    """
    return reconcile(catalog, [message_id], clock=clock, scan_seconds=scan_seconds)[message_id]


def reconcile(catalog, message_ids, *, clock=time.monotonic, scan_seconds=10):
    """Recompute requested IDs against one fresh local header snapshot.

    Returning the current results is the reconciliation operation: no persisted
    relationship state exists to drift after arrivals, refetch or deletion.
    """
    requested = list(dict.fromkeys(message_ids))
    if len(requested) > MAX_MEMBERS:
        raise ValueError("RFC reconciliation member limit exceeded")
    if not requested:
        return {}
    seeds = {key: catalog.canonical_key(key) for key in requested}
    graph = _graph(catalog, seeds.values(), clock, scan_seconds)
    return {key: _members(graph, seed) for key, seed in seeds.items()}
