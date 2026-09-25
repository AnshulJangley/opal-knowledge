"""Offline tests for the scanned-document OCR layer (ingestion/ocr.py).

These never touch a live engine: availability probes, subprocess calls, and
HTTP calls are all replaced with fakes. A real Windows OCR / Tesseract /
moondream is exercised only in the live pass.
"""

import httpx
import pytest
from pathlib import Path
from unittest.mock import AsyncMock

import ingestion.ingest as ingest_mod
import ingestion.ocr as ocr
from ingestion.ocr import (
    ExtractionResult,
    OCRUnavailableError,
    SUPPORTED_DOC_EXTS,
    SUPPORTED_IMAGE_EXTS,
    SUPPORTED_TEXT_EXTS,
    TESSERACT_IMAGE_EXTS,
)


class TestSupportedTypes:
    def test_pdf_and_images_are_document_exts(self):
        assert ".pdf" in SUPPORTED_DOC_EXTS
        assert SUPPORTED_IMAGE_EXTS <= SUPPORTED_DOC_EXTS
        assert SUPPORTED_TEXT_EXTS <= SUPPORTED_DOC_EXTS

    def test_webp_is_an_image_but_not_a_tesseract_input(self):
        assert ".webp" in SUPPORTED_IMAGE_EXTS
        assert ".webp" not in TESSERACT_IMAGE_EXTS

    def test_unrelated_ext_not_supported(self):
        assert ".exe" not in SUPPORTED_DOC_EXTS


class TestExtractTextPassthrough:
    pytestmark = pytest.mark.asyncio

    async def test_text_file_is_returned_directly(self, tmp_path):
        f = tmp_path / "notes.md"
        f.write_text("# Notes\n\nplain content", encoding="utf-8")
        result = await ocr.extract_text(f)
        assert result.engine == "text"
        assert "plain content" in result.text
        assert result.pages == 0

    async def test_unsupported_extension_raises(self, tmp_path):
        f = tmp_path / "payload.exe"
        f.write_bytes(b"MZ")
        with pytest.raises(OCRUnavailableError, match="Unsupported file type"):
            await ocr.extract_text(f)


class TestResolveEngineOrdering:
    pytestmark = pytest.mark.asyncio

    @pytest.fixture(autouse=True)
    def _clear_probe_cache(self):
        ocr.reset_probe_cache()
        yield
        ocr.reset_probe_cache()

    async def test_auto_prefers_tesseract_and_short_circuits(self, monkeypatch):
        # Tesseract leads the chain because it was MEASURED better, not assumed:
        # on the same photographed page 15.9% of Windows OCR's word tokens still
        # carried an artefact against tesseract's 2.1%, and on an engineering
        # drawing Windows OCR returned NOTHING. See the module docstring in
        # ingestion/ocr.py for the full table.
        win = AsyncMock(return_value=True)
        tess = AsyncMock(return_value=True)
        moon = AsyncMock(return_value=True)
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", win)
        monkeypatch.setattr(ocr.TesseractBackend, "available", tess)
        monkeypatch.setattr(ocr.MoondreamBackend, "available", moon)

        assert await ocr.resolve_engine(".png") == "tesseract"
        tess.assert_awaited_once()
        win.assert_not_awaited()  # first engine wins; no fallback probe

    async def test_auto_falls_through_when_first_unavailable(self, monkeypatch):
        # The safety property of leading with tesseract: most deployments will
        # NOT have the binary, and `available()` is False without it, so the
        # chain must fall through to the engine that ships with Windows.
        tess = AsyncMock(return_value=False)
        monkeypatch.setattr(ocr.TesseractBackend, "available", tess)
        win = AsyncMock(return_value=True)
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", win)
        moon = AsyncMock(return_value=True)
        monkeypatch.setattr(ocr.MoondreamBackend, "available", moon)

        assert await ocr.resolve_engine(".png") == "win"
        win.assert_awaited_once()

    async def test_override_pins_one_engine(self, monkeypatch):
        win = AsyncMock(return_value=True)
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", win)
        moon = AsyncMock(return_value=True)
        monkeypatch.setattr(ocr.MoondreamBackend, "available", moon)

        assert await ocr.resolve_engine(".png", override="moondream") == "moondream"
        win.assert_not_awaited()

    async def test_unknown_override_raises(self):
        with pytest.raises(ValueError, match="Unknown OCR_ENGINE"):
            await ocr.resolve_engine(".png", override="telepathy")

    async def test_pdf_with_win_down_and_no_rasterizers_resolves_none(self, monkeypatch):
        # tesseract/moondream cannot raster PDFs even when present, so with
        # Windows OCR unavailable there is nothing to resolve a .pdf to.
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", AsyncMock(return_value=False))
        monkeypatch.delenv("OCR_ENGINE", raising=False)
        assert await ocr.resolve_engine(".pdf") is None


class TestWindowsBackend:
    pytestmark = pytest.mark.asyncio

    @pytest.fixture(autouse=True)
    def _clear_probe_cache(self):
        ocr.reset_probe_cache()
        yield
        ocr.reset_probe_cache()

    async def test_available_false_without_helper_file(self, monkeypatch):
        monkeypatch.setattr(ocr.WindowsOcrBackend, "helper", Path("Q:/no/such/ocr_helper.ps1"))
        assert await ocr.WindowsOcrBackend().available(".png") is False

    async def test_available_false_for_unsupported_ext(self):
        assert await ocr.WindowsOcrBackend().available(".txt") is False

    async def test_extract_shapes_result_from_helper_json(self, tmp_path, monkeypatch):
        backend = ocr.WindowsOcrBackend()
        monkeypatch.setattr(
            backend,
            "_run_helper",
            AsyncMock(
                return_value={
                    "ok": True,
                    "pages": [
                        {"n": 1, "text": "P/N opal-77\nvalue 23.5"},
                        {"n": 2, "text": "second page"},
                    ],
                    "warnings": ["low confidence on figure"],
                }
            ),
        )
        result = await backend.extract(tmp_path / "scan.pdf", ".pdf")
        assert result.engine == "win"
        assert result.pages == 2
        assert "value 23.5" in result.text
        assert result.text == "P/N opal-77\nvalue 23.5\n\nsecond page"
        assert result.warnings == ["low confidence on figure"]

    async def test_extract_raises_when_helper_reports_failure(self, tmp_path, monkeypatch):
        backend = ocr.WindowsOcrBackend()
        monkeypatch.setattr(
            backend, "_run_helper", AsyncMock(return_value={"ok": False, "error": "no OCR language"})
        )
        with pytest.raises(OCRUnavailableError, match="no OCR language"):
            await backend.extract(tmp_path / "scan.pdf", ".pdf")


class TestTesseractBackend:
    pytestmark = pytest.mark.asyncio

    def _backend_with_binary(self):
        backend = ocr.TesseractBackend()
        backend._binary = "tesseract.exe"  # pretend it is installed
        return backend

    async def test_available_requires_supported_ext_and_binary(self):
        assert await self._backend_with_binary().available(".png") is True
        assert await self._backend_with_binary().available(".webp") is False
        assert await self._backend_with_binary().available(".pdf") is False

    async def test_extract_builds_expected_argv(self, tmp_path, monkeypatch):
        calls = []

        async def fake_run(cmd, timeout):
            calls.append(cmd)
            return 0, b"line one\nline two\n", b""

        monkeypatch.setattr(ocr, "_run_process", fake_run)
        result = await self._backend_with_binary().extract(tmp_path / "page.png", ".png")
        assert calls == [["tesseract.exe", str(tmp_path / "page.png"), "stdout", "-l", "eng", "--psm", "6"]]
        assert result.text == "line one\nline two"
        assert result.engine == "tesseract"
        assert result.pages == 1

    async def test_extract_raises_on_nonzero_exit(self, tmp_path, monkeypatch):
        async def fake_run(cmd, timeout):
            return 1, b"", b"no such file"

        monkeypatch.setattr(ocr, "_run_process", fake_run)
        with pytest.raises(OCRUnavailableError, match="tesseract failed"):
            await self._backend_with_binary().extract(tmp_path / "page.png", ".png")


class TestMoondreamBackend:
    @staticmethod
    def _png(tmp_path):
        f = tmp_path / "sample.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        return f

    def test_supports_images_only(self):
        backend = ocr.MoondreamBackend()
        assert backend.supports_ext(".png") is True
        assert backend.supports_ext(".pdf") is False

    @pytest.mark.asyncio
    async def test_available_false_when_model_not_listed_anywhere(self, monkeypatch):
        monkeypatch.delenv("OCR_BASE_URL", raising=False)

        async def no_model(url, payload=None):
            return {"data": [{"id": "qwen2.5:0.5b"}, {"id": "nomic-embed-text"}]}

        monkeypatch.setattr(ocr, "_fetch_json", no_model)
        backend = ocr.MoondreamBackend()
        assert await backend.available(".png") is False
        # Both the configured base and direct Ollama were tried and cached empty.
        assert backend._base == ""

    @pytest.mark.asyncio
    async def test_available_resolves_against_router_base(self, monkeypatch):
        monkeypatch.delenv("OCR_BASE_URL", raising=False)
        seen = []

        async def listing(url, payload=None):
            seen.append(url)
            return {"data": [{"id": "moondream:latest"}]}

        monkeypatch.setattr(ocr, "_fetch_json", listing)
        backend = ocr.MoondreamBackend()
        assert await backend.available(".png") is True
        assert backend._base == ocr.DEFAULT_ROUTER_BASE_URL
        assert len(seen) == 1  # direct Ollama fallback never queried

    @pytest.mark.asyncio
    async def test_extract_posts_data_uri_and_parses_text(self, tmp_path, monkeypatch):
        img = self._png(tmp_path)
        captured = {}

        async def fake_post(url, payload=None):
            captured["url"] = url
            captured["payload"] = payload
            return {"choices": [{"message": {"content": "OCR'd inspection text"}}]}

        monkeypatch.setattr(ocr, "_fetch_json", fake_post)
        backend = ocr.MoondreamBackend()
        backend._base = "http://127.0.0.1:8060/v1"  # skip availability resolution

        result = await backend.extract(img, ".png")
        assert result.text == "OCR'd inspection text"
        assert result.engine == "moondream"
        assert result.pages == 1
        assert captured["url"] == "http://127.0.0.1:8060/v1/chat/completions"
        payload = captured["payload"]
        assert payload["model"] == ocr.OCR_MODEL
        content = payload["messages"][0]["content"]
        assert content[1]["type"] == "image_url"
        assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")

    @pytest.mark.asyncio
    async def test_extract_wraps_http_failure(self, tmp_path, monkeypatch):
        img = self._png(tmp_path)

        async def boom(url, payload=None):
            raise httpx.HTTPError("connection refused")

        monkeypatch.setattr(ocr, "_fetch_json", boom)
        backend = ocr.MoondreamBackend()
        backend._base = "http://127.0.0.1:11434/v1"
        with pytest.raises(OCRUnavailableError, match="moondream OCR request failed"):
            await backend.extract(img, ".png")

    @pytest.mark.asyncio
    async def test_extract_raises_when_response_has_no_text(self, tmp_path, monkeypatch):
        img = self._png(tmp_path)

        async def empty(url, payload=None):
            return {"choices": []}

        monkeypatch.setattr(ocr, "_fetch_json", empty)
        backend = ocr.MoondreamBackend()
        backend._base = "http://127.0.0.1:8060/v1"
        with pytest.raises(OCRUnavailableError, match="returned no text"):
            await backend.extract(img, ".png")

    def test_choice_text_accepts_str_and_list(self):
        assert ocr.MoondreamBackend._choice_text(
            {"choices": [{"message": {"content": "plain"}}]}
        ) == "plain"
        assert ocr.MoondreamBackend._choice_text(
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "a"},
                                {"type": "image_url", "image_url": {"url": "x"}},
                                {"type": "text", "text": "b"},
                            ]
                        }
                    }
                ]
            }
        ) == "ab"
        assert ocr.MoondreamBackend._choice_text({"choices": []}) == ""


class TestExtractTextResolution:
    pytestmark = pytest.mark.asyncio

    @pytest.fixture(autouse=True)
    def _clear_probe_cache(self):
        ocr.reset_probe_cache()
        yield
        ocr.reset_probe_cache()

    async def test_pdf_with_no_rasterizer_raises_descriptive_error(self, monkeypatch):
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", AsyncMock(return_value=False))
        monkeypatch.delenv("OCR_ENGINE", raising=False)
        with pytest.raises(OCRUnavailableError, match="rasterizer"):
            await ocr.extract_text("scan.pdf")

    async def test_pdf_routes_to_win_when_available(self, tmp_path, monkeypatch):
        result = ExtractionResult(text="scanned page text", engine="win", pages=3)
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", AsyncMock(return_value=True))
        monkeypatch.setattr(ocr.WindowsOcrBackend, "extract", AsyncMock(return_value=result))
        out = await ocr.extract_text(tmp_path / "scan.pdf")
        assert out is result
        assert out.engine == "win"

    async def test_override_forces_moondream_for_image(self, tmp_path, monkeypatch):
        win = AsyncMock(return_value=True)
        monkeypatch.setattr(ocr.WindowsOcrBackend, "available", win)
        result = ExtractionResult(text="via moondream", engine="moondream", pages=1)
        monkeypatch.setattr(ocr.MoondreamBackend, "available", AsyncMock(return_value=True))
        monkeypatch.setattr(ocr.MoondreamBackend, "extract", AsyncMock(return_value=result))

        out = await ocr.extract_text(tmp_path / "photo.jpg", override="moondream")
        assert out.engine == "moondream"
        assert out.text == "via moondream"
        win.assert_not_awaited()  # pinned engine; win never probed


class TestIngestOcrDispatch:
    """Ingest-pipeline dispatch: text read directly, scans OCR'd and tagged."""

    def _pipeline(self, folder):
        # object.__new__ skips __init__, so no chunker/embedder/graph-builder
        # components are built and no DB connection is attempted.
        pipeline = object.__new__(ingest_mod.DocumentIngestionPipeline)
        pipeline.documents_folder = str(folder)
        return pipeline

    def test_find_document_files_discovers_text_and_scanned(self, tmp_path):
        folder = tmp_path / "docs"
        (folder / "nested").mkdir(parents=True)
        for name in ("a.md", "scan.pdf", "page.png", "notes.txt"):
            (folder / name).write_text("x", encoding="utf-8")
        (folder / "nested" / "sub.markdown").write_text("x", encoding="utf-8")

        found = [Path(f) for f in self._pipeline(folder)._find_document_files()]
        for expected in ("a.md", "scan.pdf", "page.png", "notes.txt", "nested/sub.markdown"):
            assert (folder / expected) in found

    def test_find_document_files_missing_folder_is_empty(self, tmp_path):
        assert self._pipeline(tmp_path / "nope")._find_document_files() == []

    @pytest.mark.asyncio
    async def test_text_file_read_direct_no_ocr(self, tmp_path, monkeypatch):
        f = tmp_path / "notes.md"
        f.write_text("# Notes\nplain", encoding="utf-8")
        called = []

        async def fake_ocr(path):
            called.append(path)
            return ExtractionResult(text="", engine="moondream", pages=1)

        monkeypatch.setattr(ingest_mod, "ocr_extract_text", fake_ocr)

        content, metadata = await self._pipeline(tmp_path)._extract_document_content(str(f))
        assert content == "# Notes\nplain"
        assert metadata == {}
        assert called == []  # text never reaches the OCR layer

    @pytest.mark.asyncio
    async def test_pdf_routed_to_ocr_with_metadata(self, tmp_path, monkeypatch):
        f = tmp_path / "scan.pdf"
        f.write_bytes(b"%PDF-1.4 fake")

        async def fake_ocr(path):
            return ExtractionResult(text="P/N opal-77 value 23.5", engine="win", pages=3)

        monkeypatch.setattr(ingest_mod, "ocr_extract_text", fake_ocr)

        content, metadata = await self._pipeline(tmp_path)._extract_document_content(str(f))
        assert "opal-77" in content
        assert metadata["ocr"] is True
        assert metadata["ocr_engine"] == "win"
        assert metadata["ocr_pages"] == 3
        assert "ocr_no_text" not in metadata

    @pytest.mark.asyncio
    async def test_blank_ocr_text_and_warnings_are_flagged(self, tmp_path, monkeypatch):
        f = tmp_path / "scan.pdf"
        f.write_bytes(b"%PDF-1.4 fake")

        async def fake_ocr(path):
            return ExtractionResult(text="   ", engine="win", pages=1, warnings=["low confidence"])

        monkeypatch.setattr(ingest_mod, "ocr_extract_text", fake_ocr)

        _content, metadata = await self._pipeline(tmp_path)._extract_document_content(str(f))
        assert metadata["ocr_no_text"] is True
        assert metadata["ocr_warnings"] == ["low confidence"]
