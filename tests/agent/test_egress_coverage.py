"""Static coverage guard for the agent's outbound egress policy.

The egress guard (``agent/agent_egress.py`` -> ``agent/netscope.egress_allows``)
is correct, but it is *hand-placed*: a dial is protected only because someone
remembered to call the guard at that construction site. Nothing structural stops
a new ``httpx.AsyncClient`` / ``AsyncOpenAI`` / bolt driver from being built
without it, and an omission is invisible -- the new client simply dials. On this
box the air gap is software-enforced policy, not network isolation, so an
unguarded construction site is a real hole in the air gap.

This module is the structural backstop. It walks every module under ``agent/``,
finds the call sites that construct (or open) an outbound connection, and fails
if the enclosing function does not consult the guard -- either directly, or
through a same-module helper that does. The check is static, not a proof: read
``LIMITS`` at the bottom of this module for exactly what it cannot see.

Plain-sync (``pytestmark = []``) to mirror the other agent egress tests.
"""

import ast
from pathlib import Path

import pytest

pytestmark = []

AGENT_DIR = Path(__file__).resolve().parents[2] / "agent"

# The guard entry points. A function that calls one of these is "guarded".
GUARD_CALLS = frozenset(
    {
        "guard_http_base_url",
        "guard_uri",
        "require_allowed",
        "classify_url",
        "classify_uri",
        "egress_allows",
        "egress_allows_url",
    }
)

# Calls that build or open an outbound connection, keyed by the dotted callee
# name to match on. A key containing a dot must match the whole dotted callee
# (which is what keeps ``@app.post(...)`` route decorators from being mistaken
# for ``httpx.post(...)``); a bare key matches *any* segment of the dotted
# callee, so ``neo4j.AsyncGraphDatabase.driver(...)`` is caught (the client is
# built by a classmethod, not a constructor) as well as a bare ``Graphiti(...)``.
CLIENT_CALLS = {
    "httpx.Client": "httpx client",
    "httpx.AsyncClient": "httpx client",
    "httpx.post": "httpx request",
    "httpx.get": "httpx request",
    "httpx.request": "httpx request",
    "httpx.stream": "httpx request",
    "socket.socket": "raw socket",
    "asyncio.open_connection": "raw socket",
    "AsyncOpenAI": "openai SDK client",
    "OpenAI": "openai SDK client",
    "OpenAIProvider": "openai provider",
    "OpenAIModel": "openai model",
    "OpenAIClient": "graphiti openai client",
    "OpenAIEmbedder": "graphiti embedder",
    "OpenAIRerankerClient": "graphiti reranker",
    "Graphiti": "graphiti graph client",
    "GraphDatabase": "neo4j bolt driver",
    "AsyncGraphDatabase": "neo4j bolt driver",
    "PyJWKClient": "oidc jwks fetcher",
}

_EXACT_CALLS = frozenset(name for name in CLIENT_CALLS if "." in name)
_SIMPLE_CALLS = frozenset(name for name in CLIENT_CALLS if "." not in name)

# Files whose dials are deliberately not gated at construction. The single rule
# this encodes: the guard cannot guard itself -- ``agent_egress`` posts its own
# refusals to the router's loopback sink, and calling itself to be covered would
# be circular. Any *other* entry added here is a hole, not a policy.
EXEMPT_FILES = {
    "agent_egress.py": (
        "the egress guard's own refusal reporter: it dials the router sink "
        "(loopback by default) and cannot call itself"
    ),
}

_MODULE_SCOPE = "<module>"


def _dotted(node) -> str:
    """Render a Name/Attribute chain as ``a.b.c``; "" when not a plain chain."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def _callee_label(call: ast.Call):
    """``(dotted, label)`` if this call constructs an outbound client, else None."""
    dotted = _dotted(call.func)
    if not dotted:
        return None
    if dotted in _EXACT_CALLS:
        return dotted, CLIENT_CALLS[dotted]
    for segment in dotted.split("."):
        if segment in _SIMPLE_CALLS:
            return dotted, CLIENT_CALLS[segment]
    return None


def _own_calls(node) -> list:
    """Calls made by a scope's own body -- nested defs/classes have their own."""
    calls = []
    stack = list(node.body)
    while stack:
        current = stack.pop()
        if isinstance(
            current,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            continue
        if isinstance(current, ast.Call):
            calls.append(current)
        stack.extend(ast.iter_child_nodes(current))
    return calls


def _scopes(tree: ast.Module) -> dict:
    """Qualified scope name -> the AST node holding that scope's body."""
    found = {_MODULE_SCOPE: tree}

    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = ".".join([*prefix, child.name])
                found[name] = child
                walk(child, [*prefix, child.name])
            elif isinstance(child, ast.ClassDef):
                walk(child, [*prefix, child.name])

    walk(tree, [])
    return found


def unguarded_client_calls(source: str, filename: str = "<unknown>") -> list:
    """``(lineno, dotted, label)`` for every outbound client built without the guard.

    A call site is covered when its enclosing scope calls a guard directly, or
    calls a same-module function that does. Both indirections are one level deep
    by design -- see LIMITS.
    """
    tree = ast.parse(source, filename=filename)
    scopes = _scopes(tree)
    calls_by_scope = {name: _own_calls(node) for name, node in scopes.items()}

    guarded = set()
    called_names = {}
    for name, calls in calls_by_scope.items():
        names = set()
        for call in calls:
            dotted = _dotted(call.func)
            if not dotted:
                continue
            names.add(dotted.rsplit(".", 1)[-1])
        called_names[name] = names
        if names & GUARD_CALLS:
            guarded.add(name)

    guarded_helpers = {
        name.rsplit(".", 1)[-1] for name in guarded if name != _MODULE_SCOPE
    }

    offenders = []
    for name, calls in calls_by_scope.items():
        if name in guarded or (called_names[name] & guarded_helpers):
            continue
        for call in calls:
            hit = _callee_label(call)
            if hit is not None:
                offenders.append((call.lineno, hit[0], hit[1]))
    offenders.sort()
    return offenders


def test_agent_has_no_unguarded_outbound_clients():
    """Every outbound client construction in agent/ must consult the guard."""
    offenders = []
    checked = 0
    for path in sorted(AGENT_DIR.glob("*.py")):
        if path.name.startswith("__") or path.name in EXEMPT_FILES:
            continue
        source = path.read_text(encoding="utf-8")
        hits = unguarded_client_calls(source, path.name)
        checked += 1
        for lineno, dotted, label in hits:
            offenders.append(f"  agent/{path.name}:{lineno}: {dotted} ({label})")
    assert not offenders, (
        "Outbound client(s) constructed without the egress guard. Route the "
        "destination through agent.agent_egress (guard_http_base_url / "
        "guard_uri / classify_uri) before building the client, so a public "
        "destination is refused before any socket opens:\n"
        + "\n".join(offenders)
    )
    assert checked >= 8, f"scanned only {checked} modules -- is AGENT_DIR right?"


def test_scan_is_not_vacuous():
    """Guard against a detector that silently stops detecting.

    If the matcher regresses, ``test_agent_has_no_unguarded_outbound_clients``
    would pass for the wrong reason. These are the sites the guard is known to
    sit in front of today, so a detector that stops seeing them fails here.
    """
    seen = set()
    for path in sorted(AGENT_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=path.name)
        for call in ast.walk(tree):
            if isinstance(call, ast.Call):
                dotted = _dotted(call.func)
                if dotted:
                    seen.add(f"{path.name}:{dotted}")
    for expected in (
        "providers.py:openai.AsyncOpenAI",
        "providers.py:OpenAIProvider",
        "graph_utils.py:OpenAIClient",
        "graph_utils.py:Graphiti",
        "graph_utils.py:OpenAIEmbedder",
        "api.py:asyncio.open_connection",
        "audit_feed.py:httpx.AsyncClient",
        "auth.py:PyJWKClient",
    ):
        assert expected in seen, f"detector no longer sees {expected}"


def test_exempt_files_still_exist():
    """An exemption for a deleted file must not linger silently."""
    for name in EXEMPT_FILES:
        assert (AGENT_DIR / name).exists(), f"stale egress-lint exemption: {name}"


def test_exemptions_are_justified():
    """Each exemption must carry a written reason, not a bare filename."""
    for name, reason in EXEMPT_FILES.items():
        assert len(reason) > 40, f"exemption {name} needs a real reason"


class TestDetector:
    """Self-tests: the detector must flag omissions and ignore lookalikes."""

    def test_unguarded_httpx_client_is_flagged(self):
        source = (
            "import httpx\n"
            "\n"
            "def fetch():\n"
            "    return httpx.AsyncClient(base_url='https://api.openai.com/v1')\n"
        )
        hits = unguarded_client_calls(source)
        assert len(hits) == 1
        assert hits[0][1] == "httpx.AsyncClient"

    def test_guarded_httpx_client_is_allowed(self):
        source = (
            "from . import agent_egress\n"
            "import httpx\n"
            "\n"
            "def fetch(url):\n"
            "    agent_egress.guard_uri(url, component='x')\n"
            "    return httpx.AsyncClient(base_url=url)\n"
        )
        assert unguarded_client_calls(source) == []

    def test_same_module_helper_covers_the_callsite(self):
        source = (
            "from . import agent_egress\n"
            "import httpx\n"
            "\n"
            "def _reason(host):\n"
            "    return agent_egress.classify_uri(host)\n"
            "\n"
            "def fetch(host):\n"
            "    if _reason(host):\n"
            "        return None\n"
            "    return httpx.AsyncClient(base_url=host)\n"
        )
        assert unguarded_client_calls(source) == []

    def test_guard_in_a_sibling_function_does_not_cover(self):
        """A guard elsewhere in the file must not vouch for an unrelated dial."""
        source = (
            "from . import agent_egress\n"
            "import httpx\n"
            "\n"
            "def guarded(url):\n"
            "    return agent_egress.classify_url(url)\n"
            "\n"
            "def unguarded(url):\n"
            "    return httpx.Client(base_url=url)\n"
        )
        hits = unguarded_client_calls(source)
        assert [h[1] for h in hits] == ["httpx.Client"]

    def test_route_decorator_is_not_a_client(self):
        source = (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "\n"
            "@app.post('/chat')\n"
            "async def chat():\n"
            "    return {}\n"
        )
        assert unguarded_client_calls(source) == []

    def test_openai_sdk_and_bolt_driver_are_flagged(self):
        source = (
            "import openai\n"
            "from neo4j import AsyncGraphDatabase\n"
            "\n"
            "def build(uri):\n"
            "    AsyncGraphDatabase.driver(uri)\n"
            "    return openai.AsyncOpenAI(base_url=uri)\n"
        )
        labels = [h[1] for h in unguarded_client_calls(source)]
        assert "openai.AsyncOpenAI" in labels
        assert "AsyncGraphDatabase.driver" in labels


# LIMITS -- what this check does NOT see, stated plainly:
#
#  * A dial made by a *library* that was handed a URL. The guard is only
#    visible where the client is constructed; graphiti's driver, the neo4j
#    driver and pydantic-ai all dial internally once built, and
#    ``agent_egress``'s own docstring is explicit that the datastores cannot be
#    gated at that boundary (they are surfaced at start-up instead).
#  * An indirect call: ``getattr(httpx, "AsyncClient")``, a factory stored in a
#    variable, or a client built in ``ingestion/`` (this scan covers ``agent/``
#    only, matching where the guard lives).
#  * Correctness of the guard call. This proves a guard is *consulted*, not that
#    it is consulted with the right argument or that its result is honoured.
#  * Subprocesses. A child the agent spawns (bash, python, node) opens sockets
#    this scan cannot see at all; that is the OS-layer sandbox's job
#    (``scripts/sandbox-firewall.ps1``), not this check's.
#
# It is a backstop against the ordinary omission -- a new client written without
# its guard -- and it is deliberately one level of indirection deep, so it stays
# readable and cheap.
