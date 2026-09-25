"""
Router configuration from environment variables.
"""

import logging
import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

_cfg_logger = logging.getLogger("router.config")

load_dotenv()

# Ollama (or any OpenAI-compatible local server) the router forwards to.
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")

# Router bind address. Unset means "let BIND_SCOPE decide" (loopback for an
# isolated install, the institute LAN when BIND_SCOPE=lan) — see
# agent/netscope.py. Setting ROUTER_HOST explicitly still overrides both.
ROUTER_HOST = os.getenv("ROUTER_HOST") or None
ROUTER_PORT = int(os.getenv("ROUTER_PORT", "8060"))

# Model registry file. Adding a model later means editing this file (or
# POSTing to /router/models) — no code change, no redesign.
ROUTER_REGISTRY = Path(
    os.getenv("ROUTER_REGISTRY", str(Path(__file__).parent / "models.json"))
)

# Connection store: the model servers the router can forward to. Local Ollama
# (OLLAMA_BASE_URL) is always seeded in as the non-deletable "local" entry;
# extra OpenAI-compatible servers (the GPU boxes for the larger open-weight
# models) are added here from the control API / UI.
ROUTER_CONNECTIONS_FILE = Path(
    os.getenv(
        "ROUTER_CONNECTIONS_FILE",
        str(Path(__file__).parent / "connections.json"),
    )
)

# Routing decisions are appended here (JSONL) and kept in memory.
ROUTER_DECISIONS_FILE = Path(
    os.getenv("ROUTER_DECISIONS_FILE", str(Path(__file__).parent / "decisions.jsonl"))
)
DECISIONS_MEMORY_LIMIT = int(os.getenv("ROUTER_DECISIONS_MEMORY_LIMIT", "200"))

# Immutable audit ledger (router/audit.py). Every LLM interaction is appended
# to a WORM JSONL hash chain keyed with a server-held secret. Defaults live
# under ~/.openhands/audit/ — OUT of the repo tree — so the key is never
# committed; override via env in tests/deployments.
ROUTER_AUDIT_ENABLED = (
    os.getenv("ROUTER_AUDIT_ENABLED", "1").strip().lower()
    not in ("", "0", "false", "no", "off")
)
_AUDIT_DIR = os.getenv("OPAL_AUDIT_DIR", str(Path.home() / ".openhands" / "audit"))
# Key directory defaults to a SEPARATE path from the ledger directory so that
# an operator can grant read access to the ledger (for compliance review) without
# exposing the HMAC key that authenticates it. Override OPAL_AUDIT_KEY_DIR to
# put the key on a different volume, an encrypted container, or a USB stick.
# When both vars are unset the key and ledger share ~/.openhands/audit/ — that
# is fine for a single-operator workbench; separate them for multi-user or
# audited deployments.
_AUDIT_KEY_DIR = os.getenv(
    "OPAL_AUDIT_KEY_DIR",
    os.getenv("OPAL_AUDIT_DIR", str(Path.home() / ".openhands" / "audit-keys")),
)
ROUTER_AUDIT_FILE = Path(
    os.getenv("ROUTER_AUDIT_FILE", str(Path(_AUDIT_DIR) / "ledger.jsonl"))
)
ROUTER_AUDIT_KEY_FILE = Path(
    os.getenv("ROUTER_AUDIT_KEY_FILE", str(Path(_AUDIT_KEY_DIR) / "ledger.key"))
)
# Shared-secret guard for POST /router/audit/anchor, /router/audit/ingest, and
# POST /router/egress/report (the opal UI recorder and the opal agent
# post here with X-Session-API-Key). When ROUTER_INGEST_API_KEY is not set in
# the environment, a 32-byte hex token is auto-generated on first start and
# persisted to ~/.openhands/audit/ingest.key (same directory as ledger.key, but
# a different secret — never committed). Operators who want a fixed key just set
# the env var; the file is then ignored.
def _load_or_create_ingest_key(audit_dir: str) -> str:
    """Return the ingest API key, generating and persisting it on first run."""
    env_key = os.getenv("ROUTER_INGEST_API_KEY", "").strip()
    if env_key:
        return env_key
    key_path = Path(audit_dir) / "ingest.key"
    if key_path.exists():
        try:
            key = key_path.read_text(encoding="utf-8").strip()
            if key:
                return key
        except OSError as exc:
            _cfg_logger.warning("Could not read ingest key %s: %s", key_path, exc)
    try:
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_hex(32)
        key_path.write_text(key, encoding="utf-8")
        try:
            os.chmod(key_path, 0o600)  # noqa: PTH101 - best-effort, ignored on Windows
        except OSError:
            pass
        _cfg_logger.info("Created ingest API key at %s", key_path)
        return key
    except OSError as exc:
        _cfg_logger.warning("Could not create ingest key %s: %s", key_path, exc)
        return ""


ROUTER_INGEST_API_KEY: str = _load_or_create_ingest_key(_AUDIT_DIR)

# Optional automatic document grounding (router -> opal). Fresh
# conversational (general-role) questions get the top matching knowledge-base
# chunks injected as a <KNOWLEDGE> block so answers can cite ingested
# documents. Best-effort only: when opal is unreachable or slow the
# request is forwarded ungrounded — grounding must never fail or materially
# delay an LLM call. See router/grounding.py.
ROUTER_GROUNDING_ENABLED = (
    os.getenv("ROUTER_GROUNDING_ENABLED", "1").strip().lower()
    not in ("", "0", "false", "no", "off")
)
# Served-model attribution. The router picks the model per request, so the
# model cannot know which one it is; without this it answers from whatever
# model names appear in its prompt (in opal, the `switch_llm` tool listing
# every saved profile) and can name a model that is not even installed here.
# Injects a <ROUTING> system block naming the routed model. See
# router/identity.py.
ROUTER_IDENTITY_ENABLED = (
    os.getenv("ROUTER_IDENTITY_ENABLED", "1").strip().lower()
    not in ("", "0", "false", "no", "off")
)
OPAL_GROUNDING_URL = os.getenv(
    # Default /search/hybrid (vector + keyword). NOTE: hybrid_search() was broken
    # (PG DatatypeMismatchError, score cols emitted real vs declared double
    # precision) and the default briefly pointed at /search/vector; the function
    # is fixed (sql/schema.sql casts the score cols to double precision), so the
    # original hybrid default is restored. Both endpoints return the same
    # ChunkResult schema; override via env to switch.
    "OPAL_GROUNDING_URL", "http://127.0.0.1:8058/search/hybrid"
)
GROUNDING_LIMIT = int(os.getenv("ROUTER_GROUNDING_LIMIT", "4"))
GROUNDING_BUDGET_CHARS = int(os.getenv("ROUTER_GROUNDING_BUDGET_CHARS", "6000"))
# The outer hard cap on the whole retrieval (keeps grounding additive).
#
# 8s, not 2.5s. The knowledge base embeds the query through Ollama first, and a
# cold embedding model takes 2.6-3.6s to load (measured on this box), so a 2.5s
# cap lost a race against its own first query: grounding silently dropped and
# the answer came back ungrounded. This is a ceiling, not a delay — a successful
# cold query returns as soon as it can, so the cost is a slower first answer
# rather than no grounding at all. Only a genuinely *hung* knowledge base waits
# this long; a refused connection still fails instantly.
GROUNDING_RETRIEVE_TIMEOUT = float(os.getenv("ROUTER_GROUNDING_RETRIEVE_TIMEOUT", "8"))

# httpx per-request timeout for the opal call. It MUST exceed the outer cap
# above, and it is derived from it rather than written as a literal for that
# reason.
#
# This was a hardcoded 4.0 while the outer cap was 8, which made the inner one
# the binding constraint: httpx raised `ReadTimeout` at 4s and the outer
# `asyncio.wait_for` never fired. Two consequences, both silent. The effective
# timeout stayed at 4s, so raising the cap to 8s changed nothing. And the
# carefully-worded `asyncio.TimeoutError` branch — added specifically so a
# timeout would name its duration and likely cause instead of logging
# "…ungrounded): " with nothing after the colon — became unreachable, so the
# failure kept logging exactly the empty message it was written to replace.
# Observed repeatedly on 2026-09-20/21 (13:33, 14:04, 15:42, 10:51) as
# `Knowledge retrieval failed (request will be ungrounded): ReadTimeout:`.
#
# The outer cap is the one that governs because it is the operator-facing knob
# and the one with the diagnostics. Inner > outer, always; `test_grounding_
# timeouts.py` fails if that is ever inverted again.
GROUNDING_HTTP_TIMEOUT = float(
    os.getenv(
        "ROUTER_GROUNDING_HTTP_TIMEOUT", str(GROUNDING_RETRIEVE_TIMEOUT + 2)
    )
)

# ── Outbound egress guard (router/egress.py) ────────────────────────────────
#
# The router may DIAL loopback destinations and only the model servers /
# services the operator explicitly allows — nothing else, ever. Loopback is
# implicit; every other host[:port] must be listed below or the dial is
# refused in code before any socket opens (and the refusal is chained into the
# audit ledger as kind `egress`, feeding the visible /network monitor).
ROUTER_EGRESS_ENABLED = (
    os.getenv("ROUTER_EGRESS_ENABLED", "1").strip().lower()
    not in ("", "0", "false", "no", "off")
)
# Comma/space separated host[:port] entries (port optional = any port on that
# host; host may be a hostname or a literal IP). A public address is refused
# even if listed — the allow-list can only name local/LAN peers.
EGRESS_ALLOW = os.getenv("EGRESS_ALLOW", "")
# Optional durable JSON allow-list {entries: [...]}, merged with EGRESS_ALLOW
# (operator may edit it without a restart). Defaults live under
# ~/.openhands/egress/ — out of the repo tree; env-override for tests.
_EGRESS_DIR = os.getenv("OPAL_EGRESS_DIR", str(Path.home() / ".openhands" / "egress"))
ROUTER_EGRESS_FILE = Path(
    os.getenv("ROUTER_EGRESS_FILE", str(Path(_EGRESS_DIR) / "allow.json"))
)
# Plain JSONL feed of egress observations (router refusals + watcher reports)
# backing GET /router/egress/events. The chained audit entries are the
# tamper-evident record; this file is the readable live feed.
ROUTER_EGRESS_EVENTS_FILE = Path(
    os.getenv("ROUTER_EGRESS_EVENTS_FILE", str(Path(_EGRESS_DIR) / "egress.jsonl"))
)

