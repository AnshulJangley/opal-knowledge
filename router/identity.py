"""
Served-model attribution: tell the model which model it is.

The router chooses the model per request, so the model itself cannot know.
Asked "which model are you?", a local model can only read its context — and
in opal that context listed every saved LLM profile inside the `switch_llm`
tool description. It answered "gpt-5.6-sol": a cloud profile that is not
installed on this box, is not registered with the router, and would 404 if
it were ever selected. The attribution was coming from the wrong layer —
a UI config label rather than the routing decision.

This injects the one fact the router owns, as a system block immediately
before the final user turn, the same insertion point grounding uses. It is
composed after grounding so it is the nearest context to the user's turn.

Deliberately narrow: it states the model, the category and the reason, and
forbids claiming anything else. It does not try to describe capabilities,
because the honest answer to "what can you do?" is the model's own, and
inventing one here would be the same class of bug in the other direction.
"""

from typing import Any, Dict, List, Optional, Tuple

IDENTITY_SENTINEL = "<ROUTING>"


def _text_parts(content: Any) -> List[str]:
    """Text of one message's content, handling string and part-list forms."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
    return []


def _contains_sentinel(messages: List[Dict[str, Any]]) -> bool:
    for message in messages:
        for text in _text_parts(message.get("content")):
            if IDENTITY_SENTINEL in text:
                return True
    return False


def build_identity_block(pick: Dict[str, Any]) -> str:
    """The attribution line, from the routing decision alone.

    Reads only ``model``/``category``/``reason``, so it cannot state anything
    the router did not itself decide.
    """
    return (
        f"{IDENTITY_SENTINEL}\n"
        f"You are served by the local model `{pick['model']}` "
        f"(task category: {pick['category']}; routing reason: {pick['reason']}).\n"
        "If you are asked which model or AI you are, answer with that model "
        "name and reason. The routing layer picks it per request and is the "
        "only authority on it. Do not claim to be a different model or a "
        "different vendor, and do not name any other model.\n"
        "</ROUTING>"
    )


def prepare_identified_messages(
    messages: Optional[List[Dict[str, Any]]],
    pick: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], bool]:
    """Return ``(messages_to_forward, injected)``.

    Inserted immediately before the final message so the attribution is the
    context nearest the user's turn. Idempotent: a request already carrying
    the block comes back untouched, so a retry cannot stack copies (the same
    guard grounding uses). Never raises — attribution must not be able to
    fail a request that would otherwise be served.
    """
    msgs = list(messages or [])
    if not msgs or _contains_sentinel(msgs):
        return msgs, False
    msgs.insert(len(msgs) - 1, {"role": "system", "content": build_identity_block(pick)})
    return msgs, True
