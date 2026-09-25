"""
Text extraction (OCR) for scanned documents and images.

opal's venv carries no PDF/image/OCR packages and the box is air-gapped,
so this layer turns scanned material into text using local engines that are
already present:

  * "win"       Windows OCR (Windows.Media.Ocr) + PDF page rendering
               (Windows.Data.Pdf), driven by the ocr_helper.ps1 script at the
               repository root. Built into Windows 11, zero install. This is
               the only backend that can rasterize PDF pages, so it is the
               one that makes "scanned PDFs" ingestable.
  * "tesseract" the Tesseract CLI binary (images only), if it is installed.
  * "moondream" Ollama's moondream vision model (images only), reached through
               OCR_BASE_URL (default the opal model router on :8060, which
               already routes the registered "moondream" model).

Engine selection is a fidelity-ranked probe chain (tesseract -> win ->
moondream), overridable with OCR_ENGINE=tesseract|win|moondream. The layer
never does network/process work at import time and never calls the cloud.

The order is MEASURED, not assumed — the previous order (win first) was a
guess and it was wrong on real material. Head-to-head on the operator's own
documents, scoring the share of word tokens still carrying a non-letter
artefact (Windows OCR reads `ti` as `+/-`, `tt` as `{`, `fi` as `AE`):

    image                       win                     tesseract
    photographed page 1         1695 chars, 15.9% bad   2623 chars, 2.1% bad
    photographed page 2          944 chars, 11.4% bad   2487 chars, 9.8% bad
    engineering drawing            0 chars (nothing)      36 chars

On page 1 Windows OCR rendered the exam question as `A compu+/-er ne{work
uses a layered archi{ecEure`; tesseract read it verbatim. On the drawing
Windows OCR returned NOTHING. Reordering is safe where tesseract is absent —
`TesseractBackend.available()` requires the binary, so the chain falls through
to `win` — and Tesseract is images-only, so scanned PDFs still go to `win`,
which remains the only backend that can rasterise them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import httpx

from asyncio.subprocess import PIPE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Supported file types
# ---------------------------------------------------------------------------

SUPPORTED_TEXT_EXTS = {".md", ".markdown", ".txt"}
SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
SUPPORTED_DOC_EXTS = SUPPORTED_TEXT_EXTS | SUPPORTED_IMAGE_EXTS | {".pdf"}

# Tesseract's CLI reads these natively (WebP is not supported by the CLI).
TESSERACT_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
}

# ---------------------------------------------------------------------------
# Configuration (env, no network at import)
# ---------------------------------------------------------------------------

# Default base is the opal model router so moondream OCR shows up on the same
# :8060 decisions surface as every other vision request. Direct Ollama is used
# as a fallback only when the configured base cannot answer.
DEFAULT_ROUTER_BASE_URL = "http://127.0.0.1:8060/v1"
DIRECT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
OCR_MODEL = os.environ.get("OCR_MODEL", "moondream")

REPO_ROOT = Path(__file__).resolve().parent.parent
OCR_HELPER = REPO_ROOT / "ocr_helper.ps1"

# Highest-fidelity first. `win` was first until it was measured against
# `tesseract` on real photographed pages (see the module docstring) — it lost
# badly on prose and returned nothing at all for an engineering drawing.
ENGINE_ORDER = ("tesseract", "win", "moondream")
KNOWN_ENGINES = {"win", "tesseract", "moondream"}

# Cache of one-time availability probes, keyed by ("win"|"moondream", ...).
# Cleared via reset_probe_cache() (tests call this after monkeypatching).
_PROBE_CACHE: Dict[str, object] = {}

_HTTP_TIMEOUT = httpx.Timeout(240.0, connect=5.0)


@dataclass
class ExtractionResult:
    """Text extracted from one scanned document/image."""

    text: str
    engine: str
    pages: int = 0
    warnings: List[str] = field(default_factory=list)


class OCRUnavailableError(RuntimeError):
    """Raised when no local engine can OCR the given file type."""


def reset_probe_cache() -> None:
    """Forget cached availability probes (used by tests between patches)."""
    _PROBE_CACHE.clear()


async def _cached(key: str, producer):
    """Run ``producer`` once per key and reuse the result."""
    if key not in _PROBE_CACHE:
        _PROBE_CACHE[key] = await producer()
    return _PROBE_CACHE[key]


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


async def _fetch_json(url: str, payload: Optional[dict] = None) -> dict:
    """GET or POST JSON with a bounded timeout. Raises on transport/status."""
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        if payload is None:
            response = await client.get(url)
        else:
            response = await client.post(url, json=payload)
        response.raise_for_status()
        return response.json()


async def _run_process(cmd: List[str], timeout: float) -> tuple:
    """Run a subprocess, capturing stdout/stderr, bounded by ``timeout``."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=PIPE, stderr=PIPE, creationflags=0x08000000  # CREATE_NO_WINDOW
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise OCRUnavailableError(f"OCR helper timed out after {timeout:.0f}s")
    return proc.returncode, stdout, stderr


def _powershell_exe() -> str:
    """Path to a Windows PowerShell 5.1 executable (WinRT calls need it)."""
    found = shutil.which("powershell.exe") or shutil.which("powershell")
    if found:
        return found
    fallback = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    if os.path.exists(fallback):
        return fallback
    return "powershell.exe"


# ---------------------------------------------------------------------------
# Windows OCR backend (ocr_helper.ps1)
# ---------------------------------------------------------------------------


class WindowsOcrBackend:
    """Windows.Media.Ocr + Windows.Data.Pdf via the PowerShell helper.

    The helper rasterizes PDF pages with Windows.Data.Pdf (the only built-in,
    offline PDF rasterizer on this machine), so this backend is the one that
    makes ``.pdf`` ingestable.
    """

    name = "win"
    helper = OCR_HELPER

    def supports_ext(self, ext: str) -> bool:
        return ext in (SUPPORTED_IMAGE_EXTS | {".pdf"})

    async def available(self, ext: str) -> bool:
        if not self.supports_ext(ext) or not self.helper.exists():
            return False
        probe = await _cached("win:probe", self._probe)
        return bool(probe.get("ok"))

    async def _probe(self) -> dict:
        data = await self._run_helper(["-Probe"])
        return data if isinstance(data, dict) else {"ok": False, "error": "bad helper output"}

    async def extract(self, path: Path, ext: str) -> ExtractionResult:
        data = await self._run_helper(["-Path", str(path)])
        if not data.get("ok"):
            raise OCRUnavailableError(data.get("error") or "Windows OCR helper failed")
        pages = data.get("pages") or []
        text = "\n\n".join(str(p.get("text", "")) for p in pages).strip()
        return ExtractionResult(
            text=text,
            engine=self.name,
            pages=len(pages),
            warnings=list(data.get("warnings") or []),
        )

    async def _run_helper(self, extra_args: List[str]) -> dict:
        ps = _powershell_exe()
        fd, out_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            cmd = [
                ps,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy", "Bypass",
                "-File", str(self.helper),
                *extra_args,
                "-OutJson", out_path,
            ]
            returncode, _stdout, stderr = await _run_process(cmd, timeout=300.0)
            if os.path.exists(out_path):
                try:
                    with open(out_path, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    if isinstance(data, dict):
                        return data
                except (json.JSONDecodeError, OSError):
                    pass
            # Fall back to whatever the helper printed on stdout/stderr.
            err_text = (stderr or b"").decode("utf-8", errors="replace").strip()
            return {
                "ok": False,
                "error": err_text
                or f"Windows OCR helper exited with code {returncode}",
            }
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Tesseract backend
# ---------------------------------------------------------------------------


class TesseractBackend:
    """Tesseract CLI (images only — no PDF rasterizer)."""

    name = "tesseract"

    def __init__(self) -> None:
        self._binary: Optional[str] = shutil.which("tesseract")

    def supports_ext(self, ext: str) -> bool:
        return ext in TESSERACT_IMAGE_EXTS

    async def available(self, ext: str) -> bool:
        return self.supports_ext(ext) and bool(self._binary)

    async def extract(self, path: Path, ext: str) -> ExtractionResult:
        if not self._binary:
            raise OCRUnavailableError("tesseract binary not found")
        cmd = [self._binary, str(path), "stdout", "-l", "eng", "--psm", "6"]
        returncode, stdout, stderr = await _run_process(cmd, timeout=180.0)
        if returncode != 0:
            err = (stderr or b"").decode("utf-8", errors="replace").strip()
            raise OCRUnavailableError(
                f"tesseract failed (exit {returncode}): {err or 'unknown error'}"
            )
        text = stdout.decode("utf-8", errors="replace").strip()
        return ExtractionResult(text=text, engine=self.name, pages=1)


# ---------------------------------------------------------------------------
# moondream backend (Ollama / opal router vision route)
# ---------------------------------------------------------------------------


class MoondreamBackend:
    """Ollama moondream vision model over an OpenAI-compatible endpoint.

    Images only: this backend has no PDF rasterizer. The base URL is
    OCR_BASE_URL (default the router on :8060); model availability is resolved
    against that base and, failing that, against direct Ollama.
    """

    name = "moondream"
    prompt = (
        "Transcribe all visible text in this image exactly, preserving line "
        "breaks and reading order. Output only the transcribed text, with no "
        "commentary."
    )

    def __init__(self) -> None:
        self._base: Optional[str] = None  # resolved working base URL

    def supports_ext(self, ext: str) -> bool:
        return ext in SUPPORTED_IMAGE_EXTS

    async def _resolve_base(self) -> Optional[str]:
        """Return a base URL whose /models lists OCR_MODEL, else None."""
        if self._base is not None:
            return self._base
        configured = (os.environ.get("OCR_BASE_URL") or DEFAULT_ROUTER_BASE_URL).rstrip("/")
        for base in (configured, DIRECT_OLLAMA_BASE_URL):
            names = await self._model_names(base)
            if any(str(n).lower().startswith(OCR_MODEL.lower()) for n in names):
                self._base = base
                return base
        self._base = ""
        return None

    async def _model_names(self, base_url: str) -> set:
        try:
            data = await _fetch_json(f"{base_url}/models", None)
        except (httpx.HTTPError, ValueError):
            return set()
        names = set()
        for m in data.get("data", []):
            model_id = m.get("id") or m.get("name")
            if model_id:
                names.add(model_id)
        return names

    async def available(self, ext: str) -> bool:
        if not self.supports_ext(ext):
            return False
        return bool(await self._resolve_base())

    async def extract(self, path: Path, ext: str) -> ExtractionResult:
        base = await self._resolve_base()
        if not base:
            raise OCRUnavailableError("moondream model not found on any local endpoint")
        raw = path.read_bytes()
        mime = _MIME_BY_EXT.get(ext, "application/octet-stream")
        data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        payload = {
            "model": OCR_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": self.prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ],
            "temperature": 0.0,
        }
        try:
            data = await _fetch_json(f"{base}/chat/completions", payload)
        except httpx.HTTPStatusError as exc:
            raise OCRUnavailableError(
                f"moondream OCR rejected by {base}: HTTP {exc.response.status_code}"
            )
        except httpx.HTTPError as exc:
            raise OCRUnavailableError(f"moondream OCR request failed: {exc}")
        content = self._choice_text(data)
        if not content:
            raise OCRUnavailableError("moondream OCR returned no text")
        return ExtractionResult(text=content.strip(), engine=self.name, pages=1)

    @staticmethod
    def _choice_text(data: dict) -> str:
        try:
            message = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return ""
        if isinstance(message, str):
            return message
        if isinstance(message, list):  # OpenAI-style content parts
            parts = []
            for part in message:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(part.get("text", ""))
            return "".join(parts)
        return ""


# ---------------------------------------------------------------------------
# Selection + public API
# ---------------------------------------------------------------------------

_BACKENDS = {
    "win": WindowsOcrBackend,
    "tesseract": TesseractBackend,
    "moondream": MoondreamBackend,
}


def _engine_priority(override: Optional[str]) -> List[str]:
    """Expand OCR_ENGINE (auto|win|tesseract|moondream) into an ordered list."""
    choice = (override or os.environ.get("OCR_ENGINE") or "auto").strip().lower()
    if choice == "auto":
        return list(ENGINE_ORDER)
    if choice in KNOWN_ENGINES:
        return [choice]
    raise ValueError(
        f"Unknown OCR_ENGINE {choice!r}; expected one of "
        f"auto|{'|'.join(ENGINE_ORDER)}"
    )


async def resolve_engine(
    ext: str, override: Optional[str] = None
) -> Optional[str]:
    """Name of the first engine able to handle ``ext``, or None."""
    for name in _engine_priority(override):
        backend = _BACKENDS[name]()
        if await backend.available(ext):
            return name
    return None


async def extract_text(path: str | Path, override: Optional[str] = None) -> ExtractionResult:
    """Extract text from a scanned document/image file.

    Text extensions pass through as-is (they never reach OCR). Anything else
    is OCR'd by the first available engine in the fidelity-ranked chain.
    """
    file_path = Path(path)
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_DOC_EXTS:
        raise OCRUnavailableError(
            f"Unsupported file type {ext!r}; supported: {sorted(SUPPORTED_DOC_EXTS)}"
        )
    if ext in SUPPORTED_TEXT_EXTS:
        text = file_path.read_text(encoding="utf-8", errors="replace")
        return ExtractionResult(text=text, engine="text", pages=0)

    engine_name: Optional[str] = None
    backend = None
    for name in _engine_priority(override):
        candidate = _BACKENDS[name]()
        if await candidate.available(ext):
            engine_name, backend = name, candidate
            break

    if backend is None:
        hint = {
            ".pdf": (
                "PDF pages need a rasterizer; enable the Windows OCR backend "
                "(ocr_helper.ps1 + a Windows OCR language pack), or flatten the "
                "scanned PDF to images first."
            )
        }.get(ext, "install one of: Windows OCR, tesseract, or moondream on Ollama")
        raise OCRUnavailableError(
            f"No local OCR engine available for {ext!r} ({hint})"
        )
    logger.info("OCR engine selected for %s: %s", ext, engine_name)
    return await backend.extract(file_path, ext)
