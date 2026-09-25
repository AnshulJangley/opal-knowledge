"""
Model registry: which Ollama model serves which task category.

Categories: code, general, vision, embedding.

The registry is a JSON file so a new open-weight model can be added by
editing one entry (or POSTing to /router/models) without touching code —
the "add models later without redesign" requirement.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config

logger = logging.getLogger(__name__)

VALID_CATEGORIES = {"code", "general", "vision", "embedding", "reasoning"}

# Registry shape:
#   {"routes": {"code": "...", ...},
#    "tool_capable": ["model-that-supports-tool-calling", ...]}
#
# Defaults must name models that are actually pulled into the air-gapped
# Ollama install — a default pointing at an absent model turns every
# fallback into a 404 from Ollama. qwen2.5-coder:0.5b serves both code and
# general: it is the only installed chat model that survives structured
# extraction (tinyllama was removed for failing it).
DEFAULT_REGISTRY: Dict[str, str] = {
    "code": "qwen2.5-coder:0.5b",
    "general": "qwen2.5-coder:0.5b",
    "vision": "moondream",
    "embedding": "nomic-embed-text",
    # Reasoning deliberately defaults to an ALREADY-PULLED model. The whole
    # point of this category is to point it at a chain-of-thought model once
    # one is installed, but a default naming an absent model turns every
    # reasoning request into a 404 from Ollama on an install that has not
    # pulled it yet. Assign the real model through POST /router/models.
    "reasoning": "qwen2.5-coder:0.5b",
}

# Models assumed tool-capable when the registry lists none. Kept
# conservative: routing a tools request to a model without tool support
# fails the whole agent loop (LiteLLM "does not support tools").
DEFAULT_TOOL_CAPABLE: List[str] = ["qwen2.5-coder:0.5b"]

_lock = threading.Lock()


def _read_registry() -> Dict[str, Any]:
    """Read the raw registry JSON, or defaults on any error."""
    with _lock:
        path = Path(config.ROUTER_REGISTRY)
        if not path.exists():
            return {"routes": dict(DEFAULT_REGISTRY), "tool_capable": list(DEFAULT_TOOL_CAPABLE)}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("registry root is not an object")
            return data
        except (json.JSONDecodeError, ValueError, OSError) as e:
            logger.error("Could not read registry %s: %s; using defaults", path, e)
            return {"routes": dict(DEFAULT_REGISTRY), "tool_capable": list(DEFAULT_TOOL_CAPABLE)}


def load_routes() -> Dict[str, str]:
    """Load the route table from disk, falling back to defaults."""
    data = _read_registry()
    routes = data.get("routes", {})
    if not isinstance(routes, dict):
        return dict(DEFAULT_REGISTRY)
    return {k: v for k, v in routes.items() if k in VALID_CATEGORIES}


def load_tool_capable() -> List[str]:
    """Models that support OpenAI-style tool calling."""
    models = _read_registry().get("tool_capable", DEFAULT_TOOL_CAPABLE)
    if not isinstance(models, list):
        return list(DEFAULT_TOOL_CAPABLE)
    return [m for m in models if isinstance(m, str)]


def save_routes(routes: Dict[str, str]) -> None:
    """Persist the route table to disk."""
    with _lock:
        path = Path(config.ROUTER_REGISTRY)
        # Preserve keys other than "routes" (e.g. "tool_capable") so a
        # category update never silently drops capability metadata.
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        except (json.JSONDecodeError, OSError):
            existing = {}
        existing["routes"] = routes
        path.write_text(
            json.dumps(existing, indent=2) + "\n", encoding="utf-8"
        )
        logger.info("Registry updated: %s", routes)


def get_model(category: str) -> Optional[str]:
    """Model registered for a category, if any."""
    return load_routes().get(category)


def set_model(category: str, model: str) -> None:
    """Register a model for a category and persist it."""
    if category not in VALID_CATEGORIES:
        raise ValueError(
            f"Unknown category '{category}'. Valid: {sorted(VALID_CATEGORIES)}"
        )
    routes = load_routes()
    routes[category] = model
    save_routes(routes)


def set_tool_capability(model: str, capable: bool) -> None:
    """Add or remove a model from the tool-capable list and persist it."""
    with _lock:
        path = Path(config.ROUTER_REGISTRY)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (json.JSONDecodeError, OSError):
            data = {}
        models = [m for m in data.get("tool_capable", []) if isinstance(m, str)]
        if capable and model not in models:
            models.append(model)
        if not capable and model in models:
            models.remove(model)
        data["tool_capable"] = models
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        logger.info("Tool capability for %s set to %s", model, capable)


def is_registered_model(model: str) -> bool:
    """True if the name matches a registered model exactly.

    An explicit model name from the client is honoured as a passthrough
    override instead of being re-routed.
    """
    return model in set(load_routes().values())


def categories_for_model(model: str) -> List[str]:
    """Categories a model is currently registered for."""
    return [c for c, m in load_routes().items() if m == model]
