"""Plugin layout checks mirroring Grok Build's manifest and marketplace rules
(xai-org/grok-build: plugins/manifest.rs, plugin-marketplace/src/index.rs)."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "integrations" / "grok-build"
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), path
    head = text.split("---\n", 2)[1]
    return dict(line.split(": ", 1) for line in head.strip().splitlines())


def test_manifest_name_and_convention_components():
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert NAME.fullmatch(manifest["name"])
    servers = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers["crawl-for-agent"]["command"] == "research-crawler-mcp"
    skills = list((PLUGIN / "skills").glob("*/SKILL.md"))
    assert skills and all(frontmatter(s)["name"] == s.parent.name for s in skills)
    assert all(len(frontmatter(s)["description"]) <= 1024 for s in skills)
    assert frontmatter(PLUGIN / "commands" / "pulse.md")["description"]


def test_marketplace_indexes_point_at_the_plugin():
    for folder in (".grok-plugin", ".claude-plugin"):
        index = json.loads((ROOT / folder / "marketplace.json").read_text(encoding="utf-8"))
        assert index["owner"]["name"] and NAME.fullmatch(index["name"])
        (entry,) = index["plugins"]
        target = (ROOT / entry["source"]).resolve()
        assert target == PLUGIN.resolve() and ROOT.resolve() in target.parents
        assert entry["name"] == json.loads((target / "plugin.json").read_text(encoding="utf-8"))["name"]


def test_mcp_console_script_is_declared():
    assert 'research-crawler-mcp = "research_crawler.mcp_server:main"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
