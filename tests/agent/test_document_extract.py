"""
Tests for POST /documents/extract.

The endpoint exists so a document can be used in ONE conversation without
being retained: same upload and the same local OCR chain as
/documents/ingest, but nothing written to the database or the graph. It was
added because an attached PDF previously reached the model as a filename
only, and so produced an answer from general knowledge.

The tests that matter here are the negative ones. "Returns the text" is easy;
the risks are (a) leaving a copy of a confidential document on disk, (b)
recording an extraction as if it were an ingest, which would make the audit
ledger claim a mutation that never happened, and (c) presenting a truncated
document as a whole one.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api


@pytest.fixture
def api_client():
    # No `with`: entering the context manager runs lifespan, which reaches for
    # the real database. These tests exercise the handler, not startup.
    return TestClient(api.app)


def _upload(client, filename="syllabus.pdf", data=b"%PDF-1.4 fake"):
    return client.post(
        "/documents/extract",
        files={"file": (filename, data, "application/pdf")},
    )


class TestRejectsWhatItCannotRead:
    def test_unsupported_extension_is_refused(self, api_client):
        response = _upload(api_client, filename="archive.zip")

        assert response.status_code == 400
        # The message must list what IS accepted, or the caller cannot recover.
        assert "Unsupported file type" in response.json()["detail"]

    def test_a_path_in_the_filename_is_stripped(self, api_client, tmp_path, monkeypatch):
        # `filename` reaches the filesystem, so a traversal attempt must not
        # escape the temp directory. The ingest endpoint strips it the same way.
        captured = {}

        async def fake_extract(path, *args, **kwargs):
            captured["path"] = Path(path)
            return SimpleNamespace(text="ok", engine="text", pages=1, warnings=[])

        monkeypatch.setattr(api, "ocr_extract_text", fake_extract)
        monkeypatch.setattr(api.tempfile, "mkdtemp", lambda **kw: str(tmp_path))

        _upload(api_client, filename="../../escape.pdf")

        assert captured["path"] == tmp_path / "escape.pdf"


class TestExtraction:
    def test_returns_the_text_and_engine(self, api_client, monkeypatch):
        monkeypatch.setattr(
            api,
            "ocr_extract_text",
            AsyncMock(
                return_value=SimpleNamespace(
                    text="Semester 1: Maths", engine="win", pages=65, warnings=[]
                )
            ),
        )

        response = _upload(api_client)

        assert response.status_code == 200
        body = response.json()
        assert body["text"] == "Semester 1: Maths"
        assert body["engine"] == "win"
        assert body["pages"] == 65
        assert body["truncated"] is False

    def test_caps_and_flags_a_long_document(self, api_client, monkeypatch):
        # The cap is the endpoint's contract, so a caller can trust it rather
        # than each client inventing its own.
        monkeypatch.setattr(
            api,
            "ocr_extract_text",
            AsyncMock(
                return_value=SimpleNamespace(
                    text="z" * (api.EXTRACT_MAX_CHARS + 5),
                    engine="win",
                    pages=1,
                    warnings=[],
                )
            ),
        )

        body = _upload(api_client).json()

        assert len(body["text"]) == api.EXTRACT_MAX_CHARS
        assert body["truncated"] is True


class TestLeavesNoTrace:
    def test_removes_its_temp_directory(self, api_client, tmp_path, monkeypatch):
        # A leftover copy of a confidential document is the failure this guards.
        scratch = tmp_path / "opal-extract-test"
        monkeypatch.setattr(api.tempfile, "mkdtemp", lambda **kw: str(scratch))
        monkeypatch.setattr(
            api,
            "ocr_extract_text",
            AsyncMock(
                return_value=SimpleNamespace(text="x", engine="text", pages=1, warnings=[])
            ),
        )

        _upload(api_client)

        assert not scratch.exists(), "the temp directory survived the request"

    def test_removes_it_even_when_extraction_fails(self, api_client, tmp_path, monkeypatch):
        scratch = tmp_path / "opal-extract-failing"
        monkeypatch.setattr(api.tempfile, "mkdtemp", lambda **kw: str(scratch))
        monkeypatch.setattr(
            api,
            "ocr_extract_text",
            AsyncMock(side_effect=RuntimeError("no OCR engine")),
        )

        response = _upload(api_client)

        assert response.status_code == 500
        assert not scratch.exists(), "the temp directory survived a failed request"

    def test_failure_does_not_leak_the_exception_text(self, api_client, monkeypatch):
        # D7: the response carries an incident id, never the driver's message.
        monkeypatch.setattr(
            api,
            "ocr_extract_text",
            AsyncMock(side_effect=RuntimeError("C:\\secret\\path leaked")),
        )

        body = _upload(api_client).json()

        assert "secret" not in body.get("error", "")
        assert "RuntimeError" not in str(body)


class TestAuditClassification:
    def test_recorded_as_a_read_not_an_ingest(self, api_client, monkeypatch):
        # If extraction appeared as an "ingest", the ledger would attest to a
        # mutation that never happened — the ledger's whole value is that it
        # does not do that.
        recorded = {}
        monkeypatch.setattr(
            api, "_audit_direct", lambda request, kind, meta: recorded.update(kind=kind, meta=meta)
        )
        monkeypatch.setattr(
            api,
            "ocr_extract_text",
            AsyncMock(
                return_value=SimpleNamespace(text="abc", engine="text", pages=1, warnings=[])
            ),
        )

        _upload(api_client)

        assert recorded["kind"] == "document_read"
        assert recorded["meta"]["resource"] == "documents/extract"
        assert recorded["meta"]["chars"] == 3
