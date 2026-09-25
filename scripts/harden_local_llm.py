"""
Harden the local LLM configuration for an air-gapped workbench.

Usage:
    python scripts/harden_local_llm.py            # report drift; exit 1 if any
    python scripts/harden_local_llm.py --dry-run  # same, explicit
    python scripts/harden_local_llm.py --apply    # fix it

WHY THIS EXISTS
    opal's default LLM config is not local-only out of the box, in three
    independent ways, and each one has caused a real visible defect:

    1. CLOUD PROFILES. A profile with no `base_url` has its provider resolve
       to the vendor's cloud API. This box carried `gpt-5.6-sol`, unused but
       listed - and the agent, asked "which model are you?", answered with
       that name, because the `switch_llm` tool description enumerates every
       saved profile and that list sits in the prompt on every call.

    2. `enable_switch_llm_tool`. While true, the tool description above is
       injected into every request, which is what put the profile list in
       front of the model in the first place.

    3. CLOUD-ONLY INFERENCE FIELDS in the settings `llm` block
       (`reasoning_effort`, `extended_thinking_budget`,
       `prompt_cache_retention`, `enable_encrypted_reasoning`). These are
       OpenAI/OpenRouter parameters. Sent at a local model they are at best
       inert and at worst consume the whole context budget on thinking - an
       `extended_thinking_budget` of 200000 against a 4096-token context is
       how a reply comes back empty.

    `~/.openhands/` is machine state: nothing in either repository writes it,
    so these settings survive a pull but not a wipe, and they are invisible to
    code review. This script is the durable, reviewable form of that config.

SAFETY
    Reads and reports by default; writes only with --apply. Every write is
    announced before it happens, and the settings file is edited in place
    with a `.bak` copy beside it - not atomically replaced, so a partial
    write cannot lose the original.

    --profile-dir and --settings exist so the script is testable against temp
    directories; the defaults are the real user config.
"""

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

DEFAULT_PROFILE_DIR = Path.home() / ".openhands" / "profiles"
DEFAULT_SETTINGS = Path.home() / ".openhands" / "settings.json"

# A base_url on one of these never leaves the box. Anything else - including
# an absent base_url, where litellm resolves the provider to its vendor's
# cloud endpoint - is a dial off the machine.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# Cloud-only inference parameters, and the value each is reset to. Scalars go
# to None ("not set"); the boolean goes to False rather than None because the
# schema declares it a bool, not an optional.
CLOUD_LLM_FIELDS: Dict[str, Any] = {
    "reasoning_effort": None,
    "reasoning_summary": None,
    "prompt_cache_retention": None,
    "extended_thinking_budget": None,
    "enable_encrypted_reasoning": False,
}


def classify_profile(data: Dict[str, Any]) -> Tuple[bool, str]:
    """Is this profile local-only? Returns ``(is_local, why)``."""
    base_url = (data.get("base_url") or "").strip()
    if not base_url:
        return False, "no base_url â€” the provider resolves to its vendor's cloud API"
    host = urlparse(base_url).hostname or ""
    if host in LOCAL_HOSTS:
        return True, f"loopback ({host})"
    return False, f"non-loopback base_url host {host!r}"


def find_cloud_profiles(profile_dir: Path) -> List[Tuple[Path, str]]:
    """Every profile in ``profile_dir`` that is not local-only."""
    found: List[Tuple[Path, str]] = []
    if not profile_dir.is_dir():
        return found
    for path in sorted(profile_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # An unreadable profile is drift too: it is still offered to the
            # model in the switch list, and nobody has seen what is in it.
            found.append((path, f"unreadable ({type(exc).__name__})"))
            continue
        is_local, why = classify_profile(data)
        if not is_local:
            found.append((path, why))
    return found


def find_settings_drift(settings_path: Path) -> List[str]:
    """Human-readable list of what in the settings file is not local-only."""
    drift: List[str] = []
    if not settings_path.is_file():
        return drift
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"unreadable settings.json ({type(exc).__name__})"]

    if data.get("agent_settings", {}).get("enable_switch_llm_tool") is not False:
        drift.append(
            "agent_settings.enable_switch_llm_tool is not false â€” the switch_llm "
            "tool description lists every saved profile into every prompt"
        )

    llm = data.get("agent_settings", {}).get("llm", {})
    for field, clean in CLOUD_LLM_FIELDS.items():
        if field in llm and llm[field] != clean:
            drift.append(
                f"agent_settings.llm.{field} = {llm[field]!r} (cloud-only; "
                f"should be {clean!r})"
            )
    return drift


def apply_hardening(profile_dir: Path, settings_path: Path) -> List[str]:
    """Fix the drift. Returns the actions taken."""
    actions: List[str] = []

    for path, why in find_cloud_profiles(profile_dir):
        if why.startswith("unreadable"):
            continue  # report only; never delete a file we could not parse
        path.unlink()
        actions.append(f"deleted profile {path.name} ({why})")

    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return actions

        changed = False
        agent_settings = data.setdefault("agent_settings", {})
        if agent_settings.get("enable_switch_llm_tool") is not False:
            agent_settings["enable_switch_llm_tool"] = False
            actions.append("set agent_settings.enable_switch_llm_tool = false")
            changed = True

        llm = agent_settings.setdefault("llm", {})
        for field, clean in CLOUD_LLM_FIELDS.items():
            if field in llm and llm[field] != clean:
                actions.append(f"set agent_settings.llm.{field} = {clean!r}")
                llm[field] = clean
                changed = True

        if changed:
            backup = settings_path.with_suffix(settings_path.suffix + ".bak")
            shutil.copy2(settings_path, backup)
            settings_path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            actions.append(f"backed up the original to {backup.name}")

    return actions


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report or fix non-local LLM configuration.",
    )
    parser.add_argument(
        "--profile-dir", type=Path, default=DEFAULT_PROFILE_DIR,
        help=f"LLM profiles directory (default: {DEFAULT_PROFILE_DIR})",
    )
    parser.add_argument(
        "--settings", type=Path, default=DEFAULT_SETTINGS,
        help=f"settings.json (default: {DEFAULT_SETTINGS})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="fix the drift")
    mode.add_argument(
        "--dry-run", action="store_true",
        help="report only (the default; accepted for symmetry with migrate.py)",
    )
    args = parser.parse_args(argv)

    cloud = find_cloud_profiles(args.profile_dir)
    drift = find_settings_drift(args.settings)

    if not cloud and not drift:
        print("local-only LLM configuration: OK")
        return 0

    print("NON-LOCAL LLM CONFIGURATION FOUND\n")
    print(f"Profiles directory: {args.profile_dir}")
    for path, why in cloud:
        print(f"  - {path.name}: {why}")
    if drift:
        print(f"\nSettings: {args.settings}")
        for item in drift:
            print(f"  - {item}")

    if not args.apply:
        print("\nNothing was changed. Re-run with --apply to fix.")
        return 1

    print("\nApplying:")
    for action in apply_hardening(args.profile_dir, args.settings):
        print(f"  - {action}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
