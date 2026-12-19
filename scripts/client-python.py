"""Second real-service client; no excerpts or credentials in output."""

import asyncio
import json
import os
import sys
import re
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run():
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in (
            "PATH",
            "RAG_STATE_DIR",
            "QDRANT_URL",
            "QDRANT_API_KEY",
            "QDRANT_COLLECTION",
            "OLLAMA_URL",
            "RAG_MCP_RESULT_FORMAT",
        )
    }
    async with stdio_client(
        StdioServerParameters(command=sys.executable, args=["-m", "proton_rag.mcp_server"], env=env)
    ) as (r, w):
        async with ClientSession(r, w) as client:
            init = await client.initialize()
            tools = await client.list_tools()
            named_tools = {tool.name: tool for tool in tools.tools}
            assert named_tools["read_attachment_text"].annotations.readOnlyHint
            assert named_tools["search_mail"].annotations.readOnlyHint
            if os.environ.get("RAG_INTEROP_OCR_QUERY"):
                found = await client.call_tool(
                    "search_mail",
                    {
                        "query": os.environ["RAG_INTEROP_OCR_QUERY"],
                        "mode": "exact",
                    },
                )
                assert not found.isError
                source = json.loads(found.content[0].text)["sources"][0]
                assert source["citation"].startswith("attachment:///")
                page = await client.call_tool(
                    "read_attachment_text", {"source_id": source["citation"]}
                )
                assert not page.isError
                assert json.loads(page.content[0].text)["method"] in ("ocr", "native")
            if os.environ.get("RAG_INTEROP_OCR_SEMANTIC_QUERY"):
                found = await client.call_tool(
                    "search_mail",
                    {
                        "query": os.environ["RAG_INTEROP_OCR_SEMANTIC_QUERY"],
                        "max_bytes": 16000,
                    },
                )
                assert not found.isError
                sources = json.loads(found.content[0].text)["sources"]
                source = next(s for s in sources if s.get("provenance", {}).get("method") == "ocr")
                assert source["citation"].startswith("attachment:///")
                for span in source["source_spans"]:
                    page = await client.call_tool(
                        "read_attachment_text",
                        {
                            "source_id": source["citation"],
                            "offset": span["start"],
                            "length": span["end"] - span["start"],
                        },
                    )
                    assert not page.isError
                    assert (
                        json.loads(page.content[0].text)["text"]
                        == source["text"][span["document_start"] : span["document_end"]]
                    )
            result = await client.call_tool(
                "search_mail",
                {"query": os.environ.get("RAG_INTEROP_QUERY", "When does cobalt arrive?")},
            )
            assert not result.isError
            assert result.structuredContent == (
                None
                if env.get("RAG_MCP_RESULT_FORMAT") == "text"
                else json.loads(result.content[0].text)
            )
            if not os.environ.get("RAG_INTEROP_QUERY"):
                assert "Tuesday" in result.content[0].text
            assert "imap:///" in result.content[0].text
            hit = json.loads(result.content[0].text)["sources"][0]
            original = None
            if os.environ.get("RAG_INTEROP_QUERY"):
                full = await client.call_tool(
                    "read_mail", {"message_id": hit["message_id"], "length": 128}
                )
                assert not full.isError
                original = json.loads(full.content[0].text)["text"]
            evidence = await client.call_tool(
                "grep_mail",
                {
                    "pattern": re.escape(original[:32])
                    if os.environ.get("RAG_INTEROP_QUERY")
                    else "ABC123",
                    "message_ids": [hit["message_id"]],
                    "max_bytes": 4000,
                },
            )
            assert not evidence.isError
            assert evidence.structuredContent == (
                None
                if env.get("RAG_MCP_RESULT_FORMAT") == "text"
                else json.loads(evidence.content[0].text)
            )
            assert len(evidence.content[0].text.encode()) <= 4000
            assert json.loads(evidence.content[0].text)["sources"][0]["citation"] == hit["citation"]
            batch = await client.call_tool(
                "read_mail_batch",
                {
                    "requests": [
                        {"message_id": hit["message_id"], "length": 128},
                        {"message_id": "unknown-fixture"},
                    ]
                },
            )
            assert not batch.isError
            assert len(batch.content[0].text.encode()) <= 3900
            messages = json.loads(batch.content[0].text)["messages"]
            assert messages[0]["message_id"] == hit["message_id"]
            assert messages[0]["offset"] == 0
            assert messages[1]["error"]
            alias = await client.call_tool("read_mail_batch", {"message_ids": [hit["message_id"]]})
            assert not alias.isError
            page = json.loads(alias.content[0].text)
            if page["next_call"]:
                following = await client.call_tool(
                    page["next_call"]["tool"], page["next_call"]["arguments"]
                )
                assert not following.isError
                assert (
                    json.loads(following.content[0].text)["messages"][0]["offset"]
                    == page["messages"][0]["next_offset"]
                )
            print(
                json.dumps(
                    {
                        "client": "Python SDK",
                        "protocol": init.protocolVersion,
                        "transport": "stdio",
                        "live": True,
                        "passed": True,
                    }
                )
            )


asyncio.run(run())
