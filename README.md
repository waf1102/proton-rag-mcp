<p align="center">
  <img src="docs/assets/banner.svg" alt="Proton RAG MCP — your inbox, ready for your AI assistant" width="1040">
</p>

<p align="center">
  <a href="https://github.com/waf1102/proton-rag-mcp/actions/workflows/checks.yml"><img src="https://github.com/waf1102/proton-rag-mcp/actions/workflows/checks.yml/badge.svg" alt="Checks"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/MCP-stdio%20%7C%20HTTP-8B5CF6" alt="MCP over stdio or Streamable HTTP">
  <img src="https://img.shields.io/badge/Platform-Linux-3A4856?logo=linux&amp;logoColor=white" alt="Linux">
</p>

<p align="center">
  <a href="#requirements">Requirements</a> ·
  <a href="#get-started">Get started</a> ·
  <a href="#connect-your-ai-assistant">Connect your assistant</a> ·
  <a href="#documentation">Documentation</a>
</p>

**Search your Proton Mail in plain language from Claude Code, Cursor, or VS Code.** Find messages and attachments, trace results back to their sources, and optionally generate answers with OpenRouter.

> “Find the invoice for my last laptop purchase.”<br>
> “What did the contractor say about the delivery date?”<br>
> “Find the email with the signed agreement attached.”

- **Search across folders** — index all selectable folders, or choose your own. Folder and label copies share one indexed email.
- **Find text in attachments** — native PDF/DOCX extraction and opt-in local OCR for PNG, JPEG, TIFF and scanned PDF pages. Selective-index bindings include current page text in semantic search; exact search and grep preserve original evidence.
- **Keep mail untouched** — no sending, deleting, moving, or marking messages as read.
- **See where answers came from** — results include subjects, senders, dates, and source citations.
- **Pick up where you left off** — incremental indexing resumes after interruptions.

For quick lookups such as "my last 10 emails", "mail from Alice this week", or "who emails me most", use `list_mail` and `mail_stats`: they read the local catalog directly and answer in milliseconds. For situations described by meaning, use `search_mail` in hybrid mode with `max_bytes=16000`; for identifiers and known phrases, use `grep_mail` with related terms joined by `|`. Include optional `lexical_query` for keyword alternatives in a hybrid call. Check replies and potential confirmations under other subjects with `related_mail(outcome_query=...)` before describing a promise as unresolved. These tools return cited evidence and coverage limits. See [mail retrieval](docs/retrieval.md).

Fresh indexes use source-mapped selective chunks, retaining authored/ambiguous text while omitting confident quotes and signatures from embeddings. Existing indexes require the [verified selective shadow migration](docs/operations-qdrant-migration.md#selective-text-and-ocr-shadow-migration); upgrading code alone never silently rebuilds or changes a bound collection. Quote-only messages remain accessible through exact search, threads and source reads.

## How it works

```mermaid
flowchart LR
    Mail[Proton Mail Bridge] -->|Read-only IMAP| Index[Python indexer]
    Index --> Store[Qdrant hybrid retrieval]
    Index <-->|Local embeddings| Ollama[Ollama]
    Index --> Catalog[SQLite catalog and cached text]
    Server --> Catalog
    Assistant[Your AI assistant] <-->|MCP| Server[MCP server]
    Server -->|Search| Store
    Server -.->|Optional answers| Router[OpenRouter]
```

Indexing and retrieval run on your machine. Search results are then shared with the assistant you connect, so that assistant's data policies apply. Enabling `answer_mail` also sends selected excerpts and your question to OpenRouter. [More about data storage and privacy →](docs/security.md)

## Requirements

| You need | Details |
| --- | --- |
| **Linux** | Run Bridge, the indexer, and the MCP server on the same host. The client examples below assume the client also runs there. |
| **Proton Mail Bridge** | A [paid Proton Mail plan with Bridge access](https://proton.me/support/protonmail-bridge-install), Bridge installed and signed in, and its IMAP credentials. Use IMAP **STARTTLS** mode. |
| **Python 3.11+ and uv** | Install [Python](https://www.python.org/downloads/) and [uv](https://docs.astral.sh/uv/getting-started/installation/). |
| **Docker Engine + Compose v2** | Follow [Docker's installation guide](https://docs.docker.com/engine/install/). Your user must be able to run `docker compose`. [Rootless Podman](docs/podman.md) is also supported. |
| **Git, Bash, and OpenSSL** | Used by the setup commands below. |
| **Memory and storage** | Budget roughly **3 GiB of available RAM** and keep **at least 3 GiB of disk space free**, plus storage for images, the embedding model, and your mail index. Storage grows with mailbox size; keep room for [paired backups](docs/operations.md#backups-and-restore-verification). |
| **An MCP client** | Claude Code, Cursor, VS Code with Copilot, or another client that can launch a local stdio server. |

**Optional:** an [OpenRouter API key](https://openrouter.ai/settings/keys) with available credits for `answer_mail`. Search works without one. A GPU and a local chat model are not required.

**Optional local OCR:** install Tesseract, its configured language packs and Poppler explicitly. On Debian/Ubuntu: `sudo apt-get install tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd poppler-utils`. Set `RAG_OCR_ENABLED=true` and run the [bounded OCR backfill](docs/operations.md#local-ocr-and-attachment-text). Nothing is downloaded at runtime. OCR is an unverified transcription; page citations resolve through `read_attachment_text`. OCR does not enter the vector index in this release.

## Get started

Docker Compose runs **Qdrant 1.19.2 and Ollama**. The Python indexer and MCP server run on the host alongside Bridge.

### 1. Download and install

```bash
git clone https://github.com/waf1102/proton-rag-mcp.git
cd proton-rag-mcp
uv sync --locked
```

### 2. Start the local index

Create a private Qdrant API key, preserving any existing file:

```bash
umask 077
mkdir -p "$HOME/.config/proton-rag"
if [ ! -f "$HOME/.config/proton-rag/qdrant.env" ]; then
  printf 'QDRANT__SERVICE__API_KEY=%s\n' "$(openssl rand -hex 32)" \
    > "$HOME/.config/proton-rag/qdrant.env"
fi
```

Start services and download the embedding model:

```bash
cd deploy
docker compose up -d ollama qdrant
docker compose exec ollama ollama pull nomic-embed-text
cd ..
```

Qdrant listens only at `http://127.0.0.1:6333`. Copy the key from your private `qdrant.env` file into the `QDRANT_API_KEY` setting below. The application creates a collection for a fresh catalog and verifies its ownership and embedding profile on subsequent starts. Existing catalogs need the [migration procedure](docs/operations-qdrant-migration.md).

Prefer Podman? Use the [Podman guide](docs/podman.md) for this step, then continue below.

### 3. Connect Proton Mail

In Bridge, open your account's mailbox configuration and copy its **IMAP username and password**. These are separate from your Proton login password.

Export Bridge's TLS certificate from **Settings → Advanced settings → Export TLS certificates** ([Proton's guide](https://proton.me/support/comprehensive-guide-to-bridge-settings)). Save the certificate as `~/.config/proton-rag/bridge-ca.pem`. This application needs the certificate, not the exported private key.

Create `~/.config/proton-rag/mail.env` in your editor with the following values. Replace `YOUR_USER` and the three credential placeholders; use the IMAP host and port shown by Bridge if they differ.

```bash
RAG_STATE_DIR='/home/YOUR_USER/.local/share/proton-rag/mail'
QDRANT_URL='http://127.0.0.1:6333'
QDRANT_COLLECTION='proton-mail'
QDRANT_API_KEY='YOUR_QDRANT_API_KEY'
IMAP_HOST='127.0.0.1'
IMAP_PORT='1143'
IMAP_CA_FILE='/home/YOUR_USER/.config/proton-rag/bridge-ca.pem'
IMAP_USER='YOUR_BRIDGE_USERNAME'
IMAP_PASS='YOUR_BRIDGE_PASSWORD'
```

Protect the file, then load it into your Bash session:

```bash
chmod 600 "$HOME/.config/proton-rag/mail.env"
set -a
source "$HOME/.config/proton-rag/mail.env"
set +a
```

### 4. Start indexing

From the repository root, in the same terminal:

```bash
uv run proton-rag
```

Leave this running while you connect your assistant in another terminal. **You can search as messages become indexed**; you do not need to wait for the entire mailbox. The first import can take a while for large accounts. Later syncs fetch new messages and resume saved progress.

All selectable folders are included by default. To choose folders, add either of these settings to `mail.env` before starting the indexer:

```bash
# Index only these folders:
RAG_FOLDERS='["INBOX", "Folders/Work"]'

# Or keep all folders except these:
RAG_EXCLUDED_FOLDERS='["Trash", "Spam"]'
```

Use your exact Bridge folder names. If both settings are present, exclusions take precedence. For unattended indexing, follow the [background service guide](docs/operations.md#background-service).

## Connect your AI assistant

The client launches the MCP server automatically. **Keep the indexer running separately** to pick up new mail.

Some clients forward only tool descriptions, omitting the MCP server's initialization instructions. The tools include the essential search, citation, verification, and stopping guidance themselves. For ordinary questions, they recommend a bounded answer with disclosed coverage; exhaustive requests still require paging through all results.

By default, each retrieval response includes both MCP text content and structured content for compatibility. Clients that serialize the entire result into model context (including AnythingLLM) can set `RAG_MCP_RESULT_FORMAT=text` in **this server's** `env` configuration to send one copy of the evidence. Citation values, coverage, errors, and continuation arguments remain in the JSON text. Keep the default `both` for clients that use structured content directly. Restart or reconnect the MCP client after changing its environment or updating the server; existing stdio processes keep their loaded code and tool descriptions.

```json
"env": {
  "RAG_MCP_RESULT_FORMAT": "text"
}
```

Merge this key with the server's existing environment settings. No reindexing is needed.

Choose a client below. Replace `/home/YOUR_USER/proton-rag-mcp` with your checkout's absolute path and use the same API key, state directory, and collection as above. Run `pwd` from the repository root to find your checkout path. Do not use `~` in JSON paths.

<details>
<summary><strong>Claude Code</strong></summary>

In a new Bash terminal, enter the repository directory, then load your configuration and register the server for your user:

```bash
cd /home/YOUR_USER/proton-rag-mcp
set -a
source "$HOME/.config/proton-rag/mail.env"
set +a

claude mcp add --scope user \
  --env QDRANT_API_KEY="$QDRANT_API_KEY" \
  --env QDRANT_URL="$QDRANT_URL" \
  --env QDRANT_COLLECTION="$QDRANT_COLLECTION" \
  --env RAG_STATE_DIR="$RAG_STATE_DIR" \
  --transport stdio proton-mail -- "$PWD/.venv/bin/proton-rag-mcp"
```

Open Claude Code and run `/mcp` to confirm `proton-mail` is connected. [Claude Code MCP documentation](https://code.claude.com/docs/en/mcp).

</details>

<details>
<summary><strong>Cursor</strong></summary>

Add this server to your personal `~/.cursor/mcp.json` file. If the file already contains servers, merge the `proton-mail` entry into its `mcpServers` object.

```json
{
  "mcpServers": {
    "proton-mail": {
      "command": "/home/YOUR_USER/proton-rag-mcp/.venv/bin/proton-rag-mcp",
      "env": {
        "QDRANT_API_KEY": "YOUR_QDRANT_API_KEY",
        "QDRANT_URL": "http://127.0.0.1:6333",
        "QDRANT_COLLECTION": "proton-mail",
        "RAG_STATE_DIR": "/home/YOUR_USER/.local/share/proton-rag/mail"
      }
    }
  }
}
```

Save the file, restart Cursor, and enable `proton-mail` in its MCP settings. The tools are available to Agent. [Cursor MCP documentation](https://prod.cursor.com/help/customization/mcp).

</details>

<details>
<summary><strong>VS Code with GitHub Copilot</strong></summary>

Open the Command Palette and run **MCP: Open User Configuration**. Add this server and the password input to your user configuration, preserving any existing entries:

```json
{
  "servers": {
    "proton-mail": {
      "type": "stdio",
      "command": "/home/YOUR_USER/proton-rag-mcp/.venv/bin/proton-rag-mcp",
      "env": {
        "QDRANT_API_KEY": "${input:proton-qdrant-key}",
        "QDRANT_URL": "http://127.0.0.1:6333",
        "QDRANT_COLLECTION": "proton-mail",
        "RAG_STATE_DIR": "/home/YOUR_USER/.local/share/proton-rag/mail"
      }
    }
  },
  "inputs": [
    {
      "id": "proton-qdrant-key",
      "type": "promptString",
      "description": "Qdrant API key for Proton Mail",
      "password": true
    }
  ]
}
```

Start the server from the configuration editor, enter your Qdrant key when prompted, and enable its tools in Copilot Chat's Agent mode. [VS Code MCP documentation](https://code.visualstudio.com/docs/agent-customization/mcp-servers).

</details>

Client configurations only need access to the local index; do not add your Bridge password. Keep API keys in personal configuration, outside Git.

<details>
<summary><strong>Streamable HTTP (clients that connect by URL)</strong></summary>

Run the server yourself instead of letting the client launch it. HTTP requires a bearer token of at least 16 characters:

```bash
set -a; source "$HOME/.config/proton-rag/mail.env"; set +a
export RAG_MCP_TOKEN="$(openssl rand -hex 32)"
uv run proton-rag-mcp --transport http   # serves http://127.0.0.1:8765/mcp
```

Point the client at `http://127.0.0.1:8765/mcp` with the header `Authorization: Bearer <token>`. `--host`/`--port` (or `RAG_MCP_HOST`/`RAG_MCP_PORT`) change the bind address. The server has no TLS: for remote clients, keep it on loopback and use an SSH tunnel or a TLS reverse proxy. `RAG_MCP_ALLOW_NO_AUTH=1` disables the token, and is accepted only on a loopback host. The deprecated HTTP+SSE transport is not supported.

</details>

### Try it

Ask your assistant:

> Use `search_mail` to find emails about my upcoming trip. Include the sender, date, and source for each result.

| Tool | What it does | Needs OpenRouter? |
| --- | --- | --- |
| `list_mail` | Fast, newest-first browsing by date, last N days, sender, recipient, subject, folder, attachments, or conversation. No search query or embeddings. | No |
| `list_folders` | Lists indexed folders with message counts and newest dates. | No |
| `mail_stats` | Counts emails by sender, recipient, folder, day, week, month, or year with the same filters. | No |
| `search_mail` | Finds messages with compact previews, filters, and citations; exact mode can list every matching indexed email. | No |
| `read_mail` | Opens full extracted message and attachment text by ID; follows pages for long messages. | No |
| `read_mail_batch` | Reads up to five messages in inline pages, with ready-to-use continuation calls. | No |
| `index_status` | Reports indexing progress, indexed dates, and incomplete folder coverage. | No |
| `answer_mail` | Generates an answer from selected excerpts, with citations. | Yes |

For extraction tasks, ask the assistant to search first, then call `read_mail_batch` with `message_ids` from the results and execute each returned `next_call` until it is `null`. `read_mail` remains available for explicit single-message reads. `index_status` separates unique indexed emails from folder/label entry counts. Check it before drawing conclusions about older mail: an incomplete index cannot establish that no older messages exist. Hybrid search ranks a limited set of results. For requests such as “find every receipt,” use **exact mode** and execute each returned `next_call` until `has_more` is `false`. Exact mode supports words, quoted phrases, and `AND` / `OR` / `NOT`. It enumerates matching indexed text; it cannot infer every possible meaning of a question.

For example, ask: “Search in exact mode for `\"American Airlines\"`, then read the matching emails and extract their flight numbers.” Sender, subject, folder, and date filters can narrow the results. Date filters refer to **when the email was sent**; a flight in 2018 may appear in an email sent in 2017. [Search examples and pagination →](docs/retrieval.md)

Citations identify messages in your index; they are not clickable Proton Mail links. PDF and DOCX text extraction is supported; scanned images need OCR before their text can be searched.

Eligible PDF/image source bytes are retained privately for re-extraction, with separate RFC headers and unchanged-text spans. Older catalogs can use the [resumable read-only source backfill](docs/operations.md#retained-sources-and-extraction-backfill) without rebuilding vectors. `index_status.extraction` exposes incomplete source coverage; source retention alone does not add OCR.

### Optional: enable OpenRouter answers

Add `OPENROUTER_API_KEY` to the MCP server's environment in your client configuration. For Cursor or VS Code, add these entries inside the server's `env` object (use a password input in VS Code if preferred):

```json
"OPENROUTER_API_KEY": "YOUR_OPENROUTER_API_KEY",
"OPENROUTER_MODEL": "openai/gpt-4.1-mini"
```

For Claude Code, include an additional `--env OPENROUTER_API_KEY="$OPENROUTER_API_KEY"` when registering the server, after setting that variable in your shell. To update an existing registration, run `claude mcp remove --scope user proton-mail` and repeat the registration command with the extra option.

Restart the MCP server in your client. `answer_mail` will appear alongside `search_mail`. The model above is the default; you can choose another OpenRouter model. OpenRouter usage is billed to your account. Your assistant can already use search results in its own replies without enabling this extra tool.

## Documentation

| Guide | What you'll find |
| --- | --- |
| [Configuration & operations](docs/operations.md) | All environment variables, background services, upgrades, and backups. |
| [Migration](docs/operations-qdrant-migration.md) | Frozen export, resumable import, cutover and rollback. |
| [Podman setup](docs/podman.md) | Rootless containers with systemd Quadlet. |
| [Privacy & security](docs/security.md) | Mail access, local storage, and what leaves your machine. |
| [Fedora deployment](docs/fedora.md) | Fedora-specific setup and migration notes. |
| [Validation](docs/validation.md) | Test commands, live checks, and deployment coverage. |
| [Retrieval ranking evaluation](docs/ranking-validation.md) | Known-evidence recovery, local latency, Gemini limits and legacy rollback. |
| [Completed Qdrant migration](docs/qdrant-migration-validation.md) | Verified transfer counts, live cutover, recovery rehearsal, and remaining indexing. |

## Contributing

Bug reports and focused pull requests are welcome. Include reproduction steps and redact mail contents and credentials from logs. See [Validation](docs/validation.md) for the development checks.
