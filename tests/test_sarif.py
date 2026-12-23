"""Tests for ``iterate report --format sarif`` (SARIF 2.1.0 for Code scanning)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from iterate_cli.cli import main as cli_main


def _init_project(root: Path, capsys) -> Path:
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (root / "tests").mkdir()
    capsys.readouterr()
    assert cli_main(["init", "-p", str(root), "--yes"]) == 0
    capsys.readouterr()
    return root


def _payload() -> dict:
    return {
        "project": "/tmp/p",
        "skill_version": "9.9.9",
        "generated_at": "2026-01-01T00:00:00Z",
        "summary": {"blocking": True, "health": "errors"},
        "doctor": {
            "findings": [
                {"severity": "ok", "check": "ok.check", "message": "fine", "detail": ""},
                {
                    "severity": "error",
                    "check": "config.test",
                    "message": "bad config",
                    "detail": "fix it",
                },
                {
                    "severity": "warn",
                    "check": "iterate.md.markers",
                    "message": "no markers",
                    "detail": "",
                },
            ]
        },
    }


def test_builds_valid_sarif_with_mapped_levels_and_locations() -> None:
    from iterate_cli.sarif import build_sarif

    sarif = build_sarif(_payload())
    assert sarif["version"] == "2.1.0"
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["version"] == "9.9.9"
    assert [r["id"] for r in run["tool"]["driver"]["rules"]] == [
        "config.test",
        "iterate.md.markers",
    ]
    results = run["results"]
    assert [r["level"] for r in results] == ["error", "warning"]
    assert (
        results[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        == "iterate.config.yaml"
    )
    assert (
        results[1]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        == "ITERATE.md"
    )
    assert "bad config\nfix it" == results[0]["message"]["text"]
    assert results[0]["partialFingerprints"]["iterate/v1"]


def test_fingerprints_are_stable_and_exclude_timestamps() -> None:
    from iterate_cli.sarif import build_sarif

    assert build_sarif(_payload())["runs"][0]["results"] == (
        build_sarif(_payload())["runs"][0]["results"]
    )


def test_cli_emits_single_sarif_document(tmp_path: Path, capsys) -> None:
    _init_project(tmp_path, capsys)
    with (tmp_path / "pyproject.toml").open("a", encoding="utf-8") as handle:
        handle.write("\n# drift\n")
    capsys.readouterr()

    code = cli_main(["report", "--format", "sarif", "-p", str(tmp_path)])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["version"] == "2.1.0"
    assert payload["runs"][0]["tool"]["driver"]["name"] == "iterate"
    assert payload["runs"][0]["results"]


def test_cli_strict_exit_code_matches_report(tmp_path: Path, capsys) -> None:
    _init_project(tmp_path, capsys)
    with (tmp_path / "pyproject.toml").open("a", encoding="utf-8") as handle:
        handle.write("\n# drift\n")
    capsys.readouterr()

    code = cli_main(["report", "--format", "sarif", "--strict", "-p", str(tmp_path)])
    capsys.readouterr()
    assert code == 1


def test_cli_out_writes_file_and_json_conflict_is_usage_error(
    tmp_path: Path, capsys
) -> None:
    _init_project(tmp_path, capsys)
    target = tmp_path / "out.sarif"
    code = cli_main(
        ["report", "--format", "sarif", "--out", str(target), "-p", str(tmp_path)]
    )
    capsys.readouterr()
    assert code == 0
    assert json.loads(target.read_text(encoding="utf-8"))["version"] == "2.1.0"

    conflict = cli_main(["report", "--json", "--format", "sarif", "-p", str(tmp_path)])
    assert conflict == 2
    assert "different documents" in json.loads(capsys.readouterr().out)["error"]
