"""Group4: local RFC graph regressions, without embeddings or mailbox access."""

import hashlib
import json
from email.message import EmailMessage

import pytest

from proton_rag.catalog import Catalog
from proton_rag.evidence import citation, resolve
from proton_rag.extract import parse
from proton_rag.message_content import capture
from proton_rag import threads


def ingest(catalog, key, header_id, *, references=(), reply_to=(), active=True):
    msg = EmailMessage()
    msg["Message-ID"] = header_id
    msg["Subject"] = "Unrelated subject " + key
    msg["From"] = "Alice <alice@example.test>"
    msg["To"] = "Bob <bob@example.test>"
    if references:
        msg["References"] = " ".join(references)
    if reply_to:
        msg["In-Reply-To"] = " ".join(reply_to)
    msg.set_content("Original unchanged wording " + key)
    raw = msg.as_bytes()
    parsed = parse(raw)
    canonical = catalog.intent(
        key, "INBOX", "1", key, hashlib.sha256(raw).hexdigest(), False, parsed["metadata"]
    )
    catalog.store_text(canonical, parsed["text"], parsed["skipped"], parsed["text_truncated"])
    capture(catalog, canonical, raw)
    if active:
        catalog.activate(key, ["point-" + key])
    return canonical


def test_late_parent_reconciles_without_losing_citations(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    child = ingest(catalog, "child", "<child@example.test>", reply_to=("<parent@example.test>",))
    old_citation = citation(catalog.message(key=child))
    text = catalog.get_text(child)
    first = threads.members(catalog, child)
    assert first.message_ids == [child]
    assert first.missing_parents == [
        {"child_message_id": child, "rfc_message_id": "<parent@example.test>"}
    ]
    parent = ingest(catalog, "parent", "<parent@example.test>")
    reconciled = threads.reconcile(catalog, [child])[child]
    assert set(reconciled.message_ids) == {parent, child}
    assert reconciled.missing_parents == []
    assert reconciled.edges == [
        {"parent_message_id": parent, "child_message_id": child, "relation": "rfc_header"}
    ]
    assert resolve(catalog, old_citation)["message_key"] == child
    assert citation(catalog.message(key=parent)) == citation(
        resolve(catalog, citation(catalog.message(key=parent)))
    )
    assert catalog.get_text(child) == text
    with catalog.connect() as db:
        assert (
            db.execute("SELECT sent_at FROM message_dates WHERE key=?", (parent,)).fetchone()[0]
            is None
        )


def test_reference_cycle_is_bounded_and_reported(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    a = ingest(catalog, "a", "<a@example.test>", reply_to=("<b@example.test>",))
    ingest(catalog, "b", "<b@example.test>", reply_to=("<a@example.test>",))
    result = threads.members(catalog, a)
    assert result.message_ids == [a]
    assert result.edges == []
    assert result.coverage["cycles_blocked"] == 2
    assert any(link["reason"] == "cycle" for link in result.ambiguous_links)
    self_key = ingest(catalog, "self", "<self@example.test>", reply_to=("<self@example.test>",))
    assert threads.members(catalog, self_key).edges == []


def test_duplicate_message_id_does_not_force_parent(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    child = ingest(
        catalog, "child", "<child@example.test>", references=("<duplicate@example.test>",)
    )
    one = ingest(catalog, "one", "<duplicate@example.test>")
    two = ingest(catalog, "two", "<duplicate@example.test>")
    result = threads.members(catalog, child)
    assert result.message_ids == [child]
    assert result.edges == []
    assert result.ambiguous_links[0]["reason"] == "duplicate_message_id"
    assert set(result.ambiguous_links[0]["candidate_message_ids"]) == {one, two}
    catalog.mark_deleting(two)
    assert set(threads.members(catalog, child).message_ids) == {child, one}
    catalog.forget(one)
    assert threads.members(catalog, child).missing_parents


def test_group4_prepared_inactive_uncommitted_and_stale_headers_excluded(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    child = ingest(catalog, "child", "<child@example.test>", reply_to=("<parent@example.test>",))
    parent = ingest(catalog, "parent", "<parent@example.test>", active=False)
    assert threads.members(catalog, child).message_ids == [child]
    catalog.activate(parent, ["parent-point"])
    with catalog.connect() as db:
        db.execute("CREATE TABLE index_messages (key TEXT PRIMARY KEY, phase TEXT)")
        db.execute("INSERT INTO index_messages VALUES (?, 'ready')", (child,))
        db.execute("INSERT INTO index_messages VALUES (?, 'prepared')", (parent,))
    assert threads.members(catalog, child).message_ids == [child]
    with catalog.connect() as db:
        db.execute("UPDATE index_messages SET phase='ready' WHERE key=?", (parent,))
    assert set(threads.members(catalog, child).message_ids) == {child, parent}
    with catalog.connect() as db:
        db.execute("UPDATE messages SET digest='changed' WHERE key=?", (parent,))
    assert threads.members(catalog, child).message_ids == [child]
    with catalog.connect() as db:
        db.execute("UPDATE documents SET active=0 WHERE message_key=?", (child,))
    assert threads.members(catalog, child).message_ids == []


def test_group4_subjects_never_link_and_participants_use_exact_addresses(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    a = ingest(catalog, "a", "<a@example.test>")
    ingest(catalog, "b", "<b@example.test>")
    assert threads.members(catalog, a).message_ids == [a]
    assert threads.participants(
        {
            "sender": "Same Name <Alice@EXAMPLE.TEST>",
            "recipients": "Same Name <other@example.test>, bob@elsewhere.test",
            "cc": "Alice@example.test",
        }
    ) == {"Alice@example.test", "other@example.test", "bob@elsewhere.test"}
    assert threads.participants({"sender": "Same Name", "recipients": "example.test"}) == set()


def test_component_and_time_limits_fail_closed(tmp_path, monkeypatch):
    catalog = Catalog(tmp_path / "catalog.db")
    root = ingest(catalog, "root", "<root@example.test>")
    ingest(catalog, "child", "<child@example.test>", references=("<root@example.test>",))
    monkeypatch.setattr(threads, "MAX_MEMBERS", 1)
    with pytest.raises(ValueError, match="member limit"):
        threads.members(catalog, root)
    with pytest.raises(ValueError, match="budget"):
        threads.members(catalog, root, clock=lambda: 1, scan_seconds=0)


def test_group4_alias_memberships_and_missing_header_coverage(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = ingest(catalog, "seed", "<seed@example.test>")
    row = catalog.message(key=seed)
    alias = catalog.intent(
        "alias", "Archive", "1", "2", row["digest"], False, json.loads(row["metadata"])
    )
    catalog.activate("alias", ["same-point"])
    assert alias == seed
    assert threads.members(catalog, "alias").message_ids == [seed]
    catalog.retire("seed")
    assert threads.members(catalog, seed).message_ids == [seed]
    with catalog.connect() as db:
        db.execute("DELETE FROM message_headers WHERE message_key=?", (seed,))
    result = threads.members(catalog, seed)
    assert result.message_ids == [seed]
    assert result.coverage["missing_headers"] == 1
    assert result.coverage["complete"] is False
    assert all(not isinstance(value, list) for value in result.coverage.values())
    catalog.forget("seed")
    assert threads.members(catalog, "alias").message_ids == [seed]
    catalog.forget("alias")
    assert threads.members(catalog, seed).message_ids == []


def add_unrelated_mail(catalog, count):
    """Bulk synthetic source records, avoiding MIME parsing for irrelevant mail."""
    with catalog.connect() as db:
        db.executemany(
            "INSERT INTO messages VALUES (?,?, '[]',1,?, 'active')",
            (
                (
                    f"noise-{i}",
                    f"noise-digest-{i}",
                    '{"subject":"Unrelated","sender":"noise@example.test"}',
                )
                for i in range(count)
            ),
        )
        db.execute(
            "INSERT INTO documents (key,folder,validity,uid,digest,message_key,active,synthetic) "
            "SELECT key,'Archive','1',key,digest,key,1,1 "
            "FROM messages WHERE key LIKE 'noise-%'"
        )
        db.execute(
            "INSERT INTO extraction_sources SELECT key,digest,1,1,1,'complete',NULL,NULL "
            "FROM messages WHERE key LIKE 'noise-%'"
        )
        db.execute(
            "INSERT INTO message_headers SELECT key,'<' || key || '@example.test>','[]','[]',1 "
            "FROM messages WHERE key LIKE 'noise-%'"
        )


def test_large_mailbox_discovers_only_requested_rfc_component(tmp_path, monkeypatch):
    catalog = Catalog(tmp_path / "catalog.db")
    root = ingest(catalog, "root", "<root@example.test>")
    reply = ingest(catalog, "reply", "<reply@example.test>", reply_to=("<root@example.test>",))
    monkeypatch.setattr(threads, "MAX_MEMBERS", 2)
    add_unrelated_mail(catalog, 10_001)
    result = threads.members(catalog, root)
    assert set(result.message_ids) == {root, reply}
    assert result.edges == [
        {"parent_message_id": root, "child_message_id": reply, "relation": "rfc_header"}
    ]
    assert result.coverage["scanned_messages"] == 2
    assert result.coverage["complete"]


def test_duplicate_parent_outside_discovered_component_is_still_ambiguous(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    root = ingest(catalog, "root", "<duplicate@example.test>")
    reply = ingest(catalog, "reply", "<reply@example.test>", reply_to=("<duplicate@example.test>",))
    add_unrelated_mail(catalog, 10_001)
    other = ingest(catalog, "zz-distant", "<duplicate@example.test>")
    result = threads.members(catalog, reply)
    assert result.message_ids == [reply]
    assert result.edges == []
    assert set(result.ambiguous_links[0]["candidate_message_ids"]) == {root, other}


def test_unrelated_missing_headers_and_cycles_do_not_change_thread_coverage(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    root = ingest(catalog, "root", "<root@example.test>")
    ingest(
        catalog,
        "elsewhere-a",
        "<elsewhere-a@example.test>",
        reply_to=("<elsewhere-b@example.test>",),
    )
    ingest(
        catalog,
        "elsewhere-b",
        "<elsewhere-b@example.test>",
        reply_to=("<elsewhere-a@example.test>",),
    )
    absent = ingest(catalog, "unavailable", "<unavailable@example.test>")
    with catalog.connect() as db:
        db.execute("DELETE FROM message_headers WHERE message_key=?", (absent,))
    result = threads.members(catalog, root)
    assert result.message_ids == [root]
    assert result.coverage["scope"] == "rfc_candidate_component"
    assert result.coverage["missing_headers"] == 0
    assert result.coverage["cycles_blocked"] == 0
    assert result.coverage["complete"]
