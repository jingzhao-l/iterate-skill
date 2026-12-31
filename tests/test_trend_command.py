"""Tests for ``iterate trend`` — project health history.

The CLI could already answer "how healthy is this project now?" (``report``),
but not "is it getting better or worse than last time?". These tests pin the
whole new contract: snapshot shape, idempotent recording, tolerant reads of a
corrupt history, prune/clear safety, the latest-vs-previous diff, the
``--json`` one-document promise, and CLI discoverability.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from iterate_cli.cli import main as cli_main
from iterate_cli.trend import (
    DEFAULT_LIMIT,
    SCHEMA_VERSION,
    TREND_DIR,
    TREND_FILENAME,
    append_snapshot,
    build_snapshot,
    build_trend_payload,
    compare,
    load_entries,
    run_trend,
    trend_path,
)

_NOW = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)


def _run(project: Path, *args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(["trend", "--no-banner", "-p", str(project), *args])
    return code, out.getvalue(), err.getvalue()


def _entry(
    *,
    recorded_at: str = "2026-11-30T08:00:00Z",
    health: str = "healthy",
    passed: int = 10,
    warnings: int = 0,
    errors: int = 0,
    failing: dict[str, str] | None = None,
) -> dict:
    return {
        "schema": SCHEMA_VERSION,
        "recorded_at": recorded_at,
        "skill_version": "3.20.0",
        "health": health,
        "passed": passed,
        "warnings": warnings,
        "errors": errors,
        "blocking": errors > 0,
        "drift": "none",
        "onboarded": True,
        "config_error": False,
        "dimensions": ["code-quality"],
        "features": [],
        "failing_checks": failing or {},
        "digest": f"digest-{recorded_at}",
    }


def _write_entries(project: Path, entries: list[dict]) -> Path:
    path = trend_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(entry, sort_keys=True) + "\n" for entry in entries),
        encoding="utf-8",
    )
    return path


class TestSnapshot:
    def test_snapshot_captures_report_fields(self, tmp_path: Path) -> None:
        snapshot = build_snapshot(tmp_path, now=_NOW)
        assert snapshot["schema"] == SCHEMA_VERSION
        assert snapshot["recorded_at"] == "2026-12-01T08:00:00Z"
        assert snapshot["health"] in {"healthy", "warnings", "errors"}
        assert isinstance(snapshot["failing_checks"], dict)
        assert snapshot["digest"]

    def test_digest_ignores_timestamp_and_version(self, tmp_path: Path) -> None:
        first = build_snapshot(tmp_path, now=_NOW)
        later = build_snapshot(
            tmp_path, now=datetime(2026, 12, 2, 9, 30, tzinfo=timezone.utc)
        )
        assert first["digest"] == later["digest"]
        assert first["recorded_at"] != later["recorded_at"]

    def test_digest_changes_when_health_changes(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
        before = build_snapshot(tmp_path, now=_NOW)
        (tmp_path / "ITERATE.md").write_text("# broken\n", encoding="utf-8")
        after = build_snapshot(tmp_path, now=_NOW)
        assert before["digest"] != after["digest"]


class TestRecord:
    def test_record_appends_one_line(self, tmp_path: Path) -> None:
        code = run_trend(tmp_path, "record", json_output=True)
        assert code == 0
        path = trend_path(tmp_path)
        assert path.is_file()
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["schema"] == SCHEMA_VERSION

    def test_record_is_idempotent_without_force(self, tmp_path: Path) -> None:
        assert run_trend(tmp_path, "record", json_output=True) == 0
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_trend(tmp_path, "record", json_output=True)
        assert code == 0
        payload = json.loads(out.getvalue())
        assert payload["status"] == "unchanged"
        assert len(trend_path(tmp_path).read_text(encoding="utf-8").splitlines()) == 1

    def test_record_force_appends_duplicate(self, tmp_path: Path) -> None:
        assert run_trend(tmp_path, "record", json_output=True) == 0
        assert run_trend(tmp_path, "record", force=True, json_output=True) == 0
        assert len(trend_path(tmp_path).read_text(encoding="utf-8").splitlines()) == 2

    def test_record_trims_to_max_entries(self, tmp_path: Path, monkeypatch) -> None:
        import iterate_cli.trend as trend_module

        monkeypatch.setattr(trend_module, "MAX_ENTRIES", 2)
        for index in range(4):
            append_snapshot(
                tmp_path, _entry(recorded_at=f"2026-11-{20 + index}T08:00:00Z")
            )
        entries, _ = load_entries(tmp_path)
        assert len(entries) == 2
        assert entries[-1]["recorded_at"] == "2026-11-23T08:00:00Z"

    def test_record_uses_shared_state_directory(self, tmp_path: Path) -> None:
        run_trend(tmp_path, "record", json_output=True)
        assert (tmp_path / TREND_DIR / TREND_FILENAME).is_file()

    def test_record_reports_actual_stored_count_when_history_is_trimmed(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The reported count must match what is actually stored.

        Regression: `count` / "snapshot #N" used len(entries)+1, so once
        history hit MAX_ENTRIES every new record claimed an ever-growing
        snapshot number while the file stayed capped.
        """
        import iterate_cli.trend as trend_module

        monkeypatch.setattr(trend_module, "MAX_ENTRIES", 2)

        code, out, _err = _run(tmp_path, "record", "--json")
        assert code == 0
        assert json.loads(out)["count"] == 1

        code, out, _err = _run(tmp_path, "record", "--force", "--json")
        assert code == 0
        assert json.loads(out)["count"] == 2

        code, out, _err = _run(tmp_path, "record", "--force", "--json")
        assert code == 0
        payload = json.loads(out)
        assert payload["count"] == 2
        entries, _ = load_entries(tmp_path)
        assert len(entries) == 2

        code, out, _err = _run(tmp_path, "record", "--force")
        assert code == 0
        assert "snapshot #2" in out
        assert "snapshot #3" not in out


class TestList:
    def test_empty_history_is_an_advisory_success(self, tmp_path: Path) -> None:
        code, out, _err = _run(tmp_path, "list")
        assert code == 0
        assert "no snapshots yet" in out
        assert not trend_path(tmp_path).exists()

    def test_empty_history_json_is_one_document(self, tmp_path: Path) -> None:
        code, out, _err = _run(tmp_path, "--json")
        assert code == 0
        payload = json.loads(out)
        assert payload["entries"] == []
        assert payload["delta"] is None
        assert payload["next_actions"] == ["iterate trend record"]

    def test_timeline_renders_every_entry(self, tmp_path: Path) -> None:
        _write_entries(
            tmp_path,
            [
                _entry(recorded_at="2026-11-29T08:00:00Z", passed=9, warnings=1),
                _entry(recorded_at="2026-11-30T08:00:00Z", passed=10),
            ],
        )
        code, out, _err = _run(tmp_path)
        assert code == 0
        assert "2026-11-29" in out
        assert "2026-11-30" in out
        # Time distinguishes two snapshots recorded on the same day.
        assert "08:00" in out

    def test_unreadable_history_is_an_actionable_error(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from pathlib import Path as _Path

        _write_entries(tmp_path, [_entry()])

        def _boom(self, *args, **kwargs):
            raise PermissionError("denied")

        monkeypatch.setattr(_Path, "read_text", _boom)
        code, out, _err = _run(tmp_path, "--json")
        assert code == 1
        assert "could not read" in json.loads(out)["error"]

    def test_state_dir_that_is_a_file_is_reported(self, tmp_path: Path) -> None:
        (tmp_path / TREND_DIR).write_text("not a directory\n", encoding="utf-8")
        code, out, _err = _run(tmp_path, "--json")
        assert code == 1
        assert "not a directory" in json.loads(out)["error"]

    def test_limit_keeps_newest_entries(self, tmp_path: Path) -> None:
        _write_entries(
            tmp_path,
            [
                _entry(recorded_at="2026-11-28T08:00:00Z"),
                _entry(recorded_at="2026-11-29T08:00:00Z"),
                _entry(recorded_at="2026-11-30T08:00:00Z"),
            ],
        )
        payload = build_trend_payload(tmp_path, limit=2)
        assert [entry["recorded_at"] for entry in payload["entries"]] == [
            "2026-11-29T08:00:00Z",
            "2026-11-30T08:00:00Z",
        ]

    def test_corrupt_lines_are_skipped_and_counted(self, tmp_path: Path) -> None:
        path = _write_entries(tmp_path, [_entry()])
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("{not json}\n")
            handle.write('{"recorded_at": "x"}\n')
        code, out, err = _run(tmp_path, "--json")
        assert code == 0
        payload = json.loads(out)
        assert payload["summary"]["skipped"] == 2
        assert len(payload["entries"]) == 1
        assert "corrupt" in err

    def test_non_utf8_bytes_do_not_crash(self, tmp_path: Path) -> None:
        path = trend_path(tmp_path)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe garbage\n" + json.dumps(_entry()).encode() + b"\n")
        code, out, _err = _run(tmp_path, "--json")
        assert code == 0
        assert json.loads(out)["summary"]["skipped"] == 1

    def test_default_limit_is_exported(self) -> None:
        assert DEFAULT_LIMIT >= 1


class TestDelta:
    def test_no_previous_snapshot_has_no_delta(self) -> None:
        delta = compare(None, _entry())
        assert delta["available"] is False
        assert delta["regression"] is False

    def test_detects_new_and_resolved_failures(self) -> None:
        previous = _entry(
            health="warnings", warnings=1, failing={"drift": "warn"}
        )
        current = _entry(
            health="warnings",
            warnings=2,
            failing={"drift": "warn", "config.schema": "warn"},
        )
        delta = compare(previous, current)
        assert delta["new_failures"] == ["config.schema"]
        assert delta["resolved"] == []
        assert delta["warnings"] == 1

        fixed = compare(current, _entry(health="healthy", failing={}))
        assert fixed["resolved"] == ["config.schema", "drift"]

    def test_escalation_from_warn_to_error_is_a_regression(self) -> None:
        previous = _entry(health="warnings", warnings=1, failing={"drift": "warn"})
        current = _entry(health="errors", errors=1, failing={"drift": "error"})
        delta = compare(previous, current)
        assert delta["escalated"] == ["drift"]
        assert delta["regression"] is True

    def test_improvement_is_not_a_regression(self) -> None:
        previous = _entry(
            health="errors", errors=1, failing={"config.schema": "error"}
        )
        current = _entry(health="healthy")
        delta = compare(previous, current)
        assert delta["regression"] is False
        assert delta["resolved"] == ["config.schema"]


class TestPruneAndClear:
    def test_prune_keeps_newest(self, tmp_path: Path) -> None:
        _write_entries(
            tmp_path,
            [
                _entry(recorded_at=f"2026-11-{20 + index}T08:00:00Z")
                for index in range(5)
            ],
        )
        code, out, _err = _run(tmp_path, "prune", "--keep", "2", "--json")
        assert code == 0
        payload = json.loads(out)
        assert payload["removed"] == 3
        assert payload["kept"] == 2
        entries, _ = load_entries(tmp_path)
        assert entries[-1]["recorded_at"] == "2026-11-24T08:00:00Z"

    def test_prune_rejects_non_positive_keep(self, tmp_path: Path) -> None:
        _write_entries(tmp_path, [_entry()])
        code, out, _err = _run(tmp_path, "prune", "--keep", "0", "--json")
        assert code == 2
        assert "--keep" in json.loads(out)["error"]
        assert len(load_entries(tmp_path)[0]) == 1

    def test_clear_requires_confirmation(self, tmp_path: Path) -> None:
        _write_entries(tmp_path, [_entry()])
        code, out, _err = _run(tmp_path, "clear", "--json")
        assert code == 2
        assert "clear --yes" in json.loads(out)["error"]
        assert trend_path(tmp_path).is_file()

    def test_clear_with_yes_deletes_history(self, tmp_path: Path) -> None:
        _write_entries(tmp_path, [_entry(), _entry()])
        code, out, _err = _run(tmp_path, "clear", "--yes", "--json")
        assert code == 0
        assert json.loads(out)["removed"] == 2
        assert not trend_path(tmp_path).exists()

    def test_clear_on_missing_history_is_a_no_op(self, tmp_path: Path) -> None:
        code, out, _err = _run(tmp_path, "clear", "--yes", "--json")
        assert code == 0
        assert json.loads(out)["removed"] == 0


class TestCliWiring:
    def test_trend_is_listed_in_help(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli_main(["--help"])
        assert exc.value.code == 0
        assert "trend" in out.getvalue()

    def test_trend_help_documents_actions(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli_main(["trend", "--help"])
        assert exc.value.code == 0
        text = out.getvalue()
        for verb in ("list", "record", "prune", "clear"):
            assert verb in text

    def test_unknown_action_is_a_usage_error(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit) as exc:
            cli_main(["trend", "bogus", "-p", str(tmp_path)])
        assert exc.value.code == 2
        assert run_trend(tmp_path, "bogus", json_output=True) == 2

    def test_action_typo_suggests_the_closest_verb(self, tmp_path: Path) -> None:
        err = io.StringIO()
        with pytest.raises(SystemExit), contextlib.redirect_stderr(err):
            cli_main(["trend", "recrod", "-p", str(tmp_path)])
        assert "did you mean 'record'" in err.getvalue()

    def test_json_record_then_list_roundtrip(self, tmp_path: Path) -> None:
        code, out, _err = _run(tmp_path, "record", "--json")
        assert code == 0
        recorded = json.loads(out)
        assert recorded["status"] == "recorded"

        code, out, _err = _run(tmp_path, "--json")
        assert code == 0
        payload = json.loads(out)
        assert len(payload["entries"]) == 1
        assert payload["latest"]["recorded_at"] == recorded["entry"]["recorded_at"]

    def test_missing_project_still_honours_json_contract(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli_main(
                ["trend", "--json", "-p", "/nonexistent/iterate-trend-project"]
            )
        assert code == 1
        assert "error" in json.loads(out.getvalue())
