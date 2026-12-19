"""Fast catalog browsing: date order, filters, paging, threads and counts."""

import pytest

from proton_rag.catalog import Catalog
from proton_rag.mailbox import Inventory
from proton_rag.mcp_server import build
from test_mail_reading import call


def message(
    catalog,
    i,
    subject,
    *,
    sender="peer@example.test",
    recipient="me@example.test",
    folder="INBOX",
    attachments=(),
    cc="",
):
    key = "proton-mail-" + format(i, "064x")
    metadata = {
        "subject": subject,
        "sender": sender,
        "recipients": recipient,
        "cc": cc,
        "date": f"Wed, {i:02d} Jun 2018 12:00:00 +0000",
        "attachments": list(attachments),
    }
    catalog.intent(key, folder, "1", str(i), str(i), False, metadata)
    catalog.store_text(key, f"subject: {subject}\n\nBody number {i}", [], False)
    catalog.activate(key, [])
    return key


def mailbox(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    keys = [
        message(catalog, 3, "Plans", sender="Alice <alice@example.test>"),
        message(catalog, 1, "Invoice", sender="shop@example.test", attachments=["inv.pdf"]),
        message(
            catalog,
            5,
            "Re: Plans",
            sender="me@example.test",
            recipient="alice@example.test",
            folder="Sent",
        ),
        message(catalog, 2, "News", sender="news@example.test", cc="bob@example.test"),
        message(catalog, 4, "Plans", sender="alice@example.test", recipient="me@example.test"),
    ]
    return catalog, keys


async def test_list_newest_first_pages_by_cursor_without_gaps(tmp_path):
    catalog, _ = mailbox(tmp_path)
    server = build(catalog, object())
    seen, page = [], await call(server, "list_mail", {"limit": 2})
    while True:
        seen += [m["subject"] for m in page["messages"]]
        if not page["has_more"]:
            break
        page = await call(server, page["next_call"]["tool"], page["next_call"]["arguments"])
    assert seen == ["Re: Plans", "Plans", "Plans", "News", "Invoice"]
    oldest = await call(server, "list_mail", {"order": "oldest", "limit": 1})
    assert oldest["messages"][0]["subject"] == "Invoice"
    assert oldest["messages"][0]["date"] == "2018-06-01T12:00:00Z"
    assert oldest["messages"][0]["preview"] == "Body number 1"
    assert oldest["latest_indexed_date"] == "2018-06-05T12:00:00Z"


async def test_undated_mail_pages_after_dated_mail_in_both_orders(tmp_path):
    catalog, _ = mailbox(tmp_path)
    for i in (6, 7):
        key = "proton-mail-" + format(i, "064x")
        catalog.intent(key, "INBOX", "1", str(i), str(i), False, {"subject": f"Undated {i}"})
        catalog.activate(key, [])
    server = build(catalog, object())
    for order, dated in [
        ("newest", ["Re: Plans", "Plans", "Plans", "News", "Invoice"]),
        ("oldest", ["Invoice", "News", "Plans", "Plans", "Re: Plans"]),
    ]:
        seen, page = [], await call(server, "list_mail", {"limit": 2, "order": order})
        while True:
            seen += [m["subject"] for m in page["messages"]]
            if not page["has_more"]:
                break
            page = await call(server, "list_mail", page["next_call"]["arguments"])
        assert seen == [*dated, "Undated 6", "Undated 7"]
    months = await call(server, "mail_stats", {"group_by": "month"})
    assert [g["group"] for g in months["groups"]] == ["2018-06", "undated"]


async def test_list_filters_combine(tmp_path):
    catalog, _ = mailbox(tmp_path)
    server = build(catalog, object())

    async def subjects(**args):
        return [m["subject"] for m in (await call(server, "list_mail", args))["messages"]]

    assert await subjects(sender="ALICE") == ["Plans", "Plans"]
    assert await subjects(recipient="bob@") == ["News"]
    assert await subjects(has_attachment=True) == ["Invoice"]
    assert await subjects(folder="Sent") == ["Re: Plans"]
    assert await subjects(sent_after="2018-06-02", sent_before="2018-06-04") == ["Plans", "News"]
    assert await subjects(days=1) == []


async def test_unread_filter_uses_synced_flags_and_leaves_unknown_out(tmp_path):
    catalog, keys = mailbox(tmp_path)
    server = build(catalog, object())
    before = await call(server, "list_mail", {"folder": "INBOX"})
    assert {m["unread"] for m in before["messages"]} == {None}
    assert (await call(server, "list_mail", {"unread": True}))["messages"] == []
    inbox = Inventory("INBOX", "1", ("1", "2", "3", "4"), frozenset({"2", "4"}))
    catalog.record_seen(inbox)

    async def subjects(**args):
        return [m["subject"] for m in (await call(server, "list_mail", args))["messages"]]

    assert await subjects(unread=True) == ["Plans", "News"]
    # The Sent copy's flags are unsynced, so it is neither read nor unread.
    assert await subjects(unread=False) == ["Plans", "Invoice"]
    counted = await call(server, "mail_stats", {"group_by": "folder", "unread": True})
    assert [(g["group"], g["count"]) for g in counted["groups"]] == [("INBOX", 2)]
    folders = {
        f["folder"]: f["unread"] for f in (await call(server, "list_folders", {}))["folders"]
    }
    assert folders == {"INBOX": 2, "Sent": None}


async def test_list_cursor_rejects_changed_arguments(tmp_path):
    catalog, _ = mailbox(tmp_path)
    server = build(catalog, object())
    page = await call(server, "list_mail", {"limit": 1})
    with pytest.raises(Exception, match="cursor alone"):
        await server.call_tool(
            "list_mail", {"cursor": page["next_call"]["arguments"]["cursor"], "sender": "x"}
        )


async def test_thread_of_lists_conversation_chronologically(tmp_path):
    catalog, keys = mailbox(tmp_path)
    server = build(catalog, object())
    page = await call(server, "list_mail", {"thread_of": keys[0], "order": "oldest"})
    assert [m["message_id"] for m in page["messages"]] == [keys[0], keys[4], keys[2]]


async def test_stats_and_folders(tmp_path):
    catalog, _ = mailbox(tmp_path)
    server = build(catalog, object())
    senders = await call(server, "mail_stats", {"group_by": "sender", "limit": 1})
    assert senders["total_messages"] == 5
    assert senders["groups"] == [
        {"group": "Alice <alice@example.test>", "count": 2, "latest_date": "2018-06-04T12:00:00Z"}
    ]
    assert senders["groups_truncated"] is True
    months = await call(server, "mail_stats", {"group_by": "month"})
    assert [(g["group"], g["count"]) for g in months["groups"]] == [("2018-06", 5)]
    folders = await call(server, "mail_stats", {"group_by": "folder", "sender": "alice"})
    assert [(g["group"], g["count"]) for g in folders["groups"]] == [("INBOX", 2)]
    listing = await call(server, "list_folders", {})
    assert [(f["folder"], f["indexed_messages"]) for f in listing["folders"]] == [
        ("INBOX", 4),
        ("Sent", 1),
    ]
