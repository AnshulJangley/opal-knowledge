"""The ingestion pipeline must not build a second, unused graph client.

U22: ``initialize()`` called both ``initialize_graph()`` (the module-global
client at agent/graph_utils.py:604) and ``GraphBuilder.initialize()`` (the
builder's own, at ingestion/graph_builder.py:50). Every graph write goes
through the builder's, so the first was pure overhead — a second Graphiti
client carrying its own Neo4j driver and embedding client — and ``close()``
mirrored it on the way out.
"""

from unittest.mock import AsyncMock

import pytest

from agent import graph_utils
from agent.models import IngestionConfig
from ingestion import ingest


@pytest.fixture
def pipeline():
    return ingest.DocumentIngestionPipeline(IngestionConfig())


@pytest.mark.asyncio
async def test_initialize_leaves_the_module_global_client_alone(monkeypatch, pipeline):
    monkeypatch.setattr(ingest, "initialize_database", AsyncMock())
    monkeypatch.setattr(pipeline.graph_builder, "initialize", AsyncMock())
    global_init = AsyncMock()
    monkeypatch.setattr(graph_utils.graph_client, "initialize", global_init)

    await pipeline.initialize()

    global_init.assert_not_called()
    # The client the pipeline actually writes through is still initialized.
    pipeline.graph_builder.initialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_leaves_the_module_global_client_alone(monkeypatch, pipeline):
    monkeypatch.setattr(ingest, "close_database", AsyncMock())
    monkeypatch.setattr(pipeline.graph_builder, "close", AsyncMock())
    global_close = AsyncMock()
    monkeypatch.setattr(graph_utils.graph_client, "close", global_close)

    pipeline._initialized = True
    await pipeline.close()

    global_close.assert_not_called()
    pipeline.graph_builder.close.assert_awaited_once()
