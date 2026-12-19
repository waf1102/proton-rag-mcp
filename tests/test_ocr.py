import io
import os
from pathlib import Path
import sys
import threading
import time
from dataclasses import FrozenInstanceError, replace

import pytest

from proton_rag.config import Settings
from proton_rag import ocr


AVAILABLE = dict.fromkeys(
    ("tesseract", "pdfinfo", "pdftotext", "pdftoppm", "languages", "pillow", "orientation"), True
)


def _image(kind="PNG", *, size=(200, 200), frames=1):
    Image = pytest.importorskip("PIL.Image")
    stream = io.BytesIO()
    images = [Image.new("RGB", size, "white") for _ in range(frames)]
    if frames > 1:
        images[0].save(stream, format=kind, save_all=True, append_images=images[1:])
    else:
        images[0].save(stream, format=kind)
    return stream.getvalue()


def test_missing_engine_or_language_reports_unavailable(monkeypatch):
    settings = Settings(ocr_enabled=True, ocr_tesseract="/nonexistent/tesseract")
    monkeypatch.setattr(
        ocr, "_dependencies", lambda _: ("unavailable", {**AVAILABLE, "tesseract": False})
    )
    result = ocr.extract(b"image", "image/png", settings)
    assert result.pages[0].status == "unavailable"
    assert result.pages[0].text == ""
    monkeypatch.setattr(
        ocr, "_dependencies", lambda _: ("missing-language", {**AVAILABLE, "languages": False})
    )
    assert ocr.extract(b"image", "image/png", settings).pages[0].status == "unavailable"


def test_disabled_ocr_never_probes_or_starts_process(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("disabled OCR invoked an engine")

    monkeypatch.setattr(ocr, "_dependencies", forbidden)
    result = ocr.extract(b"image", "image/png", Settings())
    assert result.pages[0].status == "skipped"
    assert result.policy_version == ocr.processing_policy(Settings())


def test_ocr_policy_change_reprocesses_affected_artifact_only(monkeypatch):
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("actual-engine-v1", AVAILABLE))
    settings = Settings(ocr_enabled=True)
    initial = ocr.processing_policy(settings)
    for field, value in (
        ("ocr_dpi", 300),
        ("ocr_languages", ("fra",)),
        ("ocr_orientation", False),
        ("ocr_max_pixels", 100),
        ("ocr_workers", 2),
        ("ocr_total_timeout", 99),
    ):
        assert ocr.processing_policy(replace(settings, **{field: value})) != initial
    assert ocr.processing_policy(replace(settings, workspace="other")) == initial
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("actual-engine-v2", AVAILABLE))
    assert ocr.processing_policy(settings) != initial


def test_stored_engine_policy_comparison_never_probes(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("retrieval policy check invoked dependencies")

    monkeypatch.setattr(ocr, "_dependencies", forbidden)
    settings = Settings(ocr_enabled=True)
    assert ocr.policy_version(settings, "stored-engine") != ocr.policy_version(
        replace(settings, ocr_dpi=300), "stored-engine"
    )


def test_dependency_fingerprint_includes_actual_language_pack_bytes(monkeypatch, tmp_path):
    pytest.importorskip("PIL")
    executable = tmp_path / "engine"
    executable.write_bytes(b"synthetic executable")
    (tmp_path / "eng.traineddata").write_bytes(b"language version one")
    (tmp_path / "osd.traineddata").write_bytes(b"orientation")
    monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path))
    monkeypatch.setattr(ocr.shutil, "which", lambda name: str(executable))

    def command(args, *rest, **kwargs):
        if "--list-langs" in args:
            return f'List of available languages in "{tmp_path}" (2):\neng\nosd\n', ""
        return "Synthetic engine version 1", ""

    monkeypatch.setattr(ocr, "_command", command)
    first, available = ocr._dependencies(Settings(ocr_enabled=True))
    assert available["languages"] and available["orientation"]
    (tmp_path / "eng.traineddata").write_bytes(b"language version two")
    second, _ = ocr._dependencies(Settings(ocr_enabled=True))
    assert first != second
    _, unavailable = ocr._dependencies(Settings(ocr_enabled=True, ocr_languages=("fra",)))
    assert not unavailable["languages"]


def _pdf_pages(monkeypatch, tmp_path, native, settings=None, cached=()):
    Image = pytest.importorskip("PIL.Image")
    settings = settings or Settings(ocr_enabled=True)
    calls = []

    def command(args, *rest, **kwargs):
        calls.append(args)
        if args[0] == settings.ocr_pdfinfo:
            return (f"Pages: {len(native)}\nPage    1 size: 72 x 72 pts\n", "")
        if args[0] == settings.ocr_pdftotext:
            return native[int(args[2]) - 1], ""
        if args[0] == settings.ocr_pdftoppm:
            Image.new("RGB", (200, 200), "white").save(args[-1] + ".png")
            return "", ""
        raise AssertionError(args)

    monkeypatch.setattr(ocr, "_command", command)
    monkeypatch.setattr(
        ocr,
        "_ocr_image",
        lambda image, number, directory, settings, available, diagnostics=(): ocr.OCRPage(
            number,
            "ocr",
            "Synthetic scanned invoice COBALT731",
            "processed",
            diagnostics=diagnostics,
        ),
    )
    pages = []
    ocr._extract_pages(
        b"synthetic PDF",
        "application/pdf",
        settings,
        AVAILABLE,
        {page.page_number: page for page in cached},
        pages.append,
        tmp_path,
    )
    return pages, calls


def test_scanned_pdf_page_yields_cited_ocr_text(monkeypatch, tmp_path):
    pages, _ = _pdf_pages(monkeypatch, tmp_path, [""])
    assert pages[0].method == "ocr"
    assert pages[0].page_number == 1
    assert "COBALT731" in pages[0].text
    assert "native_quality_uncertain" in pages[0].diagnostics
    # Citation publication/read is exercised by test_attachment_text.


def test_mixed_pdf_preserves_native_text_without_duplicate_ocr(monkeypatch, tmp_path):
    native = "Native invoice wording containing enough useful text to pass quality gate."
    pages, calls = _pdf_pages(monkeypatch, tmp_path, [native, ""])
    assert [page.method for page in pages] == ["native", "ocr"]
    assert pages[0].text == native
    renders = [args for args in calls if args[0] == "pdftoppm"]
    assert len(renders) == 1 and renders[0][2] == "2"


def test_garbled_native_layer_is_not_assumed_complete(monkeypatch, tmp_path):
    pages, _ = _pdf_pages(monkeypatch, tmp_path, ["\ufffd" * 200, "A" * 200])
    assert all(page.method == "ocr" for page in pages)
    assert not ocr._quality("Nonempty short layer", Settings())


def test_cached_successful_pages_are_not_reprocessed(monkeypatch, tmp_path):
    cached = ocr.OCRPage(1, "native", "Previously extracted exact page", "processed")
    pages, calls = _pdf_pages(monkeypatch, tmp_path, ["ignored", ""], cached=(cached,))
    assert pages[0] == cached
    assert not any(args[0] == "pdftotext" and args[2] == "1" for args in calls)


def test_pdf_page_and_document_output_bounds(monkeypatch, tmp_path):
    settings = Settings(ocr_enabled=True, ocr_max_pages=1, ocr_max_output_chars=10)
    pages, _ = _pdf_pages(
        monkeypatch,
        tmp_path,
        ["Useful native content with many words and letters enough for gate.", ""],
        settings,
    )
    assert pages[0].status == "truncated" and len(pages[0].text) == 10
    assert pages[1].status == "skipped" and pages[1].diagnostics == ("page_limit",)


@pytest.mark.parametrize(
    "kind,media_type,frames",
    [("PNG", "image/png", 1), ("JPEG", "image/jpeg", 1), ("TIFF", "image/tiff", 2)],
)
def test_supported_images_preserve_page_identity(monkeypatch, tmp_path, kind, media_type, frames):
    def command(*args, **kwargs):
        return "Synthetic scan transcription", ""

    monkeypatch.setattr(ocr, "_command", command)
    pages = []
    ocr._extract_pages(
        _image(kind, frames=frames),
        media_type,
        Settings(ocr_enabled=True, ocr_orientation=False),
        AVAILABLE,
        {},
        pages.append,
        tmp_path,
    )
    assert [page.page_number for page in pages] == list(range(1, frames + 1))
    assert all(page.status == "processed" and page.method == "ocr" for page in pages)


def test_blank_image_is_no_text_not_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_command", lambda *args, **kwargs: ("", ""))
    pages = []
    ocr._extract_pages(
        _image(),
        "image/png",
        Settings(ocr_enabled=True, ocr_orientation=False),
        AVAILABLE,
        {},
        pages.append,
        tmp_path,
    )
    assert pages[0].status == "no_text"


def test_small_image_policy_skips_without_engine(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_command", lambda *args, **kwargs: pytest.fail("unexpected engine"))
    pages = []
    ocr._extract_pages(
        _image(size=(10, 10)),
        "image/png",
        Settings(ocr_enabled=True),
        AVAILABLE,
        {},
        pages.append,
        tmp_path,
    )
    assert pages[0].status == "skipped" and pages[0].diagnostics == ("small_image_policy",)


def test_orientation_supported_and_missing_pack_are_honest(monkeypatch, tmp_path):
    Image = pytest.importorskip("PIL.Image")

    def command(args, *rest, **kwargs):
        return ("Rotate: 90\n", "") if "osd" in args else ("transcribed", "")

    monkeypatch.setattr(ocr, "_command", command)
    image = Image.new("RGB", (200, 100), "white")
    page = ocr._ocr_image(image, 1, tmp_path, Settings(ocr_enabled=True), AVAILABLE)
    assert "orientation_corrected" in page.diagnostics
    page = ocr._ocr_image(
        image, 1, tmp_path, Settings(ocr_enabled=True), {**AVAILABLE, "orientation": False}
    )
    assert "orientation_unavailable" in page.diagnostics


def test_input_byte_limit_prevents_decoding(monkeypatch):
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("test", AVAILABLE))
    result = ocr.extract(b"1234", "image/png", Settings(ocr_enabled=True, ocr_max_bytes=3))
    assert result.pages[0].diagnostics == ("input_byte_limit",)


def test_ocr_timeout_preserves_body_and_kills_children(tmp_path):
    child_pid = tmp_path / "pid"
    program = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); open(sys.argv[1],'w').write(str(p.pid)); time.sleep(60)"
    with pytest.raises(ocr._Failure) as failure:
        ocr._command([sys.executable, "-c", program, str(child_pid)], 1, 65536)
    assert failure.value.code == "subprocess_timeout"
    pid = int(child_pid.read_text())
    for _ in range(100):
        status = Path(f"/proc/{pid}/stat")
        try:
            state = status.read_text().split()[2]
        except (FileNotFoundError, ProcessLookupError):
            break
        if state == "Z":
            break
        time.sleep(0.01)
    else:
        pytest.fail("OCR descendant survived timeout")
    # No catalog/body input is modified by this isolated subprocess operation.


def test_malformed_image_structured_failure_and_private_temp_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("test", AVAILABLE))
    monkeypatch.setattr(ocr.tempfile, "tempdir", str(tmp_path))
    result = ocr.extract(b"not an image", "image/png", Settings(ocr_enabled=True))
    assert result.pages[0].status == "failed"
    assert result.pages[0].diagnostics == ("malformed_or_resource_limit",)
    assert not list(tmp_path.glob("proton-ocr-*"))


def test_decoded_pixel_limit_skips_before_loading(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_command", lambda *args, **kwargs: pytest.fail("unexpected engine"))
    pages = []
    settings = Settings(ocr_enabled=True, ocr_max_pixels=20000)
    ocr._extract_pages(_image(), "image/png", settings, AVAILABLE, {}, pages.append, tmp_path)
    assert pages[0].status == "skipped"
    assert pages[0].diagnostics == ("pixel_limit",)


def test_total_timeout_kills_worker_descendant_and_cleans_temps(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("test", AVAILABLE))
    monkeypatch.setattr(ocr.tempfile, "tempdir", str(tmp_path))
    pid_file = tmp_path / "child-pid"
    executable = tmp_path / "slow-tesseract"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    executable.chmod(0o700)
    settings = Settings(
        ocr_enabled=True, ocr_tesseract=str(executable), ocr_orientation=False, ocr_total_timeout=2
    )
    result = ocr.extract(_image(), "image/png", settings)
    assert result.pages[-1].status == "failed"
    assert result.pages[-1].diagnostics == ("total_timeout",)
    pid = int(pid_file.read_text())
    for _ in range(100):
        status = Path(f"/proc/{pid}/stat")
        try:
            state = status.read_text().split()[2]
        except FileNotFoundError:
            break
        if state == "Z":
            break
        time.sleep(0.01)
    else:
        pytest.fail("worker descendant survived total timeout")
    assert not list(tmp_path.glob("proton-ocr-*"))


def test_page_callback_cancellation_cleans_private_temp(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("test", AVAILABLE))
    monkeypatch.setattr(ocr.tempfile, "tempdir", str(tmp_path))
    executable = tmp_path / "synthetic-tesseract"
    executable.write_text(f"#!{sys.executable}\nprint('Synthetic transcription')\n")
    executable.chmod(0o700)
    settings = Settings(ocr_enabled=True, ocr_tesseract=str(executable), ocr_orientation=False)

    def cancelled(page):
        raise RuntimeError("caller cancelled")

    with pytest.raises(RuntimeError, match="caller cancelled"):
        ocr.extract(_image(), "image/png", settings, page_callback=cancelled)
    assert not list(tmp_path.glob("proton-ocr-*"))


def test_stop_event_kills_active_child_and_retains_completed_pages(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "_dependencies", lambda _: ("test", AVAILABLE))
    monkeypatch.setattr(ocr.tempfile, "tempdir", str(tmp_path))
    pid_file = tmp_path / "active-child"
    count_file = tmp_path / "engine-calls"
    executable = tmp_path / "interruptible-tesseract"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys, time\n"
        f"counter = pathlib.Path({str(count_file)!r})\n"
        "count = int(counter.read_text()) if counter.exists() else 0\n"
        "counter.write_text(str(count + 1))\n"
        "if count == 0:\n"
        "    print('First page completed transcription')\n"
        "else:\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"    pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "    time.sleep(60)\n"
    )
    executable.chmod(0o700)
    stop = threading.Event()

    def cancel_when_active():
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        stop.set()

    watcher = threading.Thread(target=cancel_when_active, daemon=True)
    completed = []
    settings = Settings(ocr_enabled=True, ocr_tesseract=str(executable), ocr_orientation=False)
    content = _image("TIFF", frames=2)
    watcher.start()
    try:
        with pytest.raises(InterruptedError, match="OCR cancelled"):
            ocr.extract(content, "image/tiff", settings, page_callback=completed.append, stop=stop)
    finally:
        stop.set()
        watcher.join(timeout=11)
    assert len(completed) == 1
    assert completed[0].page_number == 1 and completed[0].status == "processed"
    pid = int(pid_file.read_text())
    for _ in range(100):
        status = Path(f"/proc/{pid}/stat")
        try:
            state = status.read_text().split()[2]
        except FileNotFoundError:
            break
        if state == "Z":
            break
        time.sleep(0.01)
    else:
        pytest.fail("active child survived cancellation")
    assert not list(tmp_path.glob("proton-ocr-*"))


def test_results_are_immutable():
    page = ocr.OCRPage(1, "ocr", "text", "processed")
    with pytest.raises(FrozenInstanceError):
        page.text = "replacement"


@pytest.mark.skipif(
    not os.environ.get("OCR_TEST_TESSERACT"), reason="explicit real OCR binary not configured"
)
def test_real_tesseract_transcribes_synthetic_png():
    Image = pytest.importorskip("PIL.Image")
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    ImageFont = pytest.importorskip("PIL.ImageFont")
    image = Image.new("RGB", (1600, 400), "white")
    font = ImageFont.truetype("DejaVuSans.ttf", 64)
    ImageDraw.Draw(image).text((50, 120), "Synthetic invoice COBALT731", fill="black", font=font)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    settings = Settings(
        ocr_enabled=True, ocr_tesseract=os.environ["OCR_TEST_TESSERACT"], ocr_orientation=False
    )
    result = ocr.extract(stream.getvalue(), "image/png", settings)
    assert result.pages[0].status == "processed"
    assert "COBALT731" in result.pages[0].text
    assert result.policy_version == ocr.processing_policy(settings)
