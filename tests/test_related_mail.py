"""Related-message evidence must expose replies without claiming global thread coverage."""

import hashlib
import json
from email.message import EmailMessage

import pytest

from proton_rag.catalog import Catalog
from proton_rag.mcp_server import build
from proton_rag.message_content import capture
from proton_rag.retrieval import wire_size
from test_mail_reading import call


def message(
    catalog,
    i,
    subject,
    body,
    *,
    sender="peer@example.test",
    recipient="me@example.test",
    date=None,
    header_id=None,
    references=(),
    reply_to=None,
):
    key = "proton-mail-" + format(i, "064x")
    metadata = {
        "subject": subject,
        "sender": sender,
        "recipients": recipient,
        "date": f"Wed, {i:02d} Jun 2018 12:00:00 +0000" if date is None else date,
    }
    source = None
    digest = str(i)
    if header_id is not None:
        raw = EmailMessage()
        raw["Subject"] = subject
        raw["From"] = sender
        if recipient:
            raw["To"] = recipient
        if metadata["date"]:
            raw["Date"] = metadata["date"]
        raw["Message-ID"] = header_id
        if references:
            raw["References"] = " ".join(references)
        if reply_to is not None:
            raw["In-Reply-To"] = reply_to
        raw.set_content(body)
        source = raw.as_bytes()
        digest = hashlib.sha256(source).hexdigest()
    catalog.intent(key, "INBOX", "1", str(i), digest, False, metadata)
    catalog.store_text(key, f"subject: {subject}\nsender: {sender}\n\n{body}", [], False)
    catalog.activate(key, [])
    if source is not None:
        capture(catalog, key, source)
    return key


async def test_related_finds_reply_and_preserves_quoted_context(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(
        catalog,
        1,
        "Service Record",
        "Did you find my record?",
        sender="me@example.test",
        recipient="peer@example.test",
    )
    reply = message(
        catalog,
        2,
        "RE: Fwd: Service Record",
        "I have it. We can meet Friday.\n\nOn Tuesday, Me wrote:\nDid you find my record?",
    )
    message(
        catalog, 3, "Service Record", "Different person's records", sender="stranger@example.test"
    )
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    assert [s["message_id"] for s in result["sources"]] == [reply, seed]
    assert "I have it. We can meet Friday." in result["sources"][0]["text"]
    assert "Did you find" in result["sources"][0]["text"]
    assert result["sources"][0]["quoted_history_omitted"] is False
    assert result["matched_messages"] == 2
    assert result["has_more"] is False
    assert result["exhaustive"] is False


async def test_related_outcome_query_finds_other_sender_and_subject_without_assuming_completion(
    tmp_path,
):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Re: Receipt correction", "I will refund $47.52.")
    pending = message(catalog, 2, "Re: Receipt correction", "I am still working on the refund.")
    receipt = message(
        catalog,
        3,
        "Deposit notification",
        "Shop sent you $47.52. Memo: refund.",
        sender="bank@bank.example",
        recipient="me@example.test",
    )
    message(
        catalog,
        4,
        "Deposit notification",
        "Different amount $48.52 refund.",
        sender="bank@bank.example",
    )
    server = build(catalog, object())
    result = await call(
        server, "related_mail", {"message_id": seed, "outcome_query": '"47.52"', "max_bytes": 4000}
    )
    assert result["outcome_query"] == '"47.52"'
    found = []
    while True:
        assert wire_size(result) <= 4000
        found.extend(result["sources"])
        if not result["has_more"]:
            break
        result = await call(server, "related_mail", result["next_call"]["arguments"])
    assert {s["message_id"] for s in found} == {seed, pending, receipt}
    deposit = next(s for s in found if s["message_id"] == receipt)
    assert deposit["relation"] == "outcome_query"
    assert "Shop sent you $47.52" in deposit["text"]
    assert "candidate" in result["notice"].lower()
    assert result["exhaustive"] is False


async def test_related_subject_override_includes_renamed_exchange(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Service Record Community Hours", "I will update the hours")
    reply = message(catalog, 2, "Re: Service Record", "Here are the records.")
    result = await call(
        build(catalog, object()), "related_mail", {"message_id": seed, "subject": "Service Record"}
    )
    assert [s["message_id"] for s in result["sources"]] == [reply, seed]


async def test_related_cursor_preserves_budget_rechecks_deletion_and_rejects_changed_arguments(
    tmp_path,
):
    catalog = Catalog(tmp_path / "catalog.db")
    keys = [message(catalog, i, "Receipt correction", "日本語 🦊 " * 300) for i in range(1, 9)]
    server = build(catalog, object())
    result = await call(server, "related_mail", {"message_id": keys[0], "max_bytes": 4000})
    assert result["has_more"]
    assert wire_size(result) <= 4000
    first = [s["message_id"] for s in result["sources"]]
    with pytest.raises(Exception, match="cursor alone"):
        await server.call_tool(
            "related_mail",
            {"cursor": result["next_call"]["arguments"]["cursor"], "subject": "Changed"},
        )
    catalog.retire(keys[1])
    recovered = first
    while result["has_more"]:
        result = await call(server, "related_mail", result["next_call"]["arguments"])
        assert wire_size(result) <= 4000
        recovered += [s["message_id"] for s in result["sources"]]
    assert recovered == [key for key in reversed(keys) if key != keys[1]]


async def test_related_excludes_uncommitted_content_and_reports_skipped_attachments(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Technical change", "I will deploy the change")
    pending = message(catalog, 2, "Re: Technical change", "Deployment completed")
    with catalog.connect() as db:
        db.execute("CREATE TABLE index_messages (key TEXT PRIMARY KEY, phase TEXT)")
        db.executemany(
            "INSERT INTO index_messages VALUES (?,?)", [(seed, "ready"), (pending, "uploading")]
        )
    catalog.store_text(
        seed,
        "The deployment plan is attached",
        [{"name": "scan.png", "reason": "unsupported"}],
        False,
    )
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    assert [s["message_id"] for s in result["sources"]] == [seed]
    assert result["sources"][0]["extraction"]["skipped_parts"] == [
        {"name": "scan.png", "reason": "unsupported"}
    ]
    assert "unsupported" in json.dumps(result)


async def test_related_does_not_treat_technical_from_field_as_quoted_history(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    text = "From: service@example.test\nTo: relay@example.test\nUse these values in the relay configuration."
    seed = message(catalog, 1, "Relay configuration", text)
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    assert result["sources"][0]["text"] == text
    assert result["sources"][0]["quoted_history_omitted"] is False


async def test_related_preserves_inline_completion_and_quoted_context(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    text = "See my answers inline.\n> Can you send the corrected receipt?\nYes, attached. It is now corrected."
    seed = message(catalog, 1, "Receipt correction", text)
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    assert "Yes, attached. It is now corrected." in result["sources"][0]["text"]


async def test_correspondence_candidates_are_memory_and_time_bounded(tmp_path):
    from proton_rag.related import correspondence_keys

    catalog = Catalog(tmp_path / "catalog.db")
    message(catalog, 1, "Re: Technical reply", "Done")
    with pytest.raises(ValueError, match="memory limit"):
        correspondence_keys(catalog, {}, max_bytes=1)
    with pytest.raises(ValueError, match="time limit"):
        correspondence_keys(catalog, {}, scan_seconds=0)


async def test_related_preserves_html_flattened_reply_and_history(tmp_path):
    from proton_rag.extract import parse

    raw = b"Content-Type: text/html\r\n\r\n<div>Done, the receipt is attached.</div><div>On Tuesday, Me wrote:</div><blockquote>I will send tomorrow.</blockquote>"
    extracted = parse(raw)
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Corrected receipt", extracted["text"])
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    assert "Done, the receipt is attached." in result["sources"][0]["text"]
    assert "I will send tomorrow." in result["sources"][0]["text"]
    assert result["sources"][0]["quoted_history_omitted"] is False
    assert "quoted history" in result["notice"]


def test_related_expiry_and_retired_seed(tmp_path):
    from proton_rag.related import RelatedMail

    catalog = Catalog(tmp_path / "catalog.db")
    keys = [message(catalog, i, "Receipt correction", "日本語 🦊 " * 300) for i in range(1, 4)]
    now = [0]
    reader = RelatedMail(catalog, clock=lambda: now[0], ttl=1)
    result = reader.query(message_id=keys[0], max_bytes=4000)
    now[0] = 2
    with pytest.raises(ValueError, match="expired"):
        reader.query(**result["next_call"]["arguments"])
    result = reader.query(message_id=keys[0], max_bytes=4000)
    catalog.retire(keys[0])
    with pytest.raises(ValueError, match="Seed message is unavailable"):
        reader.query(**result["next_call"]["arguments"])


async def test_outcome_pages_recheck_commit_and_deletion_and_bind_query(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Re: Technical change", "I will update reference xyz-42.")
    receipts = [
        message(
            catalog,
            i,
            "Build notification",
            "日本語 🦊 " * 300 + " xyz-42 completed.",
            sender="ci@example.test",
        )
        for i in range(2, 8)
    ]
    with catalog.connect() as db:
        db.execute("CREATE TABLE index_messages (key TEXT PRIMARY KEY, phase TEXT)")
        db.executemany(
            "INSERT INTO index_messages VALUES (?,?)", [(k, "ready") for k in [seed, *receipts]]
        )
        db.execute("UPDATE index_messages SET phase='uploading' WHERE key=?", (receipts[-1],))
    server = build(catalog, object())
    result = await call(
        server, "related_mail", {"message_id": seed, "outcome_query": '"xyz-42"', "max_bytes": 4000}
    )
    assert result["has_more"]
    found = [s["message_id"] for s in result["sources"]]
    unseen = next(k for k in receipts[:-1] if k not in found)
    catalog.retire(unseen)
    with pytest.raises(Exception, match="cursor alone"):
        await server.call_tool(
            "related_mail", {**result["next_call"]["arguments"], "outcome_query": "other"}
        )
    while result["has_more"]:
        result = await call(server, "related_mail", result["next_call"]["arguments"])
        assert wire_size(result) <= 4000
        assert result["outcome_query"] == '"xyz-42"'
        found.extend(s["message_id"] for s in result["sources"])
    assert len(found) == len(set(found))
    assert set(found) == {seed, *receipts[:-1]} - {unseen}


def test_ranked_keyword_candidates_are_bounded_and_reject_invalid_queries(tmp_path):
    from proton_rag.lexical import ranked_hits

    catalog = Catalog(tmp_path / "catalog.db")
    for i in range(1, 15):
        message(catalog, i, "Build notification", "日本語 🦊 " * 2000 + " xyz-42 completed.")
    hits = ranked_hits(catalog, '"xyz-42"', {}, 10)
    assert len(hits) == 10
    assert all(len(h["text"]) <= 1600 and "completed" in h["text"] for h in hits)
    with pytest.raises(ValueError, match="time limit"):
        ranked_hits(catalog, "completed", {}, 10, scan_seconds=0)
    for query in ["", '"unfinished', "*"]:
        with pytest.raises(ValueError, match="exact query"):
            ranked_hits(catalog, query, {}, 10)


async def test_outcome_keeps_deep_match_and_authored_prefix_in_same_thread(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Re: Technical change", "I will fix reference REF12345.")
    reply = message(
        catalog,
        2,
        "Re: Technical change",
        "Here is the completion log.\n" + "layout " * 1000 + "\nPayment received REF12345.",
    )
    result = await call(
        build(catalog, object()), "related_mail", {"message_id": seed, "outcome_query": "REF12345"}
    )
    text = next(s["text"] for s in result["sources"] if s["message_id"] == reply)
    assert "Here is the completion log." in text
    assert "Payment received REF12345." in text


async def test_outcome_long_unicode_query_fits_minimum_budget(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(catalog, 1, "Re: Technical change", "I will update the record.")
    query = " OR ".join('"' + "未" * 80 + str(i) + '"' for i in range(40))
    result = await call(
        build(catalog, object()),
        "related_mail",
        {"message_id": seed, "outcome_query": query, "max_bytes": 4000},
    )
    assert wire_size(result) <= 4000
    assert result["sources"][0]["message_id"] == seed
    assert result["outcome_query_truncated"] is True


async def test_outcome_slots_add_evidence_beyond_already_included_thread(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    keys = [
        message(catalog, i, "Re: Receipt correction", "REF12345 refund received.")
        for i in range(1, 15)
    ]
    bank = message(
        catalog,
        15,
        "Bank notification",
        "Incidental terms " * 1000 + "REF12345 refund received.",
        sender="bank@example.test",
    )
    server = build(catalog, object())
    result = await call(
        server,
        "related_mail",
        {"message_id": keys[0], "outcome_query": "REF12345 AND refund", "max_bytes": 16000},
    )
    assert result["sources"][0]["message_id"] == bank
    assert result["sources"][0]["relation"] == "outcome_query"
    assert "REF12345 refund received" in result["sources"][0]["text"]
    found = [s["message_id"] for s in result["sources"]]
    while result["has_more"]:
        result = await call(server, "related_mail", result["next_call"]["arguments"])
        assert wire_size(result) <= 16000
        found.extend(s["message_id"] for s in result["sources"])
    assert set(found) == {bank, *keys}


@pytest.mark.parametrize("subject", ["", "Re"])
async def test_renamed_subject_found_through_reply_header(tmp_path, subject):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(
        catalog,
        1,
        subject,
        "I will locate the record.",
        recipient="",
        header_id="<record-root@example.test>",
        references=("<missing-ancestor@example.test>",),
    )
    reply = message(
        catalog,
        2,
        "Your requested archive is ready",
        "Found the original record.",
        sender="archive@example.test",
        recipient="",
        header_id="<record-reply@example.test>",
        references=("<duplicate-archive@example.test>", "<record-root@example.test>"),
        reply_to="<record-root@example.test>",
    )
    for i in (3, 4):
        message(
            catalog,
            i,
            "Unrelated archive",
            "This duplicated ID is not a definite parent.",
            recipient="",
            header_id="<duplicate-archive@example.test>",
        )
    before = {key: catalog.get_text(key) for key in (seed, reply)}
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    sources = {source["message_id"]: source for source in result["sources"]}
    assert set(sources) == {seed, reply}
    assert sources[seed]["relation"] == "seed"
    assert sources[reply]["relation"] == "rfc_header"
    assert sources[reply]["text"] == "Found the original record."
    assert all(source["date_missing"] is False for source in sources.values())
    assert result["thread_coverage"]["missing_parents"] == 1
    assert result["thread_coverage"]["ambiguous_links"] >= 1
    assert set(result["thread_coverage"]) - {"missing_parents", "ambiguous_links"}
    assert result["coverage"]
    assert result["data_path"] == "local_only"
    assert result["exhaustive"] is False
    assert {key: catalog.get_text(key) for key in before} == before


async def test_reused_subject_is_labeled_heuristic_not_definitive(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(
        catalog,
        1,
        "Record request",
        "First request.",
        header_id="<first-request@example.test>",
    )
    unrelated = message(
        catalog,
        2,
        "Re: Record request",
        "A separate request months later.",
        header_id="<independent-request@example.test>",
    )
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    sources = {source["message_id"]: source for source in result["sources"]}
    assert set(sources) == {seed, unrelated}
    assert sources[unrelated]["relation"] == "heuristic_candidate"
    assert sources[seed]["relation"] in {"seed", "heuristic_candidate"}
    assert all(source["relation"] != "rfc_header" for source in sources.values())
    assert all(source["date_missing"] is False for source in sources.values())
    assert result["thread_coverage"]["heuristic_candidates"] >= 1
    assert result["thread_coverage"]["missing_parents"] == 0
    assert result["thread_coverage"]["ambiguous_links"] == 0
    assert result["exhaustive"] is False


async def test_undated_message_is_not_lost(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(
        catalog,
        1,
        "",
        "When was it sent?",
        recipient="",
        header_id="<date-root@example.test>",
    )
    undated = message(
        catalog,
        2,
        "The requested record",
        "Here it is; the date header is absent.",
        recipient="",
        date="",
        header_id="<undated-reply@example.test>",
        references=("<date-root@example.test>",),
    )
    result = await call(build(catalog, object()), "related_mail", {"message_id": seed})
    assert [source["message_id"] for source in result["sources"]] == [seed, undated]
    sources = {source["message_id"]: source for source in result["sources"]}
    assert sources[seed]["date_missing"] is False
    assert sources[undated]["date_missing"] is True
    assert sources[undated]["relation"] == "rfc_header"
    assert sources[undated]["metadata"]["date"] == ""
    assert result["matched_messages"] == 2


async def test_outcome_query_still_finds_other_subject(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed = message(
        catalog,
        1,
        "",
        "I will refund REF-4725.",
        recipient="",
        header_id="<refund-root@example.test>",
    )
    reply = message(
        catalog,
        2,
        "Processing your request",
        "The refund is being processed.",
        recipient="",
        header_id="<refund-reply@example.test>",
        reply_to="<refund-root@example.test>",
    )
    receipt = message(
        catalog,
        3,
        "Deposit notice",
        "REF-4725 credited to your account.",
        sender="bank@example.test",
        header_id="<bank-deposit@example.test>",
    )
    server = build(catalog, object())
    result = await call(
        server,
        "related_mail",
        {"message_id": seed, "outcome_query": '"REF-4725"', "max_bytes": 4000},
    )
    found = []
    while True:
        assert wire_size(result) <= 4000
        assert result["outcome_query"] == '"REF-4725"'
        assert result["thread_coverage"]["missing_parents"] == 0
        assert result["thread_coverage"]["ambiguous_links"] == 0
        found.extend(result["sources"])
        if not result["has_more"]:
            break
        result = await call(server, "related_mail", result["next_call"]["arguments"])
    sources = {source["message_id"]: source for source in found}
    assert set(sources) == {seed, reply, receipt}
    assert len(found) == len(sources)
    assert sources[seed]["relation"] == "seed"
    assert sources[reply]["relation"] == "rfc_header"
    assert sources[receipt]["relation"] == "outcome_query"
    assert "REF-4725 credited" in sources[receipt]["text"]
    assert all(source["date_missing"] is False for source in found)
    assert result["exhaustive"] is False


async def test_deleted_member_hidden_on_continuation(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    keys = [
        message(
            catalog,
            i,
            f"Renamed archive {i}",
            "日本語 🦊 " * 300,
            recipient="",
            header_id=f"<archive-{i}@example.test>",
            reply_to=f"<archive-{i - 1}@example.test>" if i > 1 else None,
        )
        for i in range(1, 9)
    ]
    server = build(catalog, object())
    result = await call(server, "related_mail", {"message_id": keys[0], "max_bytes": 4000})
    assert result["has_more"] is True
    assert wire_size(result) <= 4000
    found = list(result["sources"])
    seen = {source["message_id"] for source in found}
    deleted = next(key for key in keys[1:] if key not in seen)
    catalog.retire(deleted)
    while result["has_more"]:
        result = await call(server, "related_mail", result["next_call"]["arguments"])
        assert wire_size(result) <= 4000
        assert all(source["message_id"] != deleted for source in result["sources"])
        found.extend(result["sources"])
    assert [source["message_id"] for source in found] == [
        key for key in reversed(keys) if key != deleted
    ]
    assert len(found) == len({source["message_id"] for source in found})
    assert all(
        source["relation"] == ("seed" if source["message_id"] == keys[0] else "rfc_header")
        for source in found
    )
    assert all(source["date_missing"] is False for source in found)
