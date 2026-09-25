"""
Best-effort automatic document grounding.

A fresh *conversational* (general-role) question gets the top matching chunks
from the local opal knowledge base (opal) fetched and injected as a
``<KNOWLEDGE>`` block immediately before the user message, so the routed model
answers from the ingested corpus — and cites the document it used — instead of
only its own parametric memory. That is the "automatic grounding" half of the
workbench: answers to domain questions stop being generic model knowledge.

Grounding is strictly additive and must never break a request:
  * it fires only for the auto-routed ``general`` role on a fresh user *text*
    turn — pinned/``override``, ``code``, ``vision`` and embedding traffic is
    untouched, and a mid-tool-loop turn (the previous message is a tool result
    or an assistant ``tool_calls``) is skipped so agent runs are never perturbed;
  * a short hard timeout plus an all-exceptions catch means opal being
    down, slow or returning garbage just forwards the request ungrounded (the
    decision log records the miss, and records whether it was an infrastructure
    failure — ``reason: "retrieval_error"`` — or a genuinely empty result —
    ``reason: "no_relevant_documents"`` — so an outage is never mistaken for an
    empty knowledge base);
  * it is idempotent: if a ``<KNOWLEDGE>`` block is already in the history the
    turn is not grounded again (opal resends full history on retries).
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

import httpx

from . import config
from . import egress
from .classifier import CATEGORY_GENERAL

logger = logging.getLogger("router.grounding")

# Delimits the injected block and is the marker used to detect that a turn was
# already grounded (retry/idempotency).
GROUNDING_SENTINEL = "<KNOWLEDGE>"
GROUNDING_CLOSE = "</KNOWLEDGE>"

# Hard ceiling on how much of one hit's body text is injected (the caller's
# total char budget is shared across all hits).
_MAX_CHARS_PER_DOC = 1200
# Fresh user-text length fed to the retriever as the query.
_MAX_QUERY_CHARS = 800

_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    """Short-timeout client for the opal search call (created lazily)."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=config.GROUNDING_HTTP_TIMEOUT,
            headers={"Content-Type": "application/json"},
        )
    return _client


def _text_parts(content: Any) -> List[str]:
    """Text fragments of a message ``content`` (a str, or a part list)."""
    if isinstance(content, str):
        return [content] if content else []
    if isinstance(content, list):
        return [
            item.get("text")
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
            and item.get("text")
        ]
    return []


def _text_of(content: Any) -> str:
    """Message ``content`` flattened to one whitespace-normalised string."""
    return " ".join(" ".join(_text_parts(content)).split())


def _has_image(content: Any) -> bool:
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("image_url", "image"):
                return True
    return False


def _contains_sentinel(messages: List[Dict[str, Any]]) -> bool:
    for message in messages:
        for text in _text_parts(message.get("content")):
            if GROUNDING_SENTINEL in text:
                return True
    return False


def should_ground(
    messages: Optional[List[Dict[str, Any]]], category: str
) -> Tuple[bool, str]:
    """Is this request a fresh conversational question to ground?

    Returns ``(True, "")`` when it should be grounded, or ``(False, reason)``
    explaining why not.
    """
    if category != CATEGORY_GENERAL:
        return False, f"category is {category!r}, not conversational"
    msgs = list(messages or [])
    if not msgs:
        return False, "no messages to ground"
    tail = msgs[-1]
    if not isinstance(tail, dict) or tail.get("role") != "user":
        return False, "last message is not a user turn"
    content = tail.get("content")
    if not _text_of(content):
        return False, "last user turn carries no text"
    if _has_image(content):
        return False, "last user turn carries an image"
    if len(msgs) >= 2:
        prev = msgs[-2]
        if isinstance(prev, dict):
            if prev.get("role") == "tool":
                return False, "mid tool-loop (preceded by a tool result)"
            if prev.get("role") == "assistant" and prev.get("tool_calls"):
                return False, "mid tool-loop (preceded by an assistant tool call)"
    if _contains_sentinel(msgs):
        return False, "knowledge block already present"
    return True, ""


async def retrieve(query: str) -> Optional[List[Dict[str, Any]]]:
    """Top chunks from opal, or ``None`` on any failure.

    ``None`` (never an exception) is the signal that the request should go
    through ungrounded — a down/slow/erroring knowledge base must not fail or
    materially delay the LLM call. The three outcomes are deliberately
    distinct: ``None`` = retrieval failed, ``[]`` = retrieval ran and the
    corpus has nothing relevant, a list = hits. Callers label them differently
    so an outage is not logged as an empty knowledge base.
    """
    try:
        # Egress guard: the knowledge base lives on loopback/LAN by design and
        # may only be dialed if it is loopback or operator allow-listed. A
        # refused destination simply ungrounds the request (never fails it);
        # the refusal itself is chained into the audit ledger.
        decision = egress.classify_url(config.OPAL_GROUNDING_URL)
        if not decision["allowed"]:
            egress.record_refused(
                target=config.OPAL_GROUNDING_URL,
                reason=decision["reason"],
                component="grounding",
                host=decision["host"],
                port=decision["port"],
            )
            logger.warning("Grounding egress refused: %s", decision["reason"])
            return None

        async def _do() -> List[Dict[str, Any]]:
            response = await _get_client().post(
                config.OPAL_GROUNDING_URL,
                json={"query": query, "limit": config.GROUNDING_LIMIT},
            )
            response.raise_for_status()
            data = response.json()
            results = data.get("results") if isinstance(data, dict) else None
            return [r for r in (results or []) if isinstance(r, dict)]

        return await asyncio.wait_for(_do(), timeout=config.GROUNDING_RETRIEVE_TIMEOUT)
    except asyncio.TimeoutError:
        # TimeoutError carries NO message, so the shared handler below logged
        # "…ungrounded): " with nothing after the colon. That is how a 2.5s cap
        # on a query that needs a cold embedding model went unnoticed. Name the
        # duration and the usual cause instead of relying on str(exc).
        logger.warning(
            "Knowledge retrieval timed out after %.1fs (request will be "
            "ungrounded). The knowledge base is reachable but slow; a cold "
            "embedding model is the usual cause — raise "
            "ROUTER_GROUNDING_RETRIEVE_TIMEOUT if it persists.",
            config.GROUNDING_RETRIEVE_TIMEOUT,
        )
        return None
    except Exception as exc:  # noqa: BLE001 — grounding must never raise
        logger.warning(
            "Knowledge retrieval failed (request will be ungrounded): %s: %s",
            type(exc).__name__,
            exc,
        )
        return None


def build_knowledge_block(
    results: List[Dict[str, Any]], budget_chars: int = 6000
) -> Optional[str]:
    """Compact markdown knowledge block, or ``None`` when nothing usable.

    One ``## <document_title>`` section per hit; the body of each is trimmed
    (``_MAX_CHARS_PER_DOC`` per doc, then the shared ``budget_chars`` total), so
    a large corpus reply stays within the small model's context budget.
    """
    useful: List[Tuple[str, str]] = []
    for result in results:
        title = str(
            result.get("document_title") or result.get("document_id") or "document"
        ).strip()
        body = _text_of(result.get("content"))
        if body:
            useful.append((title, body))
    if not useful:
        return None

    head = [
        GROUNDING_SENTINEL,
        # Phrased as guidance about UNCERTAINTY, not as a sentence to say.
        #
        # It used to read "If they do not answer the question, say the
        # knowledge base has nothing relevant rather than guessing." A local
        # 4B model took that literally and recited it as its entire answer:
        # asked to compute the power in a 47 ohm resistor it replied, verbatim,
        # "The knowledge base has nothing relevant." The intent (never present
        # a guess as sourced) was right; writing it as words to say turned it
        # into a script the model followed instead of answering.
        #
        # The rule is kept, and the refusal is explicitly withdrawn: a question
        # the corpus does not cover is still a question to answer, marked as
        # not coming from the knowledge base.
        "Retrieved from the local opal knowledge base (best match first). "
        "Cite these as [document_title] for any claim you take from them. "
        "If they do not cover the question, say so in one short clause and "
        "then answer from your own general knowledge, clearly marked as NOT "
        "coming from the knowledge base. Never present general knowledge as "
        "if it were sourced - and never refuse a question merely because the "
        "knowledge base is silent on it.",
    ]
    lines = list(head)
    used = sum(len(line) for line in lines)
    for title, body in useful:
        remaining = budget_chars - used
        if remaining <= 0:
            break
        room = min(_MAX_CHARS_PER_DOC, remaining - len(title) - 4)
        if room <= 0:
            continue
        lines.append(f"## {title}\n\n{body[:room]}")
        used += len(title) + room + 4
    lines.append(GROUNDING_CLOSE)
    return "\n\n".join(lines)


async def prepare_grounded_messages(
    messages: Optional[List[Dict[str, Any]]],
    category: str,
    enabled: Optional[bool] = None,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Ground a request when eligible.

    Returns ``(messages_to_forward, grounding_info_or_None)``. The message list
    is always a shallow copy — the input is never mutated. When grounded, a
    ``system`` ``<KNOWLEDGE>`` block is inserted immediately before the final
    user turn. ``grounding_info`` is ``None`` when nothing was attempted (not a
    conversational question / grounding disabled), so non-conversational
    requests keep clean decision rows; otherwise it holds a small dict for the
    decision-log ``grounding`` field.
    """
    if enabled is None:
        enabled = config.ROUTER_GROUNDING_ENABLED
    msgs = list(messages or [])
    if not enabled or category != CATEGORY_GENERAL or not msgs:
        return msgs, None

    should, reason = should_ground(msgs, category)
    if not should:
        # Expected non-events (mid tool-loop, image, already grounded) are not
        # worth an audit row; only *attempted* grounding is recorded.
        return msgs, None

    query = _text_of(msgs[-1].get("content"))[:_MAX_QUERY_CHARS]
    results = await retrieve(query)
    if results is None:
        # An infrastructure failure, NOT an empty corpus. These two used to
        # share one label ("fieldline_unavailable_or_empty"), which is the same
        # conflation opal's retrieval layer just fixed: an outage must not be
        # readable as "the knowledge base has nothing relevant". The request is
        # still forwarded ungrounded either way — only the recorded reason
        # differs, so the decision log tells an operator which of the two it
        # was.
        return msgs, {
            "triggered": True,
            "retrieved": 0,
            "reason": "retrieval_error",
            "query": query,
        }
    if not results:
        # The search ran and matched nothing above opal's relevance floor.
        return msgs, {
            "triggered": True,
            "retrieved": 0,
            "reason": "no_relevant_documents",
            "query": query,
        }

    block = build_knowledge_block(results, budget_chars=config.GROUNDING_BUDGET_CHARS)
    if block is None:
        return msgs, {
            "triggered": True,
            "retrieved": len(results),
            "reason": "no_usable_text",
            "query": query,
        }

    grounded = list(msgs)
    grounded.insert(len(grounded) - 1, {"role": "system", "content": block})
    info = {
        "triggered": True,
        "retrieved": len(results),
        "documents": [
            {
                "title": r.get("document_title") or r.get("document_id") or "document",
                "score": r.get("score"),
            }
            for r in results[: config.GROUNDING_LIMIT]
        ],
        "query": query,
    }
    return grounded, info
