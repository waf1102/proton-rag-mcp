"""Shared runtime settings for ingestion and MCP clients."""

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    state_dir: Path = Path.home() / ".local/share/proton-rag/mail"
    qdrant_url: str = "http://127.0.0.1:6333"
    ollama_url: str = "http://127.0.0.1:11434"
    embedding_model: str = "nomic-embed-text"
    embedding_dimension: int = 768
    embedding_context: int = 2048
    chunk_chars: int = 1800
    chunk_overlap: int = 200
    workspace: str = "proton-mail"
    imap_host: str = "127.0.0.1"
    imap_port: int = 1143
    folders: tuple[str, ...] = ()
    excluded_folders: tuple[str, ...] = ()
    poll_seconds: int = 30
    batch_size: int = 25
    embedding_timeout: int = 300
    min_free_bytes: int = 2 * 1024**3
    warn_free_bytes: int = 3 * 1024**3
    storage_paths: tuple[str, ...] = ()
    max_message_bytes: int = 32 * 1024 * 1024
    parser_timeout: int = 15
    max_text_chars: int = 200_000
    max_parts: int = 200
    ocr_enabled: bool = False
    ocr_tesseract: str = "tesseract"
    ocr_pdfinfo: str = "pdfinfo"
    ocr_pdftotext: str = "pdftotext"
    ocr_pdftoppm: str = "pdftoppm"
    ocr_languages: tuple[str, ...] = ("eng",)
    ocr_orientation: bool = True
    ocr_max_bytes: int = 32 * 1024 * 1024
    ocr_max_pixels: int = 25_000_000
    ocr_min_pixels: int = 10_000
    ocr_max_pages: int = 100
    ocr_dpi: int = 200
    ocr_max_output_chars: int = 200_000
    ocr_timeout: int = 30
    ocr_total_timeout: int = 600
    ocr_workers: int = 1
    ocr_memory_bytes: int = 1024 * 1024 * 1024
    ocr_native_min_chars: int = 40
    ocr_native_min_alnum_percent: int = 50
    search_default: int = 10
    search_max: int = 50
    search_ranking: str = "ensemble"
    mcp_result_format: str = "both"
    mcp_transport: str = "stdio"
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8765
    excerpt_chars: int = 4000
    answer_sources: int = 5
    max_output: int = 1024
    model: str = "openai/gpt-4.1-mini"

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        values = {}
        names = {
            "state_dir": "RAG_STATE_DIR",
            "qdrant_url": "QDRANT_URL",
            "ollama_url": "OLLAMA_URL",
            "workspace": "QDRANT_COLLECTION",
            "imap_host": "IMAP_HOST",
            "imap_port": "IMAP_PORT",
            "folders": "RAG_FOLDERS",
            "excluded_folders": "RAG_EXCLUDED_FOLDERS",
            "model": "OPENROUTER_MODEL",
            "max_output": "RAG_MAX_OUTPUT_TOKENS",
        }
        defaults = cls()
        for field in cls.__dataclass_fields__:
            key = names.get(field, "RAG_" + field.upper())
            if key not in env:
                continue
            raw = env[key]
            default = getattr(defaults, field)
            if isinstance(default, tuple):
                value = json.loads(raw)
                if not isinstance(value, list) or any(
                    not isinstance(x, str) or not x for x in value
                ):
                    raise ValueError(f"{key} must be a JSON array of nonempty strings")
                values[field] = tuple(value)
            elif isinstance(default, bool):
                if raw.casefold() not in {"true", "false", "1", "0"}:
                    raise ValueError(f"{key} must be true or false")
                values[field] = raw.casefold() in {"true", "1"}
            elif isinstance(default, int):
                values[field] = int(raw)
                if values[field] <= 0:
                    raise ValueError(f"{key} must be positive")
            elif isinstance(default, Path):
                values[field] = Path(raw).expanduser().absolute()
            else:
                if not raw.strip():
                    raise ValueError(f"{key} must not be empty")
                values[field] = raw
        result = cls(**values)
        from .index import local_url

        local_url(result.qdrant_url)
        local_url(result.ollama_url)
        if result.chunk_chars <= result.chunk_overlap:
            raise ValueError("Chunk target must exceed overlap")
        if result.search_default > result.search_max or result.answer_sources > result.search_max:
            raise ValueError("Default retrieval limits must not exceed RAG_SEARCH_MAX")
        if result.search_ranking not in {"legacy", "ensemble"}:
            raise ValueError("RAG_SEARCH_RANKING must be legacy or ensemble")
        if result.mcp_result_format not in {"both", "text"}:
            raise ValueError("RAG_MCP_RESULT_FORMAT must be both or text")
        if result.mcp_transport not in {"stdio", "http"}:
            raise ValueError("RAG_MCP_TRANSPORT must be stdio or http")
        if result.mcp_port > 65535:
            raise ValueError("Invalid MCP port")
        if result.imap_port > 65535:
            raise ValueError("Invalid IMAP port")
        if result.warn_free_bytes < result.min_free_bytes:
            raise ValueError("The disk warning limit must not be below the pause limit")
        if not 72 <= result.ocr_dpi <= 600:
            raise ValueError("RAG_OCR_DPI must be between 72 and 600")
        if not 1 <= result.ocr_native_min_alnum_percent <= 100:
            raise ValueError("RAG_OCR_NATIVE_MIN_ALNUM_PERCENT must be between 1 and 100")
        if result.ocr_min_pixels > result.ocr_max_pixels:
            raise ValueError("OCR minimum pixels must not exceed maximum")
        if not result.ocr_languages or any(
            not language.replace("_", "").isalnum() for language in result.ocr_languages
        ):
            raise ValueError("RAG_OCR_LANGUAGES must contain language identifiers")
        return result
