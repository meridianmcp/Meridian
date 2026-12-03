"""The Codex plugin that carries the Meridian goal skill: the marketplace lists it, the manifest is valid,
and its SKILL.md is byte-identical to the canonical copy the repo uses for Claude Code."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "codex-plugin" / "meridian-goal"
MARKETPLACE = ROOT / ".agents" / "plugins" / "marketplace.json"
CANONICAL = ROOT / ".claude" / "skills" / "goal" / "SKILL.md"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_marketplace_lists_the_goal_plugin_at_a_real_folder() -> None:
    market = json.loads(MARKETPLACE.read_text(encoding="utf-8"))
    entry = next(plugin for plugin in market["plugins"] if plugin["name"] == "meridian-goal")
    assert entry["source"]["path"] == "./codex-plugin/meridian-goal"
    assert (ROOT / entry["source"]["path"]).is_dir()


def test_plugin_manifest_has_its_name_and_a_version() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "meridian-goal"
    assert manifest["version"]


def test_plugin_skill_is_byte_identical_to_the_canonical_goal_skill() -> None:
    # A drift guard: change the canonical SKILL.md and this fails until the plugin copy is updated too.
    assert _sha(PLUGIN / "skills" / "goal" / "SKILL.md") == _sha(CANONICAL)
