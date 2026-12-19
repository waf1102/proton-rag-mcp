import assert from 'node:assert/strict';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {StdioClientTransport} from '@modelcontextprotocol/sdk/client/stdio.js';
const client = new Client({name: 'proton-js-interop', version: '1.0.0'});
const live = process.env.RAG_INTEROP_LIVE === '1';
const textOnly = process.env.RAG_MCP_RESULT_FORMAT === 'text';
function checkStructured(result) {
  if (textOnly) assert.equal(result.structuredContent, undefined);
  else assert.deepEqual(result.structuredContent, JSON.parse(result.content[0].text));
}
const transport = new StdioClientTransport({
  command: '.venv/bin/python',
  args: live ? ['-m', 'proton_rag.mcp_server'] : ['tests/fixture_server.py'],
  env: Object.fromEntries(Object.entries(process.env).filter(([k]) =>
    ['PATH', 'RAG_STATE_DIR', 'QDRANT_URL', 'QDRANT_API_KEY', 'QDRANT_COLLECTION', 'OLLAMA_URL', 'RAG_MCP_RESULT_FORMAT'].includes(k))),
  stderr: 'pipe',
});
try {
  await client.connect(transport);
  const {tools} = await client.listTools();
  const namedTools = new Map(tools.map(tool => [tool.name, tool]));
  assert.equal(namedTools.get('search_mail').annotations.readOnlyHint, true);
  assert.equal(namedTools.get('read_attachment_text').annotations.readOnlyHint, true);
  if (!live) {
    const found = await client.callTool({name: 'search_mail', arguments: {query: 'SDKSCAN739', mode: 'exact'}});
    assert.equal(found.isError, false);
    checkStructured(found);
    const source = JSON.parse(found.content[0].text).sources[0];
    assert.match(source.citation, /^attachment:\/\/\//);
    const page = await client.callTool({name: 'read_attachment_text', arguments: {source_id: source.citation}});
    assert.equal(page.isError, false);
    checkStructured(page);
    assert.match(JSON.parse(page.content[0].text).text, /SDKSCAN739 confirmed/);
  }
  if (!live || process.env.RAG_INTEROP_OCR_SEMANTIC_QUERY) {
    const found = await client.callTool({name: 'search_mail', arguments: {
      query: process.env.RAG_INTEROP_OCR_SEMANTIC_QUERY || 'SDKSCAN739', max_bytes: 16000,
    }});
    assert.equal(found.isError, false);
    checkStructured(found);
    const source = JSON.parse(found.content[0].text).sources.find(s => s.provenance?.method === 'ocr');
    assert.match(source.citation, /^attachment:\/\/\//);
    for (const span of source.source_spans) {
      const page = await client.callTool({name: 'read_attachment_text', arguments: {
        source_id: source.citation, offset: span.start, length: span.end - span.start,
      }});
      assert.equal(page.isError, false);
      assert.equal(JSON.parse(page.content[0].text).text, source.text.slice(span.document_start, span.document_end));
    }
  }
  const result = await client.callTool({name: 'search_mail', arguments: {query: process.env.RAG_INTEROP_QUERY || 'When does cobalt arrive?'}});
  assert.equal(result.isError, false);
  checkStructured(result);
  if (!process.env.RAG_INTEROP_QUERY) assert.match(JSON.stringify(result), /Tuesday/);
  assert.match(JSON.stringify(result), /imap:\/\/\//);
  const hit = JSON.parse(result.content[0].text).sources[0];
  if (!live) {
    const related = await client.callTool({name: 'related_mail', arguments: {message_id: hit.message_id}});
    assert.equal(related.isError, false);
    const relatedPage = JSON.parse(related.content[0].text);
    checkStructured(related);
    assert.equal(relatedPage.sources[0].citation, hit.citation);
    assert.equal(relatedPage.sources[0].display_truncated, true);
    assert.equal(relatedPage.exhaustive, false);
    const larger = await client.callTool({name: 'search_mail', arguments: {query: 'When does cobalt arrive?', max_bytes: 16000}});
    assert.equal(larger.isError, false);
    assert.equal(JSON.parse(larger.content[0].text).sources[0].text, 'Cobalt arrives Tuesday.');
  }
  const full = await client.callTool({name: 'read_mail', arguments: {message_id: hit.message_id, offset: live ? 0 : 20000}});
  assert.equal(full.isError, false);
  if (!live) assert.match(JSON.stringify(full), /ABC123/);
  // Search previews can contain FTS ellipses; match original cached text instead.
  const originalText = JSON.parse(full.content[0].text).text;
  const evidencePattern = live ? originalText.slice(0, 32).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') : 'ABC123';
  const evidence = await client.callTool({name: 'grep_mail', arguments: {pattern: evidencePattern, message_ids: [hit.message_id], max_bytes: 4000}});
  assert.equal(evidence.isError, false);
  checkStructured(evidence);
  assert.ok(Buffer.byteLength(evidence.content[0].text, 'utf8') <= 4000);
  assert.equal(JSON.parse(evidence.content[0].text).sources[0].citation, hit.citation);
  if (!live) assert.match(evidence.content[0].text, /ABC123/);
  const batch = await client.callTool({name: 'read_mail_batch', arguments: {requests: [{message_id: hit.message_id, length: 128}, {message_id: 'unknown-fixture'}]}});
  assert.equal(batch.isError, false);
  assert.ok(Buffer.byteLength(batch.content[0].text, 'utf8') <= 3900);
  const messages = JSON.parse(batch.content[0].text).messages;
  assert.equal(messages[0].message_id, hit.message_id);
  assert.equal(messages[0].offset, 0);
  assert.ok(messages[1].error);
  const alias = await client.callTool({name: 'read_mail_batch', arguments: {message_ids: [hit.message_id]}});
  assert.equal(alias.isError, false);
  const page = JSON.parse(alias.content[0].text);
  if (page.next_call) {
    const following = await client.callTool({name: page.next_call.tool, arguments: page.next_call.arguments});
    assert.equal(following.isError, false);
    assert.equal(JSON.parse(following.content[0].text).messages[0].offset, page.messages[0].next_offset);
  }
  const status = await client.callTool({name: 'index_status', arguments: {}});
  assert.equal(status.isError, false);
  const bad = await client.callTool({name: 'search_mail', arguments: {query: '', limit: 99}});
  assert.equal(bad.isError, true);
  console.log(JSON.stringify({client: 'TypeScript SDK', transport: 'stdio', live, passed: true}));
} finally {
  await client.close();
}
