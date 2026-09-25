"""
Task classification: decide which model category a request needs.

Rules-based by design for the demo — every decision is explainable in
one line ("image attachment -> vision", "write + program -> code"). A
local classifier LLM can be layered on later without changing callers.

Two properties this module exists to hold, both learned the hard way:

1. **The request decides the route, not the conversation.** Only the user's
   own words are classified, never the assistant's replies and never an
   attached document's text. Both are in the same `messages` array, and
   classifying the whole array means the same message routes differently
   depending on what was said before it — observed live as one prompt
   arriving as `general` and then, one turn later, as `code`, because the
   agent's own reply had added the words "print" and "code".

2. **Intent, not vocabulary.** A bare domain noun (`function`, `class`,
   `loop`, `array`) is not a request to write code. A networking page saying
   "a computer network involves many different functions" is ordinary prose,
   and matching it is what sent a document summary to the coder model. A code
   route now needs a language or tool name, a file path, a pasted fence, or
   an action verb applied to an artifact. This is the principle the skill
   matcher already adopted: a trigger must express intent.
"""

import re
from typing import Dict, Any, List, Optional, Tuple

CATEGORY_CODE = "code"
CATEGORY_GENERAL = "general"
CATEGORY_VISION = "vision"
CATEGORY_REASONING = "reasoning"

# The reason returned when nothing matched. Held as a constant because it is
# asserted verbatim elsewhere, and because the follow-up look-back below gates
# on it: "no signal of its own" is exactly the condition that makes looking
# back at the previous message legitimate.
NO_SIGNAL_REASON = "no code, vision or reasoning signals"


# ── Attachment augmentation: context, not request ───────────────────────────
#
# The UI appends an attached file to the outgoing prompt as
#
#   <the user's words>
#   <files line: "<translated title>: name.pdf">
#   The user attached the following document(s) to this message.
#   Answer from them directly, and say so if they do not contain the answer.
#   --- BEGIN DOCUMENT: name.pdf ---
#   <the document's full extracted text>
#   --- END DOCUMENT: name.pdf ---
#
# (src/opal/documents/attachment-ingest.ts). None of it is the user's request.
# The delimiters and the preamble are hardcoded English in the UI rather than
# translated, so they are matchable here. The files-line TITLE *is*
# translated, which is why the attachment names are recovered from the blocks
# instead of being matched against a title this side cannot know.
DOC_BLOCK_PATTERN = re.compile(
    r"--- BEGIN DOCUMENT: (?P<name>.+?) ---\n.*?\n--- END DOCUMENT: (?P=name) ---",
    re.DOTALL,
)
DOC_PREAMBLE_LINES = (
    "The user attached the following document(s) to this message.",
    "Answer from them directly, and say so if they do not contain the answer.",
)


def strip_attachment_augmentation(text: str) -> str:
    """Remove inlined-attachment markup, leaving the user's own words.

    Conservative by construction: a message carrying no attachment comes back
    unchanged, and markup this does not recognise simply stays in the text —
    degrading to the previous behaviour rather than dropping the user's words.
    """
    if not text:
        return ""
    names = [m.group("name") for m in DOC_BLOCK_PATTERN.finditer(text)]
    if not names and not any(line in text for line in DOC_PREAMBLE_LINES):
        return text

    text = DOC_BLOCK_PATTERN.sub("", text)
    kept: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in DOC_PREAMBLE_LINES:
            continue
        # A bare attachment name, or the files line that lists it. Matching on
        # the name is also what keeps an attached `notes.ts` from tripping the
        # code-path pattern below.
        if stripped in names:
            continue
        if any(stripped.endswith(f": {name}") for name in names):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


# ── Code signals ────────────────────────────────────────────────────────────

# Unambiguous on their own: a language or tool name, a pasted code fence, or a
# word that means source code and nothing else in a request.
#
# Deliberately NOT here: a bare "node" (ordinary networking vocabulary in this
# corpus — hence `node.js`), and "go" or "ts" (too collision-prone). "code"
# keeps a lookbehind for the collocations that are not about software.
CODE_STRONG_PATTERN = re.compile(
    r"""
    (?:
        \b(?: python | javascript | typescript | java | c\+\+ | c\# | rust |
              golang | ruby | php | bash | powershell | html | css | react |
              node\.?js | flask | fastapi | django | sql | npm | pip |
              pytest | unittest | docker | git )\b
      | ```
      | \bscript\b
      | (?<!dress\ )(?<!promo\ )(?<!zip\ )(?<!postal\ )(?<!error\ )(?<!qr\ )
        \bcode\b
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)

# File extensions and filenames that imply code work.
CODE_PATH_PATTERN = re.compile(
    r"\.(py|js|jsx|ts|tsx|java|c|cpp|cs|go|rs|rb|php|sh|ps1|sql|json|yaml|yml|toml)\b",
    re.IGNORECASE,
)

# A request to PRODUCE or CHANGE something. Weak on its own — "write a letter
# to the vendor" is not code — so it only counts when paired with an artifact
# noun below. Generic verbs (make, add, update, edit, review) are deliberately
# excluded: they pair with ordinary nouns too easily.
CODE_INTENT_PATTERN = re.compile(
    r"""
    \b(?: write | create | implement | generate | build | fix | debug |
           refactor | compile | run | execute | test | migrate | rewrite |
           optimi[sz]e | patch | parse | convert | validate | install |
           configure | deploy )\w*\b
    """,
    re.VERBOSE | re.IGNORECASE,
)

# The thing being produced. Meaningless alone: "the functions of a network
# switch" and "summarize this training program" are not code requests.
CODE_ARTIFACT_PATTERN = re.compile(
    r"""
    \b(?: function | functions | method | methods | class | classes |
           module | modules | import | imports | package | packages |
           dependency | dependencies | loop | loops | array | arrays |
           dictionary | algorithm | algorithms | bug | bugs | exception |
           endpoint | endpoints | query | regex | api | interface |
           variable | variables | syntax | stack\s+trace | traceback |
           unit\s+test | test\s+suite | program | programs | library |
           libraries | schema | snippet | json | yaml | xml | csv )\b
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Framework meta-requests, not user work. opal generates conversation titles
# with a prompt that embeds the user's own message and an emoji-category list
# containing words like "package" and "refactor" — without this guard a title
# request would be classified from whichever words it happened to carry.
META_REQUEST_PATTERN = re.compile(
    r"^\s*generate\s+a\s+title\b",
    re.IGNORECASE,
)

# Prompts that explicitly ask the model to interpret an image. Deliberately
# narrow: mentioning "scanned" or "ocr" alone is a text task (the OCR tool
# already produced text), and misrouting those to a vision model would
# degrade quality. The image-attachment check is the primary signal.
VISION_KEYWORDS = re.compile(
    r"""
    \b(
        describe\s+the\s+image | read\s+the\s+image |
        what(?:'s| is)\s+in\s+(?:the|this)\s+image |
        transcribe\s+the\s+(?:image|handwriting|text) |
        extract\s+text\s+from\s+the\s+image |
        interpret\s+the\s+(?:image|drawing|diagram)
    )\b
    """,
    re.VERBOSE | re.IGNORECASE,
)


# Prompts that ask for analysis rather than an artifact. Deliberately explicit
# verbs/nouns: these are the requests a chain-of-thought model answers better
# than a plain instruct model, and they are exactly the ones that previously
# fell through to `general`.
REASONING_KEYWORDS = re.compile(
    r"""
    \b(
        explain\s+why | why\s+(?:does|do|is|are|would|did|should) |
        analyse | analyze | analysis | compare | comparison |
        trade[-\s]?offs? | pros\s+and\s+cons |
        step[-\s]by[-\s]step | reason\s+about | reasoning |
        evaluate | assess | assessment | implications |
        root\s+cause | weigh\s+up | critically
    )\b
    """,
    re.VERBOSE | re.IGNORECASE,
)


# A follow-up that refers back rather than stating its own request. Only a
# message shaped like this may be classified from the PREVIOUS user message:
# "fix it" carries no signal of its own, while "what is this pdf" names its
# own subject and must be answered on its own terms. Without this gate the
# previous turn's vocabulary would decide the route again — the very defect
# being fixed here.
BARE_FOLLOWUP_PATTERN = re.compile(
    r"""
    ^\s*
    (?: (?: now | and | then | also | please | ok | okay | so ) \s* [,:]? \s* )*
    (?: do | make | fix | apply | run | try | change | update | redo |
        continue | repeat | use | same )\b
    .{0,60}?
    \b(?: it | that | this | these | those | them | the\s+same | again )\b
    """,
    re.VERBOSE | re.IGNORECASE | re.DOTALL,
)


def _content_text(content: Any) -> str:
    """Text of one message's content, handling string and part-list forms."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return ""


def user_texts(messages: List[Dict[str, Any]]) -> List[str]:
    """The user's own words, in order, with attachment markup stripped.

    Empty entries are dropped, so a message that carried nothing but an
    attachment contributes no text rather than contributing the attachment.
    Public because the decision log previews the same text the classifier
    reads, and the two must not drift.
    """
    texts: List[str] = []
    for message in messages or []:
        if message.get("role") != "user":
            continue
        stripped = strip_attachment_augmentation(
            _content_text(message.get("content"))
        )
        if stripped.strip():
            texts.append(stripped)
    return texts


def _system_text(messages: List[Dict[str, Any]]) -> str:
    parts = []
    for message in messages or []:
        if message.get("role") != "system":
            continue
        text = _content_text(message.get("content"))
        if text.strip():
            parts.append(text)
    return "\n".join(parts)


def _has_image_attachment(messages: List[Dict[str, Any]]) -> bool:
    """True if any message carries an image part (image_url or image)."""
    for message in messages or []:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("image_url", "image"):
                return True
    return False


def _code_reason(text: str) -> Optional[str]:
    """The matched code signal for `text`, or None if there is none."""
    match = CODE_STRONG_PATTERN.search(text)
    if match:
        token = " ".join(match.group(0).split())
        label = "code fence" if token == "```" else f"token {token!r}"
        return f"code: {label}"
    if CODE_PATH_PATTERN.search(text):
        return "code: file path or extension"
    verb = CODE_INTENT_PATTERN.search(text)
    noun = CODE_ARTIFACT_PATTERN.search(text)
    if verb and noun:
        return f"code: intent {verb.group(0)!r} + subject {noun.group(0)!r}"
    return None


def _classify_text(text: str, categories: set) -> Tuple[str, str]:
    """Category and reason for one piece of text. No message plumbing."""
    if not text.strip():
        return CATEGORY_GENERAL, "empty prompt"

    if META_REQUEST_PATTERN.search(text):
        return (
            CATEGORY_GENERAL,
            "general: framework meta-request (title generation)",
        )

    if CATEGORY_VISION in categories and VISION_KEYWORDS.search(text):
        return CATEGORY_VISION, "vision: image interpretation request"

    if CATEGORY_CODE in categories:
        code_reason = _code_reason(text)
        if code_reason:
            return CATEGORY_CODE, code_reason

    if CATEGORY_REASONING in categories and REASONING_KEYWORDS.search(text):
        return CATEGORY_REASONING, "reasoning: analysis or comparison intent"

    return CATEGORY_GENERAL, NO_SIGNAL_REASON


def classify(
    body: Dict[str, Any],
    available_categories: Optional[set] = None,
) -> Tuple[str, str]:
    """Classify a chat-completions request.

    Returns (category, reason). Priority: image attachment -> vision,
    framework meta-request -> general, then vision keywords -> vision,
    then code signals -> code, then reasoning signals -> reasoning, else
    general. Reasoning sits AFTER code on purpose: a prompt carrying both
    stays with the coder model, so adding this category only captures what
    previously fell through to general and no existing route moves.
    Categories with no registered model fall through to general so an
    unconfigured category never breaks routing.

    Only the user's own words are read. The latest user message decides,
    except when it is a bare follow-up ("fix it") carrying no signal of its
    own, in which case the message before it decides. Assistant replies and
    inlined attachment text are never classified — see the module docstring.
    """
    messages = body.get("messages") or []
    categories = available_categories if available_categories is not None else {
        CATEGORY_CODE, CATEGORY_GENERAL, CATEGORY_VISION, CATEGORY_REASONING
    }

    if _has_image_attachment(messages):
        if CATEGORY_VISION in categories:
            return CATEGORY_VISION, "vision: request carries an image attachment"
        return (
            CATEGORY_GENERAL,
            "image attachment but no vision model registered",
        )

    texts = user_texts(messages)
    if not texts:
        # No user words at all. A system prompt alone is the only text there
        # is, and agent frameworks do sometimes send one.
        system = _system_text(messages)
        if not system.strip():
            return CATEGORY_GENERAL, "empty prompt"
        return _classify_text(system, categories)

    category, reason = _classify_text(texts[-1], categories)
    if (
        reason == NO_SIGNAL_REASON
        and len(texts) > 1
        and BARE_FOLLOWUP_PATTERN.search(texts[-1])
    ):
        previous_category, previous_reason = _classify_text(texts[-2], categories)
        if previous_category != CATEGORY_GENERAL:
            return (
                previous_category,
                f"{previous_reason} (bare follow-up, classified from the "
                "previous request)",
            )
    return category, reason


def classify_embeddings(body: Dict[str, Any]) -> str:
    """Category for an embeddings request (always the embedding model)."""
    return "embedding"
