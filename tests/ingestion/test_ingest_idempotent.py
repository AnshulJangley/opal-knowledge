"""Ingestion must be idempotent on (source, title) — D9, first seen as D4.

The insert used to be unconditional, with a fresh ``uuid_generate_v4()`` per
run, so a second ingest of the same file added a whole duplicate document while
Neo4j MERGE'd cleanly — the two stores diverged on every re-ingest.

These tests exercise the branch decision offline (a recording fake connection),
so they need no database. The migration that adds the backing unique index and
cleans up the existing duplicate is verified separately on a disposable DB.
"""

from unittest.mock import patch

import pytest

from agent.models import IngestionConfig
from ingestion import ingest
from ingestion.chunker import ChunkingConfig, create_chunker

EXISTING_ID = "11111111-1111-1111-1111-111111111111"
NEW_ID = "00000000-0000-0000-0000-000000000001"


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeConn:
    """Records the SQL it is asked to run; answers the lookup with `existing_id`."""

    def __init__(self, existing_id):
        self._existing_id = existing_id
        self.statements: list[str] = []

    def transaction(self):
        return _FakeTransaction()

    async def fetchval(self, sql, *args):
        self.statements.append(" ".join(sql.split()))
        return self._existing_id

    async def execute(self, sql, *args):
        self.statements.append(" ".join(sql.split()))

    async def fetchrow(self, sql, *args):
        self.statements.append(" ".join(sql.split()))
        return {"id": NEW_ID}


class _FakeAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _FakeAcquire(self._conn)


async def _chunks():
    config = ChunkingConfig(
        chunk_size=500, chunk_overlap=0, use_semantic_splitting=False
    )
    return await create_chunker(config).chunk_document(
        content=(
            "Google and Microsoft compete on AI. "
            "Nvidia ships chips from Silicon Valley. "
            "Sam Altman leads OpenAI. "
        )
        * 2,
        title="T",
        source="s.md",
    )


async def _save(conn):
    pipeline = ingest.DocumentIngestionPipeline(IngestionConfig())
    with patch.object(ingest, "db_pool", _FakePool(conn)):
        return await pipeline._save_to_postgres(
            title="T",
            source="s.md",
            content="body",
            chunks=await _chunks(),
            metadata={"a": 1},
        )


@pytest.mark.asyncio
async def test_reingest_updates_in_place_instead_of_duplicating():
    conn = _FakeConn(existing_id=EXISTING_ID)

    document_id = await _save(conn)

    joined = "\n".join(conn.statements)
    assert document_id == EXISTING_ID, "a re-ingest keeps the existing row"
    assert "UPDATE documents" in joined
    # Without this the old chunks survive alongside the new ones and the
    # document answers every query twice.
    assert "DELETE FROM chunks" in joined
    assert "INSERT INTO documents" not in joined, "must not add a second row"


@pytest.mark.asyncio
async def test_first_ingest_still_inserts():
    conn = _FakeConn(existing_id=None)

    document_id = await _save(conn)

    joined = "\n".join(conn.statements)
    assert document_id == NEW_ID
    assert "INSERT INTO documents" in joined
    assert "DELETE FROM chunks" not in joined
