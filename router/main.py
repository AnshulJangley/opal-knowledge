"""
Model auto-selection router.

OpenAI-compatible endpoints (what the client sees):
    POST /v1/chat/completions   -> routed by task category (code/general/vision)
    POST /v1/embeddings         -> always the embedding model
    GET  /v1/models             -> registered + discovered models, OpenAI list

Router control endpoints (administration + the UI):
    GET  /router/decisions      -> recent routing decisions
    GET  /router/audit/verify   -> replay + check the WORM HMAC chain
    GET  /router/audit/entries  -> read a window of chained entries
    POST /router/audit/seal     -> operator checkpoint entry
    GET  /router/audit/report   -> CMMC/ITAR/ISO27001 self-assessment
    POST /router/audit/anchor   -> seal a UI-ledger tail (X-Session-API-Key)
    POST /router/audit/ingest   -> append for a sibling process, e.g. the
                                  opal agent (X-Session-API-Key)
    GET  /router/egress/status  -> egress guard/monitor status + allow-list
    GET  /router/egress/events  -> recent egress observations (feed)
    GET  /router/egress/check   -> would the guard allow dialing url? (no dial)
    POST /router/egress/report  -> watcher ingest (X-Session-API-Key)
    GET  /router/models         -> registry + connections + union of models
    POST /router/models         -> hot-add: point a category at a model
    GET  /router/connections    -> all model servers (health-checked)
    POST /router/connections/probe       -> validate+list a base URL (no save)
    POST /router/connections             -> connect (probe + persist)
    PATCH /router/connections/{slug}     -> rename / enable / disable
    POST /router/connections/{slug}/refresh -> re-probe one server
    DELETE /router/connections/{slug}    -> disconnect (never `local`)
    GET  /healthz               -> router + upstream health
    GET  /                      -> live routing dashboard (demo view)

The router is a multi-upstream switchboard: every model call that flows
through it is classified to a task category (code/general/vision/embedding)
and sent to the model a connection is serving for that role — the "auto
best-model orchestration" of the workbench. Model ids may be qualified as
``<conn-slug>/<model>`` to pin a request (or a whole conversation via the
client's model string) to a specific server; a bare id means ``local``.
"""

import json
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from agent.netscope import (
    ClientNetworkMiddleware,
    describe_scope,
    get_allowed_origins,
    resolve_bind_host,
)

from . import audit
from . import config
from . import egress
from .classifier import classify, user_texts, CATEGORY_GENERAL, CATEGORY_VISION
from .grounding import prepare_grounded_messages
from .identity import prepare_identified_messages
from .connections import (
    LOCAL_SLUG,
    create_connection,
    discover,
    get_connection,
    identity,
    is_allowed_upstream,
    load_connections,
    make_forward_client,
    maybe_refresh,
    normalize_base_url,
    parse_qualified,
    refresh_connection,
    remove_connection,
    resolve_explicit,
    resolve_route_value,
    update_connection,
)
from .registry import (
    DEFAULT_REGISTRY,
    VALID_CATEGORIES,
    is_registered_model,
    load_routes,
    load_tool_capable,
    set_model,
    set_tool_capability,
)
from .dashboard import DASHBOARD_HTML

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("router")

app = FastAPI(title="Opal Model Router", version="1.1.0")

# Same network policy as the opal API: an origin allowlist instead of
# "*", and a scope filter so a LAN bind still only serves the institute's own
# networks. 3001 is the Vite dev origin for the opal UI.
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_allowed_origins(
        default_ports=(config.ROUTER_PORT, 3000, 3001, 8000, 8058)
    ),
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Session-API-Key"],
)

app.add_middleware(ClientNetworkMiddleware)

# In-memory ring of recent decisions; the JSONL file is the durable record.
recent_decisions: Deque[Dict[str, Any]] = deque(maxlen=config.DECISIONS_MEMORY_LIMIT)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_decision(decision: Dict[str, Any]) -> None:
    """Keep a decision in memory and append it to the JSONL log."""
    recent_decisions.append(decision)
    try:
        with open(config.ROUTER_DECISIONS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(decision, ensure_ascii=False) + "\n")
    except OSError as e:
        logger.warning("Could not append decision log: %s", e)
    logger.info(
        "routing %s -> %s/%s (%s)",
        decision["category"],
        decision.get("connection", LOCAL_SLUG),
        decision["model"],
        decision["reason"],
    )


def _prompt_preview(body: Dict[str, Any], limit: int = 140) -> str:
    """The request that decided the route, truncated for the decision log.

    The LAST user message, not the first: the router is handed the whole
    history on every turn, so the first message describes an earlier turn
    than the one being routed. Attachment markup is stripped for the same
    reason the classifier strips it — an attached document's own text is not
    the request — which is what made this log read

        what is this pdf NEW FILES ADDED: Technical_Sem (1).pdf The user attac…

    Uses the classifier's own extraction so the log cannot drift from what was
    actually classified.
    """
    texts = user_texts(body.get("messages") or [])
    if not texts:
        return ""
    text = " ".join(texts[-1].split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _routed_categories() -> set:
    """Categories that currently have a model registered."""
    return {c for c, m in load_routes().items() if m}


def _tool_capable_identities() -> set:
    """Tool-capable model identities (bare on local, qualified elsewhere)."""
    capable: set = set()
    for value in load_tool_capable():
        target = resolve_route_value(value, enabled_only=True)
        if target:
            capable.add(identity(target[0], target[1]))
    return capable


def _model_id_set() -> set:
    """Union of every model any enabled connection can serve.

    Registered route values are included even before a probe has run, so
    pickers keep working while a server list is still being refreshed.
    """
    ids: set = set()
    for value in load_routes().values():
        target = resolve_route_value(value, enabled_only=True)
        if target:
            ids.add(identity(target[0], target[1]))
    for slug, conn in load_connections().items():
        if not conn.get("enabled", True):
            continue
        for model in conn.get("discovered_models") or []:
            ids.add(identity(slug, model))
    return ids


def _resolve_assignable(model_str: str) -> Tuple[str, str]:
    """Turn an operator-supplied model id into a (slug, model) that exists.

    The id may be qualified (``gpu1/llama3.3-70b``) or bare (a model present
    on ``local``; if it is only on one other server, that server is chosen).
    Raises ValueError with a helpful message when nothing matches.
    """
    model_str = (model_str or "").strip()
    if not model_str:
        raise ValueError("model is required")
    slug, model = parse_qualified(model_str)
    connections = load_connections()

    if slug is not None:
        conn = connections.get(slug)
        if conn is None:
            raise ValueError(f"no connection named '{slug}'")
        if not conn.get("enabled", True):
            raise ValueError(f"connection '{slug}' is disabled")
        if model not in (conn.get("discovered_models") or []):
            raise ValueError(
                f"model '{model}' is not present on '{slug}' — refresh the "
                "server first, or check the name"
            )
        return slug, model

    # Bare id. Local wins; otherwise it must live on exactly one server.
    local = connections[LOCAL_SLUG]
    if model in (local.get("discovered_models") or []):
        return LOCAL_SLUG, model
    others = [
        s
        for s, c in connections.items()
        if s != LOCAL_SLUG and c.get("enabled", True)
        and model in (c.get("discovered_models") or [])
    ]
    if not others:
        raise ValueError(
            f"model '{model}' is not present on any connected server — "
            "connect the server and refresh it first"
        )
    if len(others) > 1:
        raise ValueError(
            f"model '{model}' is on several servers ({', '.join(sorted(others))}); "
            "qualify it, e.g. '{first}/{model}'".format(
                first=sorted(others)[0], model=model
            )
        )
    return others[0], model


def _pick_model(body: Dict[str, Any]) -> Dict[str, Any]:
    """Decide the target (connection, model) for a chat request.

    An explicitly requested model is honoured when it is a registered model,
    a qualified ``<conn>/<model>`` id pointing at an enabled connection, or a
    bare model present on an enabled connection — that is how a whole
    conversation is forced onto one specific model on one specific server.
    Anything else is auto-routed: classify() picks the task
    category, and the model registered for that role is used. A request that
    carries tools is re-routed to a tool-capable model when the first choice
    lacks tool support — agent frameworks need tool calling and a mismatch
    fails the whole request.
    """
    requested = body.get("model") or ""
    override: Optional[Tuple[str, str]] = None

    if requested and requested not in ("auto", "Auto"):
        if is_registered_model(requested):
            override = resolve_route_value(requested, enabled_only=True)
        if override is None:
            override = resolve_explicit(requested)
        if override is None:
            # A model can be reachable without being any route's value, and
            # that is the common case after a route is moved off it. Route
            # values are a configuration choice; a connection's
            # discovered_models is the actual reachability signal, so pin
            # against that rather than silently auto-routing to a different
            # model. _resolve_assignable refuses anything not present on an
            # enabled connection, so the air-gap property is unchanged.
            try:
                override = _resolve_assignable(requested)
            except ValueError:
                override = None

    if override:
        conn_slug, model = override
        pick = {
            "category": "override",
            "conn": conn_slug,
            "model": model,
            "reason": f"explicit model requested: {requested}",
        }
    else:
        category, reason = classify(body, available_categories=_routed_categories())
        target = resolve_route_value(load_routes().get(category), enabled_only=True)
        if target is None:
            target = resolve_route_value(
                load_routes().get(CATEGORY_GENERAL), enabled_only=True
            )
            reason += "; category has no model registered, using general"
        if target is None:
            # Every role points at a disabled/missing server. Rather than 404
            # the request, route it to the local default and let /healthz flag
            # the misconfiguration.
            target = (
                LOCAL_SLUG,
                DEFAULT_REGISTRY.get(CATEGORY_GENERAL)
                or DEFAULT_REGISTRY.get("code")
                or "auto",
            )
            reason += "; role routing unavailable, using the local default"
        conn_slug, model = target
        pick = {
            "category": category,
            "conn": conn_slug,
            "model": model,
            "reason": reason,
        }

    tools = body.get("tools")
    # NEVER reroute a vision request.
    #
    # The reroute exists so a tool-calling turn reaches a model that can emit
    # tool calls. Applied to a request carrying an image it does the opposite
    # of helping: the image is the request, and the only tool-capable models
    # here are text-only, so "rerouting" guarantees a 400 --
    #
    #   "Multimodal data provided, but model does not support multimodal
    #    requests."
    #
    # Observed live: a drawing classified correctly as `vision` was then
    # overridden to qwen3:4b and rejected outright. A tool-capable multimodal
    # model would be the better long-term answer, but until one exists, leaving
    # the image with the model that can actually see it is the only thing that
    # can work.
    if tools and pick["category"] != CATEGORY_VISION:
        capable_ids = _tool_capable_identities()
        if identity(pick["conn"], pick["model"]) not in capable_ids:
            reroute = None
            for _category, value in load_routes().items():
                t = resolve_route_value(value, enabled_only=True)
                if t and identity(t[0], t[1]) in capable_ids:
                    reroute = t
                    break
            if reroute:
                conn_slug, model = reroute
                pick = {
                    "category": pick["category"],
                    "conn": conn_slug,
                    "model": model,
                    "reason": (
                        f"{pick['reason']}; tools requested and {pick['model']} "
                        f"lacks tool support, using {model}"
                    ),
                }
    return pick


def _connection_base_url(slug: str) -> str:
    conn = get_connection(slug)
    if conn is None:
        raise HTTPException(status_code=503, detail=f"connection '{slug}' is gone")
    return conn["base_url"]


def _forward_headers(request: Request) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    auth = request.headers.get("authorization")
    if auth:
        headers["Authorization"] = auth
    return headers


def _audit_on() -> bool:
    """Is the immutable audit ledger enabled right now?"""
    return bool(getattr(config, "ROUTER_AUDIT_ENABLED", True))


async def _forward_stream(
    client: httpx.AsyncClient,
    path: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    audit_meta: Optional[Dict[str, Any]] = None,
):
    """Relay an SSE stream from the upstream connection chunk by chunk."""
    try:
        upstream = await client.send(
            client.build_request("POST", path, json=payload, headers=headers),
            stream=True,
        )
    except httpx.RequestError as e:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"upstream unreachable: {e}")
    if upstream.status_code != 200:
        content = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        if audit_meta:
            audit.append_audit(
                "llm_response",
                {
                    **audit_meta,
                    "status_code": upstream.status_code,
                    "bytes": len(content),
                    "sha256": audit.sha256_hex(content),
                    "error": f"upstream http {upstream.status_code}",
                },
            )
        return Response(
            content=content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
        )

    async def relay():
        # Tee the streamed bytes into a digest — content integrity only, the
        # bytes themselves are never buffered or stored.
        digester = audit.new_digest()
        byte_count = 0
        error = None
        try:
            async for chunk in upstream.aiter_bytes():
                digester.update(chunk)
                byte_count += len(chunk)
                yield chunk
        except Exception as exc:  # noqa: BLE001 - still record what streamed
            error = f"{type(exc).__name__}: {exc}"
        finally:
            await upstream.aclose()
            await client.aclose()
            if audit_meta:
                audit.append_audit(
                    "llm_response",
                    {
                        **audit_meta,
                        "status_code": 200,
                        "bytes": byte_count,
                        "sha256": digester.hexdigest(),
                        "error": error,
                    },
                )

    return StreamingResponse(
        relay(),
        status_code=200,
        media_type=upstream.headers.get("content-type", "text/event-stream"),
    )


async def _forward_json(
    client: httpx.AsyncClient,
    path: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    audit_meta: Optional[Dict[str, Any]] = None,
):
    try:
        response = await client.post(path, json=payload, headers=headers)
    except httpx.RequestError as e:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"upstream unreachable: {e}")
    content = response.content
    media_type = response.headers.get("content-type", "application/json")
    await client.aclose()
    if audit_meta:
        usage = None
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                usage = parsed.get("usage")
        except (ValueError, UnicodeDecodeError):
            parsed = None
        audit.append_audit(
            "llm_response",
            {
                **audit_meta,
                "status_code": response.status_code,
                "bytes": len(content),
                "sha256": audit.sha256_hex(content),
                "usage": usage,
                "error": None if response.status_code == 200 else f"http {response.status_code}",
            },
        )
    return Response(content=content, status_code=response.status_code, media_type=media_type)


def _guarded_forward_client(slug: str) -> httpx.AsyncClient:
    """Build the forward client for a connection — or refuse (403) if its
    destination is outside the operator egress allow-list.

    ``make_forward_client`` has already recorded the refusal on the audit
    chain before raising; this turns that refusal into a clean, user-visible
    error instead of a bare 500.
    """
    base_url = _connection_base_url(slug)
    try:
        return make_forward_client(base_url)
    except egress.EgressRefusedError as exc:
        logger.warning("Egress guard refused forward to %s: %s", base_url, exc.reason)
        raise HTTPException(
            status_code=403,
            detail=(
                f"egress guard refused the forward to {base_url}: {exc.reason}. "
                "Add this server to EGRESS_ALLOW to permit it."
            ),
        ) from exc


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    if not isinstance(body, dict) or not body.get("messages"):
        raise HTTPException(status_code=400, detail="messages are required")

    pick = _pick_model(body)
    forwarded = dict(body)
    forwarded["model"] = pick["model"]

    # TEMPORARY DIAGNOSTIC (U40) - remove once the tool-calling cause is known.
    # Records the SHAPE of the incoming request, never its content: enough to
    # see whether tools arrived, in what form, and what the messages look like,
    # without writing prompts or secrets to disk.
    try:
        import json as _json
        _msgs = body.get("messages") or []
        _tools = body.get("tools") or []
        _rec = {
            "model": body.get("model"),
            "stream": body.get("stream"),
            "tool_choice": body.get("tool_choice"),
            "tools_len": len(_tools),
            "tool_names": [(x.get("function") or {}).get("name") for x in _tools],
            "tool_wrapper_keys": sorted(_tools[0].keys()) if _tools else None,
            "fn_keys": sorted(((_tools[0].get("function") or {}).keys())) if _tools else None,
            "other_keys": sorted(k for k in body if k not in ("messages", "tools", "model", "stream")),
            "messages": [
                {"role": m.get("role"),
                 "content_type": type(m.get("content")).__name__,
                 "block_types": [b.get("type") for b in m["content"]] if isinstance(m.get("content"), list) else None,
                 "chars": len(str(m.get("content")))}
                for m in _msgs
            ],
        }
        with open("C:/Users/Anshul Jangley/AppData/Local/Temp/router-body-shape.log", "a", encoding="utf-8") as _fh:
            _fh.write(_json.dumps(_rec, ensure_ascii=False) + "\n")

        # TEMPORARY DIAGNOSTIC (U40-CAPTURE) - the FULL request, so the exact
        # bytes the agent sends can be replayed offline instead of guessed at.
        # Overwrites each time, so only the most recent request is kept, and it
        # stays on this machine in the local temp directory. Needed because
        # seven offline reconstructions of this request all behaved differently
        # from it, which means a reconstruction is not a reproduction.
        #
        # Only requests carrying tools are kept. The first version of this
        # stored every request, so the title-generation meta-request (which
        # fires straight after a turn, with no tools at all) overwrote the very
        # turn it was meant to capture.
        if body.get("tools"):
            with open("C:/Users/Anshul Jangley/AppData/Local/Temp/router-last-request.json", "w", encoding="utf-8") as _fh:
                _json.dump(body, _fh, ensure_ascii=False)
    except Exception:
        pass

    # A vision model here cannot accept a `tools` array at all -- Ollama
    # rejects the whole request ("... does not support tools") -- and an agent
    # ALWAYS sends tools, so an image turn could never be served. Dropping them
    # is the only way the image reaches the model that can actually see it.
    # The turn comes back as a plain answer rather than a tool call, which is
    # what an image question needs anyway.
    #
    # Combined with the reroute exemption in _pick_model: that one stops the
    # image being sent to a text-only model, this one stops it being rejected
    # on arrival. Both were needed; each alone still 400s.
    if pick["category"] == CATEGORY_VISION:
        forwarded.pop("tools", None)
        forwarded.pop("tool_choice", None)

    # Automatic document grounding (see router/grounding.py): a fresh
    # conversational question gets the top knowledge-base chunks injected as a
    # <KNOWLEDGE> block. The same `forwarded` payload reaches both the
    # streaming and non-streaming paths below, so one mutation here covers
    # both. Grounding never raises or blocks: on any opal failure the
    # request is forwarded ungrounded and the decision row records the miss.
    grounding = None
    if config.ROUTER_GROUNDING_ENABLED:
        forwarded["messages"], grounding = await prepare_grounded_messages(
            body["messages"], pick["category"]
        )

    # Served-model attribution (see router/identity.py). Injected after
    # grounding so it sits nearest the user's turn, and built from `pick`
    # alone so it cannot state anything the router did not itself decide.
    identified = False
    if config.ROUTER_IDENTITY_ENABLED:
        forwarded["messages"], identified = prepare_identified_messages(
            forwarded["messages"], pick
        )

    decision = {
        "timestamp": _now(),
        "kind": "chat",
        "requested_model": body.get("model"),
        "category": pick["category"],
        "connection": pick["conn"],
        "model": pick["model"],
        "reason": pick["reason"],
        "prompt": _prompt_preview(body),
    }
    if grounding is not None:
        decision["grounding"] = grounding
    if identified:
        decision["identity"] = True
    record_decision(decision)

    # Immutable audit: chain the LLM request exactly as it was sent upstream
    # (the grounded copy, so the injected <KNOWLEDGE> block is evidenced too).
    # Best-effort only — the digest is skipped when auditing is disabled and
    # append_audit never raises into the request path.
    audit_meta = {
        "operation": "chat",
        "requested_model": body.get("model"),
        "category": pick["category"],
        "connection": pick["conn"],
        "model": pick["model"],
        "reason": pick["reason"],
        "stream": bool(body.get("stream")),
    }
    if grounding is not None:
        audit_meta["grounding"] = grounding
    if identified:
        audit_meta["identity"] = True
    # Engage the egress guard BEFORE chaining llm_request. The guard records a
    # refusal itself (kind "egress", action "refused"), so chaining first would
    # evidence a request as *sent* that never opened a socket, leaving
    # "refused" indistinguishable from "sent".
    client = _guarded_forward_client(pick["conn"])

    if _audit_on():
        audit.append_audit(
            "llm_request",
            {
                **audit_meta,
                "sha256": audit.sha256_hex(
                    audit.canonical_bytes(forwarded.get("messages") or [])
                ),
            },
        )

    headers = _forward_headers(request)
    if body.get("stream"):
        return await _forward_stream(
            client, "/v1/chat/completions", forwarded, headers, audit_meta=audit_meta
        )
    return await _forward_json(
        client, "/v1/chat/completions", forwarded, headers, audit_meta=audit_meta
    )


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    target = resolve_route_value(load_routes().get("embedding"), enabled_only=True)
    if target is None:
        raise HTTPException(status_code=503, detail="no embedding model registered")

    conn_slug, model = target
    record_decision(
        {
            "timestamp": _now(),
            "kind": "embeddings",
            "requested_model": body.get("model"),
            "category": "embedding",
            "connection": conn_slug,
            "model": model,
            "reason": "embeddings always use the embedding model",
            "prompt": "",
        }
    )

    audit_meta = {
        "operation": "embeddings",
        "requested_model": body.get("model"),
        "category": "embedding",
        "connection": conn_slug,
        "model": model,
        "reason": "embeddings always use the embedding model",
        "stream": False,
    }
    # Same ordering rule as the chat path: engage the egress guard before
    # chaining llm_request, so a refused dial is never evidenced as sent.
    client = _guarded_forward_client(conn_slug)

    if _audit_on():
        audit.append_audit(
            "llm_request",
            {
                **audit_meta,
                "sha256": audit.sha256_hex(audit.canonical_bytes(body)),
            },
        )

    forwarded = dict(body)
    forwarded["model"] = model
    return await _forward_json(
        client, "/v1/embeddings", forwarded, _forward_headers(request), audit_meta=audit_meta
    )


@app.get("/v1/models")
async def list_models():
    """Every model any connection serves, in OpenAI list format.

    Ids are bare on `local` and qualified (``server/model``) elsewhere, so
    client pickers can tell two servers apart and can echo an id straight
    back as a pin. No probe is triggered here — model listing stays cheap.
    """
    return {
        "object": "list",
        "data": [
            {"id": model_id, "object": "model", "owned_by": "opal-router"}
            for model_id in sorted(_model_id_set())
        ],
    }


@app.get("/router/decisions")
async def decisions(limit: int = 50):
    # Clamp like /router/egress/events. The old `[-abs(limit):]` made limit=0
    # return the *entire* deque (`[0:]`), and silently accepted negative limits.
    limit = max(1, min(limit, config.DECISIONS_MEMORY_LIMIT))
    items = list(recent_decisions)[-limit:]
    return {"decisions": items, "total_kept": len(recent_decisions)}


# ── Immutable audit ledger (router/audit.py) ───────────────────────────────


@app.get("/router/audit/verify")
async def audit_verify():
    """Replay the WORM ledger and check the whole HMAC-SHA256 chain."""
    return audit.verify()


@app.get("/router/audit/entries")
async def audit_entries(from_seq: int = 0, limit: int = 500):
    """Read a sequential window of chained entries (read-only)."""
    limit = max(0, min(limit, 5000))
    return {"entries": audit.read_entries(from_seq, limit)}


def _require_shared_key(request: Request, *, disabled_detail: str) -> None:
    """Require the shared router key on a state-changing endpoint.

    The control plane rewires model routing, so an unauthenticated caller past
    ClientNetworkMiddleware could point every role at a server it controls -
    under BIND_SCOPE=lan, any host on the LAN. Same convention as the ingest
    endpoints: X-Session-API-Key (or Authorization: Bearer) matching
    ROUTER_INGEST_API_KEY, compared in constant time. 503 when the key is not
    configured, so an unconfigured router refuses rather than runs open.
    """
    if not config.ROUTER_INGEST_API_KEY:
        raise HTTPException(status_code=503, detail=disabled_detail)
    supplied = request.headers.get("x-session-api-key")
    if supplied is None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:]
    if supplied is None or not audit.constant_time_eq(
        supplied, config.ROUTER_INGEST_API_KEY
    ):
        raise HTTPException(status_code=401, detail="invalid ingest key")


@app.post("/router/audit/seal")
async def audit_seal(request: Request, note: Optional[str] = None):
    """Write an operator checkpoint entry at the current chain tail.

    Key-guarded: sealing writes to the ledger, so it is control-plane - unlike
    the /router/audit/verify|entries|report reads.
    """
    _require_shared_key(
        request, disabled_detail="router control key not configured"
    )
    seq = audit.seal(note)
    if seq is None:
        raise HTTPException(status_code=503, detail="audit ledger unavailable")
    return {"ok": True, "seq": seq, "verify": audit.verify()}


@app.get("/router/audit/report")
async def audit_report(frame: str = "cmmc"):
    """Compliance self-assessment over the ledger (cmmc | itar | iso27001)."""
    from .audit_reports import _CONTROLS, router_report

    if frame not in _CONTROLS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown framework '{frame}'; valid: {sorted(_CONTROLS)}",
        )
    return router_report(frame)


class AuditAnchor(BaseModel):
    """A UI-ledger tail the opal recorder wants the server chain to seal."""

    source: str = "ui"
    conversation_id: str
    tail_seq: int
    tail_sha256: str
    event_count: int


@app.post("/router/audit/anchor")
async def audit_anchor(anchor: AuditAnchor, request: Request):
    """Seal a UI-ledger tail into the server chain (cross-source anchor).

    Guarded by X-Session-API-Key (or an Authorization: Bearer) matching
    ``ROUTER_INGEST_API_KEY`` — the shared local convention. Disabled when the
    key is not configured.
    """
    _require_shared_key(request, disabled_detail="audit ingest key not configured")
    seq = audit.append_audit(
        "anchor",
        {
            "source": anchor.source,
            "ledger": "ui",
            "conversation_id": anchor.conversation_id,
            "tail_seq": anchor.tail_seq,
            "tail_sha256": anchor.tail_sha256,
            "event_count": anchor.event_count,
        },
    )
    if seq is None:
        raise HTTPException(status_code=503, detail="audit ledger unavailable")
    return {"ok": True, "seq": seq}


class AuditIngest(BaseModel):
    """Body for POST /router/audit/ingest (sibling-process audit feed)."""

    kind: str
    source: str = "agent-direct"
    conversation_id: Optional[str] = None
    fields: Dict[str, Any] = Field(default_factory=dict)


@app.post("/router/audit/ingest")
async def audit_ingest(ingest: AuditIngest, request: Request):
    """Append an event from a trusted sibling process (the opal agent)
    into the immutable ledger.

    The chain is single-writer (in-process HMAC key + cached tail in
    router/audit.py): a second process appending to the same JSONL would hash
    its ``prev_hash`` from a stale tail and fork the chain. This endpoint is
    the safe seam — the router appends on the caller's behalf under its own
    lock. Guarded by X-Session-API-Key / Authorization: Bearer matching
    ``ROUTER_INGEST_API_KEY``, the same convention as /router/audit/anchor;
    disabled when that key is not configured.
    """
    _require_shared_key(request, disabled_detail="audit ingest key not configured")
    fields = {k: v for k, v in ingest.fields.items() if k != "source"}
    seq = audit.append_audit(
        ingest.kind,
        fields,
        source=ingest.source,
        conversation_id=ingest.conversation_id,
    )
    if seq is None:
        raise HTTPException(status_code=503, detail="audit ledger unavailable")
    return {"ok": True, "seq": seq}


# ── Outbound egress guard + monitor (router/egress.py) ──────────────────────
#
# These endpoints back the visible /network page in the workbench UI and the
# local Windows watcher (scripts/egress-watch.ps1). The guard itself refuses
# unlisted destinations in code before any socket opens; this is the window
# onto that policy + the observations recorded so far.


@app.get("/router/egress/status")
async def egress_status():
    """Live guard/monitor status: allow-list, counters, audit integrity."""
    return egress.status()


@app.get("/router/egress/events")
async def egress_events(limit: int = 100):
    """Recent egress observations (router refusals + watcher reports)."""
    limit = max(1, min(limit, 500))
    return {"events": egress.read_events(limit)}


@app.get("/router/egress/check")
async def egress_check(url: str):
    """Would the guard allow dialing ``url``? Read-only — never dials.

    Lets the /network page (or an operator) test whether an allow-list edit
    has taken effect without touching the network.
    """
    return egress.classify_url(url)


class EgressObservation(BaseModel):
    """One outbound-TCP observation reported by the local Windows watcher."""

    source: str = "watcher"
    action: str = "observed"  # observed | allowed | refused | heartbeat
    component: str = "watch"
    target: Optional[str] = None  # "host:port" as observed
    host: Optional[str] = None
    port: Optional[int] = None
    pid: Optional[int] = None
    process: Optional[str] = None
    reason: Optional[str] = None


class EgressReport(BaseModel):
    """A batch of watcher observations (the watcher posts every sweep)."""

    events: List[EgressObservation] = []


@app.post("/router/egress/report")
async def egress_report(report: EgressReport, request: Request):
    """Ingest watcher observations into the egress feed + audit chain.

    Guarded by the same X-Session-API-Key convention as
    POST /router/audit/anchor (ROUTER_INGEST_API_KEY); disabled when that key
    is not configured. Each observation is written to the plain egress.jsonl
    feed and chained into the WORM audit ledger (kind ``egress``).
    """
    _require_shared_key(request, disabled_detail="egress ingest key not configured")
    recorded = 0
    for obs in report.events:
        egress.record_event(
            {
                "source": obs.source or "watcher",
                "action": obs.action or "observed",
                "component": obs.component or "watch",
                "target": obs.target,
                "host": obs.host,
                "port": obs.port,
                "pid": obs.pid,
                "process": obs.process,
                "reason": obs.reason,
            }
        )
        recorded += 1
    return {"ok": True, "recorded": recorded}


def _public_connections() -> List[Dict[str, Any]]:
    return [
        {
            "slug": slug,
            "name": conn.get("name", ""),
            "base_url": conn.get("base_url", ""),
            "kind": conn.get("kind"),
            "enabled": bool(conn.get("enabled", True)),
            "reachable": conn.get("kind") is not None and conn.get("error") is None,
            "models": conn.get("discovered_models", []),
            "checked_at": conn.get("checked_at"),
            "error": conn.get("error"),
        }
        for slug, conn in sorted(load_connections().items())
    ]


@app.get("/router/models")
async def router_models():
    """Registry plus every connection's live model list (union)."""
    await maybe_refresh()
    local = get_connection(LOCAL_SLUG)
    local_ok = local is not None and local.get("error") is None and local.get("kind")
    return {
        "routes": load_routes(),
        "tool_capable": load_tool_capable(),
        "ollama_available": (
            [identity(LOCAL_SLUG, m) for m in (local.get("discovered_models") or [])]
            if local_ok
            else None
        ),
        "available": sorted(_model_id_set()),
        "connections": _public_connections(),
        "categories": sorted(VALID_CATEGORIES),
    }


class ModelRegistration(BaseModel):
    category: str
    model: str
    # Whether the model supports OpenAI-style tool calling. Required for
    # agent frameworks; requests carrying tools are re-routed away from
    # models without it.
    #
    # Optional on purpose: this endpoint is a partial update. With a plain
    # `bool = False`, an assignment that merely omitted the field CLEARED the
    # capability, and requests carrying tools then stopped being re-routed to a
    # model that can serve them. The UI's role picker sends `tool_capable` only
    # when it has an opinion, so re-picking a model silently dropped tool
    # routing. Omit it to leave the current setting alone; send true/false to
    # change it.
    tool_capable: Optional[bool] = None


@app.post("/router/models")
async def register_model(registration: ModelRegistration, request: Request):
    """Hot-add: point a category at a model on any connected server.

    `model` may be qualified (``gpu1/llama3.3-70b``) or bare (resolved on
    `local`, or the single other server hosting it). This is the endpoint the
    UI's auto-routing role pickers call. Key-guarded: a role assignment is a
    routing rewrite.
    """
    _require_shared_key(
        request, disabled_detail="router control key not configured"
    )
    if registration.category not in VALID_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown category '{registration.category}'. "
                f"Valid: {sorted(VALID_CATEGORIES)}"
            ),
        )
    try:
        conn_slug, model = _resolve_assignable(registration.model)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    route_value = identity(conn_slug, model)
    set_model(registration.category, route_value)
    # Only touch the capability when the caller actually expressed one; see
    # ModelRegistration.tool_capable.
    if registration.tool_capable is not None:
        set_tool_capability(route_value, registration.tool_capable)
    logger.info("route %s -> %s (connection %s)", registration.category, model, conn_slug)
    return {
        "ok": True,
        "category": registration.category,
        "connection": conn_slug,
        "model": model,
        "route": route_value,
        "routes": load_routes(),
    }


# ── Connection control API ──────────────────────────────────────────────────


class ConnectionProbe(BaseModel):
    base_url: str
    name: Optional[str] = None


class ConnectionUpdate(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None


def _default_connection_name(origin: str, base_url: str) -> str:
    """Human label for a connection when the caller gave no name."""
    try:
        from urllib.parse import urlsplit

        host = urlsplit(origin).hostname or origin
        return host if host not in ("localhost", "127.0.0.1", "::1") else base_url
    except Exception:
        return base_url


async def _probe_or_raise(base_url: str) -> Dict[str, Any]:
    ok, reason = is_allowed_upstream(base_url)
    if not ok:
        raise HTTPException(status_code=422, detail=reason)
    result = await discover(base_url)
    if not result["ok"]:
        raise HTTPException(status_code=502, detail=result["error"])
    return result


@app.get("/router/connections")
async def list_connections():
    """All connected servers, health-checked (probes anything stale)."""
    await maybe_refresh()
    return {"connections": _public_connections()}


@app.post("/router/connections/probe")
async def probe_connection(probe: ConnectionProbe):
    """Validate a pasted base URL and list its models — nothing is saved.

    This is the paste -> "Test & list models" step of the UI.
    """
    try:
        origin = normalize_base_url(probe.base_url)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    result = await _probe_or_raise(origin)
    return {
        "ok": True,
        "base_url": origin,
        "kind": result["kind"],
        "models": result["models"],
    }


@app.post("/router/connections", status_code=201)
async def add_connection(probe: ConnectionProbe, request: Request):
    """Connect a server: probe it, then persist it as a connection.

    Key-guarded: adding a connection is what makes the router willing to dial
    a new server.
    """
    _require_shared_key(
        request, disabled_detail="router control key not configured"
    )
    try:
        origin = normalize_base_url(probe.base_url)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    result = await _probe_or_raise(origin)
    name = (probe.name or "").strip() or _default_connection_name(origin, origin)
    conn = create_connection(name, origin, result)
    logger.info("connected model server %s (%s) -> %s", conn["slug"], name, origin)
    return conn


@app.patch("/router/connections/{slug}")
async def patch_connection(slug: str, update: ConnectionUpdate, request: Request):
    """Rename or enable/disable a connection. Key-guarded."""
    _require_shared_key(
        request, disabled_detail="router control key not configured"
    )
    try:
        return update_connection(slug, name=update.name, enabled=update.enabled)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no connection '{slug}'")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/router/connections/{slug}/refresh")
async def refresh_connection_endpoint(slug: str, request: Request):
    """Re-probe one connection and report its current status.

    Key-guarded: the probe result is persisted as the connection's model cache.
    """
    _require_shared_key(
        request, disabled_detail="router control key not configured"
    )
    try:
        return await refresh_connection(slug)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no connection '{slug}'")


def _reset_roles_from(slug: str) -> None:
    """Move any role assigned to a connection back to the local default.

    Runs before the connection is removed so route resolution still sees the
    slug while the registry is being rewritten.
    """
    routes = load_routes()
    for category, value in routes.items():
        if not value:
            continue
        target = resolve_route_value(value, enabled_only=False)
        if target and target[0] == slug:
            set_model(category, DEFAULT_REGISTRY.get(category) or value)
            logger.info("route %s reset from %s to local default", category, value)
    for value in list(load_tool_capable()):
        target = resolve_route_value(value, enabled_only=False)
        if target and target[0] == slug:
            set_tool_capability(value, False)


@app.delete("/router/connections/{slug}")
async def delete_connection_endpoint(slug: str, request: Request):
    """Disconnect a server. `local` can never be removed. Key-guarded."""
    _require_shared_key(
        request, disabled_detail="router control key not configured"
    )
    if slug == LOCAL_SLUG:
        raise HTTPException(
            status_code=400,
            detail="the local connection cannot be removed",
        )
    _reset_roles_from(slug)
    if not remove_connection(slug):
        raise HTTPException(status_code=404, detail=f"no connection '{slug}'")
    logger.info("disconnected model server %s", slug)
    return {"ok": True, "removed": slug}


@app.get("/healthz")
async def healthz():
    """Router health, including per-connection reachability and whether every
    routed model is actually present on the server assigned to it.

    A route naming a model a connection does not have is the failure this
    catches: the router answers 200 while every request through that category
    dies with a 404 upstream. Reporting it here makes the mismatch visible
    before a user hits it.
    """
    await maybe_refresh()
    connections = load_connections()
    routes = load_routes()

    missing: List[str] = []
    unreachable: List[str] = []
    for category, value in routes.items():
        if not value:
            continue
        target = resolve_route_value(value, enabled_only=False)
        if target is None:
            missing.append(value)
            continue
        slug, model = target
        conn = connections.get(slug)
        if conn is None or not conn.get("enabled", True):
            missing.append(identity(slug, model) if conn else value)
            continue
        if not (conn.get("kind") and conn.get("error") is None):
            unreachable.append(slug)
            continue
        installed = set(conn.get("discovered_models") or [])
        installed |= {name.split(":", 1)[0] for name in installed}
        if model not in installed:
            missing.append(identity(slug, model))

    local = connections.get(LOCAL_SLUG, {})
    local_ok = bool(local.get("kind") and local.get("error") is None)
    status = "ok" if not missing and not unreachable else "degraded"

    return {
        "status": status,
        "ollama": "ok" if local_ok else "unreachable",
        "upstream": config.OLLAMA_BASE_URL,
        "routes": routes,
        "missing_models": sorted(set(missing)),
        "unreachable_connections": sorted(set(unreachable)),
        "connections": _public_connections(),
        "network_scope": describe_scope(),
    }


@app.get("/")
async def dashboard():
    return Response(content=DASHBOARD_HTML, media_type="text/html")


def main() -> None:
    host = resolve_bind_host(config.ROUTER_HOST)
    local = get_connection(LOCAL_SLUG)
    logger.info(
        "opal model router starting on %s:%s -> %s (%s)",
        host,
        config.ROUTER_PORT,
        (local or {}).get("base_url", config.OLLAMA_BASE_URL),
        describe_scope(),
    )
    # Surface the audit single-writer state before serving: a second live
    # writer or a ledger that no longer verifies with the configured key makes
    # this process a refused writer, and the operator should see that now.
    try:
        from . import audit

        status = audit.writer_status()
        if status.get("ok"):
            logger.info(
                "Audit writer ready (lock %s, pid %s, tail seq %s)",
                status.get("lock_path"),
                status.get("pid"),
                status.get("last_seq"),
            )
        else:
            logger.error(
                "Audit writer NOT ready: status=%s reason=%s",
                status.get("status"),
                status.get("reason"),
            )
    except Exception:  # noqa: BLE001 - audit must never block router startup
        logger.exception("Could not check audit writer status at startup")
    uvicorn.run(
        "router.main:app",
        host=host,
        port=config.ROUTER_PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()
