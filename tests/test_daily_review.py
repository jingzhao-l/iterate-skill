"""Regression tests from the 2026-12-23 full review + the SARIF output feature.

Each test names the concrete failure it prevents; see CHANGELOG 3.25.0.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from iterate_cli.cli import main as cli_main


def _init_project(root: Path, capsys) -> Path:
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (root / "tests").mkdir()
    capsys.readouterr()
    assert cli_main(["init", "-p", str(root), "--yes"]) == 0
    capsys.readouterr()
    return root


# ---------------------------------------------------------------------------
# YAML safety helpers
# ---------------------------------------------------------------------------


class TestYamlSafety:
    def test_duplicate_keys_detected_at_any_depth(self) -> None:
        from iterate_cli.yaml_safety import find_duplicate_keys

        text = "git:\n  target_branch: main\ngit:\n  target_branch: dev\n"
        assert find_duplicate_keys(text) == ["git"]

        nested = "validation:\n  commands:\n    pytest: [a]\n    pytest: [b]\n"
        assert find_duplicate_keys(nested) == ["pytest"]

    def test_unique_and_invalid_yaml_report_no_duplicates(self) -> None:
        from iterate_cli.yaml_safety import find_duplicate_keys

        assert find_duplicate_keys("a: 1\nb:\n  c: 2\n") == []
        assert find_duplicate_keys("a: [unclosed\n") == []

    def test_shared_alias_is_not_circular_but_self_reference_is(self) -> None:
        from iterate_cli.yaml_safety import has_circular_reference

        shared = {"a": {"x": 1}}
        shared["b"] = shared["a"]
        assert has_circular_reference(shared) is False

        loop: dict = {}
        loop["self"] = loop
        assert has_circular_reference(loop) is True

        listed: list = []
        listed.append(listed)
        assert has_circular_reference(listed) is True
        assert has_circular_reference([1, {"k": "v"}]) is False

    def test_circular_config_is_reported_not_traceback(self, tmp_path: Path, capsys) -> None:
        (tmp_path / "iterate.config.yaml").write_text(
            "goal: &g {a: *g}\n", encoding="utf-8"
        )
        code = cli_main(["config", "get", "goal", "--json", "-p", str(tmp_path)])
        out = capsys.readouterr().out
        assert code == 1
        assert "could not be parsed" in json.loads(out)["error"]

    def test_config_set_refuses_duplicate_keys_and_leaves_file_untouched(
        self, tmp_path: Path, capsys
    ) -> None:
        original = "git:\n  target_branch: main\ngit:\n  target_branch: dev\n"
        path = tmp_path / "iterate.config.yaml"
        path.write_text(original, encoding="utf-8")

        code = cli_main(["config", "set", "max_rounds", "5", "-p", str(tmp_path)])
        captured = capsys.readouterr()
        assert code == 1
        assert "duplicate key" in captured.err
        assert path.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# CLI contract / extra arguments
# ---------------------------------------------------------------------------


class TestCliContract:
    def test_help_json_uses_the_dedicated_refusal(self, capsys) -> None:
        code = cli_main(["help", "--json"])
        captured = capsys.readouterr()
        assert code == 2
        assert "not supported for 'help'" in json.loads(captured.out)["error"]

    def test_template_list_rejects_extra_argument(self, capsys) -> None:
        assert cli_main(["template", "list", "extra"]) == 2
        captured = capsys.readouterr()
        assert "unexpected argument" in captured.err

        assert cli_main(["template", "list", "extra", "--json"]) == 2
        assert "error" in json.loads(capsys.readouterr().out)

    def test_backup_list_rejects_extra_argument(self, tmp_path: Path, capsys) -> None:
        assert cli_main(["backup", "list", "foo", "-p", str(tmp_path)]) == 2
        captured = capsys.readouterr()
        assert "unexpected argument" in captured.err


# ---------------------------------------------------------------------------
# Show / config robustness
# ---------------------------------------------------------------------------


class TestShowRobustness:
    def test_malformed_section_is_surfaced_in_json(
        self, tmp_path: Path, capsys
    ) -> None:
        _init_project(tmp_path, capsys)
        cfg_path = tmp_path / "iterate.config.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["git"] = "legacy"
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

        code = cli_main(["show", "--json", "-p", str(tmp_path)])
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert any("git" in w for w in payload["config_warnings"])

    def test_date_keys_do_not_crash_json_or_tui(
        self, tmp_path: Path, capsys
    ) -> None:
        _init_project(tmp_path, capsys)
        cfg_path = tmp_path / "iterate.config.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["validation"] = {"commands": {date(2024, 1, 1): ["pytest"]}}
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

        json_code = cli_main(["show", "--json", "-p", str(tmp_path)])
        payload = json.loads(capsys.readouterr().out)
        assert json_code == 0
        assert "2024-01-01" in payload["config"]["validation"]["commands"]

        tui_code = cli_main(["show", "--no-banner", "-p", str(tmp_path)])
        captured = capsys.readouterr()
        assert tui_code == 0
        assert "2024-01-01" in captured.out + captured.err


# ---------------------------------------------------------------------------
# Personalization preservation
# ---------------------------------------------------------------------------


class TestPersonalizationPreservation:
    def test_manual_restricted_bullets_survive_load_and_render(
        self, tmp_path: Path
    ) -> None:
        from iterate_cli.generator import USER_END_MARKER, USER_START_MARKER
        from iterate_cli.personalize import (
            RESTRICTED_SECTION_HEADER,
            PersonalizationData,
            load_personalization_from_iterate_md,
        )

        manual = (
            f"{USER_START_MARKER}\n\n"
            f"{RESTRICTED_SECTION_HEADER}\n\n"
            "- `secrets/**`\n- `vendor/**`\n- never edit generated files\n\n"
            f"{USER_END_MARKER}\n"
        )
        (tmp_path / "ITERATE.md").write_text(manual, encoding="utf-8")

        _notes, _conventions, preserved = load_personalization_from_iterate_md(tmp_path)
        data = PersonalizationData(protected_paths=["legacy/**"], preserved_md=preserved)
        rendered = data.to_user_md_sections()

        assert "`legacy/**`" in rendered
        assert "`secrets/**`" in rendered
        assert "`vendor/**`" in rendered
        assert "never edit generated files" in rendered

    def test_header_inside_code_fence_does_not_delete_user_content(self) -> None:
        from iterate_cli.personalize import merge_user_sections

        existing = (
            "```markdown\n"
            "## 禁区与风险区 / Restricted & Risk Areas\n"
            "example line kept\n"
            "```\n\n"
            "## My Manual Notes\n\nkeep me\n"
        )
        merged = merge_user_sections(existing, "")
        assert "example line kept" in merged
        assert "keep me" in merged

    def test_ctrl_c_between_writes_rolls_back_config(
        self, tmp_path: Path, capsys, monkeypatch
    ) -> None:
        from iterate_cli import generator
        from iterate_cli.generator import USER_END_MARKER, USER_START_MARKER
        from iterate_cli.personalize import PersonalizationData, save_personalization

        config_path = tmp_path / "iterate.config.yaml"
        original = "max_rounds: 3\n"
        config_path.write_text(original, encoding="utf-8")
        (tmp_path / "ITERATE.md").write_text(
            f"# P\n\n{USER_START_MARKER}\n\nhi\n\n{USER_END_MARKER}\n",
            encoding="utf-8",
        )

        real_write = generator.atomic_write
        calls = {"n": 0}

        def flaky(path, content):
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt
            real_write(path, content)

        monkeypatch.setattr(generator, "atomic_write", flaky)
        with pytest.raises(KeyboardInterrupt):
            save_personalization(
                tmp_path,
                PersonalizationData(
                    protected_paths=["legacy/**"], iterate_notes=["a note"]
                ),
            )
        assert config_path.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Small validators
# ---------------------------------------------------------------------------


def test_dimension_set_name_rejects_trailing_newline() -> None:
    from iterate_cli.dimension_sets import is_valid_set_name

    assert is_valid_set_name("frontend") is True
    assert is_valid_set_name("frontend\n") is False


def test_config_bool_accepts_yaml_on_off() -> None:
    from iterate_cli.configcmd import ConfigValueError, _parse_bool

    assert _parse_bool("on") is True
    assert _parse_bool("off") is False
    assert _parse_bool("TRUE") is True
    with pytest.raises(ConfigValueError):
        _parse_bool("maybe")
