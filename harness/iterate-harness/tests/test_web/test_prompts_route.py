"""Prompt & context workbench HTTP route tests (design §17.3 P28).

Pins the console contract: read-only inventory projection shared with
``ih prompts``, section/template detail with 404 suggestions and 422 for blank
names, JSON/Markdown export with 422 for unknown formats, and the guarantee
that GET requests never create config/data/memory/``.iterate-harness`` dirs.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from iterate_harness.personalization import rules as personalization_rules
from iterate_harness.web.api import create_app


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config"
    data = tmp_path / "data"
    store = tmp_path / "local_rules"
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ITERATE_CONFIG_DIR", str(config))
    monkeypatch.setenv("ITERATE_DATA_DIR", str(data))
    monkeypatch.delenv("CLAUDE_CODE_COORDINATOR_MODE", raising=False)
    monkeypatch.setattr(personalization_rules, "_RULES_DIR", store)
    monkeypatch.setattr(personalization_rules, "_RULES_FILE", store / "rules.md")
    monkeypatch.setattr(personalization_rules, "_FACTS_FILE", store / "facts.json")
    return SimpleNamespace(
        home=home, config=config, data=data, store=store, project=project
    )


def _without_generated(text: str) -> str:
    return re.sub(r"^- Generated: .*$", "- Generated: <ts>", text, flags=re.M)


def test_prompts_inventory_route_is_read_only_and_projects_sections(
    client: TestClient, isolated: SimpleNamespace
) -> None:
    response = client.get(
        "/api/v1/prompts", params={"project_root": str(isolated.project)}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["project_root"] == str(isolated.project.resolve())
    assert payload["generated_at"].endswith("+00:00")
    assert payload["latest_user_prompt"] == ""
    assert [row["name"] for row in payload["sections"]] == [
        "system",
        "reasoning_settings",
        "skills",
        "delegation",
        "memory",
    ]
    assert payload["summary"]["section_count"] == 5
    assert payload["summary"]["template_count"] == 3
    assert payload["summary"]["severity"] == "warning"
    assert [item["kind"] for item in payload["issues"]] == [
        "iterate_md_missing"
    ]
    assert payload["issues"][0]["remedy"]
    assert payload["commands"]["show"] == "ih prompts show system"
    assert all("dry_run_suffix" in t for t in payload["templates"])
    assert not isolated.config.exists()
    assert not isolated.data.exists()
    assert not (isolated.project / ".iterate-harness").exists()


def test_prompts_inventory_accepts_prompt_and_root(
    client: TestClient,
    isolated: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unpinned server falls back to its launch project when project_root is omitted.
    monkeypatch.setattr(
        "iterate_harness.web.roots.root_is_allowed", lambda root: True
    )
    response = client.get(
        "/api/v1/prompts",
        params={"project_root": str(isolated.project), "prompt": "  fix tests  "},
    )
    assert response.status_code == 200
    assert response.json()["latest_user_prompt"] == "fix tests"

    missing = client.get(
        "/api/v1/prompts",
        params={"project_root": str(isolated.project / "nope")},
    )
    assert missing.status_code == 404


def test_prompt_detail_section_template_and_absent_catalog(
    client: TestClient, isolated: SimpleNamespace
) -> None:
    root = str(isolated.project)
    section = client.get(
        "/api/v1/prompts/detail", params={"name": "system", "project_root": root}
    )
    assert section.status_code == 200
    body = section.json()
    assert body["kind"] == "section"
    assert body["name"] == "system"
    assert body["present"] is True
    assert body["note"] == ""
    assert "IterateHarness" in body["section"]["text"]
    assert body["section"]["meta"]["custom_prompt"] is False
    assert body["template"] is None
    assert body["commands"]["show"] == "ih prompts show system"

    template = client.get(
        "/api/v1/prompts/detail",
        params={"name": "strict", "project_root": root},
    )
    assert template.status_code == 200
    tbody = template.json()
    assert tbody["kind"] == "template"
    assert tbody["present"] is True
    assert tbody["section"] is None
    assert tbody["template"]["name"] == "strict"
    assert tbody["template"]["dry_run_suffix"]

    absent = client.get(
        "/api/v1/prompts/detail",
        params={"name": "issue_context", "project_root": root},
    )
    assert absent.status_code == 200
    abody = absent.json()
    assert abody["kind"] == "section"
    assert abody["present"] is False
    assert abody["section"]["index"] == -1
    assert abody["note"]
    assert not (isolated.project / ".iterate-harness").exists()


def test_prompt_detail_unknown_and_blank_names(
    client: TestClient, isolated: SimpleNamespace
) -> None:
    root = str(isolated.project)
    unknown = client.get(
        "/api/v1/prompts/detail", params={"name": "sytem", "project_root": root}
    )
    assert unknown.status_code == 404
    detail = unknown.json()["detail"]
    assert "sytem" in detail
    assert "system" in detail
    assert "您是否想找" in detail

    far = client.get(
        "/api/v1/prompts/detail",
        params={"name": "zzzzzzzzzz", "project_root": root},
    )
    assert far.status_code == 404
    assert "ih prompts list" in far.json()["detail"]

    blank = client.get(
        "/api/v1/prompts/detail", params={"name": "   ", "project_root": root}
    )
    assert blank.status_code == 422
    assert blank.json()["detail"] == "prompt name must not be blank"

    missing = client.get("/api/v1/prompts/detail", params={"project_root": root})
    assert missing.status_code == 422


def test_prompt_export_json_markdown_and_invalid_format(
    client: TestClient, isolated: SimpleNamespace
) -> None:
    root = str(isolated.project)
    default = client.get("/api/v1/prompts/export", params={"project_root": root})
    assert default.status_code == 200
    assert default.headers["content-type"].startswith("application/json")
    assert (
        'filename="prompt-context.json"' in default.headers["content-disposition"]
    )
    payload = default.json()
    assert payload["summary"]["section_count"] == 5
    assert [row["name"] for row in payload["sections"]][0] == "system"

    markdown = client.get(
        "/api/v1/prompts/export",
        params={"format": "markdown", "project_root": root},
    )
    assert markdown.status_code == 200
    assert markdown.headers["content-type"].startswith("text/markdown")
    assert (
        'filename="prompt-context.md"' in markdown.headers["content-disposition"]
    )
    assert markdown.text.startswith("# Prompt & Context Report")
    assert "## Sections" in markdown.text
    assert "## Templates" in markdown.text
    assert "iterate_md_missing" in markdown.text

    alias = client.get(
        "/api/v1/prompts/export",
        params={"format": " MD ", "project_root": root},
    )
    assert alias.status_code == 200
    # Each export stamps its own Generated timestamp; everything else matches.
    assert _without_generated(alias.text) == _without_generated(markdown.text)

    bad = client.get(
        "/api/v1/prompts/export",
        params={"format": "yaml", "project_root": root},
    )
    assert bad.status_code == 422
    assert "json|markdown" in bad.json()["detail"]
    assert not isolated.config.exists()
    assert not isolated.data.exists()


def test_prompts_routes_report_issue_metadata_and_coordinator_mode(
    client: TestClient,
    isolated: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated.project / "CLAUDE.md").write_text(
        "x" * 12001, encoding="utf-8"
    )
    response = client.get(
        "/api/v1/prompts", params={"project_root": str(isolated.project)}
    )
    assert response.status_code == 200
    payload = response.json()
    kinds = {item["kind"]: item for item in payload["issues"]}
    assert "instruction_truncated" in kinds
    assert kinds["instruction_truncated"]["severity"] == "warning"
    claude = next(s for s in payload["sections"] if s["name"] == "claude_md")
    assert claude["truncated"] is True

    monkeypatch.setenv("CLAUDE_CODE_COORDINATOR_MODE", "1")
    coord = client.get(
        "/api/v1/prompts", params={"project_root": str(isolated.project)}
    )
    assert coord.status_code == 200
    cpayload = coord.json()
    assert cpayload["summary"]["coordinator_mode"] is True
    names = [s["name"] for s in cpayload["sections"]]
    assert "skills" not in names and "delegation" not in names
    assert any(i["kind"] == "coordinator_mode" for i in cpayload["issues"])

    detail = client.get(
        "/api/v1/prompts/detail",
        params={"name": "skills", "project_root": str(isolated.project)},
    )
    assert detail.status_code == 200
    assert detail.json()["present"] is False
