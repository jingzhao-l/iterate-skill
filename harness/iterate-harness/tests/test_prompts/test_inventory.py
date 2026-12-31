"""Prompt & context workbench inventory tests (design §17.3 P28).

Pins the read-only contract shared by ``ih prompts`` and
``GET /api/v1/prompts``: exact section projection from the runtime builder,
diagnostics with copyable remedies for every broken/oversize source, detail
lookup (sections take precedence over kickoff templates), suggestions, export
renderers and the doctor check that consumes the same inventory.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from iterate_harness.config.settings import MemorySettings, Settings
from iterate_harness import doctor as doctor_module
from iterate_harness.doctor import OK, WARN, run_doctor
from iterate_harness.memory.inject import DEFAULT_MAX_ENTRY_CHARS
from iterate_harness.memory.paths import project_memory_dir
from iterate_harness.personalization import rules as personalization_rules
from iterate_harness.prompts import inventory as inventory_module
from iterate_harness.prompts.context import (
    INSTRUCTION_FILE_MAX_CHARS,
    ITERATE_MD_MAX_CHARS,
)
from iterate_harness.prompts.inventory import (
    SECTION_CATALOG,
    build_prompt_detail,
    build_prompt_inventory,
    list_prompt_templates,
    prompts_to_markdown,
    render_prompt_detail,
    render_prompts_inventory,
    suggest_prompt_names,
)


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


def _write_settings(config: Path, payload: dict[str, object]) -> None:
    config.mkdir(parents=True, exist_ok=True)
    (config / "settings.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def test_empty_project_inventory_is_readonly_and_structured(
    isolated: SimpleNamespace,
) -> None:
    inventory = build_prompt_inventory(isolated.project)

    assert inventory["project_root"] == str(isolated.project.resolve())
    assert inventory["generated_at"].endswith("+00:00")
    assert [row["name"] for row in inventory["sections"]] == [
        "system",
        "reasoning_settings",
        "skills",
        "delegation",
        "memory",
    ]
    assert [row["index"] for row in inventory["sections"]] == [0, 1, 2, 3, 4]
    for row in inventory["sections"]:
        assert row["chars"] >= len(row["preview"]) > 0
        assert row["lines"] >= 1
        assert row["truncated"] is False
        assert row["title"] and row["kind"] and row["source"]
    assert len(inventory["templates"]) == 3
    kinds = [(item["kind"], item["severity"]) for item in inventory["issues"]]
    assert kinds == [("iterate_md_missing", "warning")]
    issue = inventory["issues"][0]
    assert issue["section"] == "prompts"
    assert "ih iterate onboard" in issue["remedy"]
    assert issue["target"] == "ITERATE.md"
    summary = inventory["summary"]
    assert summary["section_count"] == 5
    assert summary["total_chars"] == sum(
        row["chars"] for row in inventory["sections"]
    )
    assert summary["truncated_section_count"] == 0
    assert summary["template_count"] == 3
    assert summary["issue_count"] == 1
    assert summary["warning_count"] == 1
    assert summary["error_count"] == 0
    assert summary["info_count"] == 0
    assert summary["severity"] == "warning"
    assert summary["coordinator_mode"] is False
    assert summary["fast_mode"] is False
    assert summary["memory_enabled"] is True
    assert summary["custom_system_prompt"] is False
    assert inventory["commands"] == {
        "overview": "ih prompts",
        "list": "ih prompts list",
        "templates": "ih prompts templates",
        "show": "ih prompts show system",
        "validate": "ih prompts validate --strict",
        "export": "ih prompts export --format markdown",
    }
    # Read-only: looking must never create config/data/memory/.iterate-harness.
    assert not isolated.config.exists()
    assert not isolated.data.exists()
    assert not isolated.store.exists()
    assert not (isolated.project / ".iterate-harness").exists()


def test_section_preview_truncation_respects_limit(
    isolated: SimpleNamespace,
) -> None:
    inventory = build_prompt_inventory(
        isolated.project, max_preview_chars=40
    )
    for row in inventory["sections"]:
        assert len(row["preview"]) <= 40
        assert row["chars"] >= len(row["preview"])
    system = inventory["sections"][0]
    assert len(system["preview"]) == 40
    assert system["chars"] > 40


def test_blank_custom_prompt_and_fast_mode_diagnostics(
    isolated: SimpleNamespace,
) -> None:
    _write_settings(
        isolated.config, {"system_prompt": "   ", "fast_mode": True}
    )
    inventory = build_prompt_inventory(isolated.project)
    kinds = {item["kind"]: item for item in inventory["issues"]}
    assert "custom_system_prompt_blank" in kinds
    assert kinds["custom_system_prompt_blank"]["severity"] == "warning"
    assert "ih config" in kinds["custom_system_prompt_blank"]["remedy"]
    assert kinds["fast_mode"]["severity"] == "info"
    assert "fast_mode" in kinds["fast_mode"]["target"]
    names = [row["name"] for row in inventory["sections"]]
    assert names[:2] == ["system", "fast_mode"]
    summary = inventory["summary"]
    assert summary["fast_mode"] is True
    assert summary["custom_system_prompt"] is True
    assert summary["info_count"] == 1
    assert summary["warning_count"] == 2
    assert summary["severity"] == "warning"
    assert all(item["remedy"] for item in inventory["issues"])
    # The system section is now sourced from settings.system_prompt.
    assert inventory["sections"][0]["source"] == "settings.system_prompt"


def test_coordinator_mode_suppresses_skills_and_delegation(
    isolated: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_COORDINATOR_MODE", "1")
    inventory = build_prompt_inventory(isolated.project)
    names = [row["name"] for row in inventory["sections"]]
    assert names[0] == "system"
    assert "skills" not in names
    assert "delegation" not in names
    system = inventory["sections"][0]
    assert system["kind"] == "coordinator"
    assert system["title"] == "Coordinator System Prompt"
    kinds = {item["kind"]: item for item in inventory["issues"]}
    assert kinds["coordinator_mode"]["severity"] == "info"
    assert "CLAUDE_CODE_COORDINATOR_MODE" in kinds["coordinator_mode"]["target"]
    assert inventory["summary"]["coordinator_mode"] is True

    detail = build_prompt_detail("skills", isolated.project)
    assert detail is not None
    assert detail["kind"] == "section"
    assert detail["present"] is False
    assert "未被注入" in detail["note"]
    assert detail["section"]["name"] == "skills"
    assert detail["section"]["kind"] == "skills"
    assert detail["section"]["text"] == ""

    system_detail = build_prompt_detail("system", isolated.project)
    assert system_detail is not None
    assert system_detail["present"] is True
    assert system_detail["section"]["meta"]["coordinator_mode"] is True
    assert [item["kind"] for item in system_detail["issues"]] == [
        "coordinator_mode"
    ]


def test_iterate_md_missing_empty_and_truncated(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    md = project / "ITERATE.md"

    missing = build_prompt_inventory(project)
    assert [i["kind"] for i in missing["issues"]] == ["iterate_md_missing"]
    assert "iterate_md" not in [row["name"] for row in missing["sections"]]

    md.write_text("   \n\n", encoding="utf-8")
    empty = build_prompt_inventory(project)
    kinds = [i["kind"] for i in empty["issues"]]
    assert "iterate_md_empty" in kinds
    assert "iterate_md_missing" not in kinds
    assert "ih iterate refresh" in next(
        i["remedy"] for i in empty["issues"] if i["kind"] == "iterate_md_empty"
    )

    md.write_text("x" * (ITERATE_MD_MAX_CHARS + 50), encoding="utf-8")
    over = build_prompt_inventory(project)
    row = next(r for r in over["sections"] if r["name"] == "iterate_md")
    assert row["truncated"] is True
    issue = next(i for i in over["issues"] if i["kind"] == "iterate_md_truncated")
    assert str(ITERATE_MD_MAX_CHARS) in issue["detail"]
    detail = build_prompt_detail("iterate_md", project)
    assert detail is not None
    assert detail["present"] is True
    assert detail["section"]["truncated"] is True
    assert detail["section"]["meta"]["truncated"] is True
    assert detail["section"]["meta"]["source_chars"] == ITERATE_MD_MAX_CHARS + 50
    assert [i["kind"] for i in detail["issues"]] == ["iterate_md_truncated"]


def test_iterate_md_drift_and_drift_error(
    isolated: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = isolated.project
    (project / "ITERATE.md").write_text("# Project\n\nMap\n", encoding="utf-8")

    monkeypatch.setattr(
        inventory_module,
        "check_onboarding_drift",
        lambda cwd: SimpleNamespace(has_drift=True, summary=lambda: "2 files changed"),
    )
    drift = build_prompt_inventory(project)
    issue = next(i for i in drift["issues"] if i["kind"] == "iterate_md_drift")
    assert "2 files changed" in issue["detail"]
    assert "ih iterate refresh" in issue["remedy"]

    def _boom(cwd: Path) -> None:
        raise RuntimeError("bad config")

    monkeypatch.setattr(inventory_module, "check_onboarding_drift", _boom)
    errored = build_prompt_inventory(project)
    issue = next(
        i for i in errored["issues"] if i["kind"] == "iterate_md_drift_error"
    )
    assert "bad config" in issue["detail"]
    assert "iterate.config.yaml" in issue["remedy"]


def test_instruction_file_truncation_and_symlink(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    (project / "CLAUDE.md").write_text(
        "a" * (INSTRUCTION_FILE_MAX_CHARS + 1), encoding="utf-8"
    )
    inventory = build_prompt_inventory(project)
    row = next(r for r in inventory["sections"] if r["name"] == "claude_md")
    assert row["truncated"] is True
    issue = next(
        i for i in inventory["issues"] if i["kind"] == "instruction_truncated"
    )
    assert str(INSTRUCTION_FILE_MAX_CHARS) in issue["detail"]
    detail = build_prompt_detail("claude_md", project)
    assert detail is not None
    assert detail["section"]["meta"]["truncated"] is True
    assert [i["kind"] for i in detail["issues"]] == ["instruction_truncated"]

    (project / "CLAUDE.md").unlink()
    target = isolated.home / "real_claude.md"
    target.write_text("# Real instructions\n", encoding="utf-8")
    (project / "CLAUDE.md").symlink_to(target)
    linked = build_prompt_inventory(project)
    issue = next(
        i for i in linked["issues"] if i["kind"] == "instruction_symlink"
    )
    assert issue["target"].endswith("CLAUDE.md")
    assert "claude_md" not in [row["name"] for row in linked["sections"]]


def test_issue_and_pr_context_diagnostics(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    ctx_dir = project / ".iterate-harness"
    ctx_dir.mkdir()
    (ctx_dir / "issue.md").write_text("i" * 12001, encoding="utf-8")
    target = isolated.home / "comments.md"
    target.write_text("looks good\n", encoding="utf-8")
    (ctx_dir / "pr_comments.md").symlink_to(target)

    inventory = build_prompt_inventory(project)
    row = next(r for r in inventory["sections"] if r["name"] == "issue_context")
    assert row["truncated"] is True
    kinds = {i["kind"]: i for i in inventory["issues"]}
    assert "issue_context_truncated" in kinds
    assert kinds["issue_context_truncated"]["target"].endswith("issue.md")
    assert "pr_comments_symlink" in kinds
    assert "pr_comments" not in [
        r["name"] for r in inventory["sections"]
    ]
    # The symlink target must not be read into the prompt.
    pr_detail = build_prompt_detail("pr_comments", project)
    assert pr_detail is not None
    assert pr_detail["present"] is False
    assert [i["kind"] for i in pr_detail["issues"]] == ["pr_comments_symlink"]


def test_corrupt_local_rules_and_facts_diagnostics(
    isolated: SimpleNamespace,
) -> None:
    store = isolated.store
    store.mkdir()
    (store / "rules.md").mkdir()  # non-regular rules path
    (store / "facts.json").write_text("{not json", encoding="utf-8")

    inventory = build_prompt_inventory(isolated.project)
    kinds = {i["kind"]: i for i in inventory["issues"]}
    assert "local_rules_not_regular" in kinds
    assert "ih personalization list --rules" in kinds[
        "local_rules_not_regular"
    ]["remedy"]
    assert "facts_invalid" in kinds
    assert "corrupt facts JSON" in kinds["facts_invalid"]["detail"]
    assert "ih personalization clear --yes" in kinds["facts_invalid"]["remedy"]
    assert "local_rules" not in [
        row["name"] for row in inventory["sections"]
    ]
    local_detail = build_prompt_detail("local_rules", isolated.project)
    assert local_detail is not None
    assert local_detail["present"] is False
    assert [i["kind"] for i in local_detail["issues"]] == [
        "local_rules_not_regular",
        "facts_invalid",
    ]


def test_memory_diagnostics_and_disabled_setting(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    memory_dir = project_memory_dir(project)
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text(
        "\n".join(f"- item {index}" for index in range(6)), encoding="utf-8"
    )
    (memory_dir / "large_note.md").write_text(
        "n" * (DEFAULT_MAX_ENTRY_CHARS + 10), encoding="utf-8"
    )

    settings = Settings(memory=MemorySettings(max_entrypoint_lines=3))
    inventory = build_prompt_inventory(project, settings=settings)
    kinds = {i["kind"]: i for i in inventory["issues"]}
    assert "memory_entrypoint_truncated" in kinds
    assert "3 行上限" in kinds["memory_entrypoint_truncated"]["detail"]
    assert "memory_file_truncated" in kinds
    assert kinds["memory_file_truncated"]["target"] == "large_note.md"
    row = next(r for r in inventory["sections"] if r["name"] == "memory")
    assert row["truncated"] is True
    detail = build_prompt_detail("memory", project, settings=settings)
    assert detail is not None
    assert [i["kind"] for i in detail["issues"]][:2] == [
        "memory_entrypoint_truncated",
        "memory_file_truncated",
    ]

    disabled = Settings(memory=MemorySettings(enabled=False))
    quiet = build_prompt_inventory(project, settings=disabled)
    assert "memory" not in [r["name"] for r in quiet["sections"]]
    assert not any(
        i["kind"].startswith("memory_") for i in quiet["issues"]
    )
    assert quiet["summary"]["memory_enabled"] is False


def test_memory_entrypoint_symlink_and_relevant_section(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    memory_dir = project_memory_dir(project)
    memory_dir.mkdir(parents=True)
    target = isolated.home / "memory_target.md"
    target.write_text("- external\n", encoding="utf-8")
    (memory_dir / "MEMORY.md").symlink_to(target)

    inventory = build_prompt_inventory(project)
    kinds = {i["kind"]: i for i in inventory["issues"]}
    assert "memory_entrypoint_not_regular" in kinds
    assert "不是普通文件" in kinds["memory_entrypoint_not_regular"]["detail"]

    # Replace with a real index that points at a searchable note.
    (memory_dir / "MEMORY.md").unlink()
    (memory_dir / "MEMORY.md").write_text(
        "# Index\n- [Pytest tips](pytest_tips.md)\n", encoding="utf-8"
    )
    (memory_dir / "pytest_tips.md").write_text(
        "Pytest markers and fixtures workflow\n", encoding="utf-8"
    )
    relevant = build_prompt_inventory(
        project, latest_user_prompt="fix pytest fixtures"
    )
    assert relevant["latest_user_prompt"] == "fix pytest fixtures"
    row = next(
        r for r in relevant["sections"] if r["name"] == "memory_relevant"
    )
    assert row["kind"] == "memory"
    assert row["chars"] > 0
    detail = build_prompt_detail(
        "memory_relevant", project, latest_user_prompt="fix pytest fixtures"
    )
    assert detail is not None
    assert detail["present"] is True
    assert "Relevant Memories" in detail["section"]["text"]
    missing_relevance = build_prompt_detail("memory_relevant", project)
    assert missing_relevance is not None
    assert missing_relevance["present"] is False
    assert "--prompt" in missing_relevance["note"]


def test_detail_contract_templates_catalog_and_unknowns(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    system = build_prompt_detail("system", project)
    assert system is not None
    assert system["kind"] == "section"
    assert system["present"] is True
    assert system["note"] == ""
    assert "IterateHarness" in system["section"]["text"]
    assert system["section"]["meta"]["custom_prompt"] is False
    assert system["commands"]["show"] == "ih prompts show system"
    assert system["template"] is None

    strict = build_prompt_detail("strict", project)
    assert strict is not None
    assert strict["kind"] == "template"
    assert strict["present"] is True
    assert strict["section"] is None
    assert strict["template"]["name"] == "strict"
    assert strict["template"]["default"] is False
    assert strict["template"]["dry_run_suffix"]
    assert "ih iterate review --template" in strict["note"]

    # A known catalog section that is absent still returns metadata.
    absent = build_prompt_detail("issue_context", project)
    assert absent is not None
    assert absent["kind"] == "section"
    assert absent["present"] is False
    assert absent["section"]["index"] == -1
    assert absent["section"]["title"] == SECTION_CATALOG["issue_context"]["title"]
    assert absent["note"]

    assert build_prompt_detail("no-such-prompt", project) is None
    assert build_prompt_detail("   ", project) is None


def test_prompt_name_suggestions_and_templates_are_copies() -> None:
    assert "system" in suggest_prompt_names("sytem")
    assert "strict" in suggest_prompt_names("strct")
    assert suggest_prompt_names("zzzzzzzzzz") == []
    assert len(suggest_prompt_names("sytem", limit=1)) == 1

    rows = list_prompt_templates()
    assert [row["name"] for row in rows] == ["standard", "strict", "quick"]
    assert [row["default"] for row in rows] == [True, False, False]
    assert rows[0]["dry_run_suffix"] == ""
    assert rows[1]["dry_run_suffix"]
    rows[0]["description"] = "mutated"
    assert list_prompt_templates()[0]["description"] != "mutated"


def test_renderers_and_markdown_export(
    isolated: SimpleNamespace,
) -> None:
    project = isolated.project
    (project / "CLAUDE.md").write_text(
        "Use ``` fences inside instructions\n", encoding="utf-8"
    )
    inventory = build_prompt_inventory(project)

    text = render_prompts_inventory(inventory)
    assert "IterateHarness prompt & context" in text
    assert "Sections (6):" in text
    assert "Templates (3):" in text
    assert "Issues (" in text
    assert "iterate_md_missing" in text
    assert "remedy:" in text
    assert "ih prompts show system" in text

    markdown = prompts_to_markdown(inventory)
    assert markdown.startswith("# Prompt & Context Report")
    assert "## Issues" in markdown
    assert "## Sections" in markdown
    assert "## Templates" in markdown
    assert "iterate_md_missing" in markdown
    assert "### `standard` (default)" in markdown
    assert "````text" in markdown  # fence outgrows embedded ``` runs
    assert markdown.endswith("\n")

    detail = build_prompt_detail("system", project)
    assert detail is not None
    rendered = render_prompt_detail(detail)
    assert rendered.startswith("Prompt section: system")
    assert "present" in rendered.splitlines()[0]
    assert "---" in rendered
    template_text = render_prompt_detail(build_prompt_detail("strict", project))
    assert template_text.startswith("Prompt template: strict")
    assert "dry-run suffix:" in template_text
    absent_text = render_prompt_detail(build_prompt_detail("issue_context", project))
    assert "not injected" in absent_text
    assert "(section not currently injected)" in absent_text


def test_doctor_prompts_check_ok_warn_and_exception(
    isolated: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = isolated.project
    # The prompts check itself is read-only (the full doctor run has unrelated
    # storage checks that create data dirs, so test the check directly here).
    prompts = doctor_module._prompts_check(project)
    assert prompts.status == WARN
    assert prompts.title == "提示词与上下文"
    assert "iterate_md_missing" in prompts.detail
    assert "ih iterate onboard" in prompts.remedy
    assert "ih prompts validate" in prompts.remedy
    assert not isolated.config.exists()
    assert not isolated.data.exists()
    assert not (project / ".iterate-harness").exists()

    (project / "ITERATE.md").write_text("# Project\n\nModule map\n", encoding="utf-8")
    healthy = doctor_module._prompts_check(project)
    assert healthy.status == OK
    assert "个提示词段" in healthy.detail
    assert "字符" in healthy.detail
    assert "个模板" in healthy.detail

    def _boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("inventory exploded")

    monkeypatch.setattr(inventory_module, "build_prompt_inventory", _boom)
    broken = doctor_module._prompts_check(project)
    assert broken.status == WARN
    assert "inventory exploded" in broken.detail
    assert "ih prompts validate" in broken.remedy

    # And the full doctor report wires the check in under id "prompts".
    broken_report = run_doctor(project)
    wired = next(c for c in broken_report.checks if c.id == "prompts")
    assert wired.status == WARN
    assert "inventory exploded" in wired.detail
