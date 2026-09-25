"""
Graph-build mode selection (U16).

`GRAPH_BUILD_MODE` picks between two very different ingestion paths: `rule`,
the deterministic LLM-free path that works on the bundled 0.5B model, and
`graphiti`, Graphiti's temporal LLM extraction, which needs a model large
enough to reliably emit its structured JSON.

U16 records that the **graphiti path itself has never been exercised on this
box** -- it cannot be, without a bigger model, so that half stays open and is
not pretended otherwise here. What *is* testable without any model is the
selection contract that decides which path runs, and it had no test coverage
at all: nothing pinned the default, the precedence between the environment
variable and the explicit argument, or the fallback for an unrecognised value.

A fallback that silently picked the wrong path would corrupt a graph quietly,
which is exactly the failure this pins against.
"""

import logging
import re
from pathlib import Path

import pytest

from ingestion.graph_builder import GraphBuilder

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def selected_mode(monkeypatch, env=None, arg=None) -> str:
    """Build a GraphBuilder with the given env/argument and return its mode."""
    if env is None:
        monkeypatch.delenv("GRAPH_BUILD_MODE", raising=False)
    else:
        monkeypatch.setenv("GRAPH_BUILD_MODE", env)
    return GraphBuilder(graph_build_mode=arg).mode


class TestVocabulary:
    def test_the_two_mode_names_are_exactly_as_documented(self):
        # Pinned as a pair: the strings cross a process boundary through the
        # environment, so a rename that missed a call site would show up as a
        # silent fallback to rule rather than an error.
        assert GraphBuilder.RULE_MODE == "rule"
        assert GraphBuilder.GRAPHITI_MODE == "graphiti"

    def test_every_mode_named_in_env_example_is_one_the_code_accepts(self):
        # A drift guard: .env.example is where an operator learns these names,
        # so a value documented there that the code would reject is a trap.
        # \w+ not \S+: the same string appears in prose ("...with
        # GRAPH_BUILD_MODE=graphiti.") where \S+ would swallow the full stop.
        documented = re.findall(
            r"GRAPH_BUILD_MODE=(\w+)", ENV_EXAMPLE.read_text(encoding="utf-8")
        )
        assert documented, "no GRAPH_BUILD_MODE example found in .env.example"
        assert set(documented) <= {
            GraphBuilder.RULE_MODE,
            GraphBuilder.GRAPHITI_MODE,
        }


class TestDefaultAndPrecedence:
    def test_defaults_to_rule_with_nothing_set(self, monkeypatch):
        assert selected_mode(monkeypatch) == "rule"

    def test_the_environment_variable_selects_the_mode(self, monkeypatch):
        assert selected_mode(monkeypatch, env="graphiti") == "graphiti"

    def test_an_explicit_argument_beats_the_environment(self, monkeypatch):
        # The argument is how a caller overrides per-run; if the environment
        # won, an ingest could not be redirected without editing .env.
        assert selected_mode(monkeypatch, env="graphiti", arg="rule") == "rule"
        assert selected_mode(monkeypatch, env="rule", arg="graphiti") == "graphiti"

    @pytest.mark.parametrize("raw", ["GRAPHITI", "Graphiti", "  graphiti  ", "Rule"])
    def test_accepts_case_and_surrounding_space(self, monkeypatch, raw):
        expected = "graphiti" if raw.strip().lower() == "graphiti" else "rule"
        assert selected_mode(monkeypatch, env=raw) == expected


class TestUnknownValuesFallBack:
    @pytest.mark.parametrize("raw", ["", "   ", "neo4j", "RULE_MODE", "graphiti2"])
    def test_unrecognised_values_fall_back_to_rule(self, monkeypatch, raw):
        assert selected_mode(monkeypatch, env=raw) == "rule"

    def test_unrecognised_values_warn_rather_than_failing_silently(
        self, monkeypatch, caplog
    ):
        with caplog.at_level(logging.WARNING):
            assert selected_mode(monkeypatch, env="nonsense") == "rule"

        assert "Unknown GRAPH_BUILD_MODE" in caplog.text
        # The warning must name what was rejected, or it cannot be acted on.
        assert "nonsense" in caplog.text

    def test_an_unrecognised_argument_falls_back_too(self, monkeypatch):
        assert selected_mode(monkeypatch, arg="not-a-mode") == "rule"

    def test_a_valid_mode_does_not_warn(self, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING):
            selected_mode(monkeypatch, env="graphiti")

        assert "Unknown GRAPH_BUILD_MODE" not in caplog.text
