"""Tests for iterate_cli.doctor (project health diagnostics).

Covers the doctor checks across normal, warning, and error paths, plus
the ``--json`` structured output and CLI exit codes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from iterate_cli.cli import main as cli_main
from iterate_cli.doctor import (
    CANONICAL_DIMENSIONS,
    SKILL_VERSION,
    DoctorFinding,
    DoctorReport,
    _render_summary,
    apply_safe_fixes,
    render_report,
    run_doctor,
    run_doctor_fix,
)
from iterate_cli.refresh import load_onboarding_config

ITERATE_MD = "ITERATE.md"
CONFIG_YAML = "iterate.config.yaml"


def _make_project(tmp_path: Path, *, complete: bool = True) -> Path:
    """Create a minimal onboarded project under tmp_path."""
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    if complete:
        (project / ITERATE_MD).write_text("# Project\n", encoding="utf-8")
    return project


def _write_config(project: Path, config: dict) -> None:
    (project / CONFIG_YAML).write_text(
        yaml.safe_dump(config, allow_unicode=True), encoding="utf-8"
    )


def _base_config() -> dict:
    return {
        "dimensions": ["correctness", "security"],
        "onboarding": {
            "skill_version": SKILL_VERSION,
            "channel": "cli",
            "completed_at": "2026-08-15T00:00:00Z",
            "drift_check": False,
        },
    }


# ---------------------------------------------------------------------------
# run_doctor — normal / error paths
# ---------------------------------------------------------------------------


class TestDoctorReport:
    def test_has_errors_and_warnings(self) -> None:
        report = DoctorReport("x")
        report.findings.clear()
        assert not report.has_errors()
        assert not report.has_warnings()

    def test_to_dict_shape(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        data = report.to_dict()
        assert data["project"] == str(project)
        assert data["skill_version"] == SKILL_VERSION
        assert isinstance(data["healthy"], bool)
        assert isinstance(data["findings"], list)


class TestDoctorOnboarding:
    def test_missing_onboarding_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path, complete=False)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(f.check == "onboarding" and f.severity == "error" for f in report.findings)

    def test_complete_onboarding_passes(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "onboarding" and f.severity == "ok" for f in report.findings)


class TestDoctorConfig:
    def test_invalid_config_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        (project / CONFIG_YAML).write_text(
            "dimensions: [unclosed bracket", encoding="utf-8"
        )
        report = run_doctor(project)
        assert report.has_errors()
        assert any(f.check == "config.parse" and f.severity == "error" for f in report.findings)

    def test_unknown_dimension_is_warning(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = ["correctness", "not_a_real_dim"]
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "dimensions" and f.severity == "warn" for f in report.findings)

    def test_invalid_scope_is_warning(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["review"] = {"scope": "everything"}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(f.check == "review.scope" and f.severity == "warn" for f in report.findings)

    def test_invalid_target_branch_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["git"] = {"target_branch": "   "}
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(f.check == "git.target_branch" and f.severity == "error" for f in report.findings)

    def test_invalid_validation_commands_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {"python": []}}
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(f.check == "validation.commands" and f.severity == "error" for f in report.findings)

    def test_valid_validation_commands_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {"python": ["pytest tests/ -q"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "validation.commands" and f.severity == "ok" for f in report.findings)

    def test_empty_dimensions_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = []
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(f.check == "dimensions" and f.severity == "error" for f in report.findings)

    def test_duplicate_dimensions_is_warning(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = ["correctness", "correctness"]
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "dimensions" and f.severity == "warn" for f in report.findings)

    def test_max_rounds_out_of_bounds_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["max_rounds"] = 51
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(f.check == "max_rounds" and f.severity == "error" for f in report.findings)

    def test_max_rounds_valid_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["max_rounds"] = 3
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "max_rounds" and f.severity == "ok" for f in report.findings)

    def test_reasoning_effort_invalid_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["reasoning_effort"] = "turbo"
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(
            f.check == "reasoning_effort" and f.severity == "error"
            for f in report.findings
        )

    def test_reasoning_effort_valid_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["reasoning_effort"] = "low"
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(
            f.check == "reasoning_effort" and f.severity == "ok"
            for f in report.findings
        )

    def test_reasoning_effort_unset_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(
            f.check == "reasoning_effort" and f.severity == "ok"
            for f in report.findings
        )

    def test_invalid_language_is_warning(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["language"] = "fr"
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "language" and f.severity == "warn" for f in report.findings)

    def test_invalid_command_whitelist_is_warning(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"command_whitelist": ["pytest", "pytest"]}
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "validation.command_whitelist" and f.severity == "warn" for f in report.findings)

    def test_valid_command_whitelist_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"command_whitelist": ["pytest"]}
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "validation.command_whitelist" and f.severity == "ok" for f in report.findings)


class TestDoctorSkillVersion:
    def test_version_mismatch_is_warning(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["onboarding"]["skill_version"] = "9.9.9"
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(f.check == "skill_version" and f.severity == "warn" for f in report.findings)


# ---------------------------------------------------------------------------
# render_report — json output and exit codes
# ---------------------------------------------------------------------------


class TestRenderReport:
    def test_json_output_is_valid_json(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        code = render_report(report, json_output=True)
        out = capsys.readouterr().out
        data = json.loads(out)
        assert data["skill_version"] == SKILL_VERSION
        assert code == 0

    def test_error_report_returns_nonzero(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path, complete=False)
        report = run_doctor(project)
        code = render_report(report, json_output=True)
        assert code == 1
        data = json.loads(capsys.readouterr().out)
        assert data["healthy"] is False


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


class TestDoctorCLI:
    def test_doctor_cli_json(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        code = cli_main(["doctor", "-p", str(project), "--json"])
        assert code == 0

    def test_doctor_cli_error_exit(self, tmp_path) -> None:
        project = _make_project(tmp_path, complete=False)
        code = cli_main(["doctor", "-p", str(project)])
        assert code == 1

    def test_doctor_cli_json_out_writes_file(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        out_path = tmp_path / "nested" / "report.json"
        code = cli_main(["doctor", "-p", str(project), "--json-out", str(out_path)])
        assert code == 0
        assert out_path.is_file()
        data = json.loads(out_path.read_text(encoding="utf-8"))
        assert data["project"] == str(project)
        assert data["skill_version"] == SKILL_VERSION
        assert data["healthy"] is True

    def test_status_cli_json(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        code = cli_main(["status", "-p", str(project), "--json"])
        assert code == 0
        data = json.loads(capsys.readouterr().out)
        assert data["onboarded"] is True

    def test_global_json_flag_before_subcommand(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        code = cli_main(["--json", "status", "-p", str(project)])
        assert code == 0
        data = json.loads(capsys.readouterr().out)
        assert data["onboarded"] is True


# ---------------------------------------------------------------------------
# apply_safe_fixes — non-destructive config repair
# ---------------------------------------------------------------------------


class TestApplySafeFixes:
    def test_clean_config_is_unchanged(self) -> None:
        config = _base_config()
        new_config, fixes = apply_safe_fixes(config)
        assert fixes == []
        assert new_config == config

    def test_duplicate_dimensions_deduped(self) -> None:
        config = _base_config()
        config["dimensions"] = ["correctness", "correctness", "security"]
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["dimensions"] == ["correctness", "security"]
        assert any("duplicate" in f for f in fixes)

    def test_duplicate_count_excludes_non_string_removals(self) -> None:
        """The reported duplicate count must be about duplicates only.

        Regression: the count compared the deduped list against the *pre-filter*
        list, so it folded two unrelated removal causes into one number and
        reported a falsehood about the user's own config.
        """
        config = _base_config()
        # One duplicate, plus a non-string that is dropped separately.
        config["dimensions"] = ["correctness", "correctness", 123]
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["dimensions"] == ["correctness"]
        dup_fixes = [f for f in fixes if "duplicate" in f]
        assert dup_fixes, fixes
        assert "removed 1 duplicate(s)" in dup_fixes[0], dup_fixes

    def test_duplicate_count_not_inflated_by_non_string_removals(self) -> None:
        """A non-string entry must never inflate the duplicate count.

        Regression: this claimed two duplicates for a config with one.
        """
        config = _base_config()
        config["dimensions"] = ["correctness", "correctness", ["x"]]
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["dimensions"] == ["correctness"]
        dup_fixes = [f for f in fixes if "duplicate" in f]
        assert "removed 1 duplicate(s)" in dup_fixes[0], dup_fixes

    def test_no_duplicate_message_when_only_non_strings_removed(self) -> None:
        """Dropping a non-string is not a duplicate removal."""
        config = _base_config()
        config["dimensions"] = ["correctness", 123]
        _, fixes = apply_safe_fixes(config)
        assert not [f for f in fixes if "duplicate" in f], fixes

    def test_personalization_unique_lists_are_deduped(self) -> None:
        config = _base_config()
        config["personalization"] = {
            "protected_paths": ["a/", "a/"],
            "forbidden_fixes": ["x", "x"],
            "fix_priority_order": ["security", "security"],
        }
        new_config, fixes = apply_safe_fixes(config)

        assert new_config["personalization"]["protected_paths"] == ["a/"]
        assert new_config["personalization"]["forbidden_fixes"] == ["x"]
        assert new_config["personalization"]["fix_priority_order"] == ["security"]
        assert len([f for f in fixes if "personalization." in f]) == 3

    def test_dimension_set_dimensions_are_deduped(self) -> None:
        config = _base_config()
        config["dimension_sets"] = {
            "api": {"dimensions": ["security", "security", "correctness"]}
        }
        new_config, fixes = apply_safe_fixes(config)

        assert new_config["dimension_sets"]["api"]["dimensions"] == [
            "security",
            "correctness",
        ]
        assert any("dimension_sets.api" in f for f in fixes)

    def test_empty_dimensions_restored(self) -> None:
        config = _base_config()
        config["dimensions"] = []
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["dimensions"] == list(CANONICAL_DIMENSIONS)
        assert any("defaults" in f for f in fixes)

    def test_invalid_language_reset(self) -> None:
        config = _base_config()
        config["language"] = "fr"
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["language"] == "en"
        assert any("language" in f for f in fixes)

    def test_invalid_reasoning_effort_reset_to_default(self) -> None:
        config = _base_config()
        config["reasoning_effort"] = "turbo"
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["reasoning_effort"] is None
        assert any("reasoning_effort" in f for f in fixes)

    def test_valid_reasoning_effort_unchanged(self) -> None:
        config = _base_config()
        config["reasoning_effort"] = "high"
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["reasoning_effort"] == "high"
        assert fixes == []

    def test_max_rounds_clamped(self) -> None:
        config = _base_config()
        config["max_rounds"] = 999
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["max_rounds"] == 50
        assert any("clamped" in f for f in fixes)

    def test_max_rounds_non_integer_removed(self) -> None:
        config = _base_config()
        config["max_rounds"] = "lots"
        new_config, fixes = apply_safe_fixes(config)
        assert "max_rounds" not in new_config
        assert any("non-integer" in f for f in fixes)

    def test_empty_target_branch_reset(self) -> None:
        config = _base_config()
        config["git"] = {"target_branch": "   "}
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["git"]["target_branch"] == "main"
        assert any("target_branch" in f for f in fixes)

    def test_skill_version_synced(self) -> None:
        config = _base_config()
        config["onboarding"]["skill_version"] = "9.9.9"
        new_config, fixes = apply_safe_fixes(config)
        assert new_config["onboarding"]["skill_version"] == SKILL_VERSION
        assert any("skill_version" in f for f in fixes)


# ---------------------------------------------------------------------------
# run_doctor_fix — writes fixed config with a backup
# ---------------------------------------------------------------------------


class TestStrictJsonConsistency:
    """``healthy`` must agree with the exit code under ``--strict``.

    Regression: `healthy` was computed from `has_errors()` only, so a
    warnings-only report under `--strict` printed `"healthy": true` while the
    process exited 1 — `jq .healthy` and `$?` disagreed about the same run.
    """

    @staticmethod
    def _warnings_only_report():
        """A report carrying a warning but no error."""
        return _report_with("warn")

    def test_warnings_only_strict_exits_one_but_report_says_unhealthy(
        self, capsys
    ) -> None:
        report = self._warnings_only_report()
        assert report.has_warnings() and not report.has_errors()

        rc = render_report(report, json_output=True, strict=True)
        payload = json.loads(capsys.readouterr().out)

        assert rc == 1, "strict + warnings must exit 1"
        assert payload["healthy"] is False, "healthy must match the exit code"
        assert payload["blocking"] is True
        assert payload["strict"] is True

    def test_warnings_only_non_strict_stays_healthy(self, capsys) -> None:
        report = self._warnings_only_report()
        rc = render_report(report, json_output=True, strict=False)
        payload = json.loads(capsys.readouterr().out)

        assert rc == 0, "without --strict, warnings are not blocking"
        assert payload["healthy"] is True
        assert payload["blocking"] is False

    def test_raw_signals_survive_the_simplification(self, capsys) -> None:
        report = self._warnings_only_report()
        render_report(report, json_output=True, strict=True)
        payload = json.loads(capsys.readouterr().out)

        assert payload["has_warnings"] is True
        assert payload["has_errors"] is False

    def test_errors_still_unhealthy_without_strict(self, capsys) -> None:
        report = _report_with("error")
        rc = render_report(report, json_output=True, strict=False)
        payload = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert payload["healthy"] is False


class TestRunDoctorFix:
    def test_repairs_and_writes_backup(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = ["correctness", "correctness"]
        _write_config(project, config)

        ok, fixes = run_doctor_fix(project)
        assert ok
        assert fixes

        # Backup file created.
        backups = list(project.glob(f"{CONFIG_YAML}.doctorfix-*"))
        assert len(backups) == 1

        # Config now deduplicated.
        fixed = load_onboarding_config(project)
        assert fixed["dimensions"] == ["correctness"]

        # Re-running doctor reports no dimensions warning.
        report = run_doctor(project)
        assert not any(f.check == "dimensions" and f.severity == "warn" for f in report.findings)

    def test_two_fixes_in_same_second_keep_both_backups(self, tmp_path) -> None:
        """Backups must not collide within the same second.

        Regression: the backup name carried only a second-resolution timestamp,
        so two ``doctor --fix`` runs inside one second (a CI retry loop, a shell
        for-loop over configs, two terminals) resolved to the same path and the
        second copy2 overwrote the first — destroying the only pre-fix copy of
        a file the fix was about to rewrite.
        """
        project = _make_project(tmp_path)
        for index in range(2):
            config = _base_config()
            config["dimensions"] = ["correctness", "correctness"]
            _write_config(project, config)
            ok, fixes = run_doctor_fix(project)
            assert ok and fixes

        backups = list(project.glob(f"{CONFIG_YAML}.doctorfix-*"))
        assert len(backups) == 2, f"expected 2 distinct backups, got {backups}"

    def test_backup_name_has_entropy_beyond_the_timestamp(self, tmp_path) -> None:
        """The backup name must not be a pure timestamp."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = ["correctness", "correctness"]
        _write_config(project, config)
        assert run_doctor_fix(project)[0]

        (backup,) = project.glob(f"{CONFIG_YAML}.doctorfix-*")
        suffix = backup.name[len(CONFIG_YAML) + len(".doctorfix-"):]
        # <timestamp>-<entropy>; the part after the last dash must be non-empty.
        assert "-" in suffix, suffix
        assert suffix.rsplit("-", 1)[1].strip(), suffix

    def test_noop_when_clean(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        ok, fixes = run_doctor_fix(project)
        assert ok
        assert fixes == []
        assert list(project.glob(f"{CONFIG_YAML}.doctorfix-*")) == []

    def test_missing_config_returns_false(self, tmp_path) -> None:
        # _make_project creates ITERATE.md but not iterate.config.yaml.
        project = _make_project(tmp_path)
        ok, fixes = run_doctor_fix(project)
        assert not ok
        assert fixes == []

    def test_empty_config_is_rebuilt_not_silently_skipped(self, tmp_path) -> None:
        """An empty config must be rewritten, not merely announced.

        Regression: the fix path printed "rebuilding it with safe defaults" but
        seeded ``config = {}``, which produced no fixes and hit the
        ``if not fixes: return True, []`` early return — nothing was written and
        doctor kept reporting the same empty file.
        """
        project = _make_project(tmp_path)
        (project / CONFIG_YAML).write_text("", encoding="utf-8")

        ok, fixes = run_doctor_fix(project)

        assert ok
        assert any("empty, rebuilt" in f for f in fixes), fixes
        rebuilt = load_onboarding_config(project)
        assert rebuilt is not None
        assert rebuilt["dimensions"] == list(CANONICAL_DIMENSIONS)
        # The write is on disk, so a second doctor run no longer sees it empty.
        report = run_doctor(project)
        assert not any(
            "empty" in finding.detail.lower() for finding in report.findings
        ), [f.detail for f in report.findings]

    def test_empty_mapping_config_is_rebuilt_not_silently_skipped(
        self, tmp_path
    ) -> None:
        """`{}` parses successfully but is as unusable as an empty file.

        Regression: ``load_onboarding_config`` returns ``{}`` (not ``None``),
        so the fix path fell through to ``apply_safe_fixes({})``, found nothing
        to repair, and returned "nothing to fix" while doctor kept reporting
        the same broken config forever.
        """
        project = _make_project(tmp_path)
        (project / CONFIG_YAML).write_text("{}\n", encoding="utf-8")

        ok, fixes = run_doctor_fix(project)

        assert ok
        assert any("empty, rebuilt" in f for f in fixes), fixes
        rebuilt = load_onboarding_config(project)
        assert rebuilt is not None
        assert rebuilt["dimensions"] == list(CANONICAL_DIMENSIONS)

    def test_comments_only_config_is_rebuilt(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        (project / CONFIG_YAML).write_text("# just a note\n", encoding="utf-8")

        ok, fixes = run_doctor_fix(project)

        assert ok
        assert any("empty, rebuilt" in f for f in fixes), fixes
        assert load_onboarding_config(project)["dimensions"] == list(
            CANONICAL_DIMENSIONS
        )

    def test_cli_fix_flag_applies(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["language"] = "fr"
        _write_config(project, config)
        code = cli_main(["doctor", "-p", str(project), "--fix"])
        assert code == 0


# ---------------------------------------------------------------------------
# config.schema — full JSON Schema validation (config.schema check)
# ---------------------------------------------------------------------------


class TestDoctorConfigSchema:
    def test_valid_config_matches_schema(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        assert any(
            f.check == "config.schema" and f.severity == "ok" for f in report.findings
        )

    def test_unknown_key_is_schema_violation(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        # additionalProperties:false → any unknown top-level key is a violation.
        config["bogus_top_level_key"] = "not in schema"
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "config.schema" and f.severity == "warn" for f in report.findings
        )

    def test_wrong_type_is_schema_violation(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        # dimensions must be an array of strings.
        config["dimensions"] = "not-a-list"
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "config.schema" and f.severity == "warn" for f in report.findings
        )

    def test_empty_command_module_is_schema_violation(self, tmp_path) -> None:
        # A module mapped to an empty command array is meaningless (the runtime
        # drops empty modules anyway); minItems:1 makes the schema reject it.
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {"python": []}}
        _write_config(project, config)
        report = run_doctor(project)
        schema_warns = [
            f for f in report.findings
            if f.check == "config.schema" and f.severity == "warn"
        ]
        assert schema_warns and any("non-empty" in f.detail for f in schema_warns)

    def test_broken_schema_is_unavailable_not_a_crash(self, monkeypatch) -> None:
        """Lazily-raised jsonschema errors (unknown type / bad $ref) must be
        swallowed as "schema unavailable" instead of crashing the doctor run."""
        import iterate_cli.doctor as doctor_module

        broken_schemas = [
            {"type": "not-a-real-jsonschema-type"},
            {
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/does-not-exist"}},
            },
        ]
        for schema in broken_schemas:
            monkeypatch.setattr(
                doctor_module, "_load_config_schema", lambda s=schema: s
            )
            assert doctor_module._schema_violations({"x": 1}) is None


# ---------------------------------------------------------------------------
# validation.whitelist — command whitelist compliance
# ---------------------------------------------------------------------------


class TestDoctorWhitelistCompliance:
    def _config_with_commands(self, commands, whitelist) -> dict:
        config = _base_config()
        config["validation"] = {
            "commands": {"python": commands},
            "command_whitelist": whitelist,
        }
        return config

    def test_all_commands_whitelisted_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, self._config_with_commands(["pytest tests/ -q"], ["pytest"]))
        report = run_doctor(project)
        assert any(
            f.check == "validation.whitelist" and f.severity == "ok"
            for f in report.findings
        )

    def test_non_whitelisted_command_warns(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(
            project,
            self._config_with_commands(["pytest tests/ -q", "custom-tool run"], ["pytest"]),
        )
        report = run_doctor(project)
        assert any(
            f.check == "validation.whitelist" and f.severity == "warn"
            for f in report.findings
        )

    def test_unsafe_whitelist_entry_warns(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        # Semicolon is a shell metacharacter and must be rejected.
        _write_config(
            project,
            self._config_with_commands(["pytest tests/ -q"], ["pytest; rm -rf"]),
        )
        report = run_doctor(project)
        assert any(
            f.check == "validation.whitelist" and f.severity == "warn"
            for f in report.findings
        )


# ---------------------------------------------------------------------------
# personalization.consistency — dimension references must be enabled
# ---------------------------------------------------------------------------


class TestDoctorPersonalizationConsistency:
    def test_consistent_references_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["personalization"] = {
            "version": "1.0",
            "fix_priority_order": ["correctness", "security"],
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "personalization.consistency" and f.severity == "ok"
            for f in report.findings
        )

    def test_disabled_dimension_reference_warns(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        # dimensions only enable correctness + security; performance is disabled.
        config["personalization"] = {
            "version": "1.0",
            "fix_priority_order": ["correctness", "performance"],
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "personalization.consistency" and f.severity == "warn"
            for f in report.findings
        )


class TestDoctorDimensionSets:
    def test_absent_sets_are_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "ok"
            for f in report.findings
        )

    def test_valid_sets_are_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = {
            "frontend": {
                "dimensions": ["ui-ux", "correctness"],
                "focus": {"ui-ux": "check responsive layout"},
            }
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(
            f.check == "dimension_sets" and f.severity == "ok"
            for f in report.findings
        )

    def test_empty_list_is_error_not_absent(self, tmp_path) -> None:
        """A falsy non-mapping (``[]``) is the wrong type, not "no sets".

        The old ``if not raw`` treated ``[]``/``""``/``0`` as absent and
        reported OK, hiding a schema violation from the diagnostic.
        """
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = []
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "error"
            for f in report.findings
        )

    def test_empty_mapping_is_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = {}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "ok"
            for f in report.findings
        )

    def test_non_mapping_sets_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = ["frontend"]
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "error"
            for f in report.findings
        )

    def test_invalid_set_name_warns(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = {"bad name": {"dimensions": ["correctness"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "warn"
            for f in report.findings
        )

    def test_unknown_dimension_warns(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = {"x": {"dimensions": ["correctness", "nonsense"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "warn"
            for f in report.findings
        )

    def test_focus_outside_set_warns(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = {
            "x": {"dimensions": ["correctness"], "focus": {"security": "hint"}}
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimension_sets" and f.severity == "warn"
            for f in report.findings
        )

    def test_unhashable_dimension_entry_does_not_crash(self, tmp_path) -> None:
        # Regression: a hand-edited config with a non-string (nested list)
        # ``dimensions`` entry used to raise TypeError: unhashable type: 'list'
        # inside the duplicate-detection pass, crashing the whole doctor run.
        # It must degrade to a normal warning (the entry is not a canonical id).
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimension_sets"] = {
            "frontend": {"dimensions": [[], "correctness"]},
        }
        _write_config(project, config)
        report = run_doctor(project)
        dim_set = next(
            f for f in report.findings if f.check == "dimension_sets"
        )
        assert dim_set.severity == "warn"
        assert "unknown dimension(s)" in dim_set.detail


# ---------------------------------------------------------------------------
# _render_summary — warning-state UX (summary must not contradict findings)
# ---------------------------------------------------------------------------


class _CapturingTui:
    """Minimal stand-in for `tui` that records the last method + text."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def empty_line(self) -> None:
        self.lines.append(("empty", ""))

    def error(self, text: str) -> None:
        self.lines.append(("error", text))

    def warning(self, text: str) -> None:
        self.lines.append(("warning", text))

    def success(self, text: str) -> None:
        self.lines.append(("success", text))

    def finished_line(self) -> str:
        return self.lines[-1][1]


def _report_with(*severities: str) -> DoctorReport:
    report = DoctorReport("/fake/project")
    report.findings.extend(
        DoctorFinding(severity=s, check="check", message="msg") for s in severities
    )
    return report


class TestRenderSummary:
    def test_clean_report_says_healthy(self) -> None:
        tui = _CapturingTui()
        _render_summary(tui, _report_with("ok", "ok"))
        assert tui.finished_line() == "Doctor: healthy (2 checks passed)."

    def test_warnings_only_reported_as_nonblocking(self) -> None:
        tui = _CapturingTui()
        _render_summary(tui, _report_with("ok", "warn"))
        line = tui.finished_line()
        assert "warning" in line and "healthy" in line
        assert "non-blocking" in line

    def test_errors_reported_as_failed(self) -> None:
        tui = _CapturingTui()
        _render_summary(tui, _report_with("ok", "error"))
        assert "error" in tui.finished_line()

    def test_mixed_severities_prefer_error_message(self) -> None:
        tui = _CapturingTui()
        _render_summary(tui, _report_with("warn", "error", "ok"))
        assert "error" in tui.finished_line()
        assert "warning" not in tui.finished_line()

    def test_errors_report_passed_check_count(self) -> None:
        tui = _CapturingTui()
        _render_summary(tui, _report_with("ok", "error", "ok"))
        line = tui.finished_line()
        assert "1 error" in line
        assert "2 check(s) passed" in line
        assert "warning" not in line


# ---------------------------------------------------------------------------
# Regression: malformed dimensions / shell-metachar safety net (P1 fixes)
# ---------------------------------------------------------------------------


class TestDoctorDimensionGuard:
    def test_scalar_dimensions_is_error_not_healthy(self, tmp_path) -> None:
        """`dimensions: "correctness"` (scalar) must NOT be reported healthy.

        Previously _dimension_ids silently fell back to the canonical list, so
        a malformed config was reported as "All 9 configured dimension(s) are
        canonical" — contradicting the schema warning.
        """
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = "correctness"
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(
            f.check == "dimensions" and f.severity == "error" for f in report.findings
        )
        assert not any(
            f.check == "dimensions" and f.severity == "ok" for f in report.findings
        )

    def test_missing_dimensions_falls_back_to_canonical(self, tmp_path) -> None:
        """dimensions absent → canonical defaults (schema makes it optional)."""
        project = _make_project(tmp_path)
        config = _base_config()
        config.pop("dimensions", None)
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "dimensions" and f.severity == "ok" for f in report.findings
        )


class TestDoctorCommandMetacharSafetyNet:
    def test_metachars_rejected_without_whitelist(self, tmp_path) -> None:
        """`command_whitelist` absent must not let `pytest; rm -rf /` pass."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {"python": ["pytest; rm -rf /"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(
            f.check == "validation.whitelist" and f.severity == "error"
            for f in report.findings
        )

    def test_clean_command_without_whitelist_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {"python": ["pytest tests/ -q"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(
            f.check == "validation.command_whitelist" and f.severity == "ok"
            for f in report.findings
        )

    def test_metachars_rejected_even_when_whitelisted(self, tmp_path) -> None:
        """Metacharacters are rejected even if a whitelist prefix matches."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {
            "commands": {"python": ["pytest; rm -rf /"]},
            "command_whitelist": ["pytest"],
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()

    def test_metachars_rejected_when_whitelist_malformed(self, tmp_path) -> None:
        """A malformed ``command_whitelist`` (e.g. a bare string) must NOT turn
        off the shell-metacharacter safety net. Before the fix, a string
        whitelist short-circuited both the standalone metachar check and the
        compliance check, letting ``pytest; rm -rf /`` pass a health gate."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {
            "commands": {"python": ["pytest; rm -rf /"]},
            # Bare string instead of a list.
            "command_whitelist": "pytest",
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert report.has_errors()
        assert any(
            f.check == "validation.whitelist" and f.severity == "error"
            for f in report.findings
        )

    def test_malformed_whitelist_still_warns_structure(self, tmp_path) -> None:
        """The structure warning for a non-list whitelist is still emitted even
        when the metachar safety net also fires."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {
            "commands": {"python": ["pytest -q"]},
            "command_whitelist": {"not": "a list"},
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "validation.command_whitelist" and f.severity == "warn"
            for f in report.findings
        )


class TestDoctorPersonalizationTolerance:
    def test_none_dimension_entries_are_skipped_not_flagged(self, tmp_path) -> None:
        """Entries missing a dimension must not be reported as broken.

        Matches scripts/validate.py::validate_personalization_consistency,
        which skips empty/missing dimensions (previously doctor reported a
        misleading "point to disabled dimension None").
        """
        project = _make_project(tmp_path)
        config = _base_config()
        config["personalization"] = {
            "version": "1.0",
            "dimension_focus": [{"focus": "no dimension key"}],
            "known_intentional": [{"file": "a.py", "line": 1, "reason": "x"}],
        }
        _write_config(project, config)
        report = run_doctor(project)
        # A hand-edited entry missing its `dimension` key must NOT be reported
        # as "points to disabled dimension None". (The generic schema check may
        # still warn that the config is missing required personalization
        # fields — that is a separate, legitimate concern and not what this
        # test guards.)
        consistency = next(
            (
                f
                for f in report.findings
                if f.check == "personalization.consistency"
            ),
            None,
        )
        assert consistency is not None
        assert consistency.severity == "ok"

    def test_skill_version_missing_is_ok_with_accurate_message(self, tmp_path) -> None:
        """No recorded skill_version → accurate ok (not a false "matches")."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["onboarding"].pop("skill_version", None)
        _write_config(project, config)
        report = run_doctor(project)
        match = next(
            (f for f in report.findings if f.check == "skill_version"), None
        )
        assert match is not None
        assert match.severity == "ok"
        assert "No recorded" in match.message


# ---------------------------------------------------------------------------
# Fail-open regression: an unsafe whitelist entry must not disable the scan
# ---------------------------------------------------------------------------


class TestWhitelistFailOpen:
    def _config_with_commands(self, commands, whitelist) -> dict:
        config = _base_config()
        config["validation"] = {
            "commands": {"python": commands},
            "command_whitelist": whitelist,
        }
        return config

    def test_unsafe_entry_does_not_mask_command_metachars(self, tmp_path) -> None:
        """A metachar whitelist entry must not make ``pytest; rm -rf /`` pass.

        Before the fix, ``_check_whitelist_compliance`` returned early on the
        first unsafe entry, silently skipping the command-level metachar scan
        (fail-open). Both problems must now be reported.
        """
        project = _make_project(tmp_path)
        _write_config(
            project,
            self._config_with_commands(["pytest; rm -rf /"], ["pytest; oops"]),
        )
        report = run_doctor(project)
        assert report.has_errors()
        assert any(
            f.check == "validation.whitelist" and f.severity == "error"
            for f in report.findings
        )

    def test_whitespace_padded_entry_matches_command(self) -> None:
        """Whitespace-padded whitelist entries must still prefix-match."""
        from iterate_cli.doctor import DoctorReport, _check_whitelist_compliance

        report = DoctorReport("x")
        _check_whitelist_compliance(
            report, [" pytest "], {"python": ["pytest tests/ -q"]}
        )
        assert not report.has_warnings()

    def test_entry_chars_net_runs_without_commands(self, tmp_path) -> None:
        """Metachar whitelist entries are flagged even with no commands."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"command_whitelist": ["pytest; rm"]}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "validation.whitelist" and f.severity == "warn"
            for f in report.findings
        )


class TestDoctorManifestDriftReasons:
    def test_disabled_drift_check_reason(self, tmp_path) -> None:
        """Drift disabled → message says so (not the generic 'not applicable')."""
        project = _make_project(tmp_path)
        _write_config(project, _base_config())  # drift_check: False
        report = run_doctor(project)
        match = next((f for f in report.findings if f.check == "drift"), None)
        assert match is not None
        assert match.severity == "ok"
        assert "drift check is disabled" in match.message

    def test_no_fingerprints_reason(self, tmp_path) -> None:
        """Drift enabled but nothing recorded → 'no fingerprints recorded'."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["onboarding"]["drift_check"] = True
        _write_config(project, config)
        report = run_doctor(project)
        match = next((f for f in report.findings if f.check == "drift"), None)
        assert match is not None
        assert "no fingerprints recorded" in match.message


class TestDoctorInvariants:
    def test_non_mapping_invariants_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = ["nope"]
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "invariants" and f.severity == "error" for f in report.findings
        )

    def test_empty_ensure_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = {"ensure": []}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "invariants.ensure" and f.severity == "error"
            for f in report.findings
        )

    def test_metachar_invariant_command_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = {"commands": {"python": ["pytest; rm -rf /"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "invariants.commands" and f.severity == "error"
            for f in report.findings
        )

    def test_clean_invariants_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = {
            "ensure": ["src/main.py"],
            "commands": {"python": ["pytest -q"]},
        }
        _write_config(project, config)
        report = run_doctor(project)
        assert not report.has_errors()
        assert any(
            f.check == "invariants.commands" and f.severity == "ok"
            for f in report.findings
        )


class TestDoctorIterateMdMarkers:
    def test_missing_markers_warn(self, tmp_path) -> None:
        project = _make_project(tmp_path)  # ITERATE.md is just "# Project\n"
        _write_config(project, _base_config())
        report = run_doctor(project)
        assert any(
            f.check == "iterate.md.markers" and f.severity == "warn"
            for f in report.findings
        )

    def test_present_markers_ok(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        (project / ITERATE_MD).write_text(
            "# Project\n\n"
            "<!-- ITERATE:USER-OWNED:START -->\nmanual\n"
            "<!-- ITERATE:USER-OWNED:END -->\n",
            encoding="utf-8",
        )
        _write_config(project, _base_config())
        report = run_doctor(project)
        assert any(
            f.check == "iterate.md.markers" and f.severity == "ok"
            for f in report.findings
        )


class TestRenderReportStrict:
    """``--strict`` makes warnings blocking for CI gating."""

    def test_warnings_only_non_strict_returns_zero(self, capsys) -> None:
        assert render_report(_report_with("ok", "warn"), json_output=True, strict=False) == 0

    def test_warnings_only_strict_returns_one(self, capsys) -> None:
        assert render_report(_report_with("ok", "warn"), json_output=True, strict=True) == 1

    def test_errors_always_return_one(self, capsys) -> None:
        assert render_report(_report_with("error"), json_output=True, strict=False) == 1


class TestRunDoctorFixFingerprintCaptures:
    """B3: doctor --fix restores missing fingerprints for an onboarded project."""

    def test_captures_missing_fingerprints(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        (project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        # Onboarding record with skill_version but no fingerprints (e.g. an
        # AI-channel/hand-edited onboarding) — drift detection was silently off.
        _write_config(project, _base_config())
        ok, fixes = run_doctor_fix(project)
        assert ok
        assert any("onboarding.fingerprints" in f for f in fixes)
        config = load_onboarding_config(project)
        assert config is not None
        stamps = config["onboarding"]["fingerprints"]
        assert any(entry["path"] == "pyproject.toml" for entry in stamps)

    def test_leaves_existing_fingerprints_untouched(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        (project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        config = _base_config()
        config["onboarding"]["fingerprints"] = [
            {"path": "pyproject.toml", "sha256": "a" * 64}
        ]
        _write_config(project, config)
        ok, fixes = run_doctor_fix(project)
        assert ok
        assert not any("onboarding.fingerprints" in f for f in fixes)


class TestScalarOnboardingConfig:
    """Regression: scalar onboarding value must not crash doctor."""

    def test_doctor_survives_scalar_onboarding(self, tmp_path) -> None:
        """A hand-edited config with ``onboarding: scalar-string`` must not
        raise AttributeError in _check_manifest_drift."""
        project = _make_project(tmp_path)
        # Write a raw YAML with a scalar onboarding value (not a mapping).
        (project / CONFIG_YAML).write_text(
            "onboarding: scalar-string\ndimensions: [correctness]\n",
            encoding="utf-8",
        )
        # Must not raise AttributeError.
        report = run_doctor(project)
        assert not report.has_errors()


class TestMetacharSafetyNetContradiction:
    """C2: metachar errors must not be paired with a contradictory success line."""

    def test_no_contradictory_ok_without_whitelist(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {"python": ["pytest; rm -rf /"]}}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "validation.whitelist" and f.severity == "error"
            for f in report.findings
        )
        assert not any(
            f.check == "validation.command_whitelist" and f.severity == "ok"
            for f in report.findings
        )


class TestScalarSectionsAreErrors:
    """C3: scalar review/git/validation sections are hard errors, not silent success."""

    def test_scalar_review_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, {**_base_config(), "review": "string-scope"})
        report = run_doctor(project)
        assert any(
            f.check == "review.scope" and f.severity == "error"
            for f in report.findings
        )

    def test_scalar_git_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, {**_base_config(), "git": "main"})
        report = run_doctor(project)
        assert any(
            f.check == "git.target_branch" and f.severity == "error"
            for f in report.findings
        )

    def test_scalar_validation_is_error(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, {**_base_config(), "validation": "commands"})
        report = run_doctor(project)
        assert any(
            f.check == "validation.commands" and f.severity == "error"
            for f in report.findings
        )


class TestRunDoctorFixSerializationError:
    """C4: run_doctor_fix must catch yaml.YAMLError on the write path."""

    def test_yaml_error_returns_false(self, tmp_path, monkeypatch) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["onboarding"]["skill_version"] = "99.99.99"
        _write_config(project, config)

        def _boom(data, **kwargs):
            raise yaml.YAMLError("nope")

        monkeypatch.setattr("yaml.safe_dump", _boom)
        ok, fixes = run_doctor_fix(project)
        assert not ok
        assert fixes


class TestRenderNextActionsInvariantsEnsure:
    """C5: invariants.ensure findings map to a next action."""

    def test_invariants_ensure_offers_action(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = {"ensure": []}
        _write_config(project, config)
        report = run_doctor(project)
        assert any(
            f.check == "invariants.ensure" and f.severity == "error"
            for f in report.findings
        )
        render_report(report)
        out = capsys.readouterr().out
        # No ``language`` in the config -> English, matching the rest of the
        # doctor output (the hints used to be hardcoded Chinese).
        assert "invariants config is invalid" in out

    def test_next_actions_follow_configured_language(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = {"ensure": []}
        config["language"] = "zh"
        _write_config(project, config)
        report = run_doctor(project)
        render_report(report)
        out = capsys.readouterr().out
        assert "invariants 配置异常" in out
        assert "invariants config is invalid" not in out

    def test_explicit_language_argument_wins(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["invariants"] = {"ensure": []}
        config["language"] = "zh"
        _write_config(project, config)
        report = run_doctor(project)
        render_report(report, language="en")
        out = capsys.readouterr().out
        assert "invariants config is invalid" in out


# ---------------------------------------------------------------------------
# validation.commands check: multi-module reporting, guard parity, empty=warn
# ---------------------------------------------------------------------------


class TestCheckValidationCommands:
    def _config(self, validation) -> dict:
        return {"validation": validation} if validation is not None else {}

    def test_empty_commands_is_warn_not_error(self) -> None:
        """An onboarded config with no commands: warn, but stay schema-valid.

        guard post-check fails closed on this state; doctor must acknowledge
        it (warn) WITHOUT flipping a brand-new project to unhealthy.
        """
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(report, self._config({"commands": {}}))
        assert not report.has_errors()
        assert report.has_warnings()
        assert any("fail closed" in f.message for f in report.findings)

    def test_all_invalid_modules_reported_not_just_first(self) -> None:
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(
            report,
            self._config(
                {"commands": {"python": "not-a-list", "go": 42, "rust": {}}}
            ),
        )
        assert report.has_errors()
        detail = next(
            f.detail or ""
            for f in report.findings
            if f.check == "validation.commands" and f.severity == "error"
        )
        for module in ("python", "go", "rust"):
            assert module in detail, f"{module!r} missing from {detail!r}"

    def test_non_dict_commands_is_error(self) -> None:
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(
            report, self._config({"commands": "pytest -q"})
        )
        assert report.has_errors()

    def test_non_dict_validation_section_is_error(self) -> None:
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(report, {"validation": "bogus"})
        assert report.has_errors()
        assert any(
            f.check == "validation.commands" and f.severity == "error"
            for f in report.findings
        )

    def test_known_safe_command_passes(self) -> None:
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(
            report, self._config({"commands": {"python": ["pytest -q"]}})
        )
        assert not report.has_errors()
        assert not report.has_warnings()

    def test_unrecognised_tool_is_warn_not_silent_ok(self) -> None:
        """`mytool --check` passes structure but guard will refuse it.

        doctor must not report "healthy" for a config guard deterministically
        fails — the two gates used to disagree.
        """
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(
            report, self._config({"commands": {"python": ["mytool --check"]}})
        )
        assert not report.has_errors()
        assert report.has_warnings()
        assert any("mytool" in (f.detail or "") for f in report.findings)

    def test_metachar_command_is_error(self) -> None:
        """The 6c safety net lives in the whitelist check, not this one.

        `_check_validation_commands` only flags structure/known-safe-tool;
        the shell-metacharacter rejection is `_check_commands_metachars`
        (invoked from `_check_validation_whitelist`). Assert the full
        pipeline so a metachar command can never reach a "healthy" report.
        """
        from iterate_cli.doctor import (
            _check_validation_commands,
            _check_validation_whitelist,
        )

        report = DoctorReport("/fake")
        config = self._config({"commands": {"python": ["pytest; rm -rf /"]}})
        _check_validation_commands(report, config)
        _check_validation_whitelist(report, config)
        assert report.has_errors()
        assert any(
            f.severity == "error" and "validation" in f.check
            for f in report.findings
        )


# ---------------------------------------------------------------------------
# ITERATE.md marker check: unreadable file must not vanish from the report
# ---------------------------------------------------------------------------


class TestCheckIterateMdMarkers:
    def test_missing_markers_is_warning(self, tmp_path: Path) -> None:
        from iterate_cli.doctor import _check_iterate_md_markers

        report = DoctorReport("/fake")
        (tmp_path / ITERATE_MD).write_text("# no markers here\n", encoding="utf-8")
        _check_iterate_md_markers(report, tmp_path)
        assert report.has_warnings()
        assert not report.has_errors()

    def test_valid_markers_is_ok(self, tmp_path: Path) -> None:
        from iterate_cli.doctor import (
            USER_END_MARKER,
            USER_START_MARKER,
            _check_iterate_md_markers,
        )

        report = DoctorReport("/fake")
        (tmp_path / ITERATE_MD).write_text(
            f"# doc\n{USER_START_MARKER}\nmanual\n{USER_END_MARKER}\n",
            encoding="utf-8",
        )
        _check_iterate_md_markers(report, tmp_path)
        assert not report.has_warnings()
        assert not report.has_errors()

    def test_non_utf8_file_is_warned_not_silent(self, tmp_path: Path) -> None:
        """A file doctor cannot read must not produce a clean report.

        Previously the read failure returned early with no finding, giving
        "onboarding ✓ + 0 marker findings" for an unreadable file.
        """
        from iterate_cli.doctor import _check_iterate_md_markers

        report = DoctorReport("/fake")
        (tmp_path / ITERATE_MD).write_bytes(b"\xff\xfe\x00 invalid utf-8")
        _check_iterate_md_markers(report, tmp_path)
        assert report.has_warnings()
        assert any("UTF-8" in f.message for f in report.findings)

    def test_missing_file_is_reported_as_missing_not_utf8(
        self, tmp_path: Path
    ) -> None:
        """A missing ITERATE.md is not an "exists but unreadable" file."""
        from iterate_cli.doctor import _check_iterate_md_markers

        report = DoctorReport("/fake")
        _check_iterate_md_markers(report, tmp_path)
        finding = next(
            f for f in report.findings if f.check == "iterate.md.markers"
        )
        assert finding.severity == "warn"
        assert "missing" in finding.message.lower()
        assert "UTF-8" not in finding.message
        assert "iterate onboard" in finding.detail


# ---------------------------------------------------------------------------
# export_report_json: atomic write + strict parity with the process exit code
# ---------------------------------------------------------------------------


class TestExportReportJson:
    def test_strict_is_threaded_through(self, tmp_path: Path) -> None:
        """A --strict failing run must not export `healthy: true`.

        The export path used to default to strict=False while the process
        itself exited 1, writing a report that contradicted the exit code.
        """
        from iterate_cli.doctor import export_report_json

        report = _report_with("ok", "warn")
        out = tmp_path / "report.json"
        export_report_json(report, out, strict=True)
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["healthy"] is False
        assert payload["strict"] is True

    def test_non_strict_warnings_report_healthy(self, tmp_path: Path) -> None:
        from iterate_cli.doctor import export_report_json

        report = _report_with("ok", "warn")
        out = tmp_path / "report.json"
        export_report_json(report, out, strict=False)
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["healthy"] is True
        assert payload["strict"] is False

    def test_writes_are_atomic_no_tmp_left_behind(self, tmp_path: Path) -> None:
        from iterate_cli.doctor import export_report_json

        out = tmp_path / "nested" / "report.json"
        export_report_json(_report_with("ok"), out)
        assert out.is_file()
        leftovers = list(out.parent.glob("*.tmp"))
        assert leftovers == [], f"temp files left behind: {leftovers}"

    def test_overwrites_existing_report(self, tmp_path: Path) -> None:
        from iterate_cli.doctor import export_report_json

        out = tmp_path / "report.json"
        out.write_text("stale", encoding="utf-8")
        export_report_json(_report_with("error"), out)
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["healthy"] is False


# ---------------------------------------------------------------------------
# doctor standalone main(): --strict / --json-out wiring
# ---------------------------------------------------------------------------


class TestDoctorStandaloneMain:
    def test_strict_flags_export_and_exit_code(self, tmp_path: Path, capsys) -> None:
        """doctor.main --strict --json-out must agree with each other."""
        from iterate_cli.doctor import main as doctor_main

        project = _make_project(tmp_path)
        config = _base_config()
        config["validation"] = {"commands": {}}
        _write_config(project, config)
        out = tmp_path / "report.json"
        code = doctor_main(
            ["-p", str(project), "--strict", "--json-out", str(out)]
        )
        capsys.readouterr()
        payload = json.loads(out.read_text(encoding="utf-8"))
        # The empty-commands finding is a warning; --strict makes it blocking,
        # so both the process exit code and the exported file must say so.
        assert payload["healthy"] is False
        assert code == 1

    def test_json_out_failure_returns_one(self, tmp_path: Path, capsys) -> None:
        from iterate_cli.doctor import main as doctor_main

        project = _make_project(tmp_path)
        blocker = tmp_path / "blocker"
        blocker.write_text("I am a file, not a directory\n", encoding="utf-8")
        code = doctor_main(
            ["-p", str(project), "--json-out", str(blocker / "report.json")]
        )
        captured = capsys.readouterr()
        assert code == 1
        assert "failed to write JSON report" in captured.out + captured.err


# ---------------------------------------------------------------------------
# Hand-edited config values that are UNHASHABLE (list/dict instead of scalar)
#
# Regression: `language: [zh]` / `reasoning_effort: {a: 1}` / `review.scope:
# [full]` raised `TypeError: unhashable type` inside the membership test, so
# the tool whose entire job is diagnosing broken configs crashed on one.
# `doctor --fix` hit the same crash on a separate code path.
# ---------------------------------------------------------------------------


class TestUnhashableConfigValuesDoNotCrashDoctor:
    def test_language_list_is_a_warning(self) -> None:
        from iterate_cli.doctor import _check_language

        report = DoctorReport("/fake")
        _check_language(report, {"language": ["zh"]})
        assert report.has_warnings()
        assert any(f.check == "language" for f in report.findings)

    def test_language_dict_is_a_warning(self) -> None:
        from iterate_cli.doctor import _check_language

        report = DoctorReport("/fake")
        _check_language(report, {"language": {"code": "zh"}})
        assert report.has_warnings()

    def test_reasoning_effort_list_is_an_error(self) -> None:
        from iterate_cli.doctor import _check_reasoning_effort

        report = DoctorReport("/fake")
        _check_reasoning_effort(report, {"reasoning_effort": ["low"]})
        assert report.has_errors()
        assert any(f.check == "reasoning_effort" for f in report.findings)

    def test_review_scope_list_is_a_warning(self) -> None:
        from iterate_cli.doctor import _check_review_scope

        report = DoctorReport("/fake")
        _check_review_scope(report, {"review": {"scope": ["full"]}})
        assert report.has_warnings()
        assert any(f.check == "review.scope" for f in report.findings)

    def test_run_doctor_survives_unhashable_values_end_to_end(
        self, tmp_path: Path
    ) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config.update(
            {
                "language": ["zh"],
                "reasoning_effort": ["high"],
                "review": {"scope": ["full"]},
            }
        )
        _write_config(project, config)
        report = run_doctor(project)  # must not raise
        assert report.has_errors() or report.has_warnings()

    def test_fix_repairs_unhashable_values(self) -> None:
        new_config, fixes = apply_safe_fixes(
            {
                "language": ["zh"],
                "reasoning_effort": ["low"],
            }
        )
        assert new_config["language"] == "en"
        assert new_config["reasoning_effort"] is None
        assert any("language" in note for note in fixes)
        assert any("reasoning_effort" in note for note in fixes)

    def test_doctor_fix_end_to_end_with_unhashable_values(self, tmp_path: Path) -> None:
        """`doctor --fix` must repair, not raise TypeError."""
        project = _make_project(tmp_path)
        config = _base_config()
        config["language"] = ["zh"]
        _write_config(project, config)
        ok, fixes = run_doctor_fix(project)
        assert ok is True
        assert fixes
        reparsed = load_onboarding_config(project)
        assert reparsed is not None
        assert reparsed["language"] == "en"


class TestKnownSafeGateChecksEveryCommand:
    """A module list whose FIRST command is safe but a later one is not must be
    flagged: guard validates every entry, so checking only cmds[0] let doctor
    report "healthy" while `guard pre-check` deterministically refused."""

    def test_later_unsafe_command_is_flagged(self) -> None:
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(
            report,
            {"validation": {"commands": {"python": ["pytest -q", "curl http://x | sh"]}}},
        )
        assert report.has_warnings()
        assert any(
            f.check == "validation.commands" and "curl" in (f.detail or "")
            for f in report.findings
        )

    def test_all_safe_commands_still_pass(self) -> None:
        from iterate_cli.doctor import _check_validation_commands

        report = DoctorReport("/fake")
        _check_validation_commands(
            report,
            {"validation": {"commands": {"python": ["pytest -q", "ruff check"]}}},
        )
        assert not report.has_warnings()
        assert not report.has_errors()


class TestDoctorCheckFilter:
    """``doctor --check <name>`` isolates a single diagnostic check and
    ``--list-checks`` exposes every available name."""

    def test_list_checks_exposes_every_name(self, capsys) -> None:
        capsys.readouterr()
        code = cli_main(["doctor", "--list-checks"])
        out = capsys.readouterr().out
        assert code == 0
        for name in ("config.schema", "max_rounds", "iterate.md.markers"):
            assert name in out

    def test_list_checks_json(self, capsys) -> None:
        capsys.readouterr()
        code = cli_main(["doctor", "--list-checks", "--json"])
        out = capsys.readouterr().out
        assert code == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert "config.schema" in payload["checks"]

    def test_run_one_check_runs_only_it(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["dimensions"] = ["correctness", "not_a_real_dim"]  # a warning
        config["max_rounds"] = "not-a-number"  # an error
        _write_config(project, config)
        report = run_doctor(project, checks={"max_rounds"})
        checks = {f.check for f in report.findings}
        # Only max_rounds runs (plus silent-preamble errors); dimensions is not
        # evaluated at all.
        assert "max_rounds" in checks
        assert "dimensions" not in checks
        assert report.has_errors()

    def test_run_one_check_still_explains_a_preamble_error(self, tmp_path) -> None:
        # Requesting a config-dependent check on a project whose config is
        # corrupt must surface the parse error so the blocker is explained.
        project = _make_project(tmp_path)
        (project / CONFIG_YAML).write_text("dimensions: [broken", encoding="utf-8")
        report = run_doctor(project, checks={"max_rounds"})
        assert report.has_errors()
        assert any(f.check == "config.parse" and f.severity == "error"
                   for f in report.findings)

    def test_request_only_onboarding(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project, checks={"onboarding"})
        checks = {f.check for f in report.findings}
        assert checks == {"onboarding"}

    def test_unknown_check_name_raises(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        import pytest as _pytest

        with _pytest.raises(ValueError, match="unknown doctor check"):
            run_doctor(project, checks={"not-a-check"})

    def test_empty_filter_runs_nothing(self, tmp_path) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project, checks=set())
        assert report.findings == []

    def test_cli_unknown_check_exits_two(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        capsys.readouterr()
        code = cli_main(["doctor", "-p", str(project), "--check", "bogus"])
        err = capsys.readouterr().err
        assert code == 2
        assert "unknown doctor check" in err

    def test_cli_check_json_contract(self, tmp_path, capsys) -> None:
        project = _make_project(tmp_path)
        config = _base_config()
        config["max_rounds"] = 5  # a valid value so the check records an "ok"
        _write_config(project, config)
        capsys.readouterr()
        code = cli_main(["doctor", "-p", str(project), "--check", "max_rounds", "--json"])
        out = capsys.readouterr().out
        assert code == 0
        payload = json.loads(out)
        checks = {f["check"] for f in payload["findings"]}
        assert "max_rounds" in checks
        assert payload["has_errors"] is False

    def test_empty_check_is_a_usage_error_not_a_silent_pass(
        self, tmp_path, capsys
    ) -> None:
        """`--check ""` (or ",") must NOT run zero checks and exit 0.

        A templated `--check ${CHECKS}` that expands empty previously produced
        an empty filter set, ran no checks at all, and returned a healthy exit
        code — silently disabling the gate. It is now a usage error (exit 2).
        """
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        capsys.readouterr()
        code = cli_main(["doctor", "-p", str(project), "--check", ""])
        err = capsys.readouterr().err
        assert code == 2
        assert "requires at least one check name" in err

    def test_empty_check_json_emits_one_document_and_exits_two(
        self, tmp_path, capsys
    ) -> None:
        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        capsys.readouterr()
        code = cli_main(
            ["doctor", "-p", str(project), "--check", ",", "--json"]
        )
        out = capsys.readouterr().out
        assert code == 2
        payload = json.loads(out)  # exactly one JSON document on stdout
        assert payload["healthy"] is False
        assert payload["blocking"] is True
        assert "no check names given" in payload["error"]


class TestExportReportJsonLeavesNoTempFiles:
    def test_unique_tmp_is_cleaned_up(self, tmp_path: Path) -> None:
        from iterate_cli.doctor import export_report_json

        project = _make_project(tmp_path)
        _write_config(project, _base_config())
        report = run_doctor(project)
        out = tmp_path / "nested" / "report.json"
        export_report_json(report, out, strict=False)
        assert out.is_file()
        # No stray "*.tmp" siblings (the old fixed-name tmp could collide and
        # was left behind when write_text failed).
        assert list(out.parent.glob("*.tmp")) == []
