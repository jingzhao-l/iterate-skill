"""CLI tests for ``ih prompts`` (design §17.3 P28)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import iterate_harness.cli as cli
from iterate_harness.personalization import rules as personalization_rules

app = cli.app
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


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
    monkeypatch.setenv("ITERATE_AUTO_UPDATE", "0")
    monkeypatch.delenv("CLAUDE_CODE_COORDINATOR_MODE", raising=False)
    monkeypatch.setattr(personalization_rules, "_RULES_DIR", store)
    monkeypatch.setattr(personalization_rules, "_RULES_FILE", store / "rules.md")
    monkeypatch.setattr(personalization_rules, "_FACTS_FILE", store / "facts.json")
    return SimpleNamespace(
        home=home, config=config, data=data, store=store, project=project
    )


def _invoke(args: list[str]):
    return CliRunner().invoke(
        app, list(args), env={"NO_COLOR": "1", "COLUMNS": "200"}
    )


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _without_generated(text: str) -> str:
    return re.sub(r"^- Generated: .*$", "- Generated: <ts>", text, flags=re.M)


def test_prompts_help_lists_subcommands() -> None:
    result = _invoke(["prompts", "--help"])
    output = _plain(result.output)
    assert result.exit_code == 0, output
    for word in ("status", "list", "show", "validate", "export", "templates"):
        assert word in output
    assert "Prompt & context" in output or "prompt" in output.lower()


def test_prompts_bare_and_status_json_are_readonly(
    isolated: SimpleNamespace,
) -> None:
    project = str(isolated.project)
    bare = _invoke(["prompts", "--project-root", project])
    output = _plain(bare.output)
    assert bare.exit_code == 0, output
    assert "IterateHarness prompt & context" in output
    assert "Sections (5):" in output
    assert "Templates (3):" in output
    assert "iterate_md_missing" in output
    assert "remedy: " in output

    status = _invoke(["prompts", "status", "--json", "--project-root", project])
    assert status.exit_code == 0, status.output
    payload = json.loads(status.output)
    assert payload["project_root"] == str(isolated.project.resolve())
    assert [row["name"] for row in payload["sections"]] == [
        "system",
        "reasoning_settings",
        "skills",
        "delegation",
        "memory",
    ]
    assert payload["summary"]["section_count"] == 5
    assert payload["summary"]["warning_count"] == 1
    assert [i["kind"] for i in payload["issues"]] == ["iterate_md_missing"]
    assert not isolated.config.exists()
    assert not isolated.data.exists()
    assert not (isolated.project / ".iterate-harness").exists()


def test_prompts_list_text_and_json(isolated: SimpleNamespace) -> None:
    project = str(isolated.project)
    text = _invoke(["prompts", "list", "--project-root", project])
    output = _plain(text.output)
    assert text.exit_code == 0, output
    assert "Sections (5)" in output
    assert "[0] system (base)" in output
    assert "chars ·" in output

    as_json = _invoke(["prompts", "list", "--json", "--project-root", project])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert set(payload) == {
        "project_root",
        "generated_at",
        "latest_user_prompt",
        "summary",
        "sections",
    }
    assert len(payload["sections"]) == 5


def test_prompts_show_section_template_absent_and_unknown(
    isolated: SimpleNamespace,
) -> None:
    project = str(isolated.project)
    section = _invoke(["prompts", "show", "system", "--project-root", project])
    output = _plain(section.output)
    assert section.exit_code == 0, output
    assert "Prompt section: system (System Prompt)" in output
    assert "present" in output

    as_json = _invoke(
        ["prompts", "show", "system", "--json", "--project-root", project]
    )
    payload = json.loads(as_json.output)
    assert payload["kind"] == "section"
    assert payload["present"] is True
    assert "IterateHarness" in payload["section"]["text"]
    assert payload["commands"]["show"] == "ih prompts show system"

    template = _invoke(
        ["prompts", "show", "strict", "--json", "--project-root", project]
    )
    assert template.exit_code == 0, template.output
    tpayload = json.loads(template.output)
    assert tpayload["kind"] == "template"
    assert tpayload["template"]["name"] == "strict"
    assert tpayload["template"]["default"] is False

    template_text = _invoke(
        ["prompts", "show", "strict", "--project-root", project]
    )
    assert "Prompt template: strict" in _plain(template_text.output)
    assert "dry-run suffix:" in _plain(template_text.output)

    absent = _invoke(
        ["prompts", "show", "memory_relevant", "--json", "--project-root", project]
    )
    assert absent.exit_code == 0, absent.output
    apayload = json.loads(absent.output)
    assert apayload["kind"] == "section"
    assert apayload["present"] is False
    assert "--prompt" in apayload["note"]

    unknown = _invoke(["prompts", "show", "sytem", "--project-root", project])
    uoutput = _plain(unknown.output)
    assert unknown.exit_code == 1
    assert "Unknown prompt section or template: sytem" in uoutput
    assert "Did you mean:" in uoutput
    assert "system" in uoutput
    assert "Available sections/templates:" in uoutput

    missing_root = _invoke(
        ["prompts", "show", "system", "--project-root", str(isolated.project / "no")]
    )
    assert missing_root.exit_code == 1
    assert "Project root not found" in _plain(missing_root.output)


def test_prompts_validate_ok_strict_json_and_errors(
    isolated: SimpleNamespace,
) -> None:
    project = str(isolated.project)
    ok = _invoke(["prompts", "validate", "--project-root", project])
    output = _plain(ok.output)
    assert ok.exit_code == 0, output
    assert "OK: sections=5 templates=3 chars=" in output
    assert "no errors" in output
    assert "1 warning(s) ignored (use --strict to fail)" in output
    assert "[warning] prompts/iterate_md_missing" in output

    strict = _invoke(
        ["prompts", "validate", "--strict", "--project-root", project]
    )
    assert strict.exit_code == 1
    assert "FAILED: 0 error(s), 1 warning(s)" in _plain(strict.output)

    as_json = _invoke(
        ["prompts", "validate", "--json", "--project-root", project]
    )
    assert as_json.exit_code == 0
    payload = json.loads(as_json.output)
    assert payload["ok"] is True
    assert payload["summary"]["section_count"] == 5
    assert [i["kind"] for i in payload["issues"]] == ["iterate_md_missing"]

    strict_json = _invoke(
        ["prompts", "validate", "--strict", "--json", "--project-root", project]
    )
    assert strict_json.exit_code == 1
    assert json.loads(strict_json.output)["ok"] is False

    # A corrupt facts store is diagnosed with a copyable remedy.
    isolated.store.mkdir()
    (isolated.store / "facts.json").write_text("{bad", encoding="utf-8")
    corrupt = _invoke(["prompts", "validate", "--project-root", project])
    coutput = _plain(corrupt.output)
    assert corrupt.exit_code == 0
    assert "[warning] prompts/facts_invalid" in coutput
    assert "ih personalization clear --yes" in coutput
    assert "2 warning(s) ignored" in coutput

    # Healthy project clears warnings entirely.
    (isolated.project / "ITERATE.md").write_text("# Project\n\nMap\n", encoding="utf-8")
    (isolated.store / "facts.json").unlink()
    healthy = _invoke(
        ["prompts", "validate", "--strict", "--project-root", project]
    )
    houtput = _plain(healthy.output)
    assert healthy.exit_code == 0, houtput
    assert "OK: sections=" in houtput
    assert "ignored" not in houtput


def test_prompts_export_json_markdown_file_and_invalid(
    isolated: SimpleNamespace, tmp_path: Path
) -> None:
    project = str(isolated.project)
    as_json = _invoke(
        ["prompts", "export", "--format", "json", "--project-root", project]
    )
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert payload["summary"]["section_count"] == 5

    markdown = _invoke(
        ["prompts", "export", "--format", "markdown", "--project-root", project]
    )
    assert markdown.exit_code == 0, markdown.output
    assert markdown.output.startswith("# Prompt & Context Report")
    assert "## Templates" in markdown.output

    alias = _invoke(
        ["prompts", "export", "--format", "MD", "--project-root", project]
    )
    assert alias.exit_code == 0
    # Each export stamps its own Generated timestamp; everything else matches.
    assert _without_generated(alias.output) == _without_generated(markdown.output)

    target = tmp_path / "report.md"
    to_file = _invoke(
        [
            "prompts",
            "export",
            "--format",
            "markdown",
            "-o",
            str(target),
            "--project-root",
            project,
        ]
    )
    assert to_file.exit_code == 0, to_file.output
    assert "已写入" in _plain(to_file.output)
    # Each export stamps its own Generated timestamp; everything else matches.
    assert _without_generated(target.read_text(encoding="utf-8")) == (
        _without_generated(markdown.output)
    )

    # Default format is json; unknown format is a usage error (exit 2).
    default = _invoke(["prompts", "export", "--project-root", project])
    assert default.exit_code == 0
    assert json.loads(default.output)["summary"]["section_count"] == 5

    invalid = _invoke(
        ["prompts", "export", "--format", "yaml", "--project-root", project]
    )
    assert invalid.exit_code == 2
    assert "json|markdown" in _plain(invalid.output)


def test_prompts_templates_text_and_json(isolated: SimpleNamespace) -> None:
    text = _invoke(["prompts", "templates"])
    output = _plain(text.output)
    assert text.exit_code == 0, output
    assert "Templates (3)" in output
    assert "* standard (default)" in output
    assert "* strict" in output
    assert "dry-run:" in output
    assert "normal:" in output
    assert "--template" in output

    as_json = _invoke(["prompts", "templates", "--json"])
    assert as_json.exit_code == 0, as_json.output
    rows = json.loads(as_json.output)
    assert [row["name"] for row in rows] == ["standard", "strict", "quick"]
    assert [row["default"] for row in rows] == [True, False, False]
    # Listing templates never touches project or config directories.
    assert not isolated.config.exists()
    assert not isolated.data.exists()


def test_prompts_prompt_option_flows_into_inventory(
    isolated: SimpleNamespace,
) -> None:
    from iterate_harness.memory.paths import project_memory_dir

    memory_dir = project_memory_dir(isolated.project)
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text(
        "# Index\n- [Pytest](pytest.md)\n", encoding="utf-8"
    )
    (memory_dir / "pytest.md").write_text(
        "Pytest fixtures and markers\n", encoding="utf-8"
    )
    project = str(isolated.project)
    result = _invoke(
        [
            "prompts",
            "status",
            "--json",
            "--prompt",
            "fix pytest fixtures",
            "--project-root",
            project,
        ]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["latest_user_prompt"] == "fix pytest fixtures"
    assert "memory_relevant" in [row["name"] for row in payload["sections"]]
