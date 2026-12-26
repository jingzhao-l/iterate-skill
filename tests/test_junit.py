"""Tests for ``iterate report --format junit`` (JUnit XML for CI dashboards)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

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
        "strict": True,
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


def test_build_maps_severities_counts_and_properties() -> None:
    from iterate_cli.junit import build_junit

    root = build_junit(_payload())
    assert root.tag == "testsuites"
    assert root.attrib["tests"] == "3"
    assert root.attrib["failures"] == "1"
    assert root.attrib["errors"] == "1"

    suite = root.find("testsuite")
    assert suite is not None
    assert suite.attrib["name"] == "iterate.doctor"
    assert suite.attrib["timestamp"] == "2026-01-01T00:00:00Z"

    props = {
        p.attrib["name"]: p.attrib["value"]
        for p in suite.findall("properties/property")
    }
    assert props["iterate.project"] == "/tmp/p"
    assert props["iterate.skill_version"] == "9.9.9"
    assert props["iterate.strict"] == "true"
    assert props["iterate.blocking"] == "true"

    cases = suite.findall("testcase")
    assert [c.attrib["name"] for c in cases] == [
        "ok.check",
        "config.test",
        "iterate.md.markers",
    ]
    assert cases[0].find("failure") is None and cases[0].find("error") is None
    error = cases[1].find("error")
    assert error is not None
    assert error.attrib["type"] == "error"
    assert error.attrib["message"] == "bad config"
    assert error.text == "bad config\nfix it"
    failure = cases[2].find("failure")
    assert failure is not None
    assert failure.attrib["type"] == "warning"
    assert failure.text == "no markers"


def test_render_is_valid_xml_and_escapes_hostile_values() -> None:
    from iterate_cli.junit import render_junit

    payload = _payload()
    payload["doctor"]["findings"] = [
        {
            "severity": "error",
            "check": 'bad<check>&"quote"',
            "message": "line\x00 one <two> & three",
            "detail": "detail\x1b[31m red \ud800",
        }
    ]
    text = render_junit(payload)
    assert text.startswith("<?xml")
    root = ET.fromstring(text)
    case = root.find("testsuite/testcase")
    assert case is not None
    assert case.attrib["name"] == 'bad<check>&"quote"'
    error = case.find("error")
    assert error is not None
    assert error.attrib["message"] == "line one <two> & three"
    assert error.text == "line one <two> & three\ndetail[31m red "
    assert "\x00" not in text and "\x1b" not in text


def test_build_handles_empty_and_malformed_findings() -> None:
    from iterate_cli.junit import build_junit

    root = build_junit({"summary": {}})
    assert root.attrib["tests"] == "0"
    assert root.attrib["failures"] == "0"
    assert root.attrib["errors"] == "0"
    suite = root.find("testsuite")
    assert suite is not None and len(suite.findall("testcase")) == 0

    root = build_junit({"doctor": {"findings": ["not-a-dict", {}]}})
    suite = root.find("testsuite")
    assert suite is not None and len(suite.findall("testcase")) == 2
    assert root.attrib["errors"] == "0"


def test_cli_emits_single_xml_document_and_matches_exit_code(
    tmp_path: Path, capsys
) -> None:
    _init_project(tmp_path, capsys)
    with (tmp_path / "pyproject.toml").open("a", encoding="utf-8") as handle:
        handle.write("\n# drift\n")
    capsys.readouterr()

    code = cli_main(["report", "--format", "junit", "-p", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    root = ET.fromstring(out)
    assert root.tag == "testsuites"
    suite = root.find("testsuite")
    assert suite is not None
    assert int(suite.attrib["failures"]) >= 1
    assert suite.attrib["errors"] == "0"
    # Every testcase is backed by a real doctor finding, not a synthetic pass.
    assert int(suite.attrib["tests"]) == len(suite.findall("testcase"))

    strict_code = cli_main(
        ["report", "--format", "junit", "--strict", "-p", str(tmp_path)]
    )
    capsys.readouterr()
    assert strict_code == 1


def test_cli_error_findings_become_error_elements(tmp_path: Path, capsys) -> None:
    _init_project(tmp_path, capsys)
    (tmp_path / "iterate.config.yaml").write_text("goal: [broken\n", encoding="utf-8")
    capsys.readouterr()

    code = cli_main(["report", "--format", "junit", "-p", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 1
    suite = ET.fromstring(out).find("testsuite")
    assert suite is not None
    assert int(suite.attrib["errors"]) >= 1
    assert suite.findall("testcase/error")


def test_cli_out_force_and_json_conflict(tmp_path: Path, capsys) -> None:
    _init_project(tmp_path, capsys)
    target = tmp_path / "iterate-junit.xml"

    code = cli_main(
        ["report", "--format", "junit", "--out", str(target), "-p", str(tmp_path)]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == ""
    assert ET.parse(target).getroot().tag == "testsuites"

    refused = cli_main(
        ["report", "--format", "junit", "--out", str(target), "-p", str(tmp_path)]
    )
    assert refused == 2
    assert "refusing to overwrite existing file" in capsys.readouterr().err

    forced = cli_main(
        [
            "report",
            "--format",
            "junit",
            "--out",
            str(target),
            "--force",
            "-p",
            str(tmp_path),
        ]
    )
    assert forced == 0
    capsys.readouterr()

    conflict = cli_main(
        ["report", "--json", "--format", "junit", "-p", str(tmp_path)]
    )
    assert conflict == 2
    assert "different documents" in json.loads(capsys.readouterr().out)["error"]
