"""
Tests for scripts/harden_local_llm.py.

The script's job is to make the local-only LLM configuration durable and
reviewable, because ~/.openhands/ is machine state that no repository writes.
These tests pin the two rules that decide what "local-only" means - the
base_url check and the cloud-only field list - against temp directories, so
the real user config is never touched.
"""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "harden_local_llm.py"
_spec = importlib.util.spec_from_file_location("harden_local_llm", SCRIPT)
harden = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harden)


def write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def profile_dir(tmp_path):
    d = tmp_path / "profiles"
    d.mkdir()
    return d


@pytest.fixture
def settings_path(tmp_path):
    return tmp_path / "settings.json"


class TestClassifyProfile:
    def test_loopback_profile_is_local(self):
        local, why = harden.classify_profile(
            {"base_url": "http://127.0.0.1:8060/v1"}
        )
        assert local is True
        assert "loopback" in why

    def test_localhost_profile_is_local(self):
        local, _ = harden.classify_profile({"base_url": "http://localhost:11434/v1"})
        assert local is True

    def test_missing_base_url_is_cloud(self):
        """The gpt-5.6-sol case: no base_url means the provider resolves to
        its vendor's cloud API."""
        local, why = harden.classify_profile({"model": "openai/gpt-5.6-sol"})
        assert local is False
        assert "no base_url" in why

    def test_remote_host_is_cloud(self):
        local, why = harden.classify_profile(
            {"base_url": "https://api.openai.com/v1"}
        )
        assert local is False
        assert "non-loopback" in why

    def test_blank_base_url_is_cloud(self):
        local, _ = harden.classify_profile({"base_url": "   "})
        assert local is False


class TestFindCloudProfiles:
    def test_reports_only_non_local_profiles(self, profile_dir):
        write_json(profile_dir / "agni-local.json", {"base_url": "http://127.0.0.1:8060/v1"})
        write_json(profile_dir / "coder.json", {"base_url": "http://localhost:8060/v1"})
        write_json(profile_dir / "gpt-5.6-sol.json", {"model": "openai/gpt-5.6-sol"})

        names = [p.name for p, _ in harden.find_cloud_profiles(profile_dir)]
        assert names == ["gpt-5.6-sol.json"]

    def test_unreadable_profile_is_reported_not_skipped(self, profile_dir):
        (profile_dir / "broken.json").write_text("{not json", encoding="utf-8")
        found = harden.find_cloud_profiles(profile_dir)
        assert len(found) == 1
        assert "unreadable" in found[0][1]

    def test_missing_directory_is_not_an_error(self, tmp_path):
        assert harden.find_cloud_profiles(tmp_path / "nope") == []


class TestFindSettingsDrift:
    def test_clean_settings_report_nothing(self, settings_path):
        write_json(
            settings_path,
            {
                "agent_settings": {
                    "enable_switch_llm_tool": False,
                    "llm": {
                        "reasoning_effort": None,
                        "extended_thinking_budget": None,
                        "prompt_cache_retention": None,
                        "enable_encrypted_reasoning": False,
                    },
                }
            },
        )
        assert harden.find_settings_drift(settings_path) == []

    def test_switch_llm_enabled_is_drift(self, settings_path):
        write_json(settings_path, {"agent_settings": {"enable_switch_llm_tool": True}})
        drift = harden.find_settings_drift(settings_path)
        assert any("enable_switch_llm_tool" in d for d in drift)

    def test_cloud_inference_fields_are_drift(self, settings_path):
        write_json(
            settings_path,
            {
                "agent_settings": {
                    "enable_switch_llm_tool": False,
                    "llm": {
                        "reasoning_effort": "high",
                        "extended_thinking_budget": 200000,
                    },
                }
            },
        )
        drift = harden.find_settings_drift(settings_path)
        assert any("reasoning_effort" in d for d in drift)
        assert any("extended_thinking_budget" in d for d in drift)

    def test_missing_settings_file_is_not_drift(self, tmp_path):
        assert harden.find_settings_drift(tmp_path / "absent.json") == []


class TestApplyHardening:
    def test_removes_cloud_profiles_and_cleans_settings(self, profile_dir, settings_path):
        write_json(profile_dir / "agni-local.json", {"base_url": "http://127.0.0.1:8060/v1"})
        write_json(profile_dir / "gpt-5.6-sol.json", {"model": "openai/gpt-5.6-sol"})
        write_json(
            settings_path,
            {
                "agent_settings": {
                    "enable_switch_llm_tool": True,
                    "llm": {"reasoning_effort": "high", "extended_thinking_budget": 200000},
                }
            },
        )

        actions = harden.apply_hardening(profile_dir, settings_path)

        assert not (profile_dir / "gpt-5.6-sol.json").exists()
        assert (profile_dir / "agni-local.json").exists()
        assert actions

        after = json.loads(settings_path.read_text(encoding="utf-8"))
        llm = after["agent_settings"]["llm"]
        assert after["agent_settings"]["enable_switch_llm_tool"] is False
        assert llm["reasoning_effort"] is None
        assert llm["extended_thinking_budget"] is None

    def test_backs_up_the_original_before_writing(self, profile_dir, settings_path):
        write_json(
            settings_path,
            {"agent_settings": {"enable_switch_llm_tool": True, "llm": {}}},
        )
        harden.apply_hardening(profile_dir, settings_path)

        backup = settings_path.with_suffix(settings_path.suffix + ".bak")
        assert backup.is_file()
        assert json.loads(backup.read_text("utf-8"))["agent_settings"][
            "enable_switch_llm_tool"
        ] is True

    def test_does_not_delete_an_unreadable_profile(self, profile_dir, settings_path):
        broken = profile_dir / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        harden.apply_hardening(profile_dir, settings_path)
        assert broken.exists()

    def test_idempotent(self, profile_dir, settings_path):
        write_json(profile_dir / "gpt-5.6-sol.json", {"model": "openai/gpt-5.6-sol"})
        write_json(settings_path, {"agent_settings": {"enable_switch_llm_tool": True}})

        harden.apply_hardening(profile_dir, settings_path)
        assert harden.apply_hardening(profile_dir, settings_path) == []
        assert harden.find_cloud_profiles(profile_dir) == []
        assert harden.find_settings_drift(settings_path) == []


class TestMainExitCodes:
    def test_clean_config_exits_zero(self, profile_dir, settings_path):
        write_json(profile_dir / "agni-local.json", {"base_url": "http://127.0.0.1:8060/v1"})
        write_json(settings_path, {"agent_settings": {"enable_switch_llm_tool": False}})
        assert harden.main(["--profile-dir", str(profile_dir), "--settings", str(settings_path)]) == 0

    def test_drift_without_apply_exits_nonzero_and_changes_nothing(
        self, profile_dir, settings_path
    ):
        cloud = write_json(profile_dir / "gpt-5.6-sol.json", {"model": "openai/gpt-5.6-sol"})
        write_json(settings_path, {"agent_settings": {"enable_switch_llm_tool": False}})

        assert harden.main(["--profile-dir", str(profile_dir), "--settings", str(settings_path)]) == 1
        assert cloud.exists(), "report mode must not modify anything"

    def test_apply_exits_zero_and_fixes(self, profile_dir, settings_path):
        write_json(profile_dir / "gpt-5.6-sol.json", {"model": "openai/gpt-5.6-sol"})
        write_json(settings_path, {"agent_settings": {"enable_switch_llm_tool": False}})

        assert harden.main(
            ["--profile-dir", str(profile_dir), "--settings", str(settings_path), "--apply"]
        ) == 0
        assert harden.find_cloud_profiles(profile_dir) == []

    def test_apply_and_dry_run_are_mutually_exclusive(self, profile_dir, settings_path):
        with pytest.raises(SystemExit):
            harden.main(["--apply", "--dry-run"])
