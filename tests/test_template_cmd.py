"""Tests for ``iterate template`` — bundled template surfacing.

The templates the generator consumes silently (ITERATE.md skeleton, onboarding
playbook, decision-log structure) were unreachable from the CLI: a user who
wanted to know what structure ``iterate onboard`` produces, or to customise a
copy of the skeleton, had to locate the file inside the installed skill
directory by hand. ``iterate template list|show`` makes that surface
discoverable and read-only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from iterate_cli.cli import main as cli_main
from iterate_cli.template_cmd import (
    DEFAULT_TARGETS,
    TEMPLATE_REGISTRY,
    list_templates,
    read_template,
    resolve_template,
    run_template,
)


def _run(*args: str) -> int:
    return cli_main(["template", "--no-banner", *args])


class TestRegistry:
    def test_exposes_four_canonical_templates(self) -> None:
        assert set(TEMPLATE_REGISTRY) == {
            "ITERATE.template.md",
            "onboarding-playbook.md",
            "iterate-decisions.template.md",
            "ci-workflow.yml",
        }

    def test_resolve_accepts_friendly_aliases(self) -> None:
        assert resolve_template("iterate") == "ITERATE.template.md"
        assert resolve_template("playbook") == "onboarding-playbook.md"
        assert resolve_template("decisions") == "iterate-decisions.template.md"
        assert resolve_template("ci") == "ci-workflow.yml"
        assert resolve_template("ci-workflow") == "ci-workflow.yml"
        assert resolve_template("nope") is None

    def test_every_registered_template_exists_on_disk(self) -> None:
        for item in list_templates():
            assert item["exists"], item["name"]
            assert item["path"].endswith(item["name"])

    def test_read_template_returns_content(self) -> None:
        result = read_template("ITERATE.template.md")
        assert result is not None
        canonical, content, _ = result
        assert canonical == "ITERATE.template.md"
        assert "# ITERATE.md" in content or "ITERATE.md" in content

    def test_read_unknown_returns_none(self) -> None:
        assert read_template("missing.md") is None

    def test_bundled_data_copies_match_repo_templates(self) -> None:
        # A pip wheel ships only iterate_cli/data/ (package-data), never the
        # repo-relative templates/ dir. If the two drift, a source checkout and
        # an installed package show different template content.
        data_dir = Path(__file__).resolve().parent.parent / "iterate_cli" / "data"
        repo_dir = Path(__file__).resolve().parent.parent / "templates"
        for name in TEMPLATE_REGISTRY:
            bundled = data_dir / name
            repo = repo_dir / name
            assert bundled.is_file(), f"{name} is missing from package data"
            assert repo.is_file(), f"{name} is missing from templates/"
            assert bundled.read_bytes() == repo.read_bytes(), name

    def test_list_prefers_bundled_package_data(self) -> None:
        data_dir = (
            Path(__file__).resolve().parent.parent / "iterate_cli" / "data"
        )
        for item in list_templates():
            assert Path(item["path"]).parent == data_dir, item

    def test_missing_known_template_is_an_install_error(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from iterate_cli import template_cmd

        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (tmp_path,))
        capsys.readouterr()
        code = template_cmd.run_template("show", "playbook")
        captured = capsys.readouterr()
        assert code == 1
        assert "missing from this installation" in captured.err
        # The fix is a reinstall, not a different template name.
        assert "Reinstall" in captured.out

    def test_missing_known_template_json_is_one_document(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from iterate_cli import template_cmd

        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (tmp_path,))
        capsys.readouterr()
        code = template_cmd.run_template("show", "decisions", json_output=True)
        out = capsys.readouterr().out
        assert code == 1
        payload = json.loads(out)
        assert payload["template"] == "iterate-decisions.template.md"
        assert "Reinstall" in payload["hint"]

    def test_missing_template_list_reports_exists_false(
        self, tmp_path, monkeypatch
    ) -> None:
        from iterate_cli import template_cmd

        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (tmp_path,))
        monkeypatch.setattr(template_cmd, "_PACKAGE_DATA_ROOT", tmp_path)
        items = template_cmd.list_templates()
        assert items
        assert all(not item["exists"] for item in items)


class TestCorruptTemplateFile:
    """Non-UTF-8/corrupt template files must be treated as unreadable.

    Regression: ``read_template`` caught only ``OSError``, so a corrupt
    bundled template crashed ``show`` / ``apply`` (human and ``--json``) with
    an uncaught ``UnicodeDecodeError`` traceback.
    """

    def _corrupt_dir(self, tmp_path: Path) -> Path:
        template_dir = tmp_path / "templates"
        template_dir.mkdir()
        for name in TEMPLATE_REGISTRY:
            (template_dir / name).write_bytes(b"\xff\xfe\x80not utf-8")
        return template_dir

    def test_read_template_returns_none_for_invalid_utf8(
        self, tmp_path, monkeypatch
    ) -> None:
        from iterate_cli import template_cmd

        template_dir = self._corrupt_dir(tmp_path)
        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (template_dir,))
        assert read_template("ci-workflow.yml") is None
        assert read_template("ci") is None

    def test_show_corrupt_template_human_is_install_error(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from iterate_cli import template_cmd

        template_dir = self._corrupt_dir(tmp_path)
        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (template_dir,))
        capsys.readouterr()
        code = template_cmd.run_template("show", "ci")
        captured = capsys.readouterr()
        assert code == 1
        assert "missing from this installation" in captured.err
        assert "Reinstall" in captured.out

    def test_show_corrupt_template_json_is_single_document(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from iterate_cli import template_cmd

        template_dir = self._corrupt_dir(tmp_path)
        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (template_dir,))
        capsys.readouterr()
        code = template_cmd.run_template("show", "ci", json_output=True)
        captured = capsys.readouterr()
        assert code == 1
        payload = json.loads(captured.out)
        assert payload["template"] == "ci-workflow.yml"
        assert "missing from this installation" in payload["error"]
        assert "Reinstall" in payload["hint"]
        assert "Traceback" not in captured.err

    def test_apply_corrupt_template_json_writes_nothing(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from iterate_cli import template_cmd

        template_dir = self._corrupt_dir(tmp_path)
        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (template_dir,))
        project = tmp_path / "proj"
        project.mkdir()
        capsys.readouterr()
        code = template_cmd.run_template(
            "apply", "ci", json_output=True, project_root=project
        )
        captured = capsys.readouterr()
        assert code == 1
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["action"] == "apply"
        assert payload["template"] == "ci-workflow.yml"
        assert "missing from this installation" in payload["error"]
        assert "Reinstall" in payload["hint"]
        assert not (project / ".github").exists()
        assert list(project.iterdir()) == []


class TestCliTemplate:
    def test_default_action_lists_templates(self, capsys) -> None:
        capsys.readouterr()
        code = _run()
        out = capsys.readouterr().out
        assert code == 0
        assert "ITERATE.template.md" in out
        assert "onboarding-playbook.md" in out
        assert "iterate-decisions.template.md" in out
        assert "ci-workflow.yml" in out

    def test_list_json_is_single_document(self, capsys) -> None:
        capsys.readouterr()
        code = _run("list", "--json")
        out = capsys.readouterr().out
        assert code == 0
        payload = json.loads(out)
        assert len(payload["templates"]) == 4
        assert all(t["exists"] for t in payload["templates"])

    def test_show_ci_workflow_template(self, capsys) -> None:
        capsys.readouterr()
        code = _run("show", "ci-workflow")
        out = capsys.readouterr().out
        assert code == 0
        assert "name: iterate" in out
        assert "--github-summary" in out
        assert "--annotate" in out

    def test_show_prints_content_verbatim(self, capsys) -> None:
        capsys.readouterr()
        code = _run("show", "ITERATE.template.md")
        out = capsys.readouterr().out
        assert code == 0
        assert out.strip() == (
            read_template("ITERATE.template.md")[1].strip()
        )

    def test_show_accepts_alias(self, capsys) -> None:
        capsys.readouterr()
        code = _run("show", "playbook")
        out = capsys.readouterr().out
        assert code == 0
        assert "Onboarding Playbook" in out

    def test_show_unknown_is_usage_error(self, capsys) -> None:
        capsys.readouterr()
        code = _run("show", "does-not-exist")
        captured = capsys.readouterr()
        assert code == 2
        # tui.error writes to stderr; the guidance hint goes to stdout.
        assert "Unknown template" in captured.err
        assert "template list" in captured.out

    def test_show_unknown_json_carries_hint(self, capsys) -> None:
        capsys.readouterr()
        code = _run("show", "does-not-exist", "--json")
        out = capsys.readouterr().out
        assert code == 2
        payload = json.loads(out)
        assert "does-not-exist" in payload["error"]
        assert "template list" in payload["hint"]

    def test_show_requires_a_name(self, capsys) -> None:
        capsys.readouterr()
        code = _run("show")
        captured = capsys.readouterr()
        assert code == 2
        assert "requires a template name" in captured.err

    def test_unknown_action_is_usage_error(self, capsys) -> None:
        # An unknown sub-action is an argparse choice error (SystemExit 2), the
        # same path a mistyped top-level command takes.
        import pytest

        capsys.readouterr()
        with pytest.raises(SystemExit) as excinfo:
            _run("frobnicate")
        assert excinfo.value.code == 2

    def test_works_outside_a_project(self, tmp_path, capsys) -> None:
        # Template describes the skill, not a project, so it must work from a
        # directory with no iterate state at all.
        capsys.readouterr()
        code = cli_main(["template", "list", "-p", str(tmp_path), "--no-banner"])
        out = capsys.readouterr().out
        assert code == 0
        assert "ITERATE.template.md" in out

    def test_list_shows_apply_targets(self, capsys) -> None:
        capsys.readouterr()
        code = _run("list")
        out = capsys.readouterr().out
        assert code == 0
        assert "apply target: .github/workflows/iterate.yml" in out
        assert "iterate template apply" in out

    def test_list_json_includes_default_targets(self, capsys) -> None:
        capsys.readouterr()
        code = _run("list", "--json")
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        targets = {t["name"]: t["default_target"] for t in payload["templates"]}
        assert targets["ci-workflow.yml"] == ".github/workflows/iterate.yml"
        assert targets["ITERATE.template.md"] == (
            ".iterate/templates/ITERATE.template.md"
        )

    def test_help_documents_apply(self, capsys) -> None:
        import pytest

        capsys.readouterr()
        with pytest.raises(SystemExit) as excinfo:
            cli_main(["template", "--help"])
        out = capsys.readouterr().out
        assert excinfo.value.code == 0
        assert "apply" in out
        assert "--out" in out
        assert "--force" in out
        assert "--dry-run" in out

    def test_json_flag_is_visible_in_help(self, capsys) -> None:
        import pytest

        capsys.readouterr()
        with pytest.raises(SystemExit):
            cli_main(["template", "--help"])
        out = capsys.readouterr().out
        assert "--json" in out


class TestTemplateApply:
    def test_ci_workflow_lands_at_github_actions_path(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            ["template", "apply", "ci-workflow", "-p", str(tmp_path), "--no-banner"]
        )
        captured = capsys.readouterr()
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        assert code == 0
        assert target.is_file()
        expected = read_template("ci-workflow.yml")[1]
        assert target.read_text(encoding="utf-8") == expected
        assert "Applied ci-workflow.yml" in captured.out
        # Long paths may be wrapped across lines in a narrow (non-TTY) console.
        flat = "".join(captured.out.split("\n"))
        assert ".github" in flat and "workflows" in flat and "iterate.yml" in flat

    def test_alias_resolves_to_the_same_template(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            ["template", "apply", "ci", "-p", str(tmp_path), "--no-banner"]
        )
        assert code == 0
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        assert target.read_text(encoding="utf-8") == read_template("ci-workflow.yml")[1]

    def test_reference_templates_default_to_dot_iterate_templates(
        self, tmp_path, capsys
    ) -> None:
        capsys.readouterr()
        code = cli_main(
            ["template", "apply", "decisions", "-p", str(tmp_path), "--no-banner"]
        )
        assert code == 0
        target = tmp_path / ".iterate" / "templates" / "iterate-decisions.template.md"
        assert target.is_file()
        assert target.read_text(encoding="utf-8") == read_template(
            "iterate-decisions.template.md"
        )[1]

    def test_reapply_identical_content_is_a_noop(self, tmp_path, capsys) -> None:
        cli_main(["template", "apply", "ci-workflow", "-p", str(tmp_path), "--no-banner"])
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        mtime_before = target.stat().st_mtime_ns
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert payload["ok"] is True
        assert payload["status"] == "unchanged"
        assert payload["template"] == "ci-workflow.yml"
        assert payload["path"] == str(target.resolve())
        assert target.stat().st_mtime_ns == mtime_before

    def test_existing_different_file_is_refused_without_force(
        self, tmp_path, capsys
    ) -> None:
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        target.parent.mkdir(parents=True)
        target.write_text("my custom workflow\n", encoding="utf-8")
        capsys.readouterr()
        code = cli_main(
            ["template", "apply", "ci-workflow", "-p", str(tmp_path), "--no-banner"]
        )
        captured = capsys.readouterr()
        assert code == 1
        assert "refusing to overwrite" in captured.err
        assert "--force" in captured.out
        assert target.read_text(encoding="utf-8") == "my custom workflow\n"

    def test_refusal_json_is_one_document(self, tmp_path, capsys) -> None:
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        target.parent.mkdir(parents=True)
        target.write_text("keep me\n", encoding="utf-8")
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--json",
                "--no-banner",
            ]
        )
        out = capsys.readouterr().out
        assert code == 1
        payload = json.loads(out)
        assert payload["ok"] is False
        assert payload["path"] == str(target.resolve())
        assert "--force" in payload["hint"]
        assert target.read_text(encoding="utf-8") == "keep me\n"

    def test_force_overwrites_existing_file(self, tmp_path, capsys) -> None:
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        target.parent.mkdir(parents=True)
        target.write_text("old\n", encoding="utf-8")
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--force",
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert payload["status"] == "overwritten"
        assert target.read_text(encoding="utf-8") == read_template("ci-workflow.yml")[1]

    def test_dry_run_writes_nothing_and_creates_no_dirs(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--dry-run",
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert payload["status"] == "would_write"
        assert payload["dry_run"] is True
        assert not (tmp_path / ".github").exists()

    def test_dry_run_on_conflict_still_reports_refusal(
        self, tmp_path, capsys
    ) -> None:
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        target.parent.mkdir(parents=True)
        target.write_text("old\n", encoding="utf-8")
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--dry-run",
                "--no-banner",
            ]
        )
        assert code == 1
        assert target.read_text(encoding="utf-8") == "old\n"

    def test_dry_run_with_force_previews_overwrite(self, tmp_path, capsys) -> None:
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        target.parent.mkdir(parents=True)
        target.write_text("old\n", encoding="utf-8")
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--dry-run",
                "--force",
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert payload["status"] == "would_overwrite"
        assert target.read_text(encoding="utf-8") == "old\n"

    def test_out_relative_to_project_root(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "playbook",
                "-p",
                str(tmp_path),
                "--out",
                "docs/iterate-playbook.md",
                "--no-banner",
            ]
        )
        assert code == 0
        target = tmp_path / "docs" / "iterate-playbook.md"
        assert target.is_file()
        assert target.read_text(encoding="utf-8") == read_template("playbook")[1]

    def test_out_absolute_path(self, tmp_path, capsys) -> None:
        absolute = tmp_path / "elsewhere" / "ci.yml"
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci",
                "-p",
                str(tmp_path / "project"),
                "--out",
                str(absolute),
                "--no-banner",
            ]
        )
        # The project directory must exist, but the absolute --out may be
        # anywhere (parent directories are created).
        assert code == 1
        (tmp_path / "project").mkdir()
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci",
                "-p",
                str(tmp_path / "project"),
                "--out",
                str(absolute),
                "--no-banner",
            ]
        )
        assert code == 0
        assert absolute.is_file()

    def test_out_dash_is_usage_error(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci",
                "-p",
                str(tmp_path),
                "--out",
                "-",
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 2
        assert payload["ok"] is False
        assert "template show" in payload["hint"]

    def test_destination_is_a_directory_is_an_error(self, tmp_path, capsys) -> None:
        target = tmp_path / ".github" / "workflows" / "iterate.yml"
        target.mkdir(parents=True)
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci-workflow",
                "-p",
                str(tmp_path),
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 1
        assert payload["ok"] is False
        assert "is a directory" in payload["error"]

    def test_apply_unknown_template_is_usage_error(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            ["template", "apply", "nope", "-p", str(tmp_path), "--json", "--no-banner"]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 2
        assert payload["ok"] is False
        assert "unknown template" in payload["error"]
        assert "template list" in payload["hint"]

    def test_apply_requires_a_name(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            ["template", "apply", "-p", str(tmp_path), "--json", "--no-banner"]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 2
        assert "requires a template name" in payload["error"]

    def test_apply_missing_project_directory_errors(self, tmp_path, capsys) -> None:
        capsys.readouterr()
        code = cli_main(
            [
                "template",
                "apply",
                "ci",
                "-p",
                str(tmp_path / "missing"),
                "--json",
                "--no-banner",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 1
        assert "project directory not found" in payload["error"]

    def test_apply_missing_template_file_is_install_error(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from iterate_cli import template_cmd

        monkeypatch.setattr(template_cmd, "_TEMPLATE_DIRS", (tmp_path / "empty",))
        capsys.readouterr()
        code = run_template(
            "apply",
            "ci",
            json_output=True,
            project_root=tmp_path,
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 1
        assert payload["ok"] is False
        assert "Reinstall" in payload["hint"]

    def test_default_targets_cover_every_registered_template(self) -> None:
        assert set(DEFAULT_TARGETS) == set(TEMPLATE_REGISTRY)
