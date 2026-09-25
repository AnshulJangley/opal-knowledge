"""
FastAPI endpoints for the agentic RAG system.
"""

import os
import asyncio
import json
import logging
import shutil
import socket
import tempfile
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Dict, Any, List, Optional, Set
from datetime import datetime
import uuid

from fastapi import FastAPI, HTTPException, Request, Depends, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
import uvicorn
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from .agent import rag_agent, AgentDependencies
from .auth import authenticate_request, oidc_enabled
from .providers import get_embedding_client, get_embedding_model
from . import audit_feed
from . import audit_db
from . import identity
from . import tenant_scope
from . import agent_egress
from .graph_plan import document_uuid
from .netscope import (
    ClientNetworkMiddleware,
    describe_scope,
    get_allowed_origins,
    resolve_bind_host,
)
from .db_utils import (
    initialize_database,
    close_database,
    create_session,
    get_session,
    add_message,
    get_session_messages,
    test_connection,
    get_document,
    soft_delete_document,
)
from .graph_utils import graph_client, initialize_graph, close_graph, test_graph_connection
from .models import (
    ChatRequest,
    ChatResponse,
    SearchRequest,
    SearchResponse,
    StreamDelta,
    ErrorResponse,
    HealthStatus,
    ToolCall,
    GraphSnapshot,
)
from .tools import (
    vector_search_tool,
    graph_search_tool,
    hybrid_search_tool,
    list_documents_tool,
    VectorSearchInput,
    GraphSearchInput,
    HybridSearchInput,
    DocumentListInput
)
from .models import IngestionConfig
from ingestion.ingest import DocumentIngestionPipeline
from ingestion.ocr import SUPPORTED_DOC_EXTS, extract_text as ocr_extract_text

# Load environment variables
load_dotenv()

logger = logging.getLogger(__name__)

# Application configuration
APP_ENV = os.getenv("APP_ENV", "development")
# No 0.0.0.0 default: an unset APP_HOST must not publish the API to every
# interface. resolve_bind_host() honours an explicit APP_HOST, otherwise
# loopback unless BIND_SCOPE=lan opts into the institute network.
APP_HOST = resolve_bind_host(os.getenv("APP_HOST"))
APP_PORT = int(os.getenv("APP_PORT", 8058))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# Configure logging
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper()),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)

# Set debug level for our module during development
if APP_ENV == "development":
    logger.setLevel(logging.DEBUG)


async def _warm_embedding_model() -> None:
    """Load the embedding model at boot instead of on the user's first question.

    Hybrid search embeds the query through Ollama. When the model is not
    resident Ollama loads it first — 2.6-3.6s measured here — which overran the
    router's grounding timeout, so the first grounded question after a break
    came back silently ungrounded. Pay that cost here, off the request path.

    Best-effort by construction: a model that will not load must not stop the
    API from starting. It also does not *hold* the model — Ollama still unloads
    it when idle, which is why the router's timeout was widened as well.
    """
    model = get_embedding_model()
    try:
        client = get_embedding_client()
        await client.embeddings.create(model=model, input="warmup")
        logger.info("Embedding model warmed (%s)", model)
    except Exception as exc:  # noqa: BLE001 — startup must never break on warm-up
        logger.warning(
            "Embedding model warm-up failed (%s: %s); the first search may be slow",
            type(exc).__name__,
            exc,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for FastAPI app."""
    # Startup
    logger.info("Starting up agentic RAG API...")
    
    db_ok = False
    # Neo4j is not probed here: graph init is deferred to first use (below).
    # `None` records "not yet probed" rather than `False`, which would read as
    # "probed and down". /health probes it for real and overwrites this.
    graph_ok = None

    try:
        await initialize_database()
        logger.info("Database initialized")
        db_ok = await test_connection()
    except Exception as e:
        logger.error(f"Database unavailable; starting in read-only UI mode: {e}")

    # Graphiti initialization can build indexes and retry Neo4j connections.
    # Keep it lazy so the local workbench opens even when Neo4j is stopped.
    logger.info("Graph database initialization deferred until graph use")

    logger.info(
        "Agentic RAG API startup complete (database=%s, graph=%s)",
        db_ok,
        "deferred" if graph_ok is None else graph_ok,
    )
    logger.info("Network scope: %s; CORS origins: %s",
                describe_scope(), ", ".join(ALLOWED_ORIGINS) or "(none)")
    # Outbound egress scope: every endpoint the agent would dial (LLM, embedding,
    # graph, database) classified against the shared allow-list. Fatal refusals
    # (LLM/embedding) already stopped startup at module import; this records any
    # remaining refusal and logs one readable summary line. Never raises.
    try:
        app.state.egress_scope = agent_egress.log_startup_scope()
    except Exception as exc:  # noqa: BLE001 — startup must never break on scope
        logger.warning("Could not log egress scope: %s", exc)
    # Load the embedding model now so the first grounded question is not the one
    # that pays for it. Never raises, so startup is unaffected either way.
    await _warm_embedding_model()
    app.state.database_ok = db_ok
    app.state.graph_ok = graph_ok
    
    yield
    
    # Shutdown
    logger.info("Shutting down agentic RAG API...")
    
    try:
        await close_database()
        await close_graph()
        logger.info("Connections closed")
    except Exception as e:
        logger.error(f"Shutdown error: {e}")


# Create FastAPI app
app = FastAPI(
    title="Agentic RAG with Knowledge Graph",
    description="AI agent combining vector search and knowledge graph for tech company analysis",
    version="0.1.0",
    lifespan=lifespan
)

# CORS: an explicit allowlist, never "*". A wildcard origin combined with
# allow_credentials is rejected by browsers outright, and on a shared
# institute network it would let a page on any host drive this API with the
# user's credentials. Ports covered by default: this API, the opal UI,
# and the model router.
# Ports covered: this API, the opal UI served by the packaged app (:8000), the
# model router's control page (:8060), and the Vite dev server. Both :3000 and
# the :3001 the opal fork actually uses are listed - the router's own
# allow-list already carries :3001, and omitting it here is what made a
# dev-UI call to :8058 read as a CORS failure.
ALLOWED_ORIGINS = get_allowed_origins(default_ports=(APP_PORT, 3000, 3001, 8000, 8060))

app.add_middleware(GZipMiddleware, minimum_size=1000)


# Routes that require a principal and are audited. One list, shared by the
# identity and audit middleware so the two can never drift apart.
PROTECTED_PREFIXES = ("/chat", "/search/", "/documents", "/graph", "/sessions/")

# Subjects whose login has already been recorded in this process. Bounded: the
# set is cleared once it passes the cap, which can at worst re-record a live
# subject's login - never suppress one.
_LOGIN_AUDITED: Set[str] = set()
_LOGIN_AUDITED_MAX = 512


async def _audit_login(request: Request) -> None:
    """Record one ``login`` event per authenticated subject per process (B6).

    There is no login *endpoint* to hook. With OIDC the UI signs in against the
    identity provider and this API only ever sees a bearer token, so the first
    request carrying a given subject is the earliest session boundary this
    service can witness - that is what gets recorded. Once per subject rather
    than once per request, or the ledger would grow with the request rate
    instead of with the logins.

    OIDC-only by construction: it is called from the branch that just validated
    a token. With no IdP configured there is no authentication step to record,
    which is why the local-identity path emits nothing.

    The subject is marked as seen *before* the await, so a burst of concurrent
    first requests from one session records one login rather than a handful.
    """
    principal = getattr(request.state, "principal", None)
    subject = getattr(principal, "subject", None)
    if not subject:
        return
    if len(_LOGIN_AUDITED) >= _LOGIN_AUDITED_MAX:
        _LOGIN_AUDITED.clear()
    if subject in _LOGIN_AUDITED:
        return
    _LOGIN_AUDITED.add(subject)

    await audit_db.record(
        "login",
        f"session/{subject}",
        request=request,
        payload={
            "subject": subject,
            "username": getattr(principal, "username", None),
            "tenant": getattr(principal, "tenant_id", None),
            "roles": sorted(getattr(principal, "roles", ()) or ()),
            "auth": identity.auth_mode_of(request),
            "path": request.url.path,
        },
    )


class IdentityMiddleware(BaseHTTPMiddleware):
    """Resolve the caller's principal on protected routes.

    Two sources, in that order:

    * **OIDC** (agent/auth.py) when ``OIDC_ISSUER`` is set — a bearer token is
      REQUIRED and an invalid one is refused with its own status. Local
      identity is never a fallback here, so configuring an IdP can only
      tighten access, never quietly loosen it.
    * **Local operator identity** (agent/identity.py) when no IdP is
      configured — stamps the deployment's operator, so the audit below
      records a real actor instead of "anonymous". Inert unless
      ``OPAL_OPERATOR_ID`` is set.

    Health and the local UI stay public either way.
    """

    @staticmethod
    def _is_cors_preflight(request: Request) -> bool:
        """Whether this is a browser CORS preflight.

        A preflight carries no credentials by specification, so it cannot be
        authenticated and must not be refused for lacking them. Refusing it
        made every cross-origin call to a protected route fail before the real
        request was ever attempted.
        """
        return (
            request.method == "OPTIONS"
            and "access-control-request-method" in request.headers
        )

    async def dispatch(self, request: Request, call_next):
        if self._is_cors_preflight(request):
            return await call_next(request)
        if request.url.path.startswith(PROTECTED_PREFIXES):
            if oidc_enabled():
                try:
                    await authenticate_request(request)
                except HTTPException as error:
                    return JSONResponse(
                        status_code=error.status_code,
                        content={"detail": error.detail},
                        headers=error.headers,
                    )
                # B6: a validated token is the login this service can witness.
                await _audit_login(request)
            else:
                identity.apply(request)
        return await call_next(request)


class AuditDbMiddleware(BaseHTTPMiddleware):
    """Append-only DB audit for protected routes (roadmap item 10).

    Off unless OPAL_DB_AUDIT_ENABLED=1. Registered inside the identity chain so
    request.state.principal is already populated (actor = principal username or
    subject, else anonymous). Each row also records which identity source
    attributed it ("oidc"/"local"/"anonymous"), so a local-identity row is
    never mistaken for a verified one. Best-effort: record() swallows every
    failure and the router chain is fire-and-forget, so auditing never fails or
    delays the request it records.
    """

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if not audit_db.enabled() or not request.url.path.startswith(PROTECTED_PREFIXES):
            return response
        try:
            await audit_db.record(
                action=f"{request.method} {request.url.path}",
                resource=request.url.path,
                request=request,
                payload={
                    "query": request.url.query,
                    "status": response.status_code,
                    "auth": identity.auth_mode_of(request),
                },
            )
        except Exception:  # noqa: BLE001 — auditing must never break the request
            logger.exception("DB audit hook failed for %s", request.url.path)
        return response


app.add_middleware(AuditDbMiddleware)
app.add_middleware(IdentityMiddleware)

# CORS sits OUTSIDE the identity chain, and that order is load-bearing: a
# middleware only decorates responses that reach it. Registered first (as it
# was), it sat innermost, so the 401 IdentityMiddleware returns for a missing
# bearer token went out with no CORS headers, and the browser reported an
# opaque CORS failure instead of the real status. Starlette also answers a
# preflight itself, without calling the inner app, so with this ordering a
# preflight is never asked for credentials it cannot carry.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Session-API-Key"],
)

# Added last, so it is the outermost middleware: an out-of-scope host is
# refused before token validation, CORS, ingestion, or the graph ever run.
app.add_middleware(ClientNetworkMiddleware)


# Helper functions for agent execution
async def get_or_create_session(request: ChatRequest) -> str:
    """Get existing session or create new one."""
    if request.session_id:
        session = await get_session(request.session_id)
        if session:
            return request.session_id
    
    # Create new session
    return await create_session(
        user_id=request.user_id,
        metadata=request.metadata
    )


async def get_conversation_context(
    session_id: str,
    max_messages: int = 10
) -> List[Dict[str, str]]:
    """
    Get recent conversation context.
    
    Args:
        session_id: Session ID
        max_messages: Maximum number of messages to retrieve
    
    Returns:
        List of messages
    """
    messages = await get_session_messages(session_id, limit=max_messages)
    
    return [
        {
            "role": msg["role"],
            "content": msg["content"]
        }
        for msg in messages
    ]


def extract_tool_calls(result) -> List[ToolCall]:
    """
    Extract tool calls from Pydantic AI result.
    
    Args:
        result: Pydantic AI result object
    
    Returns:
        List of ToolCall objects
    """
    tools_used = []
    
    try:
        # Get all messages from the result
        messages = result.all_messages()
        
        for message in messages:
            if hasattr(message, 'parts'):
                for part in message.parts:
                    # Check if this is a tool call part
                    if part.__class__.__name__ == 'ToolCallPart':
                        try:
                            # Debug logging to understand structure
                            logger.debug(f"ToolCallPart attributes: {dir(part)}")
                            logger.debug(f"ToolCallPart content: tool_name={getattr(part, 'tool_name', None)}")
                            
                            # Extract tool information safely
                            tool_name = str(part.tool_name) if hasattr(part, 'tool_name') else 'unknown'
                            
                            # Get args - the args field is a JSON string in Pydantic AI
                            tool_args = {}
                            if hasattr(part, 'args') and part.args is not None:
                                if isinstance(part.args, str):
                                    # Args is a JSON string, parse it
                                    try:
                                        import json
                                        tool_args = json.loads(part.args)
                                        logger.debug(f"Parsed args from JSON string: {tool_args}")
                                    except json.JSONDecodeError as e:
                                        logger.debug(f"Failed to parse args JSON: {e}")
                                        tool_args = {}
                                elif isinstance(part.args, dict):
                                    tool_args = part.args
                                    logger.debug(f"Args already a dict: {tool_args}")
                            
                            # Alternative: use args_as_dict method if available
                            if hasattr(part, 'args_as_dict'):
                                try:
                                    tool_args = part.args_as_dict()
                                    logger.debug(f"Got args from args_as_dict(): {tool_args}")
                                except:
                                    pass
                            
                            # Get tool call ID
                            tool_call_id = None
                            if hasattr(part, 'tool_call_id'):
                                tool_call_id = str(part.tool_call_id) if part.tool_call_id else None
                            
                            # Create ToolCall with explicit field mapping
                            tool_call_data = {
                                "tool_name": tool_name,
                                "args": tool_args,
                                "tool_call_id": tool_call_id
                            }
                            logger.debug(f"Creating ToolCall with data: {tool_call_data}")
                            tools_used.append(ToolCall(**tool_call_data))
                        except Exception as e:
                            logger.debug(f"Failed to parse tool call part: {e}")
                            continue
    except Exception as e:
        logger.warning(f"Failed to extract tool calls: {e}")
    
    return tools_used


async def save_conversation_turn(
    session_id: str,
    user_message: str,
    assistant_message: str,
    metadata: Optional[Dict[str, Any]] = None
):
    """
    Save a conversation turn to the database.
    
    Args:
        session_id: Session ID
        user_message: User's message
        assistant_message: Assistant's response
        metadata: Optional metadata
    """
    # Save user message
    await add_message(
        session_id=session_id,
        role="user",
        content=user_message,
        metadata=metadata or {}
    )
    
    # Save assistant message
    await add_message(
        session_id=session_id,
        role="assistant",
        content=assistant_message,
        metadata=metadata or {}
    )


async def execute_agent(
    message: str,
    session_id: str,
    user_id: Optional[str] = None,
    save_conversation: bool = True
) -> tuple[str, List[ToolCall]]:
    """
    Execute the agent with a message.
    
    Args:
        message: User message
        session_id: Session ID
        user_id: Optional user ID
        save_conversation: Whether to save the conversation
    
    Returns:
        Tuple of (agent response, tools used)
    """
    try:
        # Create dependencies
        deps = AgentDependencies(
            session_id=session_id,
            user_id=user_id
        )
        
        # Get conversation context
        context = await get_conversation_context(session_id)
        
        # Build prompt with context
        full_prompt = message
        if context:
            context_str = "\n".join([
                f"{msg['role']}: {msg['content']}"
                for msg in context[-6:]  # Last 3 turns
            ])
            full_prompt = f"Previous conversation:\n{context_str}\n\nCurrent question: {message}"
        
        # Run the agent
        result = await rag_agent.run(full_prompt, deps=deps)
        
        response = result.data
        tools_used = extract_tool_calls(result)
        
        # Save conversation if requested
        if save_conversation:
            await save_conversation_turn(
                session_id=session_id,
                user_message=message,
                assistant_message=response,
                metadata={
                    "user_id": user_id,
                    "tool_calls": len(tools_used)
                }
            )
        
        return response, tools_used
        
    except Exception as e:
        # Do NOT dress a failure up as the assistant's answer. Doing so made
        # /chat answer HTTP 200 for an outage and - worse - persisted the error
        # text as the assistant turn, so every later turn in that session
        # carried it as context. Raise instead: the route turns this into a
        # sanitized 500, and the failed turn is simply not recorded.
        logger.error(
            "Agent execution failed: %s: %s", type(e).__name__, e, exc_info=True
        )
        raise


# API Endpoints
# Probe destinations the egress guard has already refused, so a refusal is
# logged/recorded once per target instead of on every /health poll (the
# ledger must not grow with the polling rate). Touched only from the event
# loop thread -- the classifier that fills it runs there, never in a worker.
_probe_refusals_reported: Set[str] = set()


def _probe_target_uri(host: str, port: int) -> str:
    """A ``scheme://host:port`` form of a probe target for the classifier."""
    value = (host or "").strip()
    if ":" in value and not value.startswith("["):
        value = f"[{value}]"  # bare IPv6 literal -> bracketed URL authority
    return f"tcp://{value}:{port}"


def _probe_refusal_reason(host: str, port: int) -> str:
    """Why the egress guard refuses this probe destination, or "" if allowed.

    The probe obeys the same outbound policy as every other agent dial
    (``agent_egress`` -> ``netscope.egress_allows``): loopback, or an operator
    allow-list entry that still resolves inside the permitted networks. A
    public destination is refused even when listed. Blocking (a hostname is
    resolved), so callers run it off the event loop; a loopback or literal
    address classifies with no DNS at all.
    """
    if not agent_egress.enabled() or agent_egress.is_loopback_host(host):
        return ""
    decision = agent_egress.classify_uri(_probe_target_uri(host, port))
    if decision["allowed"]:
        return ""
    return decision["reason"] or "refused by the egress guard"


def _report_probe_refusal(host: str, port: int, reason: str) -> None:
    """Surface a refused probe: always log, record to the router feed once."""
    logger.warning(
        "Health probe refused by the egress guard: %s:%s (%s)", host, port, reason
    )
    target = f"{host}:{port}"
    if target in _probe_refusals_reported:
        return
    _probe_refusals_reported.add(target)
    agent_egress.record_refused(
        target=_probe_target_uri(host, port),
        reason=reason,
        component="agent-probe",
        host=host,
        port=port,
    )


async def _probe_tcp(host: str, port: int, timeout: float = 0.35) -> bool:
    """Whether a TCP listener is accepting connections on host:port.

    Cheap liveness check for Neo4j and Ollama: it answers "is the port
    open" without paying for a Graphiti index build or a model load, so
    /health stays fast enough to poll.

    Probes every address ``getaddrinfo`` resolves (IPv6 and IPv4, in OS
    order) and succeeds on the first open listener. On this box
    "localhost" resolves to ::1 first while Ollama binds IPv4 only, which
    made a healthy upstream report ``llm_connection: false``.

    This is a raw socket dial, so it goes through the same outbound policy
    as every other dial the agent makes (``agent_egress``): a destination
    outside loopback / the operator allow-list is refused and recorded
    rather than probed, and each resolved address is re-checked immediately
    before its connect, so a name that re-resolves somewhere new cannot slip
    a dial past the check. Loopback -- every probe in the bundled
    deployment -- costs one string test and no DNS or lock, so /health is
    unchanged by the guard.
    """
    loop = asyncio.get_running_loop()
    guard_on = agent_egress.enabled()

    # Host-level policy first. Loopback (and a disabled guard) short-circuits
    # inside the helper with no I/O; only a real hostname pays a lookup, which
    # is why this half runs off the event loop.
    if guard_on and not agent_egress.is_loopback_host(host):
        refusal = await loop.run_in_executor(
            None, _probe_refusal_reason, host, port
        )
        if refusal:
            _report_probe_refusal(host, port, refusal)
            return False

    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, asyncio.TimeoutError):
        return False

    for family, _, _, _, sockaddr in infos:
        address, resolved_port = sockaddr[0], sockaddr[1]
        # Re-check the address actually being dialled. Literals classify with
        # no DNS, so this stays a string test on the loopback path; it is what
        # makes a name that re-resolves to a public address refuse closed.
        if guard_on and _probe_refusal_reason(address, resolved_port):
            continue
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(address, resolved_port, family=family),
                timeout=timeout,
            )
        except (OSError, asyncio.TimeoutError):
            continue
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True
    return False


def _split_host_port(url: str, default_port: int) -> tuple[str, int]:
    """Host and port from a bolt://, http:// or bare host:port string."""
    remainder = url.split("://", 1)[-1].split("/", 1)[0]
    if remainder.startswith("["):  # bracketed IPv6
        host, _, tail = remainder[1:].partition("]")
        port = tail.lstrip(":")
        return host, int(port) if port.isdigit() else default_port
    host, _, port = remainder.rpartition(":")
    if not host:
        return remainder, default_port
    return host, int(port) if port.isdigit() else default_port


def _neo4j_address() -> tuple[str, int]:
    """Neo4j bolt address from NEO4J_URI, not a hardcoded localhost."""
    return _split_host_port(
        os.getenv("NEO4J_URI", "bolt://localhost:7687"), 7687
    )


def _llm_address() -> tuple[str, int]:
    """LLM (Ollama) address from LLM_BASE_URL."""
    return _split_host_port(
        os.getenv("LLM_BASE_URL", "http://localhost:11434/v1"), 11434
    )


@app.get("/health", response_model=HealthStatus)
async def health_check():
    """Health check endpoint.

    Every field is probed rather than assumed. The graph in particular is
    initialized lazily, so a startup flag would report it unhealthy for the
    whole process lifetime; probing the configured bolt address reflects
    what a graph request would actually find.
    """
    try:
        db_probe, graph_status, llm_status = await asyncio.gather(
            test_connection(),
            _probe_tcp(*_neo4j_address()),
            _probe_tcp(*_llm_address()),
            return_exceptions=True,
        )

        def ok(value) -> bool:
            return value is True

        db_status = ok(db_probe)
        graph_status = ok(graph_status)
        llm_status = ok(llm_status)

        # Keep the startup snapshot in step with reality so other readers of
        # app.state (and the logs) do not disagree with /health.
        app.state.database_ok = db_status
        app.state.graph_ok = graph_status

        checks = (db_status, graph_status, llm_status)
        if all(checks):
            status = "healthy"
        elif any(checks):
            status = "degraded"
        else:
            status = "unhealthy"

        return HealthStatus(
            status=status,
            database=db_status,
            graph_database=graph_status,
            llm_connection=llm_status,
            version="0.1.0",
            timestamp=datetime.now()
        )

    except Exception as e:
        logger.error(f"Health check failed: {e}")
        raise HTTPException(status_code=500, detail="Health check failed")


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    """Non-streaming chat endpoint."""
    try:
        # Get or create session
        session_id = await get_or_create_session(request)
        
        # Execute agent
        response, tools_used = await execute_agent(
            message=request.message,
            session_id=session_id,
            user_id=request.user_id
        )
        
        return ChatResponse(
            message=response,
            session_id=session_id,
            tools_used=tools_used,
            metadata={"search_type": str(request.search_type)}
        )
        
    except Exception as e:
        raise _internal_error(e, "Chat") from e


@app.post("/chat/stream")
async def chat_stream(request: ChatRequest):
    """Streaming chat endpoint using Server-Sent Events."""
    try:
        # Get or create session
        session_id = await get_or_create_session(request)
        
        async def generate_stream():
            """Generate streaming response using agent.iter() pattern."""
            try:
                yield f"data: {json.dumps({'type': 'session', 'session_id': session_id})}\n\n"
                
                # Create dependencies
                deps = AgentDependencies(
                    session_id=session_id,
                    user_id=request.user_id
                )
                
                # Get conversation context
                context = await get_conversation_context(session_id)
                
                # Build input with context
                full_prompt = request.message
                if context:
                    context_str = "\n".join([
                        f"{msg['role']}: {msg['content']}"
                        for msg in context[-6:]
                    ])
                    full_prompt = f"Previous conversation:\n{context_str}\n\nCurrent question: {request.message}"
                
                # Save user message immediately
                await add_message(
                    session_id=session_id,
                    role="user",
                    content=request.message,
                    metadata={"user_id": request.user_id}
                )
                
                full_response = ""
                
                # Stream using agent.iter() pattern
                async with rag_agent.iter(full_prompt, deps=deps) as run:
                    async for node in run:
                        if rag_agent.is_model_request_node(node):
                            # Stream tokens from the model
                            async with node.stream(run.ctx) as request_stream:
                                async for event in request_stream:
                                    from pydantic_ai.messages import PartStartEvent, PartDeltaEvent, TextPartDelta
                                    
                                    if isinstance(event, PartStartEvent) and event.part.part_kind == 'text':
                                        delta_content = event.part.content
                                        yield f"data: {json.dumps({'type': 'text', 'content': delta_content})}\n\n"
                                        full_response += delta_content
                                        
                                    elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                                        delta_content = event.delta.content_delta
                                        yield f"data: {json.dumps({'type': 'text', 'content': delta_content})}\n\n"
                                        full_response += delta_content
                
                # Extract tools used from the final result
                result = run.result
                tools_used = extract_tool_calls(result)
                
                # Send tools used information
                if tools_used:
                    tools_data = [
                        {
                            "tool_name": tool.tool_name,
                            "args": tool.args,
                            "tool_call_id": tool.tool_call_id
                        }
                        for tool in tools_used
                    ]
                    yield f"data: {json.dumps({'type': 'tools', 'tools': tools_data})}\n\n"
                
                # Save assistant response
                await add_message(
                    session_id=session_id,
                    role="assistant",
                    content=full_response,
                    metadata={
                        "streamed": True,
                        "tool_calls": len(tools_used)
                    }
                )
                
                yield f"data: {json.dumps({'type': 'end'})}\n\n"
                
            except Exception as e:
                incident = _incident_id()
                logger.error(
                    "Stream error (incident %s): %s: %s",
                    incident, type(e).__name__, e, exc_info=True,
                )
                # The 200 status is already on the wire, so the chunk body is
                # the only lever left - and it must not carry exception text.
                error_chunk = {
                    "type": "error",
                    "content": (
                        f"Stream error. Incident {incident} - see the server log."
                    ),
                }
                yield f"data: {json.dumps(error_chunk)}\n\n"
        
        return StreamingResponse(
            generate_stream(),
            media_type="text/plain",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Content-Type": "text/event-stream"
            }
        )
        
    except Exception as e:
        raise _internal_error(e, "Streaming chat") from e


def _audit_direct(request: Request, kind: str, fields: Dict[str, Any]) -> None:
    """Record a direct-access event on the router ledger (roadmap item 13).

    Best-effort and fire-and-forget: a disabled feed, a dead router, or a slow
    post never fails or delays the request being recorded. The ``actor`` field
    is always filled from the request principal (``anonymous`` when OIDC is
    off). Event kinds: ``document_read`` for searches + document reads,
    ``ingest`` for uploads/folder ingestion.
    """
    fields = dict(fields)
    fields["actor"] = audit_feed.actor_of(request)
    audit_feed.fire(kind, fields, source="agent-direct")


@app.post("/search/vector")
async def search_vector(request: Request, search_request: SearchRequest):
    """Vector search endpoint."""
    try:
        input_data = VectorSearchInput(
            query=search_request.query,
            limit=search_request.limit
        )

        start_time = datetime.now()
        results = await vector_search_tool(input_data)
        end_time = datetime.now()

        # Tenant scoping (roadmap item 9): fail-closed pass-through filter.
        results = await tenant_scope.filter_results(request, results)

        query_time = (end_time - start_time).total_seconds() * 1000

        _audit_direct(request, "document_read", {
            "resource": "search/vector",
            "query": search_request.query,
            "limit": search_request.limit,
            "total_results": len(results),
            "outcome": "ok",
        })
        return SearchResponse(
            results=results,
            total_results=len(results),
            search_type="vector",
            query_time_ms=query_time
        )

    except Exception as e:
        raise _internal_error(e, "Vector search") from e


@app.post("/search/graph")
async def search_graph(request: Request, search_request: SearchRequest):
    """Knowledge graph search endpoint."""
    try:
        input_data = GraphSearchInput(
            query=search_request.query
        )

        start_time = datetime.now()
        results = await graph_search_tool(input_data)
        end_time = datetime.now()

        # Tenant scoping (roadmap item 9): graph facts are corpus-level, so
        # with scoping on a caller without a tenant context gets zero results.
        if not tenant_scope.graph_allowed(request):
            results = []

        query_time = (end_time - start_time).total_seconds() * 1000

        _audit_direct(request, "document_read", {
            "resource": "search/graph",
            "query": search_request.query,
            "total_results": len(results),
            "outcome": "ok",
        })
        return SearchResponse(
            graph_results=results,
            total_results=len(results),
            search_type="graph",
            query_time_ms=query_time
        )

    except Exception as e:
        raise _internal_error(e, "Graph search") from e


@app.post("/search/hybrid")
async def search_hybrid(request: Request, search_request: SearchRequest):
    """Hybrid search endpoint."""
    try:
        input_data = HybridSearchInput(
            query=search_request.query,
            limit=search_request.limit
        )

        start_time = datetime.now()
        results = await hybrid_search_tool(input_data)
        end_time = datetime.now()

        # Tenant scoping (roadmap item 9): fail-closed pass-through filter.
        results = await tenant_scope.filter_results(request, results)

        query_time = (end_time - start_time).total_seconds() * 1000

        _audit_direct(request, "document_read", {
            "resource": "search/hybrid",
            "query": search_request.query,
            "limit": search_request.limit,
            "total_results": len(results),
            "outcome": "ok",
        })
        return SearchResponse(
            results=results,
            total_results=len(results),
            search_type="hybrid",
            query_time_ms=query_time
        )

    except Exception as e:
        raise _internal_error(e, "Hybrid search") from e


@app.get("/documents")
async def list_documents_endpoint(
    request: Request,
    limit: int = 20,
    offset: int = 0
):
    """List documents endpoint."""
    try:
        input_data = DocumentListInput(limit=limit, offset=offset)
        documents = await list_documents_tool(input_data)

        # Tenant scoping (roadmap item 9): fail-closed filter on document ids.
        documents = await tenant_scope.filter_results(request, documents, id_key="id")
        
        return {
            "documents": documents,
            "total": len(documents),
            "limit": limit,
            "offset": offset
        }
        
    except Exception as e:
        raise _internal_error(e, "Document listing") from e


# Ingestion service ------------------------------------------------------------
#
# Ingestion is exposed over the API so the opal agent (or any local
# client) can add documents to the knowledge base without touching the
# opal workbench or running a CLI command — users stay in opal.

REPO_ROOT = Path(__file__).resolve().parent.parent
UPLOAD_DIR = REPO_ROOT / "documents"
# Markdown/text are read directly; scanned PDFs/images (.pdf/.png/.jpg/...) are
# OCR'd to text on ingest via the local engine chain (ingestion/ocr.py).
INGEST_EXTENSIONS = SUPPORTED_DOC_EXTS

# One ingestion at a time: embedding + graph building saturate the local
# LLM runtime, and concurrent Graphiti writes on small Neo4j are slow.
_ingestion_lock = asyncio.Lock()
_ingestion_pipeline: Optional[DocumentIngestionPipeline] = None


async def _get_ingestion_pipeline() -> DocumentIngestionPipeline:
    """Lazily build and initialize the shared ingestion pipeline.

    Never call close() on it: the pipeline would close the shared database
    pool and graph client this API process uses for every other endpoint.
    """
    global _ingestion_pipeline
    if _ingestion_pipeline is None:
        _ingestion_pipeline = DocumentIngestionPipeline(
            config=IngestionConfig(),
            documents_folder=str(UPLOAD_DIR),
        )
    await _ingestion_pipeline.initialize()
    return _ingestion_pipeline


def _result_payload(result) -> Dict[str, Any]:
    return {
        "ok": not result.errors,
        "document_id": result.document_id,
        "title": result.title,
        "chunks_created": result.chunks_created,
        "entities_extracted": result.entities_extracted,
        "relationships_created": result.relationships_created,
        "processing_time_ms": result.processing_time_ms,
        "errors": result.errors,
    }


@app.post("/documents/ingest")
async def ingest_document(request: Request, file: UploadFile = File(...)):
    """Upload a document and ingest it into the vector store and knowledge
    graph. Markdown/plain text is read directly; scanned PDFs and images
    (".pdf", ".png", ".jpg", ...) are OCR'd to text first by a local engine.
    This is the endpoint the opal agent calls — users never need to leave
    opal to add knowledge."""
    filename = Path(file.filename or "upload.md").name  # strip any path
    if Path(filename).suffix.lower() not in INGEST_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{Path(filename).suffix}'. "
                   f"Supported: {sorted(INGEST_EXTENSIONS)}",
        )
    if _ingestion_lock.locked():
        raise HTTPException(
            status_code=409,
            detail="Another ingestion is already running; try again shortly.",
        )

    async with _ingestion_lock:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        dest = UPLOAD_DIR / filename
        dest.write_bytes(await file.read())

        try:
            pipeline = await _get_ingestion_pipeline()
            # A folder ingest may have repointed the pipeline at another
            # directory; uploads always land in UPLOAD_DIR.
            pipeline.documents_folder = str(UPLOAD_DIR)
            result = await pipeline.ingest_file(str(dest))
        except Exception as e:
            # `filename` is the operator's own input: it belongs in the log,
            # not in the response body next to the exception text.
            logger.exception("Ingestion of uploaded file %s failed", filename)
            raise _internal_error(e, "Ingestion of the uploaded file") from e

    logger.info("Ingested upload %s: %s chunks, %s entities",
                filename, result.chunks_created, result.entities_extracted)
    payload = _result_payload(result)
    _audit_direct(request, "ingest", {
        "resource": "documents/ingest",
        "filename": filename,
        **payload,
        "outcome": "ok" if payload["ok"] else "error",
    })
    return payload


# Extraction is capped here rather than at the call site, so every client gets
# the same guarantee. A caller injects this text into a prompt, and a scanned
# PDF can run to hundreds of thousands of characters; `truncated` is returned
# so the caller can SAY a document was cut short instead of silently presenting
# a partial document as the whole thing.
EXTRACT_MAX_CHARS = 200_000


@app.post("/documents/extract")
async def extract_document(request: Request, file: UploadFile = File(...)):
    """Extract a document's text WITHOUT adding it to the knowledge base.

    The counterpart to /documents/ingest, for a caller that wants a document's
    content for one conversation only. Same upload and the same local OCR
    chain, but no rows are written and nothing reaches the graph.

    It exists because a browser cannot read text out of a PDF itself: without
    it, "use this document for this chat but don't keep it" has no way to get
    the text, which is why an attached PDF previously produced answers from
    general knowledge instead of from the document.
    """
    filename = Path(file.filename or "upload.md").name  # strip any path
    if Path(filename).suffix.lower() not in INGEST_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{Path(filename).suffix}'. "
                   f"Supported: {sorted(INGEST_EXTENSIONS)}",
        )

    # A temp directory, deliberately NOT UPLOAD_DIR: extraction must leave no
    # trace. Ingest copies into UPLOAD_DIR because the document is meant to
    # outlive the request; this is the opposite case.
    tmp_dir = Path(tempfile.mkdtemp(prefix="opal-extract-"))
    dest = tmp_dir / filename
    try:
        dest.write_bytes(await file.read())
        result = await ocr_extract_text(str(dest))
    except Exception as e:
        # `filename` is the operator's own input: it belongs in the log, not in
        # the response body next to the exception text.
        logger.exception("Extraction of uploaded file %s failed", filename)
        raise _internal_error(e, "Extraction of the uploaded file") from e
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    text = result.text or ""
    truncated = len(text) > EXTRACT_MAX_CHARS
    if truncated:
        text = text[:EXTRACT_MAX_CHARS]

    logger.info(
        "Extracted upload %s: engine=%s pages=%s chars=%s truncated=%s",
        filename, result.engine, result.pages, len(text), truncated,
    )
    # A read, not a mutation: this must not be indistinguishable from an
    # ingest in the ledger.
    _audit_direct(request, "document_read", {
        "resource": "documents/extract",
        "filename": filename,
        "engine": result.engine,
        "pages": result.pages,
        "chars": len(text),
        "truncated": truncated,
        "outcome": "ok",
    })
    return {
        "text": text,
        "engine": result.engine,
        "pages": result.pages,
        "warnings": list(result.warnings or []),
        "truncated": truncated,
    }


class FolderIngestRequest(BaseModel):
    """Request body for POST /documents/ingest/folder."""
    folder: str = Field(description="Folder to ingest, relative to the repo root")


@app.post("/documents/ingest/folder")
async def ingest_folder(request: Request, body: FolderIngestRequest):
    """Ingest every supported file in a folder that already exists on this
    machine (e.g. the bundled big_tech_docs samples, or a folder of scanned
    PDFs/images which are OCR'd on read). Same pipeline as an upload, so
    results land in the same vector store and graph."""
    folder = (REPO_ROOT / body.folder).resolve()
    # Containment first: probing .is_dir() on an escaping path ("../../etc")
    # leaks whether an out-of-tree directory exists, and an absolute
    # `folder` silently replaces REPO_ROOT when joined.
    if REPO_ROOT not in folder.parents and folder != REPO_ROOT:
        raise HTTPException(status_code=400, detail="Folder must be inside the repository")
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail=f"Folder not found: {body.folder}")
    if _ingestion_lock.locked():
        raise HTTPException(
            status_code=409,
            detail="Another ingestion is already running; try again shortly.",
        )

    async with _ingestion_lock:
        try:
            pipeline = await _get_ingestion_pipeline()
            pipeline.documents_folder = str(folder)
            results = await pipeline.ingest_documents()
        except Exception as e:
            logger.exception("Folder ingestion of %s failed", body.folder)
            raise _internal_error(e, "Folder ingestion") from e

    total_chunks = sum(r.chunks_created for r in results)
    total_errors = sum(len(r.errors) for r in results)
    logger.info("Ingested folder %s: %s documents, %s chunks, %s errors",
                body.folder, len(results), total_chunks, total_errors)
    _audit_direct(request, "ingest", {
        "resource": "documents/ingest/folder",
        "folder": body.folder,
        "total_documents": len(results),
        "total_chunks": total_chunks,
        "total_errors": total_errors,
        "outcome": "ok" if total_errors == 0 else "error",
    })
    return {
        "ok": total_errors == 0,
        "documents": [_result_payload(r) for r in results],
        "total_documents": len(results),
        "total_chunks": total_chunks,
        "total_errors": total_errors,
    }


@app.get("/documents/{document_id}")
async def get_document_endpoint(request: Request, document_id: str):
    """Return one document for the local document reader."""
    try:
        document = await get_document(document_id)
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        # Tenant scoping (roadmap item 9): a document the caller's tenant does
        # not own reads as not-found (fail-closed, RLS-consistent).
        if not await tenant_scope.allow_document(request, document):
            raise HTTPException(status_code=404, detail="Document not found")
        _audit_direct(request, "document_read", {
            "resource": "document",
            "document_id": document_id,
            "title": document.get("title") if isinstance(document, dict) else None,
            "outcome": "ok",
        })
        return document
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e, "Document retrieval") from e


async def _purge_graph_document(doc_key: str) -> None:
    """Remove one :Document node and its MENTIONS edges from the graph
    (roadmap item 18). Best-effort: a down Neo4j must never fail the tombstone.

    The graph keys document nodes by ``document_uuid`` (single-sourced from
    agent/graph_plan.py), so the same derivation locates the node to purge.
    Entity nodes are corpus-level (shared across documents) and deliberately
    survive a document deletion.
    """
    try:
        driver = getattr(getattr(graph_client, "graphiti", None), "driver", None)
        if driver is None:
            return
        doc_uuid = document_uuid(doc_key)
        await driver.execute_query(
            "MATCH (d:Document {uuid: $doc_uuid}) "
            "OPTIONAL MATCH (d)-[r:MENTIONS]->() "
            "DELETE r, d",
            params={"doc_uuid": doc_uuid},
        )
    except Exception as exc:  # noqa: BLE001 - graph cleanup is best-effort
        logger.warning("Graph purge for document %s skipped: %s", doc_key, exc)


@app.delete("/documents/{document_id}")
async def delete_document_endpoint(request: Request, document_id: str):
    """Tombstone one document (roadmap item 18).

    Sets ``documents.deleted_at`` — the row and its chunks stay for the
    append-only audit chain, while every read/search/list path stops returning
    the document. The Neo4j :Document node and its MENTIONS edges are removed
    best-effort. 204 on success; 404 when the document is missing or already
    deleted (deleted documents read as not found everywhere).
    """
    try:
        deleted = await soft_delete_document(document_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Document not found")
        await _purge_graph_document(deleted["source"] or deleted["title"] or "untitled")
        _audit_direct(request, "document_delete", {
            "resource": "document",
            "document_id": document_id,
            "title": deleted.get("title"),
            "outcome": "ok",
        })
        return Response(status_code=204)
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e, "Document delete") from e


@app.get("/graph", response_model=GraphSnapshot)
async def graph_snapshot(query: Optional[str] = None, limit: int = 250):
    """Return a graph snapshot for the local graph workbench."""
    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 1000")
    # Probe the address the graph client will actually dial. Hardcoding
    # 127.0.0.1:7687 here reported "Neo4j is not available" on any
    # deployment whose NEO4J_URI points elsewhere, even with Neo4j up.
    neo4j_host, neo4j_port = _neo4j_address()
    if not await _probe_tcp(neo4j_host, neo4j_port):
        raise HTTPException(
            status_code=503,
            detail=f"Neo4j is not reachable at {neo4j_host}:{neo4j_port}",
        )
    try:
        snapshot = await graph_client.get_graph_snapshot(query=query, limit=limit)
        return GraphSnapshot(**snapshot)
    except Exception as e:
        raise _internal_error(e, "Graph snapshot") from e


@app.get("/sessions/{session_id}")
async def get_session_info(session_id: str):
    """Get session information."""
    try:
        session = await get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        
        return session
        
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e, "Session retrieval") from e


FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


@app.get("/", include_in_schema=False)
async def workbench():
    """Serve the local Chat/Documents/Graph workbench."""
    return FileResponse(FRONTEND_DIR / "index.html")


app.mount("/assets", StaticFiles(directory=FRONTEND_DIR), name="workbench-assets")


# Exception handlers
def _incident_id() -> str:
    """A short id tying a client-visible error to one server log line."""
    return uuid.uuid4().hex[:12]


def _internal_error(exc: Exception, context: str) -> HTTPException:
    """Build a 500 that identifies the incident, not the exception.

    Raw exception text carries internal identifiers, driver messages and file
    paths to anything that can reach the API. The detail is logged instead,
    tagged with the same incident id the caller is shown, so an operator can
    still get from a user's report to the traceback.

    Deliberate, non-leaking diagnostics are NOT routed through here - a Neo4j
    address, a rejected file suffix and a refused path stay literal, because
    they describe the caller's own input rather than our internals.
    """
    incident = _incident_id()
    logger.error(
        "%s failed (incident %s): %s: %s",
        context, incident, type(exc).__name__, exc, exc_info=True,
    )
    return HTTPException(
        status_code=500,
        detail=f"{context} failed. Incident {incident} - see the server log.",
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Global exception handler.

    Must return a Response. Returning the bare ErrorResponse model made
    Starlette raise while handling the original error, so the client saw a
    connection drop instead of a 500 and the real exception never surfaced.

    The body deliberately carries neither the exception text nor its class
    name: both name internals (a driver module, a schema error) that a client
    has no business seeing. `request_id` is the handle to the logged traceback.
    """
    request_id = str(uuid.uuid4())
    logger.exception("Unhandled exception (request_id=%s) on %s %s",
                     request_id, request.method, request.url.path)

    payload = ErrorResponse(
        error="Internal server error. The incident has been logged.",
        error_type="InternalServerError",
        request_id=request_id,
    )
    return JSONResponse(status_code=500, content=payload.model_dump(mode="json"))


# Development server
if __name__ == "__main__":
    uvicorn.run(
        "agent.api:app",
        host=APP_HOST,
        port=APP_PORT,
        reload=APP_ENV == "development",
        log_level=LOG_LEVEL.lower()
    )