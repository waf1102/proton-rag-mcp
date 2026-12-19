"""Bounded, local OCR. Call only outside catalog transactions.

All untrusted decoding runs in a disposable process group. Diagnostics are codes,
never document fragments or engine stderr. OCR text is a transcription estimate.
"""

import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass

from .config import Settings

POLICY_REVISION = "ocr-page-quality-v1"
SUPPORTED = {"image/png", "image/jpeg", "image/tiff", "application/pdf"}
_SUCCESS = {"processed", "no_text", "truncated"}
_slots = threading.Condition()
_active = 0


@dataclass(frozen=True)
class OCRPage:
    page_number: int
    method: str
    text: str
    status: str
    truncation: bool = False
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class OCRResult:
    attachment_hash: str
    policy_version: str
    engine_version: str
    languages: tuple[str, ...]
    pages: tuple[OCRPage, ...]
    warnings: tuple[str, ...] = ()


class _Failure(Exception):
    def __init__(self, code):
        self.code = code


def _kill_worker_children():
    # Commands inherit the worker's private process group so cancellation can
    # kill it atomically. On a single command timeout, keep the worker alive
    # but kill every member other than itself before processing another page.
    group = os.getpgrp()
    if group != os.getpid():
        return
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) == group:
                os.kill(int(entry.name), signal.SIGKILL)
        except (OSError, ValueError, IndexError):
            continue


def _kill(process, own_group):
    try:
        if own_group:
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()


def _command(args, timeout, cap, *, grouped=True):
    """Bound stdout/stderr without unbounded communicate buffers."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=grouped,
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            )
        except OSError:
            raise _Failure("engine_unavailable") from None
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if os.fstat(out.fileno()).st_size > cap or os.fstat(err.fileno()).st_size > cap:
                    raise _Failure("output_limit")
                if time.monotonic() >= deadline:
                    raise _Failure("subprocess_timeout")
                time.sleep(0.02)
            if os.fstat(out.fileno()).st_size > cap or os.fstat(err.fileno()).st_size > cap:
                raise _Failure("output_limit")
            if process.returncode != 0:
                raise _Failure("engine_failed")
            out.seek(0)
            err.seek(0)
            return out.read(cap).decode("utf-8", "replace"), err.read(cap).decode(
                "utf-8", "replace"
            )
        finally:
            # Descendants must not survive even when the immediate process exited.
            if grouped:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                _kill(process, grouped)
            if not grouped:
                _kill_worker_children()


def _digest_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _dependencies(settings):
    identities = {}
    available = {}
    for name in ("tesseract", "pdfinfo", "pdftotext", "pdftoppm"):
        configured = getattr(settings, "ocr_" + name)
        executable = shutil.which(configured)
        try:
            if not executable:
                raise _Failure("engine_unavailable")
            out, err = _command(
                [executable, "--version" if name == "tesseract" else "-v"],
                min(settings.ocr_timeout, 5),
                65536,
            )
            identities[name] = {"version": (out + err).strip(), "binary": _digest_file(executable)}
            available[name] = True
        except (OSError, IndexError, _Failure):
            identities[name] = {"version": "unavailable", "path": configured}
            available[name] = False
    packs = {}
    if available["tesseract"]:
        try:
            out, _ = _command(
                [settings.ocr_tesseract, "--list-langs"], min(settings.ocr_timeout, 5), 65536
            )
            lines = out.splitlines()
            match = re.search(r'"([^"]+)"', lines[0])
            directory = Path(os.environ.get("TESSDATA_PREFIX") or (match.group(1) if match else ""))
            for language in (*settings.ocr_languages, "osd"):
                path = directory / (language + ".traineddata")
                packs[language] = (
                    _digest_file(path)
                    if language in lines[1:] and path.is_file()
                    else "unavailable"
                )
        except (OSError, IndexError, _Failure):
            packs = {language: "unavailable" for language in (*settings.ocr_languages, "osd")}
    identities["language_packs"] = packs
    try:
        import PIL

        identities["pillow"] = PIL.__version__
        available["pillow"] = True
    except ImportError:
        identities["pillow"] = "unavailable"
        available["pillow"] = False
    available["languages"] = all(
        packs.get(lang, "unavailable") != "unavailable" for lang in settings.ocr_languages
    )
    available["orientation"] = packs.get("osd", "unavailable") != "unavailable"
    version = json.dumps(identities, sort_keys=True, separators=(",", ":"))
    return version, available


def policy_version(settings, engine):
    """Fingerprint settings with a stored engine identity, without subprocesses."""
    policy = {key: value for key, value in asdict(settings).items() if key.startswith("ocr_")}
    policy.update(revision=POLICY_REVISION, engine=engine)
    return hashlib.sha256(
        json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def processing_policy(settings):
    """Full configuration/actual engine fingerprint; probes run outside transactions."""
    engine = engine_version(settings)
    return policy_version(settings, engine)


def engine_version(settings, media_type=None):
    return _dependencies(settings)[0] if settings.ocr_enabled else "disabled"


def _quality(text, settings):
    visible = [char for char in text if not char.isspace()]
    if len(visible) < settings.ocr_native_min_chars:
        return False
    bad = sum(char == "\ufffd" or (ord(char) < 32 and not char.isspace()) for char in text)
    if len(set(visible)) < 4:
        return False
    return (
        bad == 0
        and sum(char.isalnum() for char in visible) * 100
        >= len(visible) * settings.ocr_native_min_alnum_percent
    )


def _page(number, method, text, settings, diagnostics=(), *, already_truncated=False):
    truncated = already_truncated or len(text) > settings.ocr_max_output_chars
    text = text[: settings.ocr_max_output_chars]
    return OCRPage(
        number,
        method,
        text,
        "truncated" if truncated else "processed" if text.strip() else "no_text",
        truncated,
        diagnostics,
    )


def _ocr_image(image, number, directory, settings, available, diagnostics=()):
    from PIL import ImageOps

    pixels = image.width * image.height
    if pixels > settings.ocr_max_pixels:
        return OCRPage(number, "ocr", "", "skipped", diagnostics=("pixel_limit",))
    if pixels < settings.ocr_min_pixels:
        return OCRPage(number, "ocr", "", "skipped", diagnostics=("small_image_policy",))
    image = ImageOps.exif_transpose(image)
    image = image.convert("RGB")
    filename = directory / "page.png"
    image.save(filename)
    if settings.ocr_orientation:
        if available["orientation"]:
            try:
                out, err = _command(
                    [settings.ocr_tesseract, str(filename), "stdout", "-l", "osd", "--psm", "0"],
                    settings.ocr_timeout,
                    65536,
                    grouped=False,
                )
                match = re.search(r"Rotate:\s*(90|180|270)\b", out + err)
                if match:
                    image = image.rotate(-int(match.group(1)), expand=True)
                    image.save(filename)
                    diagnostics += ("orientation_corrected",)
            except _Failure:
                diagnostics += ("orientation_unknown",)
        else:
            diagnostics += ("orientation_unavailable",)
    out, _ = _command(
        [
            settings.ocr_tesseract,
            str(filename),
            "stdout",
            "-l",
            "+".join(settings.ocr_languages),
            "--dpi",
            str(settings.ocr_dpi),
        ],
        settings.ocr_timeout,
        settings.ocr_max_output_chars * 4 + 65536,
        grouped=False,
    )
    return _page(number, "ocr", out, settings, diagnostics)


def _extract_pages(content, media_type, settings, available, cached, emit, directory):
    from PIL import Image

    path = directory / "source"
    path.write_bytes(content)
    # Inspect dimensions before any pixel decoding; report our explicit policy.
    Image.MAX_IMAGE_PIXELS = None
    used_chars = 0

    def publish(page):
        nonlocal used_chars
        remaining = max(0, settings.ocr_max_output_chars - used_chars)
        if len(page.text) > remaining:
            page = OCRPage(
                page.page_number,
                page.method,
                page.text[:remaining],
                "truncated",
                True,
                page.diagnostics + ("document_output_limit",),
            )
        used_chars += len(page.text)
        emit(page)

    if media_type == "application/pdf":
        info, _ = _command(
            [settings.ocr_pdfinfo, str(path)], settings.ocr_timeout, 65536, grouped=False
        )
        match = re.search(r"^Pages:\s*(\d+)", info, re.MULTILINE)
        if not match:
            raise _Failure("pdf_page_count_unknown")
        count = int(match.group(1))
        for number in range(1, min(count, settings.ocr_max_pages) + 1):
            if number in cached:
                publish(cached[number])
                continue
            try:
                text, _ = _command(
                    [
                        settings.ocr_pdftotext,
                        "-f",
                        str(number),
                        "-l",
                        str(number),
                        "-enc",
                        "UTF-8",
                        str(path),
                        "-",
                    ],
                    settings.ocr_timeout,
                    settings.ocr_max_output_chars * 4 + 65536,
                    grouped=False,
                )
                if _quality(text, settings):
                    publish(_page(number, "native", text, settings, ("native_quality_pass",)))
                    continue
                info, _ = _command(
                    [settings.ocr_pdfinfo, "-f", str(number), "-l", str(number), str(path)],
                    settings.ocr_timeout,
                    65536,
                    grouped=False,
                )
                size = re.search(
                    r"(?:Page\s+\d+\s+size|Page size):\s*([\d.]+)\s+x\s+([\d.]+)\s+pts", info
                )
                if not size:
                    raise _Failure("pdf_page_size_unknown")
                width, height = (
                    math.ceil(float(value) * settings.ocr_dpi / 72) for value in size.groups()
                )
                if width <= 0 or height <= 0 or width * height > settings.ocr_max_pixels:
                    publish(OCRPage(number, "ocr", "", "skipped", diagnostics=("pixel_limit",)))
                    continue
                prefix = directory / "render"
                _command(
                    [
                        settings.ocr_pdftoppm,
                        "-f",
                        str(number),
                        "-l",
                        str(number),
                        "-singlefile",
                        "-r",
                        str(settings.ocr_dpi),
                        "-png",
                        str(path),
                        str(prefix),
                    ],
                    settings.ocr_timeout,
                    65536,
                    grouped=False,
                )
                with Image.open(str(prefix) + ".png") as image:
                    publish(
                        _ocr_image(
                            image,
                            number,
                            directory,
                            settings,
                            available,
                            ("native_quality_uncertain",),
                        )
                    )
            except _Failure as error:
                publish(OCRPage(number, "ocr", "", "failed", diagnostics=(error.code,)))
        if count > settings.ocr_max_pages:
            publish(
                OCRPage(
                    settings.ocr_max_pages + 1, "ocr", "", "skipped", diagnostics=("page_limit",)
                )
            )
    else:
        with Image.open(path) as image:
            count = getattr(image, "n_frames", 1)
            for number in range(1, min(count, settings.ocr_max_pages) + 1):
                if number in cached:
                    publish(cached[number])
                    continue
                try:
                    image.seek(number - 1)
                    publish(_ocr_image(image, number, directory, settings, available))
                except _Failure as error:
                    publish(OCRPage(number, "ocr", "", "failed", diagnostics=(error.code,)))
            if count > settings.ocr_max_pages:
                publish(
                    OCRPage(
                        settings.ocr_max_pages + 1,
                        "ocr",
                        "",
                        "skipped",
                        diagnostics=("page_limit",),
                    )
                )


def _worker(content, media_type, settings, available, cached, connection, directory):
    os.setsid()
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_AS, (settings.ocr_memory_bytes,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (settings.ocr_total_timeout,) * 2)
    resource.setrlimit(
        resource.RLIMIT_FSIZE,
        (
            max(
                settings.ocr_max_pixels * 8,
                settings.ocr_max_bytes,
                settings.ocr_max_output_chars * 4 + 65536,
            ),
        )
        * 2,
    )
    try:
        _extract_pages(
            content,
            media_type,
            settings,
            available,
            cached,
            lambda page: connection.send(("page", page)),
            Path(directory),
        )
        connection.send(("done", None))
    except _Failure as error:
        connection.send(("error", error.code))
    except BaseException:
        connection.send(("error", "malformed_or_resource_limit"))
    finally:
        connection.close()


def extract(
    content: bytes,
    media_type: str,
    settings: Settings,
    *,
    cached_pages=(),
    page_callback=None,
    stop=None,
) -> OCRResult:
    """Stream completed pages; cached successful pages must belong to this policy.

    Cancellation (including a callback exception) kills the entire worker group.
    This function neither opens a catalog transaction nor accesses the network.
    """
    global _active
    if stop is not None and stop.is_set():
        raise InterruptedError("OCR cancelled")
    engine, available = _dependencies(settings) if settings.ocr_enabled else ("disabled", {})
    policy = policy_version(settings, engine)
    digest = hashlib.sha256(content).hexdigest()

    def result(pages, warnings=()):
        return OCRResult(
            digest, policy, engine, settings.ocr_languages, tuple(pages), tuple(warnings)
        )

    if stop is not None and stop.is_set():
        raise InterruptedError("OCR cancelled")
    reason = None
    status = "skipped"
    if not settings.ocr_enabled:
        reason = "ocr_disabled"
    elif media_type not in SUPPORTED:
        reason = "unsupported_media"
    elif len(content) > settings.ocr_max_bytes:
        reason = "input_byte_limit"
    elif not all(available.get(key) for key in ("tesseract", "languages", "pillow")) or (
        media_type == "application/pdf"
        and not all(available.get(key) for key in ("pdfinfo", "pdftotext", "pdftoppm"))
    ):
        reason, status = "engine_or_language_unavailable", "unavailable"
    if reason:
        return result([OCRPage(1, "ocr", "", status, diagnostics=(reason,))], (reason,))
    cached = {page.page_number: page for page in cached_pages if page.status in _SUCCESS}
    pages = []
    deadline = time.monotonic() + settings.ocr_total_timeout
    with _slots:
        while _active >= settings.ocr_workers:
            if stop is not None and stop.is_set():
                raise InterruptedError("OCR cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result(
                    [OCRPage(1, "ocr", "", "failed", diagnostics=("concurrency_timeout",))]
                )
            _slots.wait(min(remaining, 0.1) if stop is not None else remaining)
        _active += 1
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    temporary = tempfile.TemporaryDirectory(prefix="proton-ocr-")
    process = ctx.Process(
        target=_worker,
        args=(content, media_type, settings, available, cached, send, temporary.name),
    )
    started = False
    try:
        process.start()
        started = True
        send.close()
        while True:
            if stop is not None and stop.is_set():
                raise InterruptedError("OCR cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pages.append(
                    OCRPage(
                        max((page.page_number for page in pages), default=0) + 1,
                        "ocr",
                        "",
                        "failed",
                        diagnostics=("total_timeout",),
                    )
                )
                return result(pages, ("total_timeout",))
            if not receive.poll(min(remaining, 0.1) if stop is not None else remaining):
                continue
            try:
                kind, value = receive.recv()
            except EOFError:
                kind, value = "error", "worker_resource_limit"
            if kind == "page":
                pages.append(value)
                if page_callback and value.page_number not in cached:
                    page_callback(value)
            elif kind == "done":
                return result(pages)
            else:
                pages.append(
                    OCRPage(
                        max((page.page_number for page in pages), default=0) + 1,
                        "ocr",
                        "",
                        "failed",
                        diagnostics=(value,),
                    )
                )
                return result(pages, (value,))
    finally:
        if started:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if process.is_alive():
                process.kill()
            process.join()
        receive.close()
        send.close()
        temporary.cleanup()
        with _slots:
            _active -= 1
            _slots.notify_all()
