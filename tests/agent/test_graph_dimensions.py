"""The embedding dimension in code must match the shipped schema.

These two disagreed once: ``GraphitiClient`` defaulted to OpenAI's 1536 while
``sql/schema.sql`` declared ``chunks.embedding vector(768)``, so a run with no
``.env`` produced vectors the schema could not store and failed at first
insert. This is the drift guard for that pair.
"""

import re
from pathlib import Path

from agent.graph_utils import GraphitiClient

SCHEMA = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"


def _schema_vector_dims() -> set[int]:
    """Every ``embedding vector(N)`` dimension declared in the shipped schema."""
    dims = {
        int(d)
        for d in re.findall(r"embedding\s+vector\((\d+)\)", SCHEMA.read_text(encoding="utf-8"))
    }
    assert dims, "no `embedding vector(N)` column found in sql/schema.sql"
    return dims


def test_code_default_matches_shipped_schema(monkeypatch):
    # Compares the *default*, not the configured value: the invariant is that a
    # run with no VECTOR_DIMENSION in the environment still matches the schema.
    monkeypatch.delenv("VECTOR_DIMENSION", raising=False)
    assert _schema_vector_dims() == {GraphitiClient().embedding_dimensions}


def test_env_override_still_wins(monkeypatch):
    monkeypatch.setenv("VECTOR_DIMENSION", "3072")
    assert GraphitiClient().embedding_dimensions == 3072
