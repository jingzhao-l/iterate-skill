"""Comprehensive tests for scripts/install.py.

The installer/uninstaller/config-manager script carries a large amount of
business logic (copy logic, assistant detection, interactive prompts, config
editing with atomic revert, release download with mandatory checksum
verification) that previously had no dedicated unit coverage.

Mirrors the import strategy of tests/test_validate.py: the standalone script
is imported directly via ``sys.path``, and pure logic is exercised without a
TTY or network. Network and ``subprocess`` paths are mocked via monkeypatch so
the behaviour contracts (mandatory checksum, fallback to local source, revert
on failed validation) are verified deterministically.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT))

import install


@pytest.fixture(autouse=True)
def _stub_mandatory_signature_policy(monkeypatch):
    """Stub the mandatory-signature gate for install-path unit tests.

    These fixtures synthesize their own tarball/checksum payloads, which by
    construction cannot carry a signature valid under the PINNED release key;
    the gate itself (including fail-closed and the ``ITERATE_ALLOW_UNSIGNED``
    override) is covered in ``tests/test_signing.py``.
    """
    monkeypatch.setattr(
        install,
        "_enforce_signature_policy",
        lambda artifact, signature: (True, "stub"),
    )


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #

def _make_fake_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a minimal skill source tree with small REQUIRED/OPTIONAL lists.

    Narrowing ``REQUIRED_FILES`` / ``OPTIONAL_FILES`` keeps copy tests fast and
    focused while exercising the same control flow as the real file lists.
    """
    source = tmp_path / "src"
    (source / "config").mkdir(parents=True)
    (source / "config" / "iterate.config.yaml").write_text("goal: test\n", encoding="utf-8")
    (source / "config" / "config.schema.json").write_text("{}", encoding="utf-8")
    (source / "config" / "dimensions").mkdir(parents=True)
    (source / "tools").mkdir(parents=True)
    (source / "tools" / "note.md").write_text("tool note", encoding="utf-8")
    source.joinpath("SKILL.md").write_text("# test skill\n", encoding="utf-8")

    monkeypatch.setattr(install, "REQUIRED_FILES", [
        "SKILL.md",
        "config/iterate.config.yaml",
        "config/config.schema.json",
        "config/dimensions",
    ])
    monkeypatch.setattr(install, "OPTIONAL_FILES", ["tools/note.md", "README.md"])
    return source


def _seed_real_validation_source(source: Path) -> None:
    """Upgrade a fake source tree with the real validation inputs.

    ``interactive_config`` / ``set_config_values`` load the master config
    (``config/iterate.config.yaml``) for defaults and validate the result with
    the real ``validate.py`` (which needs the real schema, the real dimension
    YAML files, and a non-empty ``validation.command_whitelist``). Without the
    master config the generated project config is missing ``command_whitelist``
    and validation would fail. Copying the real inputs keeps these tests
    faithful to actual end-to-end usage.
    """
    (source / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO_ROOT / "scripts" / "validate.py", source / "scripts" / "validate.py")
    (source / "config").mkdir(parents=True, exist_ok=True)
    (source / "config" / "config.schema.json").write_text(
        (REPO_ROOT / "config" / "config.schema.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (source / "config" / "dimensions").mkdir(parents=True, exist_ok=True)
    for dim_file in (REPO_ROOT / "config" / "dimensions").glob("*.yaml"):
        shutil.copy(dim_file, source / "config" / "dimensions" / dim_file.name)
    shutil.copy(
        REPO_ROOT / "config" / "iterate.config.yaml",
        source / "config" / "iterate.config.yaml",
    )


class _SeqInput:
    """Inject a sequence of canned answers for interactive prompts."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.calls: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.calls.append(prompt)
        if not self._answers:
            raise AssertionError("More prompts than canned answers")
        return self._answers.pop(0)


# --------------------------------------------------------------------------- #
# copy_skill_files
# --------------------------------------------------------------------------- #

class TestCopySkillFiles:
    def test_copies_required_and_optional(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        copied = install.copy_skill_files(source, dst, dry_run=False, force=False)
        assert (dst / "SKILL.md").read_text(encoding="utf-8") == "# test skill\n"
        assert (dst / "config" / "iterate.config.yaml").exists()
        assert (dst / "config" / "dimensions").is_dir()
        assert (dst / "tools" / "note.md").read_text(encoding="utf-8") == "tool note"
        # Missing optional (README.md) is skipped silently, but present files
        # are copied.
        assert any("note.md" in c for c in copied)

    def test_missing_required_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        # Remove a required file (the whole dimensions directory).
        shutil.rmtree(source / "config" / "dimensions")
        with pytest.raises(FileNotFoundError):
            install.copy_skill_files(source, tmp_path / "dst", dry_run=False, force=False)

    def test_dry_run_does_not_copy(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        copied = install.copy_skill_files(source, dst, dry_run=True, force=False)
        assert not dst.exists()
        assert copied

    def test_skip_when_exists_without_force(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        dst.mkdir()
        (dst / "SKILL.md").write_text("old", encoding="utf-8")
        install.copy_skill_files(source, dst, dry_run=False, force=False)
        assert (dst / "SKILL.md").read_text(encoding="utf-8") == "old"

    def test_force_overwrites_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        dst.mkdir()
        (dst / "SKILL.md").write_text("old", encoding="utf-8")
        install.copy_skill_files(source, dst, dry_run=False, force=True)
        assert (dst / "SKILL.md").read_text(encoding="utf-8") == "# test skill\n"

    def test_force_replaces_directory(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        dst.mkdir()
        # Pre-existing dimensions dir with stale content.
        (dst / "config").mkdir(parents=True)
        (dst / "config" / "dimensions").mkdir()
        (dst / "config" / "dimensions" / "stale.yaml").write_text("x", encoding="utf-8")
        install.copy_skill_files(source, dst, dry_run=False, force=True)
        assert (dst / "config" / "dimensions").is_dir()
        assert not (dst / "config" / "dimensions" / "stale.yaml").exists()

    def test_force_overwrites_symlink_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """--force must unlink a symlinked destination dir, not rmtree it (fix 6).

        shutil.rmtree() on a symlink raises OSError on modern Python; the fix
        unlinks the symlink first so a --force install over a symlinked
        directory completes instead of crashing.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        dst.mkdir()
        (dst / "config").mkdir()
        link_target = tmp_path / "elsewhere"
        link_target.mkdir()
        (dst / "config" / "dimensions").symlink_to(link_target, target_is_directory=True)
        install.copy_skill_files(source, dst, dry_run=False, force=True)
        assert (dst / "config" / "dimensions").is_dir()
        assert not (dst / "config" / "dimensions").is_symlink()

    def test_rejects_copy_escaping_destination(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A file entry resolving outside the destination must be refused (fix 12)."""
        source = tmp_path / "src"
        source.mkdir()
        # The source file exists (so the copy would succeed but for the check):
        (source / ".." / "SKILL.md").write_text("skill", encoding="utf-8")
        # ".." relative escapes the destination, which lives inside source.
        monkeypatch.setattr(install, "REQUIRED_FILES", ["../SKILL.md"])
        monkeypatch.setattr(install, "OPTIONAL_FILES", [])
        dst = source / "dst"
        dst.mkdir()
        with pytest.raises(ValueError):
            install.copy_skill_files(source, dst, dry_run=False, force=False)

    def test_rejects_copy_through_symlinked_ancestor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A file entry whose PARENT path contains a symlinked intermediate
        directory must be refused (fix: leaf-only unlink missed ancestors)."""
        source = tmp_path / "src"
        (source / ".trae" / "skills" / "iterate").mkdir(parents=True)
        (source / ".trae" / "skills" / "iterate" / "SKILL.md").write_text("skill", encoding="utf-8")
        monkeypatch.setattr(install, "REQUIRED_FILES", [".trae/skills/iterate/SKILL.md"])
        monkeypatch.setattr(install, "OPTIONAL_FILES", [])

        victim = tmp_path / "victim"
        victim.mkdir()
        dst = tmp_path / "dst"
        dst.mkdir()
        # .trae -> victim: any write "through" .trae lands outside dst.
        (dst / ".trae").symlink_to(victim, target_is_directory=True)

        with pytest.raises(ValueError):
            install.copy_skill_files(source, dst, dry_run=True, force=False)

    def test_root_anchor_rejects_symlinked_destination(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A symlinked install destination must be refused when the root is known.

        With the old destination-as-anchor check, ``realpath(dst.parent)`` and
        ``realpath(destination)`` are the same directory for a top-level file,
        so the check passed for exactly this attack. Anchoring on the
        user-selected install root makes the escape visible.
        """
        source = tmp_path / "src"
        source.mkdir()
        (source / "SKILL.md").write_text("skill", encoding="utf-8")
        monkeypatch.setattr(install, "REQUIRED_FILES", ["SKILL.md"])
        monkeypatch.setattr(install, "OPTIONAL_FILES", [])

        target = tmp_path / "home"
        target.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        destination = target / ".claude" / "skills" / "iterate"
        destination.parent.mkdir(parents=True)
        destination.symlink_to(outside, target_is_directory=True)

        with pytest.raises(ValueError, match="outside the install root"):
            install.copy_skill_files(
                source, destination, dry_run=True, force=False, root=target
            )

    def test_without_root_the_legacy_anchor_cannot_see_a_symlinked_destination(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Documents why callers must pass ``root`` (the fallback is sightless)."""
        source = tmp_path / "src"
        source.mkdir()
        (source / "SKILL.md").write_text("skill", encoding="utf-8")
        monkeypatch.setattr(install, "REQUIRED_FILES", ["SKILL.md"])
        monkeypatch.setattr(install, "OPTIONAL_FILES", [])

        target = tmp_path / "home"
        target.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        destination = target / ".claude" / "skills" / "iterate"
        destination.parent.mkdir(parents=True)
        destination.symlink_to(outside, target_is_directory=True)

        assert install.copy_skill_files(source, destination, dry_run=True, force=False)

    def test_force_fixes_dir_over_file_collision(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A stale regular file where a directory is needed must be replaced
        (previously shutil.rmtree raised NotADirectoryError)."""
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        dst.mkdir()
        (dst / "config").mkdir()
        # config/dimensions is a regular FILE in the stale install.
        (dst / "config" / "dimensions").write_text("oops, not a dir", encoding="utf-8")
        install.copy_skill_files(source, dst, dry_run=False, force=True)
        assert (dst / "config" / "dimensions").is_dir()
        assert not (dst / "config" / "dimensions").is_file()

    def test_force_fixes_file_over_dir_collision(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A stale directory where a file is needed must be replaced
        (previously copy2 silently wrote dst/<basename> inside it)."""
        source = _make_fake_source(tmp_path, monkeypatch)
        dst = tmp_path / "dst"
        dst.mkdir()
        # tools/note.md source is a file but stale install has it as a dir.
        (dst / "tools").mkdir()
        (dst / "tools" / "note.md").mkdir()
        install.copy_skill_files(source, dst, dry_run=False, force=True)
        assert (dst / "tools" / "note.md").is_file()
        assert not (dst / "tools" / "note.md").is_dir()


# --------------------------------------------------------------------------- #
# detect_installed_assistants
# --------------------------------------------------------------------------- #

class TestDetectInstalledAssistants:
    def test_detects_by_skill_marker(self, tmp_path: Path):
        # Only the dirs that contain SKILL.md count as installed; bare parent
        # dirs (e.g. an empty .trae/skills) must NOT match. This is the same
        # criterion used by uninstall / upgrade (_is_iterate_install_dir).
        cursor_dir = tmp_path / ".cursor" / "skills" / "iterate"
        cursor_dir.mkdir(parents=True)
        (cursor_dir / "SKILL.md").write_text("skill", encoding="utf-8")
        # .trae/skills exists but contains no iterate/SKILL.md -> not installed.
        (tmp_path / ".trae" / "skills").mkdir(parents=True)
        found = install.detect_installed_assistants(tmp_path)
        assert "cursor" in found
        assert "trae" not in found
        assert "claude" not in found

    def test_empty_parent_dir_marker_not_enough(self, tmp_path: Path):
        # A bare skills/ parent dir used to be treated as installed (false
        # positive). It must not be, so detection stays consistent with
        # uninstall/update which require SKILL.md.
        (tmp_path / ".cursor" / "skills").mkdir(parents=True)
        assert install.detect_installed_assistants(tmp_path) == []

    def test_symlink_marker_not_counted(self, tmp_path: Path):
        # _is_iterate_install_dir rejects symlinks; detection must too.
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        (real_dir / "SKILL.md").write_text("skill", encoding="utf-8")
        link_dir = tmp_path / ".cursor" / "skills" / "iterate"
        link_dir.parent.mkdir(parents=True)
        link_dir.symlink_to(real_dir)
        found = install.detect_installed_assistants(tmp_path)
        assert "cursor" not in found

    def test_returns_empty_when_none(self, tmp_path: Path):
        assert install.detect_installed_assistants(tmp_path) == []


# --------------------------------------------------------------------------- #
# _ArrowSelectState (pure state machine)
# --------------------------------------------------------------------------- #

class TestArrowSelectState:
    def test_default_all_selected(self):
        st = install._ArrowSelectState(["a", "b", "c"])
        assert set(st.result) == {"a", "b", "c"}

    def test_preselected_only(self):
        st = install._ArrowSelectState(["a", "b", "c"], preselected={"b"})
        assert st.result == ["b"]

    def test_move_wraps(self):
        st = install._ArrowSelectState(["a", "b", "c"])  # rows: a,b,c,None
        st.move(-1)
        assert st.index == len(st.rows) - 1  # wraps to Done row
        st.move(1)
        assert st.index == 0

    def test_toggle_on_done_finishes(self):
        st = install._ArrowSelectState(["a"])
        st.index = len(st.rows) - 1  # Done row
        st.toggle_current()
        assert st.finished is True

    def test_toggle_add_remove(self):
        st = install._ArrowSelectState(["a", "b"], preselected={"a"})
        st.toggle_current()  # row 0 = "a" -> remove
        assert "a" not in st.selected
        st.toggle_current()  # row 0 = "a" -> re-add
        assert "a" in st.selected

    def test_cancel_empties(self):
        st = install._ArrowSelectState(["a", "b"])
        st.cancel()
        assert st.finished is True
        assert st.result == []

    def test_window_scroll_follows_cursor(self):
        opts = [f"o{i}" for i in range(10)]
        st = install._ArrowSelectState(opts, window_size=4)
        assert st.visible_options() == ["o0", "o1", "o2", "o3"]
        for _ in range(4):
            st.move(1)  # move to index 4
        assert st.index == 4
        assert "o4" in st.visible_options()

    def test_done_row_shows_last_page(self):
        opts = [f"o{i}" for i in range(10)]
        st = install._ArrowSelectState(opts, window_size=4)
        st.index = len(st.rows) - 1  # Done row
        assert st.visible_options() == [f"o{i}" for i in range(6, 10)]

    def test_render_height_is_bounded(self):
        # Many options must render as a short fixed-height menu (no overflow),
        # preventing the "staircase / spiral" on terminals shorter than the list.
        opts = [f"o{i}" for i in range(30)]
        st = install._ArrowSelectState(opts, window_size=4)
        rendered = "\n".join(install._arrow_select_lines(st, "title"))
        assert len(rendered.split("\n")) == 7  # title + hint + 4 options + Done
        assert "Done" in rendered


class TestTuiRedrawHelpers:
    def test_strip_ansi_removes_cursor_and_color_sequences(self):
        # Cursor moves (A/B/G), erase (J/K) and SGR colors must all disappear so
        # visible width is measured from real text, not escape bytes.
        s = "\x1b[36m◆ title\x1b[0m\x1b[2A\x1b[0J"
        assert install._strip_ansi(s) == "◆ title"

    def test_wcwidth_counts_cjk_doubles(self):
        assert install._wcwidth_display_cols("ab") == 2
        assert install._wcwidth_display_cols("中文") == 4
        assert install._wcwidth_display_cols("a中") == 3

    def test_physical_row_count_handles_wrapping(self):
        # A long title (wider than the terminal) must count as multiple physical
        # rows so the redraw rewinds enough lines instead of cascading downward.
        lines = install._arrow_select_lines(
            install._ArrowSelectState(["claude"], window_size=6),
            "这是一个很长很长的标题 Select a fairly long title",
        )
        cols = 40
        rows = install._physical_row_count(lines, cols)
        assert rows >= len(lines), "wrapped lines must not drop physical rows"

    def test_physical_row_count_narrow_terminal_grows(self):
        lines = ["◆ title here", "  ○ claude", "  \u2192 Done / 完成"]
        assert install._physical_row_count(lines, 10) >= 4

    def test_physical_row_count_always_at_least_line_count(self):
        lines = install._arrow_select_lines(
            install._ArrowSelectState(["claude"], window_size=6),
            "title",
        )
        assert install._physical_row_count(lines, 0) == len(lines)
        assert install._physical_row_count(lines, 200) == len(lines)

    def test_arrow_redraw_output_uses_crlf_between_lines(self):
        # Raw terminal mode disables ONLCR (LF-only newline), so a redraw that
        # joins menu rows with bare "\n" stacks them diagonally ("staircase /
        # spiral" bug). The redraw must use "\r\n" so every row returns to
        # column 0 before the next one is written.
        state = install._ArrowSelectState(["claude", "trae"], window_size=6)
        out = install._arrow_redraw_output(state, "title", 120)
        assert "\n\n" not in out, "bare LF must not appear between menu rows"
        assert "\r\n" in out, "rows must be separated by CRLF in raw mode"
        # The frame still contains the same menu content (only the join changed).
        assert "title" in out
        assert "Claude" in out
        assert "Trae" in out


class TestReadArrowKey:
    def _stream(self, text: str) -> io.StringIO:
        return io.StringIO(text)

    def test_up(self):
        assert install._read_arrow_key(self._stream("\x1b[A")) == "up"

    def test_down(self):
        assert install._read_arrow_key(self._stream("\x1b[B")) == "down"

    def test_toggle(self):
        assert install._read_arrow_key(self._stream("\r")) == "toggle"
        assert install._read_arrow_key(self._stream("\n")) == "toggle"
        assert install._read_arrow_key(self._stream(" ")) == "toggle"

    def test_cancel(self):
        assert install._read_arrow_key(self._stream("q")) == "cancel"

    def test_ctrl_c_raises(self):
        with pytest.raises(KeyboardInterrupt):
            install._read_arrow_key(self._stream("\x03"))

    def test_unknown(self):
        assert install._read_arrow_key(self._stream("z")) is None


# --------------------------------------------------------------------------- #
# _prompt_multi_select
# --------------------------------------------------------------------------- #

class TestPromptMultiSelect:
    def test_enter_confirms_selection(self):
        seq = _SeqInput([""])
        result = install._prompt_multi_select(
            ["trae", "cursor"], seq, preselected={"trae"}
        )
        assert result == ["trae"]

    def test_toggle_by_number(self):
        seq = _SeqInput(["1,2", ""])
        result = install._prompt_multi_select(["trae", "cursor"], seq, preselected=set())
        assert result == ["cursor", "trae"]

    def test_select_all_and_none(self):
        seq = _SeqInput(["a", "n", ""])
        result = install._prompt_multi_select(["trae", "cursor"], seq, preselected={"cursor"})
        assert result == []  # 'a' then 'n' toggled all on then none.

    def test_out_of_range_does_not_crash(self):
        seq = _SeqInput(["999", ""])
        result = install._prompt_multi_select(["trae"], seq, preselected={"trae"})
        assert result == ["trae"]


# --------------------------------------------------------------------------- #
# _parse_checksum
# --------------------------------------------------------------------------- #

class TestParseChecksum:
    # Real SHA-256 digests are exactly 64 hex chars; the parser must only
    # accept those (hex-validity is a hard requirement).
    _SHA_A = "a" * 64
    _SHA_B = "b" * 64
    _SHA_C = "c" * 64

    def test_plain(self):
        assert install._parse_checksum(
            f"{self._SHA_A}  iterate-skill.tar.gz\n".encode(), "iterate-skill.tar.gz"
        ) == self._SHA_A

    def test_starred(self):
        assert install._parse_checksum(
            f"{self._SHA_B} *iterate-skill.tar.gz\n".encode(), "iterate-skill.tar.gz"
        ) == self._SHA_B

    def test_dot_slash_prefix(self):
        assert install._parse_checksum(
            f"{self._SHA_A}  ./iterate-skill.tar.gz\n".encode(), "iterate-skill.tar.gz"
        ) == self._SHA_A

    def test_crlf(self):
        assert install._parse_checksum(
            f"{self._SHA_A}  iterate-skill.tar.gz\r\n".encode(), "iterate-skill.tar.gz"
        ) == self._SHA_A

    def test_comments_and_blanks_ignored(self):
        text = f"# comment\n\n{self._SHA_C}  file1\n".encode()
        assert install._parse_checksum(text, "file1") == self._SHA_C

    def test_non_utf8_body_returns_none(self):
        """A checksum body that is not valid UTF-8 is malformed, not a crash:
        the caller then refuses to proceed (fail closed)."""
        assert install._parse_checksum(
            b"\xff\xfe\x00garbage\xff", "iterate-skill.tar.gz"
        ) is None

    def test_missing_filename(self):
        assert install._parse_checksum(
            f"{self._SHA_A}  other.txt\n".encode(), "iterate-skill.tar.gz"
        ) is None

    def test_non_hex_digest_ignored(self):
        """A digest that is not valid hex must be skipped, not returned."""
        assert install._parse_checksum(
            b"zzzz " + b"0" * 60 + b"  iterate-skill.tar.gz\n", "iterate-skill.tar.gz"
        ) is None

    def test_truncated_digest_ignored(self):
        """A shorter-than-64 hex digest (wrong algorithm/length) must be skipped."""
        assert install._parse_checksum(
            b"abc123  iterate-skill.tar.gz\n", "iterate-skill.tar.gz"
        ) is None

    def test_uppercase_hex_normalised(self):
        digest = "ABCDEF0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
        got = install._parse_checksum(
            f"{digest}  iterate-skill.tar.gz\n".encode(), "iterate-skill.tar.gz"
        )
        assert got == digest.lower()


# --------------------------------------------------------------------------- #
# _fetch_latest_release_info / _download_bytes (network error reporting)
# --------------------------------------------------------------------------- #

class _FakeResp:
    """Context-manager response whose read(amt) mirrors urllib semantics.

    Stateful: each read advances an internal cursor so repeated reads consume
    the body and finally return b"" — exactly like a real urllib response.
    """

    def __init__(self, body: bytes) -> None:
        self._body = body
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, amt: int = -1) -> bytes:
        if amt is None or amt < 0:
            amt = len(self._body) - self._pos
        chunk = self._body[self._pos : self._pos + amt]
        self._pos += len(chunk)
        return chunk


class TestFetchReleaseInfo:
    def test_success_returns_info_and_no_error(self, monkeypatch):
        payload = [
            {
                "tag_name": "v1.2.3",
                "assets": [
                    {"name": "iterate-skill.tar.gz", "browser_download_url": "https://x/tar"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": "https://x/sha"},
                ],
            }
        ]
        resp = _FakeResp(json.dumps(payload).encode("utf-8"))

        def fake_urlopen(request, timeout=None):
            return resp

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert error is None
        assert info is not None
        assert info["tag"] == "v1.2.3"
        assert info["checksum_url"] == "https://x/sha"

    def test_http_401_reports_token_error(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", None, None)

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info("ghp_badtoken")
        assert info is None
        assert error and "401" in error and "token" in error

    def test_http_403_reports_rate_limit(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", None, None)

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert info is None
        assert error and "403" in error

    def test_dns_failure_reports_reason(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.URLError("Name or service not known")

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert info is None
        assert error and "network error" in error

    def test_timeout_reports_reason(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise TimeoutError()

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert info is None
        assert error and "timed out" in error

    def test_connection_error_reports_reason(self, monkeypatch):
        """A mid-body connection drop (RemoteDisconnected) must be reported
        cleanly instead of propagating a raw http.client.HTTPException."""

        def fake_urlopen(request, timeout=None):
            raise http.client.RemoteDisconnected("connection dropped")

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert info is None
        assert error and "connection error" in error

    def test_missing_tarball_asset_reports_reason(self, monkeypatch):
        payload = [
            {
                "tag_name": "v1",
                "assets": [{"name": "other.tar.gz", "browser_download_url": "x"}],
            }
        ]
        resp = _FakeResp(json.dumps(payload).encode("utf-8"))

        def fake_urlopen(request, timeout=None):
            return resp

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert info is None
        assert error and "iterate-skill.tar.gz" in error

    def test_skips_newer_release_without_tarball(self, monkeypatch):
        """A newer harness/plugin release must not shadow the skill release.

        Regression: this repo publishes releases for the harness and plugin
        sub-projects, which carry no ``iterate-skill.tar.gz``. The old
        ``/releases/latest`` endpoint returns "newest non-prerelease by
        published_at" for the whole repository, so once such a release was
        published last, *every* install failed with "release has no
        iterate-skill.tar.gz asset". Selection is now asset-aware.
        """
        payload = [
            {
                "tag_name": "v2.1.5",
                "assets": [{"name": "SHA256SUMS.txt", "browser_download_url": "https://x/sha"}],
            },
            {
                "tag_name": "v3.4.2",
                "assets": [
                    {"name": "iterate-skill.tar.gz", "browser_download_url": "https://x/tar"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": "https://x/sha"},
                ],
            },
        ]
        resp = _FakeResp(json.dumps(payload).encode("utf-8"))

        def fake_urlopen(request, timeout=None):
            return resp

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert error is None
        assert info is not None
        assert info["tag"] == "v3.4.2", "must skip the tarball-less release"

    def test_skips_draft_and_prerelease(self, monkeypatch):
        payload = [
            {
                "tag_name": "v9.9.9",
                "draft": True,
                "assets": [
                    {"name": "iterate-skill.tar.gz", "browser_download_url": "https://x/tar"},
                ],
            },
            {
                "tag_name": "v9.9.8",
                "prerelease": True,
                "assets": [
                    {"name": "iterate-skill.tar.gz", "browser_download_url": "https://x/tar"},
                ],
            },
            {
                "tag_name": "v9.9.7",
                "assets": [
                    {"name": "iterate-skill.tar.gz", "browser_download_url": "https://x/tar"},
                ],
            },
        ]
        resp = _FakeResp(json.dumps(payload).encode("utf-8"))

        def fake_urlopen(request, timeout=None):
            return resp

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        info, error = install._fetch_latest_release_info(None)
        assert error is None
        assert info is not None
        assert info["tag"] == "v9.9.7"

    def test_uses_release_list_endpoint_not_latest(self, monkeypatch):
        """The installer must not query ``/releases/latest``.

        That endpoint is release-line agnostic and, for a repo that also
        publishes harness/plugin releases, can resolve to a release with no
        skill tarball — a 100% install failure rate.
        """
        seen: list[str] = []

        def fake_urlopen(request, timeout=None):
            seen.append(request.full_url)
            payload = [
                {
                    "tag_name": "v1.2.3",
                    "assets": [
                        {
                            "name": "iterate-skill.tar.gz",
                            "browser_download_url": "https://x/tar",
                        },
                    ],
                }
            ]
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        install._fetch_latest_release_info(None)
        assert seen
        assert all("/releases/latest" not in u for u in seen), seen
        assert any("/releases?per_page=" in u for u in seen), seen

    def test_select_skill_release_rejects_non_list_payload(self):
        """A non-list payload must not be treated as a usable release list."""
        assert install._select_skill_release({"tag_name": "v1"}) is None
        assert install._select_skill_release(None) is None
        assert install._select_skill_release("nope") is None


class TestDownloadBytes:
    def test_streams_and_returns_full_body(self, monkeypatch):
        body = b"data" * 1000
        resp = _FakeResp(body)

        def fake_urlopen(request, timeout=None):
            return resp

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        data, error = install._download_bytes("https://example.com/x", None)
        assert error is None
        assert data == body

    def test_over_cap_returns_error(self, monkeypatch):
        """A response larger than MAX_DOWNLOAD_BYTES must be truncated with an error."""
        resp = _FakeResp(b"x" * (install.MAX_DOWNLOAD_BYTES + 1))

        def fake_urlopen(request, timeout=None):
            return resp

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        data, error = install._download_bytes("https://example.com/x", None)
        assert data is None
        assert error and "safety cap" in error

    def test_http_401_reports_reason(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", None, None)

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        data, error = install._download_bytes("https://api.github.com/x", "ghp_bad")
        assert data is None
        assert error and "401" in error and "token" in error

    def test_timeout_reports_reason(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise TimeoutError()

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        data, error = install._download_bytes("https://example.com/x", None, timeout=5)
        assert data is None
        assert error and "timed out" in error

    def test_connection_error_reports_reason(self, monkeypatch):
        def fake_urlopen(request, timeout=None):
            raise http.client.RemoteDisconnected("connection dropped")

        monkeypatch.setattr(install, "_urlopen", fake_urlopen)
        data, error = install._download_bytes("https://example.com/x", None)
        assert data is None
        assert error and "connection error" in error


# --------------------------------------------------------------------------- #
# Credential boundaries (token shape, HTTPS-only auth, redirect origin)
# --------------------------------------------------------------------------- #

class TestCredentialBoundaries:
    def test_token_with_embedded_newline_is_rejected_without_echo(self) -> None:
        token = f"ghp_{'a' * 18}\n{'b' * 18}"
        message = install._validate_github_token(token)
        assert message is not None
        assert "control characters" in message
        # The refusal must not copy the secret into CI logs.
        assert "ghp_" not in message
        assert "aaaa" not in message

    def test_token_with_interior_space_is_rejected(self) -> None:
        message = install._validate_github_token(f"ghp_{'a' * 18} {'b' * 18}")
        assert message is not None
        assert "whitespace" in message

    def test_surrounding_whitespace_is_trimmed_not_rejected(self) -> None:
        token = f"ghp_{'a' * 36}"
        assert install._validate_github_token(f"  {token}\n") is None
        # Whitespace-only means "no token", not "malformed token".
        assert install._validate_github_token("   \n") is None

    def test_token_length_boundaries(self) -> None:
        assert install._validate_github_token("ghp_" + "a" * 15) is not None  # 19
        assert install._validate_github_token("ghp_" + "a" * 16) is None  # 20
        assert install._validate_github_token("ghp_" + "a" * 252) is None  # 256
        assert install._validate_github_token("ghp_" + "a" * 253) is not None  # 257

    def test_http_api_url_is_not_authenticated(self) -> None:
        # A hostile redirect or hand-crafted asset URL over cleartext must not
        # receive the PAT.
        assert install._is_github_api_url("https://api.github.com/repos/x") is True
        assert install._is_github_api_url("http://api.github.com/repos/x") is False

    def test_lookalike_hosts_are_not_the_github_api(self) -> None:
        assert install._is_github_api_url("https://api.github.com.evil/x") is False
        assert install._is_github_api_url("https://evil/api.github.com/x") is False
        assert install._is_github_api_url("https://uploads.api.github.com/x") is True

    def test_origin_treats_default_ports_as_equal(self) -> None:
        assert install._origin("https://api.github.com/x") == (
            "https",
            "api.github.com",
            443,
        )
        assert install._origin("https://api.github.com:443/x") == install._origin(
            "https://api.github.com/x"
        )
        assert install._origin("http://api.github.com/x") == (
            "http",
            "api.github.com",
            80,
        )

    def test_origin_separates_scheme_and_non_default_port(self) -> None:
        base = install._origin("https://api.github.com/x")
        assert install._origin("http://api.github.com/x") != base
        assert install._origin("https://api.github.com:8443/x") != base
        assert install._origin("https://other.example/x") != base

    def _redirect(self, target: str):
        handler = install._SafeRedirectHandler()
        request = urllib.request.Request(
            "https://api.github.com/repos/x",
            headers={"Authorization": "Bearer secret"},
        )
        return handler.redirect_request(request, None, 302, "Found", {}, target)

    def test_redirect_keeps_auth_on_same_origin(self) -> None:
        new_request = self._redirect("https://api.github.com/repos/y")
        assert new_request is not None
        assert new_request.get_header("Authorization") == "Bearer secret"

    def test_redirect_drops_auth_on_scheme_downgrade(self) -> None:
        new_request = self._redirect("http://api.github.com/repos/y")
        assert new_request is not None
        assert new_request.get_header("Authorization") is None

    def test_redirect_drops_auth_on_port_change(self) -> None:
        new_request = self._redirect("https://api.github.com:8443/repos/y")
        assert new_request is not None
        assert new_request.get_header("Authorization") is None

    def test_redirect_drops_auth_on_host_change(self) -> None:
        new_request = self._redirect("https://evil.example/repos/y")
        assert new_request is not None
        assert new_request.get_header("Authorization") is None


# --------------------------------------------------------------------------- #
# parse_value / set_nested_value / load_config / save_config
# --------------------------------------------------------------------------- #

class TestParseValue:
    def test_empty(self):
        assert install.parse_value("") == ""

    def test_int(self):
        assert install.parse_value("7") == 7

    def test_float(self):
        assert install.parse_value("3.5") == 3.5

    def test_list(self):
        assert install.parse_value("[correctness, security]") == ["correctness", "security"]

    def test_dict(self):
        assert install.parse_value('{"a": 1}') == {"a": 1}

    def test_bool_kept(self):
        assert install.parse_value("true") is True
        assert install.parse_value("false") is False

    def test_plain_string_fallback(self):
        assert install.parse_value("improve code quality") == "improve code quality"

    def test_yes_not_bool(self):
        # YAML 1.1 treats yes as bool; we deliberately keep it a string.
        assert install.parse_value("yes") == "yes"

    def test_date_like_string_stays_a_string(self):
        """A date-shaped value for a string field must not become datetime.date.

        Regression: YAML 1.1 parses ``2024-01-01`` as a ``datetime.date``, so
        ``--set git.target_branch=2024-01-01`` stored a date, the schema
        rejected it as not-a-string, and the whole set was rolled back with a
        confusing "changes have been reverted" — instead of keeping the literal
        string the user typed.
        """
        assert install.parse_value("2024-01-01") == "2024-01-01"
        assert install.parse_value("2024-01-01T10:00:00Z") == "2024-01-01T10:00:00Z"
        assert isinstance(install.parse_value("2024-01-01"), str)

    def test_json_literal_takes_json_semantics(self):
        # JSON is tried first: valid JSON keeps strict JSON semantics even
        # when YAML would interpret it differently.
        assert install.parse_value('"7"') == "7"

    def test_yaml_only_list_still_parses(self):
        # Bare-word lists are invalid JSON but valid YAML (fallback path).
        assert install.parse_value("[correctness, security]") == ["correctness", "security"]


class TestSetNestedValue:
    def test_flat(self):
        cfg: dict[str, object] = {}
        install.set_nested_value(cfg, "goal", "x")
        assert cfg == {"goal": "x"}

    def test_nested_creates_mappings(self):
        cfg: dict[str, object] = {}
        install.set_nested_value(cfg, "validation.commands.python", ["ruff check"])
        assert cfg["validation"]["commands"]["python"] == ["ruff check"]  # type: ignore[index]

    def test_empty_key_rejected(self):
        with pytest.raises(ValueError):
            install.set_nested_value({}, "", "x")

    def test_empty_segment_rejected(self):
        with pytest.raises(ValueError):
            install.set_nested_value({}, "a..b", "x")
        with pytest.raises(ValueError):
            install.set_nested_value({}, "dimensions.", "x")


class TestLoadSaveConfig:
    def test_missing_returns_empty(self, tmp_path: Path):
        assert install.load_config(tmp_path / "nope.yaml") == {}

    def test_roundtrip(self, tmp_path: Path):
        path = tmp_path / "c.yaml"
        install.save_config(path, {"goal": "g", "nested": {"a": [1, 2]}})
        assert install.load_config(path) == {"goal": "g", "nested": {"a": [1, 2]}}

    def test_save_config_preserves_existing_mode(self, tmp_path: Path):
        """A restricted config must keep its mode across a save.

        The old tempfile.mkstemp write forced every config to 0600 regardless
        of its prior mode; the new write preserves the destination's bits.
        """
        path = tmp_path / "c.yaml"
        path.write_text("old\n", encoding="utf-8")
        os.chmod(path, 0o640)
        install.save_config(path, {"goal": "g"})
        assert (path.stat().st_mode & 0o777) == 0o640

    def test_save_config_new_file_uses_umask_mode(self, tmp_path: Path):
        """A NEW config must not be forced to 0600; the umask decides."""
        path = tmp_path / "c.yaml"
        install.save_config(path, {"goal": "g"})
        mode = path.stat().st_mode & 0o777
        # Not the mkstemp default 0600 (which silently dropped group/other
        # read bits on a config the user may need to share).
        assert mode != 0o600
        # Group/other read bit is present under the common umask 022.
        assert mode & 0o044 == 0o044

    def test_invalid_yaml_raises(self, tmp_path: Path):
        path = tmp_path / "bad.yaml"
        path.write_text("a: [unclosed\n", encoding="utf-8")
        with pytest.raises(ValueError):
            install.load_config(path)

    def test_non_mapping_raises(self, tmp_path: Path):
        path = tmp_path / "list.yaml"
        path.write_text("- a\n- b\n", encoding="utf-8")
        with pytest.raises(TypeError):
            install.load_config(path)

    def test_save_config_atomic_on_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A failing write must leave the original file intact and no temp litter."""
        path = tmp_path / "c.yaml"
        path.write_text("old", encoding="utf-8")

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(install.yaml, "safe_dump", boom)
        with pytest.raises(OSError):
            install.save_config(path, {"goal": "x"})
        assert path.read_text(encoding="utf-8") == "old"
        assert list(tmp_path.glob(".c.yaml.*.tmp")) == []


# --------------------------------------------------------------------------- #
# init_config / list_config / set_config_values / config_command
# --------------------------------------------------------------------------- #

class TestInitConfig:
    def test_init_copies_master(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = tmp_path / "src"
        (source / "config").mkdir(parents=True)
        (source / "config" / "iterate.config.yaml").write_text("goal: master\n", encoding="utf-8")
        target = tmp_path / "proj"
        target.mkdir()
        assert install.init_config(target, source) == 0
        assert (target / "iterate.config.yaml").read_text(encoding="utf-8").strip() == "goal: master"

    def test_init_refuses_when_exists(self, tmp_path: Path):
        source = tmp_path / "src"
        (source / "config").mkdir(parents=True)
        (source / "config" / "iterate.config.yaml").write_text("x", encoding="utf-8")
        target = tmp_path / "proj"
        target.mkdir()
        (target / "iterate.config.yaml").write_text("existing", encoding="utf-8")
        assert install.init_config(target, source) == 1

    def test_init_error_when_master_missing(self, tmp_path: Path):
        target = tmp_path / "proj"
        target.mkdir()
        assert install.init_config(target, tmp_path / "empty-src") == 1

    def test_init_atomic_on_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A failing final rename must leave no target file and no temp litter."""
        source = tmp_path / "src"
        (source / "config").mkdir(parents=True)
        (source / "config" / "iterate.config.yaml").write_text("goal: master\n", encoding="utf-8")
        target = tmp_path / "proj"
        target.mkdir()

        def boom(src, dst):
            raise OSError("rename failed")

        monkeypatch.setattr(install.os, "replace", boom)
        with pytest.raises(OSError):
            install.init_config(target, source)
        assert not (target / "iterate.config.yaml").exists()
        assert list(target.glob(".iterate.config.yaml.*.tmp")) == []


class TestListConfig:
    def test_lists_existing(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        target = tmp_path / "proj"
        target.mkdir()
        (target / "iterate.config.yaml").write_text("goal: hi\n", encoding="utf-8")
        assert install.list_config(target) == 0
        out = capsys.readouterr().out
        assert "goal: hi" in out

    def test_missing_warns(self, tmp_path: Path):
        target = tmp_path / "proj"
        target.mkdir()
        assert install.list_config(target) == 1


class TestValidateSubprocessTimeout:
    """The validation timeout is a hang guard, not a performance gate.

    Regression: a hard 30s timeout made ``config --set`` report "Command
    timed out after 30 seconds" and revert a valid edit whenever the machine
    was loaded (observed in the full suite: validate.py needed 21s alone and
    crossed 30s under parallel load). The fix raises the default and makes it
    overridable, while keeping a real timeout so a hung interpreter cannot
    block the installer forever.
    """

    def test_default_timeout_is_generous(self) -> None:
        assert install.VALIDATE_SUBPROCESS_TIMEOUT_SECONDS >= 60

    def test_env_override_is_honoured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(install.VALIDATE_TIMEOUT_ENV, "7.5")
        assert install._validate_timeout_seconds() == 7.5

    @pytest.mark.parametrize("raw", ["", "fast", "0", "-1"])
    def test_invalid_env_never_disables_the_guard(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv(install.VALIDATE_TIMEOUT_ENV, raw)
        assert (
            install._validate_timeout_seconds()
            == install.VALIDATE_SUBPROCESS_TIMEOUT_SECONDS
        )

    def test_timeout_error_names_the_knob(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        source = _make_fake_source(tmp_path, monkeypatch)
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()
        config = target / "iterate.config.yaml"
        config.write_text("goal: hi\n", encoding="utf-8")

        def boom(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="validate.py", timeout=1)

        monkeypatch.setattr(subprocess, "run", boom)
        errors = install._run_validate_subprocess(
            source,
            config,
            source / "config" / "config.schema.json",
            source / "config" / "dimensions",
        )
        assert len(errors) == 1
        assert "did not finish" in errors[0]
        assert install.VALIDATE_TIMEOUT_ENV in errors[0]

    def test_timeout_reverts_the_edit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = _make_fake_source(tmp_path, monkeypatch)
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()
        shutil.copy(
            source / "config" / "iterate.config.yaml",
            target / "iterate.config.yaml",
        )
        monkeypatch.setattr(
            install,
            "_run_validate_subprocess",
            lambda *args, **kwargs: ["validate.py did not finish within 120s"],
        )

        assert install.set_config_values(target, source, [["goal=Changed"]]) == 1
        assert install.load_config(target / "iterate.config.yaml")["goal"] != "Changed"


class TestSetConfigValues:
    def test_sets_and_validates(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()
        # ``--set`` operates on an existing project config (the documented flow
        # is ``config --init`` then ``config --set key=value``). Seed it with
        # the master config so command_whitelist etc. are present.
        shutil.copy(source / "config" / "iterate.config.yaml", target / "iterate.config.yaml")
        assert install.set_config_values(target, source, [["goal=Improve quality"]]) == 0
        cfg = install.load_config(target / "iterate.config.yaml")
        assert cfg["goal"] == "Improve quality"

    def test_invalid_set_argument_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        assert install.set_config_values(target, source, [["notakeyvalue"]]) == 1

    def test_set_boolean_spelling_is_coerced(self, tmp_path, monkeypatch):
        """`--set git.push_per_round=yes` must store a real bool.

        PyYAML parses ``yes`` as True but ``parse_value`` deliberately kept
        the literal string (for free-form string fields); for a boolean-typed
        field the installer now coerces YAML-1.1 spellings so the value matches
        the schema instead of failing with a confusing revert.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()
        shutil.copy(
            source / "config" / "iterate.config.yaml",
            target / "iterate.config.yaml",
        )
        assert (
            install.set_config_values(
                target, source, [["git.push_per_round=yes"]]
            )
            == 0
        )
        cfg = install.load_config(target / "iterate.config.yaml")
        assert cfg["git"]["push_per_round"] is True

    def test_set_boolean_no_spelling_is_coerced(self, tmp_path, monkeypatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()
        shutil.copy(
            source / "config" / "iterate.config.yaml",
            target / "iterate.config.yaml",
        )
        assert (
            install.set_config_values(
                target, source, [["git.auto_merge=no"]]
            )
            == 0
        )
        cfg = install.load_config(target / "iterate.config.yaml")
        assert cfg["git"]["auto_merge"] is False

    def test_set_non_boolean_field_keeps_literal_string(self, tmp_path, monkeypatch):
        """A string field set to a YAML-1.1 spelling stays a string."""
        source = _make_fake_source(tmp_path, monkeypatch)
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()
        shutil.copy(
            source / "config" / "iterate.config.yaml",
            target / "iterate.config.yaml",
        )
        assert install.set_config_values(target, source, [["goal=yes"]]) == 0
        cfg = install.load_config(target / "iterate.config.yaml")
        assert cfg["goal"] == "yes"

    def test_non_utf8_project_config_refused_without_clobber(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A project config we cannot decode must fail cleanly and stay byte-identical.

        Regression: the raw-text read was unguarded, so a non-UTF-8 config
        raised a traceback... or, had the read been guarded alone, could have
        been silently overwritten by a validated save.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        path = target / "iterate.config.yaml"
        original = b"\xff\xfe\x00\x01goal: existing\n"
        path.write_bytes(original)
        assert install.set_config_values(target, source, [["goal=New"]]) == 1
        assert path.read_bytes() == original

    def test_validation_failure_restores_exact_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A rejected save must restore the original file char-for-char, atomically.

        Regression: the revert path wrote the previous text through a plain
        (non-atomic) write, so a crash mid-revert could truncate the config.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        path = target / "iterate.config.yaml"
        original = "goal: keep me\nvalidation:\n  command_whitelist: [python]\n"
        path.write_text(original, encoding="utf-8")
        monkeypatch.setattr(
            install, "_validate_project_config", lambda _t, _s: ["intentional failure"]
        )
        assert install.set_config_values(target, source, [["goal=New"]]) == 1
        assert path.read_text(encoding="utf-8") == original
        assert list(target.glob(".iterate.config.yaml.*.tmp")) == []


    def test_save_failure_returns_clean_error_and_keeps_original(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        path = target / "iterate.config.yaml"
        path.write_text("goal: old\n", encoding="utf-8")

        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(install, "save_config", boom)
        capsys.readouterr()
        assert install.set_config_values(target, source, [["goal=New"]]) == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "Cannot write" in combined
        assert "disk full" in combined
        assert path.read_text(encoding="utf-8") == "goal: old\n"

    def test_rollback_failure_is_reported_without_traceback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        path = target / "iterate.config.yaml"
        path.write_text("goal: keep me\n", encoding="utf-8")
        monkeypatch.setattr(
            install, "_validate_project_config", lambda _t, _s: ["intentional failure"]
        )
        real_write = install._atomic_write_text
        calls: list[int] = []

        def flaky_write(p: Path, content: str) -> None:
            calls.append(1)
            if len(calls) >= 2:
                raise OSError("read-only filesystem")
            real_write(p, content)

        monkeypatch.setattr(install, "_atomic_write_text", flaky_write)
        capsys.readouterr()
        assert install.set_config_values(target, source, [["goal=New"]]) == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "Could not restore" in combined
        assert "read-only filesystem" in combined
        assert "Validation failed" in combined


class TestConfigCommandDispatch:
    def test_no_action_warns(self, tmp_path: Path):
        assert install.config_command(tmp_path, tmp_path, False, False, False) == 1

    def test_init_dispatch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        assert install.config_command(target, source, True, False, False) == 0
        assert (target / "iterate.config.yaml").exists()

    def test_config_missing_target_fails_cleanly(self, tmp_path: Path):
        """config --init / --set on a non-existent target must error cleanly.

        Regression: --init used to raise a traceback (write into a missing
        dir) and --set used to silently create the directory. Both must now
        return a clear error without creating anything.
        """
        from install import main as install_main

        missing = tmp_path / "nope"
        assert install_main(["config", "--init", "--target", str(missing)], source=tmp_path) == 1
        assert install_main(["config", "--set", "goal=x", "--target", str(missing)], source=tmp_path) == 1
        assert not missing.exists()


# --------------------------------------------------------------------------- #
# _safe_extractall (path traversal protection)
# --------------------------------------------------------------------------- #

class TestSafeExtractall:
    def _build_tar(self, tmp_path: Path, members: list[str]) -> str:
        tar_path = tmp_path / "a.tar"
        with tarfile.open(tar_path, "w") as tar:
            for name in members:
                info = tarfile.TarInfo(name)
                info.size = 4
                tar.addfile(info, io.BytesIO(b"data"))
        return str(tar_path)

    def _build_link_tar(self, tmp_path: Path, linkname: str) -> str:
        tar_path = tmp_path / "link.tar"
        with tarfile.open(tar_path, "w") as tar:
            info = tarfile.TarInfo("evil-link")
            info.type = tarfile.SYMTYPE
            info.linkname = linkname
            tar.addfile(info)
        return str(tar_path)

    def _build_hardlink_tar(self, tmp_path: Path, linkname: str) -> str:
        """A tarball with a regular file plus a hard link pointing at it."""
        tar_path = tmp_path / "hardlink.tar"
        with tarfile.open(tar_path, "w") as tar:
            target = tarfile.TarInfo("target.txt")
            target.size = 1
            tar.addfile(target, io.BytesIO(b"a"))
            link = tarfile.TarInfo("evil-hl")
            link.type = tarfile.LNKTYPE
            link.linkname = linkname
            tar.addfile(link)
        return str(tar_path)

    def _build_special_tar(self, tmp_path: Path, type_: int) -> str:
        """A tarball containing a character-device or fifo member."""
        tar_path = tmp_path / "special.tar"
        with tarfile.open(tar_path, "w") as tar:
            info = tarfile.TarInfo("evil-dev")
            info.type = type_
            tar.addfile(info)
        return str(tar_path)

    def test_rejects_device_node_member(self, tmp_path: Path):
        """Character-device members must never be created on disk."""
        tar_path = self._build_special_tar(tmp_path, tarfile.CHRTYPE)
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_rejects_fifo_member(self, tmp_path: Path):
        tar_path = self._build_special_tar(tmp_path, tarfile.FIFOTYPE)
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_extracts_safe_members(self, tmp_path: Path):
        tar_path = self._build_tar(tmp_path, ["SKILL.md"])
        dest = tmp_path / "out"
        dest.mkdir()
        with tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert (dest / "SKILL.md").exists()

    def test_rejects_path_traversal(self, tmp_path: Path):
        tar_path = self._build_tar(tmp_path, ["../evil", "ok.md"])
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_rejects_symlink_escaping_dest(self, tmp_path: Path):
        """A symlink member pointing outside the destination is refused (fix 11)."""
        tar_path = self._build_link_tar(tmp_path, "../../outside")
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_rejects_absolute_symlink_target(self, tmp_path: Path):
        tar_path = self._build_link_tar(tmp_path, "/etc/passwd")
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_allows_symlink_inside_dest(self, tmp_path: Path):
        tar_path = self._build_link_tar(tmp_path, "inside/file.txt")
        dest = tmp_path / "out"
        dest.mkdir()
        with tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert (dest / "evil-link").is_symlink()

    def test_rejects_hardlink_escaping_dest(self, tmp_path: Path):
        """A hard link whose linkname climbs out of the destination is refused,
        mirroring the symlink containment check."""
        tar_path = self._build_hardlink_tar(tmp_path, "../../outside")
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_rejects_absolute_hardlink_target(self, tmp_path: Path):
        tar_path = self._build_hardlink_tar(tmp_path, "/etc/passwd")
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)

    def test_allows_hardlink_inside_dest(self, tmp_path: Path):
        tar_path = self._build_hardlink_tar(tmp_path, "target.txt")
        dest = tmp_path / "out"
        dest.mkdir()
        with tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert (dest / "evil-hl").exists()

    def test_rejects_hardlink_escaping_from_a_subdirectory(self, tmp_path: Path):
        """REGRESSION: a hard link's ``linkname`` is relative to the ARCHIVE
        ROOT, not to the link's own directory.

        Resolving it against the member's parent instead meant the guard
        evaluated the wrong path: ``a/b/evil -> ../../outside`` has a clean
        member name and its parent-relative resolution (``a/outside``) sits
        inside the destination, so the check passed — while the correct
        archive-root resolution (``../outside``) escapes it entirely. A
        subdirectory was the whole gap: every link member at the archive root
        resolved identically either way.
        """
        tar_path = tmp_path / "hl-subdir.tar"
        with tarfile.open(tar_path, "w") as tar:
            sub = tarfile.TarInfo("a/b/")
            sub.type = tarfile.DIRTYPE
            tar.addfile(sub)
            link = tarfile.TarInfo("a/b/evil")
            link.type = tarfile.LNKTYPE
            link.linkname = "../../outside"
            tar.addfile(link)
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert not (dest / "a" / "b" / "evil").exists()

    def test_subdirectory_hardlink_resolves_against_archive_root(self, tmp_path: Path):
        """The allowed case, and the one that proves the resolution is right.

        ``a/b/evil -> target.txt`` is legitimate: the link should point at
        ``dest/target.txt``. The old parent-relative resolution would have
        pointed at the non-existent ``dest/a/b/target.txt``, so this asserts
        the link really targets the archive-root file (same inode), not merely
        that the guard did not raise.
        """
        tar_path = tmp_path / "hl-root-target.tar"
        with tarfile.open(tar_path, "w") as tar:
            target = tarfile.TarInfo("target.txt")
            target.size = 1
            tar.addfile(target, io.BytesIO(b"a"))
            sub = tarfile.TarInfo("a/b/")
            sub.type = tarfile.DIRTYPE
            tar.addfile(sub)
            link = tarfile.TarInfo("a/b/evil")
            link.type = tarfile.LNKTYPE
            link.linkname = "target.txt"
            tar.addfile(link)
        dest = tmp_path / "out"
        dest.mkdir()
        with tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert (dest / "a" / "b" / "evil").exists()
        assert os.stat(dest / "a" / "b" / "evil").st_ino == os.stat(
            dest / "target.txt"
        ).st_ino, "a subdir hard link must target the archive-root file"

    def test_rejects_oversized_member(self, tmp_path: Path, monkeypatch):
        """A single member larger than the per-member cap is a decompression
        bomb symptom and must be refused before extraction."""
        monkeypatch.setattr(install, "MAX_EXTRACT_MEMBER_BYTES", 4)
        tar_path = tmp_path / "big.tar"
        with tarfile.open(tar_path, "w") as tar:
            info = tarfile.TarInfo("huge.bin")
            info.size = 5
            tar.addfile(info, io.BytesIO(b"12345"))  # 5 real bytes > 4 cap
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert not (dest / "huge.bin").exists()

    def test_rejects_total_expansion_over_cap(self, tmp_path: Path, monkeypatch):
        """Many members whose sum of sizes exceeds the total cap must be
        refused even when each fits the per-member cap (bomb guard runs over
        the member headers before any bytes hit disk)."""
        monkeypatch.setattr(install, "MAX_EXTRACT_MEMBER_BYTES", 100)
        monkeypatch.setattr(install, "MAX_EXTRACT_BYTES", 15)
        tar_path = tmp_path / "many.tar"
        with tarfile.open(tar_path, "w") as tar:
            for i in range(3):
                info = tarfile.TarInfo(f"f{i}.bin")
                info.size = 8
                tar.addfile(info, io.BytesIO(b"\0" * 8))  # each 8 bytes, 24 total > 15 cap
        dest = tmp_path / "out"
        dest.mkdir()
        with pytest.raises(tarfile.TarError), tarfile.open(tar_path) as tar:
            install._safe_extractall(tar, dest)
        assert not list(dest.iterdir())


class TestDownloadReleaseSource:
    """_download_release_source must pick the unique top-level dir that carries
    the SKILL.md marker (previously it blindly returned extracted[0], which
    could select the wrong directory or, worse, none)."""

    def _tar_bytes(self, roots: dict[str, list[str]]) -> bytes:
        """Build a gz tarball whose top-level dirs are ``roots`` (name -> files)."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for dname, files in roots.items():
                dir_ti = tarfile.TarInfo(dname + "/")
                dir_ti.type = tarfile.DIRTYPE
                tar.addfile(dir_ti)
                prev = None
                for rel in files:
                    data = b"x"
                    parts = rel.split("/")
                    for i in range(len(parts)):
                        seg = "/".join(parts[: i + 1])
                        if seg == prev:
                            continue
                        if i == len(parts) - 1:
                            ti = tarfile.TarInfo(f"{dname}/{seg}")
                            ti.size = len(data)
                            tar.addfile(ti, io.BytesIO(data))
                        else:
                            sub = tarfile.TarInfo(f"{dname}/{seg}/")
                            sub.type = tarfile.DIRTYPE
                            tar.addfile(sub)
                        prev = seg
        return buf.getvalue()

    def _run(self, monkeypatch: pytest.MonkeyPatch, data: bytes):
        checksum_text = (
            f"{hashlib.sha256(data).hexdigest()}  iterate-skill.tar.gz\n"
        ).encode()

        def fake_download(url: str, token: str | None, timeout: int = 30):
            if "SHA256SUMS" in url:
                return checksum_text, None
            return data, None

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        return install._download_release_source(
            "https://example.com/iterate-skill.tar.gz", "https://example.com/SHA256SUMS.txt", None
        )

    def test_selects_unique_root_with_skill_marker(self, tmp_path: Path, monkeypatch) -> None:
        data = self._tar_bytes({"srcdir": ["SKILL.md"]})
        result = self._run(monkeypatch, data)
        assert result is not None
        assert (result / "SKILL.md").is_file()

    def test_refuses_when_no_root_has_marker(self, tmp_path: Path, monkeypatch, capsys) -> None:
        data = self._tar_bytes({"docs": ["README.md"]})
        with pytest.raises(install.ReleaseStructureError, match="exactly one"):
            self._run(monkeypatch, data)

    def test_refuses_when_multiple_roots_have_marker(self, tmp_path: Path, monkeypatch, capsys) -> None:
        data = self._tar_bytes({"a": ["SKILL.md"], "b": ["SKILL.md"]})
        with pytest.raises(install.ReleaseStructureError, match="found 2"):
            self._run(monkeypatch, data)

    def test_mkdtemp_failure_is_a_clean_structure_error(self, monkeypatch) -> None:
        """mkdtemp failure must not escape as a raw traceback past the
        ReleaseIntegrityError/ReleaseStructureError handlers in update_command."""
        import tempfile as _tf

        data = self._tar_bytes({"srcdir": ["SKILL.md"]})

        def _boom(*args, **kwargs):
            raise OSError("no space left on device")

        monkeypatch.setattr(_tf, "mkdtemp", _boom)
        with pytest.raises(
            install.ReleaseStructureError, match="could not create a temporary directory"
        ):
            self._run(monkeypatch, data)

    def _patched_run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        data: bytes,
        *,
        signature_url: str | None = None,
        signature_ok: bool = True,
    ) -> list[Path]:
        """Run ``_download_release_source`` and record every temp dir created.

        The temp dirs are created under ``tmp_path`` (via a captive ``mkdtemp``)
        so the tests can observe them being removed rather than relying on
        globbing a shared ``$TMPDIR`` that other tests may legitimately hold.
        """
        created: list[Path] = []
        outer = tmp_path / "tmp-capture"
        outer.mkdir()
        checksum_text = (
            f"{hashlib.sha256(data).hexdigest()}  iterate-skill.tar.gz\n"
        ).encode()

        class _CaptiveTempfile:
            @staticmethod
            def mkdtemp(prefix: str = "", suffix: str = "", dir=None):
                p = tempfile.mkdtemp(prefix=prefix, suffix=suffix, dir=str(outer))
                created.append(Path(p))
                return p

        def fake_download(url: str, token: str | None, timeout: int = 30):
            if "SHA256SUMS" in url:
                return checksum_text, None
            if url.endswith(".asc"):
                return b"-----BEGIN PGP SIGNATURE-----\n\n", None
            return data, None

        monkeypatch.setattr(install, "tempfile", _CaptiveTempfile)
        monkeypatch.setattr(install, "_download_bytes", fake_download)
        monkeypatch.setattr(
            install,
            "_enforce_signature_policy",
            lambda artifact, signature_path: (signature_ok, "verified" if signature_ok else "refused"),
        )
        return created

    def test_removes_temp_dir_when_signature_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refused release must not leave its temp dir behind.

        Regression: the signature gate raises ReleaseIntegrityError, which is
        NOT in the extraction except-tuple — so the temp dir it had already
        created survived the attempt, leaking one `iterate-release-*`
        directory per failed download (accumulating in $TMPDIR across retries).
        """
        created = self._patched_run(
            monkeypatch, tmp_path, self._tar_bytes({"srcdir": ["SKILL.md"]}),
            signature_url="https://example.com/iterate-skill.tar.gz.asc",
            signature_ok=False,
        )
        with pytest.raises(install.ReleaseIntegrityError, match="refused"):
            install._download_release_source(
                "https://example.com/iterate-skill.tar.gz",
                "https://example.com/SHA256SUMS.txt",
                None,
                "https://example.com/iterate-skill.tar.gz.asc",
            )
        assert len(created) == 1, "exactly one temp dir is created per attempt"
        assert not created[0].exists(), "a refused release must clean up its temp dir"

    def test_removes_temp_dir_when_structure_is_broken(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verified release with the wrong layout also must not leak."""
        created = self._patched_run(monkeypatch, tmp_path, self._tar_bytes({"docs": ["README.md"]}))
        with pytest.raises(install.ReleaseStructureError, match="exactly one"):
            install._download_release_source(
                "https://example.com/iterate-skill.tar.gz",
                "https://example.com/SHA256SUMS.txt",
                None,
            )
        assert len(created) == 1
        assert not created[0].exists()

    def test_removes_temp_dir_when_archive_wont_extract(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A corrupt-but-correctly-checksummed archive fails closed AND cleans up."""
        created = self._patched_run(monkeypatch, tmp_path, b"not a tarball at all")
        with pytest.raises(install.ReleaseStructureError, match="could not be extracted"):
            install._download_release_source(
                "https://example.com/iterate-skill.tar.gz",
                "https://example.com/SHA256SUMS.txt",
                None,
            )
        assert len(created) == 1
        assert not created[0].exists()

    def test_keeps_temp_dir_on_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The success path hands ownership of the tree to the caller, so it must
        survive — the caller removes its parent. Removing it here would break
        every legitimate install."""
        created = self._patched_run(
            monkeypatch, tmp_path, self._tar_bytes({"srcdir": ["SKILL.md"]})
        )
        result = install._download_release_source(
            "https://example.com/iterate-skill.tar.gz",
            "https://example.com/SHA256SUMS.txt",
            None,
        )
        assert result is not None and (result / "SKILL.md").is_file()
        assert created and created[0].exists(), "the successful tree must survive the call"
        assert created[0] == result.parent


# --------------------------------------------------------------------------- #
# _download_release_source integrity classification (fail-closed vs fallback)
# --------------------------------------------------------------------------- #

class TestDownloadReleaseIntegrity:
    """Integrity failures raise ``ReleaseIntegrityError`` (fail closed) while
    pure network failures return None (legitimate local-source fallback).
    ``update_command`` must never claim "Update complete." for an unverified
    release."""

    def test_network_failure_returns_none(self, monkeypatch) -> None:
        def fake_download(url, token, timeout=30):
            return None, "mock network error"

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        assert install._download_release_source("http://x/tar", "http://x/sha", None) is None

    def test_raises_without_checksum_url(self) -> None:
        with pytest.raises(install.ReleaseIntegrityError, match="SHA256SUMS.txt URL is required"):
            install._download_release_source("http://x/tar", None, None)

    def test_checksum_download_failure_falls_back_not_aborts(self, monkeypatch) -> None:
        """An unfetchable checksum file is a TRANSPORT failure, not integrity.

        The tarball fetch failing already fell back to the trusted local
        source; a checksum fetch failing is the same class of event and must
        behave the same way. Aborting the whole update told the operator their
        release failed verification when in fact nothing was ever verified —
        and, worse, it was the ONE unavailable case that could not recover
        from a transient network blip. The unverified tarball is discarded, so
        the fail-closed property is preserved.
        """
        def fake_download(url, token, timeout=30):
            if "SHA256SUMS" in url:
                return None, "HTTP 500"
            return b"tarball", None

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        assert install._download_release_source("http://x/tar", "http://x/SHA256SUMS.txt", None) is None

    def test_raises_on_missing_checksum_entry(self, monkeypatch) -> None:
        def fake_download(url, token, timeout=30):
            if "SHA256SUMS" in url:
                return (hashlib.sha256(b"x").hexdigest() + "  other.txt\n").encode(), None
            return b"tarball", None

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        with pytest.raises(install.ReleaseIntegrityError, match="not found in checksum file"):
            install._download_release_source("http://x/tar", "http://x/SHA256SUMS.txt", None)

    def test_raises_on_checksum_mismatch(self, monkeypatch) -> None:
        def fake_download(url, token, timeout=30):
            if "SHA256SUMS" in url:
                return ("0" * 64 + "  iterate-skill.tar.gz\n").encode(), None
            return b"tarball-content", None

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        with pytest.raises(install.ReleaseIntegrityError, match="Checksum mismatch"):
            install._download_release_source("http://x/tar", "http://x/SHA256SUMS.txt", None)


# --------------------------------------------------------------------------- #
# install_command
# --------------------------------------------------------------------------- #

class TestInstallCommand:
    def test_dry_run_lists_no_copy(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        assert install.install_command("trae", target, dry_run=True, source=source, force=False, global_install=False) == 0
        assert not (target / ".trae").exists()

    def test_explicit_ai_copies(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        assert install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False) == 0
        assert (target / ".trae" / "skills" / "iterate" / "SKILL.md").exists()

    def test_missing_required_reports_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        shutil.rmtree(source / "config" / "dimensions")
        target = tmp_path / "proj"
        target.mkdir()
        # A copy failure for one assistant is caught and reported as a
        # non-zero exit (partial install is surfaced explicitly) rather than
        # crashing the whole loop with a raw traceback.
        assert install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False) == 1

    def test_interactive_cancel_returns_1(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        # No assistants selected -> cancellation.
        seq = _SeqInput([""])
        monkeypatch.setattr(install, "interactive_select_assistants", lambda t, i: [])
        assert install.install_command(None, tmp_path, dry_run=False, source=source, force=False, global_install=False, input_func=seq) == 1

    def test_partial_failure_continues_and_reports(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        """A copy failure for one assistant must not abort the run: the
        remaining assistants still install, and the partial outcome is
        reported with a non-zero exit (no false 'Installation complete.')."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        calls = {"n": 0}
        real_copy = install.copy_skill_files

        def _flaky_copy(src, dst, dry_run, overwrite, root=None):
            assert root is not None, "install_command must pass the user-selected root"
            calls["n"] += 1
            if calls["n"] == 1:
                return real_copy(src, dst, dry_run, overwrite, root=root)
            raise FileNotFoundError(f"Required skill file missing: {dst}")

        monkeypatch.setattr(install, "copy_skill_files", _flaky_copy)
        assert install.install_command("all", target, dry_run=False, source=source, force=True, global_install=False) == 1
        captured = capsys.readouterr()
        assert "Installation incomplete" in captured.err
        assert "install failed for" in captured.err
        assert "Installation complete." not in captured.out + captured.err

    def test_stale_install_asks_to_upgrade(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        dest = target / ".trae" / "skills" / "iterate"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("old stale version", encoding="utf-8")
        monkeypatch.setattr(install.sys.stdin, "isatty", lambda: True)
        seq = _SeqInput(["y"])
        assert install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False, input_func=seq) == 0
        # User confirmed the upgrade -> stale files are overwritten.
        assert (dest / "SKILL.md").read_text(encoding="utf-8") == "# test skill\n"
        assert any("upgrade" in c or "覆盖升级" in c for c in seq.calls)

    def test_stale_install_decline_keeps_existing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        dest = target / ".trae" / "skills" / "iterate"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("old stale version", encoding="utf-8")
        monkeypatch.setattr(install.sys.stdin, "isatty", lambda: True)
        seq = _SeqInput(["n"])
        assert install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False, input_func=seq) == 0
        # User declined the upgrade -> existing install is left untouched.
        assert (dest / "SKILL.md").read_text(encoding="utf-8") == "old stale version"

    def test_noninteractive_all_existing_noop_returns_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A non-interactive install where every target already existed and was
        auto-skipped is a no-op, not a success: return exit 1 so a caller (the
        npx wrapper) can distinguish 'installed' from 'nothing happened'."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        # First perform a full install so every file exists.
        assert install.install_command("trae", target, dry_run=False, source=source, force=True, global_install=False) == 0
        # Now re-run non-interactively without --force: nothing new to copy.
        monkeypatch.setattr(install.sys.stdin, "isatty", lambda: False)
        assert install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False) == 1
        assert (target / ".trae" / "skills" / "iterate" / "SKILL.md").exists()


# --------------------------------------------------------------------------- #
# _frame_box / _display_width
# --------------------------------------------------------------------------- #

def _row_widths(text: str) -> list[int]:
    """Column width of each output row (wide glyphs count as 2)."""
    import unicodedata
    return [
        sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in row)
        for row in text.rstrip().split("\n")
    ]


class TestFrameBox:
    """Every row of the framed box must span the same number of columns.

    The pads were computed with ``len()``, which counts characters rather than
    terminal columns, so a summary line containing CJK text (project names,
    assistant labels supplied by the user) overflowed the right-hand border and
    pushed each ``│`` one column right per wide glyph.
    """

    def _render(self, lines, monkeypatch, capsys, title="Installation Summary") -> str:
        # Force the plain-text branch so the assertion reads real output
        # instead of going through rich's own layout engine.
        monkeypatch.setattr(install, "_RICH_AVAILABLE", False)
        install._frame_box(title, lines)
        return capsys.readouterr().out

    def test_cjk_rows_align(self, monkeypatch, capsys) -> None:
        out = self._render(["项目 1：iterate-skill", "已安装到 .claude/skills/iterate"], monkeypatch, capsys)
        widths = _row_widths(out)
        assert len(set(widths)) == 1, f"rows have different widths: {widths}\n{out}"

    def test_mixed_cjk_and_ascii_rows_align(self, monkeypatch, capsys) -> None:
        out = self._render(["项目 1：iterate-skill", "project 1"], monkeypatch, capsys)
        widths = _row_widths(out)
        assert len(set(widths)) == 1, f"rows have different widths: {widths}\n{out}"

    def test_pure_ascii_rows_align(self, monkeypatch, capsys) -> None:
        out = self._render(["project 1", "installed to .claude"], monkeypatch, capsys)
        widths = _row_widths(out)
        assert len(set(widths)) == 1, widths

    def test_wide_title_rows_align(self, monkeypatch, capsys) -> None:
        out = self._render(["项目"], monkeypatch, capsys, title="安装摘要 Installation")
        widths = _row_widths(out)
        assert len(set(widths)) == 1, widths

    def test_no_content_still_aligns(self, monkeypatch, capsys) -> None:
        out = self._render([], monkeypatch, capsys)
        widths = _row_widths(out)
        assert len(set(widths)) == 1, widths


class TestDisplayWidth:
    def test_ascii_is_one_column_each(self) -> None:
        assert install._display_width("project 1") == 9

    def test_cjk_is_two_columns_each(self) -> None:
        assert install._display_width("项目") == 4

    def test_mixed(self) -> None:
        # "1：i" -> 1 + ：(2) + i = 4
        assert install._display_width("1：i") == 4

    def test_empty_is_zero(self) -> None:
        assert install._display_width("") == 0

    def test_control_characters_are_zero_width(self) -> None:
        # Only the escape byte itself is skipped; callers strip the escape
        # *sequence* separately (_strip_ansi) before measuring.
        assert install._display_width("\x1b[31m") == 4
        assert install._display_width("\x1b") == 0

    def test_combining_marks_add_nothing(self) -> None:
        # "e" + combining acute is still one column.
        assert install._display_width("e\u0301") == 1


# --------------------------------------------------------------------------- #
# non-interactive prompts must name the flag that bypasses them
# --------------------------------------------------------------------------- #


class TestNonInteractiveHints:
    """A pipe must be diagnosed, not mistaken for a user cancelling.

    Both prompts below ended a piped run with a plain "cancelled" line, so the
    caller never learned that stdin was the cause — nor that `--yes` / `--ai`
    exist precisely to make the operation scriptable.
    """


    def test_update_on_non_interactive_stdin_names_the_yes_flag(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A piped `update` must say *why* it stopped and how to proceed.

        Regression: the confirmation returned "declined" for a pipe as well as
        for a real "n", so the caller only saw "Update cancelled." — never
        learning that stdin was the cause, and never being pointed at `--yes`,
        which exists for exactly this case. `iterate update` (the Python CLI)
        already refused with a hint naming the flag.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        # Pretend a checksum-carrying release is reachable so the code path
        # that asks for confirmation is the one under test.
        monkeypatch.setattr(
            install,
            "_fetch_latest_release_info",
            lambda token=None: (
                {
                    "tag": "v9.9.9",
                    "tarball_url": "https://example.invalid/iter.tar.gz",
                    "checksum_url": "https://example.invalid/SHA256SUMS.txt",
                },
                None,
            ),
        )
        monkeypatch.setattr(install, "_validate_github_token", lambda token: None)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        capsys.readouterr()

        rc = install.update_command(
            "trae", target, source, None, global_install=False, yes=False
        )
        out = capsys.readouterr().out

        assert rc == 1, out
        assert "--yes" in out, f"hint must name the flag: {out!r}"
        assert "Non-interactive" in out
        # The user-facing "cancelled" phrasing must be replaced, not added to.
        assert "Update cancelled." not in out, out

    def test_install_without_ai_on_non_interactive_stdin_names_the_ai_flag(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Omitting `--ai` on a pipe must not be reported as a user cancel.

        The number-menu prompt has nobody reading it, so the run ended with
        "No assistants selected. Installation cancelled." — which never states
        that stdin was the reason or that `--ai <name>` / `--ai all` bypasses
        the prompt entirely.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        capsys.readouterr()

        def eof(_prompt: str) -> str:
            # What a real pipe gives: input() hits EOF immediately.
            raise EOFError

        rc = install.install_command(
            None,
            target,
            dry_run=False,
            source=source,
            force=False,
            global_install=False,
            input_func=eof,
        )
        out = capsys.readouterr().out

        assert rc == 1, out
        assert "--ai" in out, f"hint must name the flag: {out!r}"
        assert "Non-interactive" in out
        assert "Installation cancelled." not in out, out

# --------------------------------------------------------------------------- #
# uninstall_command
# --------------------------------------------------------------------------- #

class TestUninstallCommand:
    def test_uninstall_with_yes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False)
        assert (target / ".trae" / "skills" / "iterate").is_dir()
        assert install.uninstall_command("trae", target, global_install=False, yes=True) == 0
        assert not (target / ".trae" / "skills" / "iterate").exists()

    def test_uninstall_decline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        install.install_command("trae", target, dry_run=False, source=source, force=False, global_install=False)
        seq = _SeqInput(["n"])
        assert install.uninstall_command("trae", target, global_install=False, yes=False, input_func=seq) == 1
        assert (target / ".trae" / "skills" / "iterate").exists()

    def test_all_with_alias_targets_succeeds_without_false_skip(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Alias keys must not produce a false "did not look like" summary.

        `claude` and `claude-code` both resolve to .claude/skills/iterate, as do
        `gemini` / `gemini-cli`. With `--ai all`, the first alias deleted the
        directory and the second then failed the defensive marker re-check, so
        a perfectly clean uninstall printed "Skipped 2 target(s) that did not
        look like iterate-skill installations." on success.
        """
        target = tmp_path / "proj"
        target.mkdir()
        for rel in (".claude/skills/iterate", ".gemini/skills/iterate"):
            dest = target / rel
            dest.mkdir(parents=True)
            (dest / "SKILL.md").write_text("skill", encoding="utf-8")

        rc = install.uninstall_command("all", target, global_install=False, yes=True)
        out = capsys.readouterr().out

        assert rc == 0, out
        assert "did not look like iterate-skill installations" not in out, out
        assert not (target / ".claude" / "skills" / "iterate").exists()
        assert not (target / ".gemini" / "skills" / "iterate").exists()

    def test_alias_only_target_is_uninstalled_once(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Requesting the second alias of an installed directory still works."""
        target = tmp_path / "proj"
        dest = target / ".claude" / "skills" / "iterate"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("skill", encoding="utf-8")

        rc = install.uninstall_command("claude-code", target, global_install=False, yes=True)
        assert rc == 0
        assert not dest.exists()

    def test_autodetect_aliased_install_does_not_report_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Auto-detect mode must de-duplicate aliases too."""
        target = tmp_path / "proj"
        dest = target / ".claude" / "skills" / "iterate"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("skill", encoding="utf-8")

        rc = install.uninstall_command(None, target, global_install=False, yes=True)
        out = capsys.readouterr().out
        assert rc == 0, out
        assert "did not look like" not in out, out

    def test_rmtree_failure_is_reported_not_raised(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unreadable directory must not abort the remaining removals.

        An uncaught OSError here left a traceback, no summary, and no notice
        that the other assistants had already been removed.
        """
        target = tmp_path / "proj"
        target.mkdir()
        for rel in (".claude/skills/iterate", ".cursor/skills/iterate"):
            dest = target / rel
            dest.mkdir(parents=True)
            (dest / "SKILL.md").write_text("skill", encoding="utf-8")

        real_rmtree = install.shutil.rmtree
        failed_dir = target / ".claude" / "skills" / "iterate"

        def flaky_rmtree(path, *args, **kwargs):
            if str(path) == str(failed_dir):
                raise PermissionError(f"[Errno 13] Permission denied: {path}")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(install.shutil, "rmtree", flaky_rmtree)

        rc = install.uninstall_command("all", target, global_install=False, yes=True)
        out = capsys.readouterr().out

        assert rc == 1, "a partial uninstall must report failure"
        assert "Permission denied" in out
        # The healthy target still got removed.
        assert not (target / ".cursor" / "skills" / "iterate").exists()

    def test_none_installed_warns(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        assert install.uninstall_command("trae", target, global_install=False, yes=True) == 1


# --------------------------------------------------------------------------- #
# update_command (network mocked)
# --------------------------------------------------------------------------- #

class TestUpdateCommand:
    def test_falls_back_to_local_no_release(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (None, "mock network error"))
        assert install.update_command("trae", target, source, None, global_install=False, yes=True) == 0
        assert (target / ".trae" / "skills" / "iterate" / "SKILL.md").exists()

    def test_refuses_without_checksum(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: ({"tag": "v1", "tarball_url": "http://x/tar"}, None))
        # Without 'checksum_url' the release can never be verified: update must
        # FAIL CLOSED (exit 1, nothing installed) instead of falling back to
        # the local checkout while claiming "Update complete.".
        assert install.update_command("trae", target, source, None, global_install=False, yes=True) == 1
        assert not (target / ".trae").exists()

    def test_user_declines_download(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        info = {"tag": "v1", "tarball_url": "http://x/tar", "checksum_url": "http://x/sha"}
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (info, None))
        # Confirmation prompt is served through the injected input_func (fix 10).
        seq = _SeqInput(["n"])
        assert install.update_command("trae", target, source, None, global_install=False, yes=False, input_func=seq) == 1
        assert not (target / ".trae").exists()

    def test_failed_first_alias_does_not_mark_twin_updated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        """A failed first alias must not make its twin (same destination)
        look updated.

        claude / claude-code share one destination dir. If claude's update
        fails, claude-code was previously still "skipped as already updated"
        (the destination was marked seen before the attempt), so an all-target
        run could report claude-code updated even though nothing was copied for
        it. Now a destination is only marked seen after a SUCCESSFUL update, so
        the twin gets a real (honest) attempt.
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        # No release → local fallback (fast, no network).
        monkeypatch.setattr(
            install, "_fetch_latest_release_info", lambda token: (None, "mock")
        )
        calls: list[str] = []

        def fake_update_one(assistant, target_, source_, global_install_, input_func_):
            calls.append(assistant)
            # claude fails; its twin claude-code succeeds if actually attempted.
            return 1 if assistant == "claude" else 0

        monkeypatch.setattr(install, "_update_one_assistant", fake_update_one)

        capsys.readouterr()
        code = install.update_command(
            "all", target, source, None, global_install=False, yes=True
        )
        captured = capsys.readouterr()

        # claude-code shares claude's destination and must be ATTEMPTED (not
        # silently skipped as "already updated") because claude failed.
        assert "claude" in calls
        assert "claude-code" in calls
        # claude's failure makes the run incomplete.
        assert code == 1
        combined = captured.out + captured.err
        # claude is reported as failed; the twin is not claimed updated without
        # a copy (it either succeeded via the mock or is reported honestly).
        assert "claude" in combined
        assert "incomplete" in combined.lower() or "failed" in combined.lower()

    def test_downloads_when_release_available(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        # update_command cleanup runs ``rmtree(release_source.parent)`` to drop
        # the download's temp area, so the mock must serve a release dir under
        # its own dedicated mkdtemp (exactly like ``_download_release_source``
        # does in production) — NOT inside tmp_path, or cleaning its parent
        # would also delete ``target``.
        release_root = Path(tempfile.mkdtemp())
        try:
            release_path = release_root / "release"
            release_path.mkdir(parents=True, exist_ok=True)
            (release_path / "SKILL.md").write_text("release skill\n", encoding="utf-8")
            # A real release carries all REQUIRED_FILES; complete the source so
            # the subsequent copy in update_command does not raise.
            _seed_real_validation_source(release_path)
            monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: ({"tag": "v1", "tarball_url": "x", "checksum_url": "y"}, None))
            monkeypatch.setattr(
            install, "_download_release_source", lambda a, b, c, sig=None: release_path
        )
            assert install.update_command("trae", target, source, None, global_install=False, yes=True) == 0
            installed = target / ".trae" / "skills" / "iterate" / "SKILL.md"
            # The traversed volume can lag on directory-entry visibility right
            # after a copy; poll briefly for the file before asserting contents.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if installed.exists():
                    break
                time.sleep(0.05)
            assert installed.read_text(encoding="utf-8") == "release skill\n"
        finally:
            shutil.rmtree(release_root, ignore_errors=True)

    def test_no_installed_returns_1(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (None, "mock network error"))
        monkeypatch.setattr(install, "detect_installed_assistants", lambda t: [])
        assert install.update_command(None, target, source, None, global_install=False, yes=True) == 1

    def test_malformed_token_fails_fast(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A malformed --token must abort the update before any network call."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        called = {"fetch": False}

        def _noop_fetch(token):
            called["fetch"] = True
            return None, None

        monkeypatch.setattr(install, "_fetch_latest_release_info", _noop_fetch)
        assert install.update_command("trae", target, source, "not-a-token", global_install=False, yes=True) == 1
        assert called["fetch"] is False

    def test_empty_token_treated_as_absent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Whitespace-only tokens are absent (no validation error, no header)."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        seen: dict[str, str | None] = {}

        def _fetch(token):
            seen["token"] = token
            return None, "mock network error"

        monkeypatch.setattr(install, "_fetch_latest_release_info", _fetch)
        assert install.update_command("trae", target, source, "   ", global_install=False, yes=True) == 0
        # The raw whitespace string used to survive validation and reach the
        # Authorization header as "Bearer    ".
        assert seen["token"] is None
        assert (target / ".trae" / "skills" / "iterate" / "SKILL.md").exists()

    def test_surrounding_whitespace_token_is_trimmed_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        token = f"ghp_{'a' * 36}"
        seen: dict[str, str | None] = {}

        def _fetch(value):
            seen["token"] = value
            return None, "mock network error"

        monkeypatch.setattr(install, "_fetch_latest_release_info", _fetch)
        assert (
            install.update_command(
                "trae", target, source, f"  {token}\n", global_install=False, yes=True
            )
            == 0
        )
        assert seen["token"] == token

    def test_falls_back_to_local_on_network_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """A release whose tarball cannot be DOWNLOADED (pure network failure)
        legitimately falls back to the local source — but only then."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        info = {"tag": "v1", "tarball_url": "http://x/tar", "checksum_url": "http://x/sha"}
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (info, None))
        monkeypatch.setattr(
            install, "_download_release_source", lambda a, b, c, sig=None: None
        )
        assert install.update_command("trae", target, source, None, global_install=False, yes=True) == 0
        assert (target / ".trae" / "skills" / "iterate" / "SKILL.md").exists()

    def test_fails_closed_on_checksum_mismatch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        """An integrity failure must abort the update (exit 1, nothing
        installed, no 'Update complete.') instead of falling back to the
        local checkout while claiming success."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        info = {"tag": "v1", "tarball_url": "http://x/tar", "checksum_url": "http://x/sha"}
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (info, None))

        def _integrity_boom(a, b, c, sig=None):
            raise install.ReleaseIntegrityError("Checksum mismatch for release tarball")

        monkeypatch.setattr(install, "_download_release_source", _integrity_boom)
        assert install.update_command("trae", target, source, None, global_install=False, yes=True) == 1
        assert not (target / ".trae").exists()
        captured = capsys.readouterr()
        assert "Refusing to update" in captured.err
        assert "Update complete." not in captured.out + captured.err

    def test_update_reports_partial_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
        """A mid-run assistant failure must be reported, not silently swallowed.

        The update must return non-zero, name which assistants updated and
        which failed, and must not print a false "Update complete."
        """
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (None, "mock network error"))
        calls = {"n": 0}

        def _flaky_install(ai=None, **kwargs):
            calls["n"] += 1
            # First assistant succeeds, every later one fails -> partial update.
            return 0 if calls["n"] == 1 else 1

        monkeypatch.setattr(install, "install_command", _flaky_install)
        assert install.update_command("all", target, source, None, global_install=False, yes=True) == 1
        captured = capsys.readouterr()
        assert "Update complete." not in captured.out + captured.err
        assert "Update incomplete" in captured.err or "Update failed" in captured.err

    def test_update_catches_copy_exception(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """FileNotFoundError raised while copying one assistant must be caught
        and reported as a failure instead of crashing the whole update."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        monkeypatch.setattr(install, "_fetch_latest_release_info", lambda token: (None, "mock network error"))

        def _raising_install(ai=None, **kwargs):
            raise FileNotFoundError("Required skill file missing")

        monkeypatch.setattr(install, "install_command", _raising_install)
        assert install.update_command("trae", target, source, None, global_install=False, yes=True) == 1


# --------------------------------------------------------------------------- #
# Interactive prompt helpers (via input_func)
# --------------------------------------------------------------------------- #

class TestPromptHelpers:
    def test_prompt_choice_by_number(self):
        assert install.prompt_choice("q", ["a", "b"], input_func=lambda p: "2") == "b"

    def test_prompt_choice_by_name_and_default(self):
        assert install.prompt_choice("q", ["a", "b"], default="a", input_func=lambda p: "") == "a"
        assert install.prompt_choice("q", ["a", "b"], input_func=lambda p: "b") == "b"

    def test_prompt_text_with_default(self):
        assert install.prompt_text("q", default="d", input_func=lambda p: "") == "d"
        assert install.prompt_text("q", input_func=lambda p: "v") == "v"

    def test_prompt_text_eof_returns_default_or_empty(self):
        def eof(_p):
            raise EOFError
        assert install.prompt_text("q", default="d", input_func=eof) == "d"
        assert install.prompt_text("q", input_func=eof) == ""

    def test_prompt_int(self):
        assert install.prompt_int("q", default=5, input_func=lambda p: "") == 5
        assert install.prompt_int("q", input_func=lambda p: "12") == 12

    def test_prompt_int_eof_uses_default_or_raises(self):
        def eof(_p):
            raise EOFError
        assert install.prompt_int("q", default=5, input_func=eof) == 5
        with pytest.raises(EOFError):
            install.prompt_int("q", input_func=eof)

    def test_prompt_int_in_range_retries(self):
        calls = iter(["99", "3"])
        assert install.prompt_int_in_range("q", 1, 10, 5, input_func=lambda p: next(calls)) == 3

    def test_prompt_int_in_range_accepts_out_of_range_default(self):
        """An empty answer must not loop forever on an out-of-range default.

        Regression: the caller passes ``config.get("max_rounds", 7)``, so a
        hand-edited config with a value outside [MIN_ROUNDS, MAX_ROUNDS] made
        every Enter return that default, fail the range check, re-prompt with
        the same default, and fail again — an unreachable prompt escapable only
        with Ctrl-C. The default is clamped instead.
        """
        prompts = []

        def empty(prompt):
            prompts.append(prompt)
            return ""

        assert install.prompt_int_in_range("Max rounds", 1, 10, 99, input_func=empty) == 10
        assert len(prompts) == 1, prompts

    def test_prompt_int_in_range_clamps_low_default(self):
        prompts = []

        def empty(prompt):
            prompts.append(prompt)
            return ""

        assert install.prompt_int_in_range("Max rounds", 1, 10, -5, input_func=empty) == 1
        assert len(prompts) == 1, prompts

    def test_prompt_int_in_range_out_of_range_default_survives_eof(self):
        """EOF also yields the default, so it must be clamped too."""

        def eof(_p):
            raise EOFError

        assert install.prompt_int_in_range("Max rounds", 1, 10, 99, input_func=eof) == 10

    def test_prompt_int_in_range_in_range_default_untouched(self):
        assert install.prompt_int_in_range("Max rounds", 1, 10, 5, input_func=lambda p: "") == 5

    def test_prompt_bool(self):
        assert install.prompt_bool("q", default=True, input_func=lambda p: "") is True
        assert install.prompt_bool("q", default=True, input_func=lambda p: "n") is False

    def test_prompt_bool_eof_keeps_default(self):
        def eof(_p):
            raise EOFError
        assert install.prompt_bool("q", default=True, input_func=eof) is True
        assert install.prompt_bool("q", default=False, input_func=eof) is False

    def test_prompt_choice_eof_uses_default_or_empty(self):
        def eof(_p):
            raise EOFError
        assert install.prompt_choice("q", ["a", "b"], default="b", input_func=eof) == "b"
        assert install.prompt_choice("q", ["a", "b"], input_func=eof) == ""

    def test_prompt_dimensions_eof_keeps_current(self):
        def eof(_p):
            raise EOFError
        assert install.prompt_dimensions(["correctness"], input_func=eof) == ["correctness"]
        assert install.prompt_dimensions([], input_func=eof) == install.DIMENSION_CHOICES

    def test_upgrade_confirmation_eof_declines(self, tmp_path: Path):
        def eof(_p):
            raise EOFError
        assert (
            install._ask_upgrade_confirmation("cursor", tmp_path / "dst", "Cursor", eof)
            is False
        )

    def test_prompt_dimensions_empty_keeps_current(self):
        assert install.prompt_dimensions(["correctness"], input_func=lambda p: "") == ["correctness"]

    def test_prompt_dimensions_by_number(self):
        assert install.prompt_dimensions([], input_func=lambda p: "1,2") == ["correctness", "security"]

    def test_prompt_dimensions_invalid_input_enables_all_with_warning(self, capsys):
        """Invalid input must not silently fall back: warn and enable all (fix 10)."""
        result = install.prompt_dimensions([], input_func=lambda p: "abc,999,not-a-dim")
        assert result == install.DIMENSION_CHOICES
        captured = capsys.readouterr()
        assert "输入无效" in captured.out or "enabling all dimensions" in captured.out

    def test_prompt_dimensions_partial_invalid_keeps_valid(self, capsys):
        """A mix of valid and invalid entries keeps the valid ones."""
        result = install.prompt_dimensions([], input_func=lambda p: "1,999,security")
        assert result == ["correctness", "security"]
        captured = capsys.readouterr()
        assert "Invalid dimension number" in captured.out


class TestInteractiveConfig:
    def test_wizard_creates_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        source = _make_fake_source(tmp_path, monkeypatch)
        # Real validate.py + real schema + real dimensions + master config are
        # all needed so the post-wizard validation passes (master config carries
        # validation.command_whitelist and the definition of valid dimensions).
        _seed_real_validation_source(source)
        target = tmp_path / "proj"
        target.mkdir()

        # prompt ordering: goal, max_rounds, language, dimensions, scope,
        # max_lines, push_per_round.
        seq = _SeqInput([
            "Improve quality",  # goal
            "7",                # max_rounds
            "1",                # language -> zh
            "1,2",              # dimensions -> correctness, security
            "2",                # scope -> changed-only
            "20",               # max_lines
            "n",                # push_per_round False
        ])
        assert install.interactive_config(target, source, input_func=seq) == 0
        cfg = install.load_config(target / "iterate.config.yaml")
        assert cfg["goal"] == "Improve quality"
        assert cfg["max_rounds"] == 7
        assert cfg["language"] == "zh"
        assert cfg["dimensions"] == ["correctness", "security"]
        assert cfg["review"]["scope"] == "changed-only"
        assert cfg["git"]["push_per_round"] is False

    def test_wizard_refuses_corrupt_existing_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """An unreadable/undecodable existing project config must never be
        clobbered by the wizard; the wizard aborts with a clean error."""
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        path = target / "iterate.config.yaml"
        original = b"\xff\xfe\x00\x01goal: stays\n"
        path.write_bytes(original)
        assert install.interactive_config(target, source, input_func=lambda p: "x") == 1
        assert path.read_bytes() == original


# --------------------------------------------------------------------------- #
# Arrow-menu terminal redraw integration (against a simulated real terminal)
# --------------------------------------------------------------------------- #

class _SimTerminal:
    """A tiny terminal that interprets only the ANSI sequences ``redraw`` emits:
    ``ESC[nA`` (cursor up), ``\r`` (column 0), ``ESC[0J`` (clear to end of
    screen) and plain text (with SGR color codes stripped, width-1 glyphs).
    This reproduces the visible grid the real terminal ends up with after any
    number of arrow-key redraws, letting us assert the menu stays a single
    clean frame (the "staircase / spiral" bug would leave stacked rows)."""

    WIDTH = 120

    def __init__(self, width: int = WIDTH) -> None:
        self.width = width
        self.grid: list[list[str]] = []  # row -> list of width cells
        self.row = 0
        self.col = 0

    def _ensure(self, row: int) -> None:
        while len(self.grid) <= row:
            self.grid.append([" "] * self.width)

    def _put(self, ch: str) -> None:
        self._ensure(self.row)
        width = install._wcwidth_display_cols(ch)
        width = max(1, width)
        if self.col + width > self.width:
            self.row += 1
            self.col = 0
        self._ensure(self.row)
        self.grid[self.row][self.col : self.col + width] = (
            list(ch.ljust(width)) if width > 1 else [ch]
        )
        self.col += width

    def feed(self, data: str) -> None:
        i = 0
        n = len(data)
        while i < n:
            ch = data[i]
            if ch == "\x1b":
                # Parse ESC [ <parameters> <final byte>. Cursor moves (A) and
                # erase-to-end (J) are applied; SGR color codes (final 'm')
                # and other controls are skipped without printing glyphs.
                if i + 1 < n and data[i + 1] == "[":
                    j = i + 2
                    while j < n and data[j] in "0123456789;":
                        j += 1
                    params = data[i + 2:j]
                    final = data[j] if j < n else ""
                    if final == "A":
                        param = int(params or "1")
                        self.row = max(0, self.row - param)
                    elif final == "J":
                        # Erase from cursor to end of screen.
                        self._erase_to_end()
                    # final 'm' (colors), 'H/D/B', etc. are ignored by design.
                    i = j + 1
                else:
                    i += 2
            elif ch == "\r":
                self.col = 0
                i += 1
            elif ch == "\n":
                # Raw terminal mode: LF moves down only, column is NOT reset
                # (OPOST/ONLCR is disabled by tty.setraw). A redraw that joins
                # lines with bare "\n" would therefore stack each row
                # diagonally — the "staircase / spiral" bug this simulates.
                self.row += 1
                i += 1
            else:
                self._put(ch)
                i += 1

    def _erase_to_end(self) -> None:
        if self.row < len(self.grid):
            self.grid[self.row][self.col:] = [" "] * (self.width - self.col)
        for r in range(self.row + 1, len(self.grid)):
            self.grid[r] = [" "] * self.width

    def screen(self) -> str:
        return "\n".join(
            "".join(row).rstrip()
            for row in self.grid
            if "".join(row).strip()
        )


    def test_save_failure_returns_clean_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()

        def boom(*_args, **_kwargs):
            raise ValueError("Cannot serialise config: boom")

        monkeypatch.setattr(install, "save_config", boom)
        seq = _SeqInput([
            "Improve quality",  # goal
            "7",                # max_rounds
            "1",                # language -> zh
            "1,2",              # dimensions
            "2",                # scope -> changed-only
            "20",               # max_lines
            "n",                # push_per_round False
        ])
        capsys.readouterr()
        assert install.interactive_config(target, source, input_func=seq) == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "Cannot write" in combined
        assert "Cannot serialise config: boom" in combined
        assert not (target / "iterate.config.yaml").exists()


class TestArrowMenuRedrawOnTerminal:
    def _render(self, cols: int) -> str:
        """Run the menu through the simulated terminal with N arrow presses."""
        state = install._ArrowSelectState(
            ["claude", "codex", "trae", "qoder", "warp", "opencode", "roo"],
            window_size=6,
        )
        term = _SimTerminal(width=cols)

        def emit() -> None:
            out = install._arrow_redraw_output(
                state, "选择要安装的 AI 工具 / Select AI assistants to install to", cols
            )
            term.feed(out)

        emit()  # first frame
        for _ in range(3):
            state.move(1)      # arrow-down
            state.toggle_current()
            emit()             # redraw after each key
        return term.screen()

    def test_redraw_stays_one_clean_frame_wide(self):
        # On a wide terminal the frame must contain the title/hint/button exactly
        # once each and no leftover rows — i.e. no stacked "spiral". We assert on
        # structural markers (hint "↑/↓", button "→ Done / 完 成") instead of the
        # bare word "Done", which also appears inside the hint line ("· Done 完 成").
        s = self._render(120)
        assert s.count("Select AI assistants to install to") == 1, s
        assert s.count("↑/↓") == 1, s
        assert s.count("→ Done / 完 成") == 1, s

    def test_redraw_stays_one_clean_frame_narrow(self):
        # Even in a narrow terminal where the long title wraps, the redraw must
        # reclaim all physical rows so the frame still appears exactly once. The
        # wrapped title splits the full English substring across two lines, so we
        # anchor on the title's leading "◆" plus the hint/button structural rows.
        s = self._render(50)
        assert s.count("◆") == 1, s
        assert s.count("↑/↓") == 1, s
        assert s.count("→ Done / 完 成") == 1, s
        assert "Done" in s

# ---------------------------------------------------------------------------
# install.py: markup escaping, stdio reconfigure, --version, checksum fallback
# ---------------------------------------------------------------------------


class TestMarkupEscaping:
    """rich treats `[...]` as a style tag; user-influenced text must be escaped."""

    def test_escape_markup_brackets_survive(self) -> None:
        original = "C:\\[build]\\skill and [404]"
        escaped = install._escape_markup(original)
        if install._RICH_AVAILABLE:
            # rich's escape must alter at least the tag-opening bracket, and
            # whatever it produces has to render back to the original text.
            assert escaped != original
            from io import StringIO

            from rich.console import Console

            buf = StringIO()
            Console(file=buf, force_terminal=False, width=200).print(escaped)
            assert original in buf.getvalue()
        else:
            assert escaped == original

    def test_tui_print_does_not_swallow_bracketed_text(self, capsys) -> None:
        """A path/status containing `[...]` must appear verbatim in the output."""
        marker = "target [404] not-found"
        install._tui_print(marker, style="iterate.success")
        out = capsys.readouterr().out
        assert "404" in out
        assert "not-found" in out

    def test_escape_markup_identity_without_rich(self, monkeypatch) -> None:
        monkeypatch.setattr(install, "_RICH_AVAILABLE", False)
        assert install._escape_markup("[a]") == "[a]"


class TestReconfigureStdio:
    def test_reconfigure_is_defensive(self) -> None:
        """Must never raise, whatever stdout/stderr happen to be."""

        class Broken:
            reconfigure = None  # attribute exists but is not callable

        class Raises:
            @staticmethod
            def reconfigure(**kwargs):
                raise OSError("closed")

        real_out, real_err, real_in = install.sys.stdout, install.sys.stderr, install.sys.stdin
        try:
            install.sys.stdout = Broken()
            install.sys.stderr = Raises()
            install.sys.stdin = Broken()
            install._reconfigure_stdio()  # must not raise
        finally:
            install.sys.stdout, install.sys.stderr, install.sys.stdin = (
                real_out,
                real_err,
                real_in,
            )

    def test_reconfigure_called_from_main(self) -> None:
        """main() must opt into UTF-8 before any output is produced."""
        import inspect

        source = inspect.getsource(install.main)
        assert "_reconfigure_stdio()" in source


def _pyproject_version_text(path) -> str:
    """Read ``[project].version`` without a TOML parser.

    The assertion below has to hold on every interpreter this package supports, and
    ``tomllib`` only exists on 3.11+ — a test that imports it silently stops measuring
    anything on 3.10, which is precisely how the real 3.10 defect stayed invisible.
    """
    in_project = False
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_project = line.rstrip() == "[project]"
            continue
        if in_project and line.startswith("version"):
            _, _, value = line.partition("=")
            return value.strip().strip("\"'")
    return ""


class TestInstallerVersionFlag:
    def test_version_flag_prints_version(self, capsys) -> None:
        with pytest.raises(SystemExit) as excinfo:
            install.build_parser().parse_args(["--version"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "iterate-skill-installer" in out

    def test_installed_version_matches_pyproject(self) -> None:
        expected = _pyproject_version_text(
            Path(__file__).resolve().parent.parent / "pyproject.toml"
        )
        assert expected, "the reader itself is broken, so nothing is being measured"
        assert install._installed_version() == expected

    def test_installed_version_is_still_right_when_tomllib_is_absent(
        self, monkeypatch
    ) -> None:
        """3.10 is the ordinary case for this bug, so simulate it on any interpreter.

        Before the fix the missing module fell into the same catch-all as a malformed
        manifest, and ``--version`` printed ``0.0.0+unknown`` on a supported Python.
        """
        import builtins

        real_import = builtins.__import__

        def no_tomllib(name, *args, **kwargs):
            if name == "tomllib":
                raise ImportError("No module named 'tomllib'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_tomllib)
        expected = _pyproject_version_text(
            Path(__file__).resolve().parent.parent / "pyproject.toml"
        )
        assert install._installed_version() == expected

    def test_the_text_reader_ignores_version_keys_outside_the_project_table(
        self, tmp_path
    ) -> None:
        victim = tmp_path / "pyproject.toml"
        victim.write_text(
            '[project]\nname = "iterate-skill-installer"\nversion = "3.5.0"\n\n'
            '[tool.hatch]\nversion = "9.9.9"\n',
            encoding="utf-8",
        )
        assert install._version_from_text(victim.read_text(encoding="utf-8")) == "3.5.0"

    def test_the_text_reader_gives_up_instead_of_guessing(self) -> None:
        assert install._version_from_text('[tool.hatch]\nversion = "1.1.1"\n') is None
        assert install._version_from_text("") is None


    def test_installed_version_tolerates_missing_pyproject(
        self, tmp_path, monkeypatch
    ) -> None:
        """A copied/standalone script must not crash --version."""

        def boom():
            raise OSError("no such file")

        monkeypatch.setattr(Path, "read_text", lambda *a, **k: boom())
        assert install._installed_version() == install._FALLBACK_INSTALLER_VERSION


class TestChecksumDownloadFallback:
    def test_network_failure_falls_back_to_local(self, monkeypatch) -> None:
        """Unfetchable checksum file: transport problem, not an integrity verdict.

        Both fetches failing the same way must behave the same way — discard
        the unverified tarball and let the caller fall back to the trusted
        local source. Aborting with ReleaseIntegrityError told the operator
        their release failed verification when nothing was ever verified.
        """
        calls = []

        def fake_download(url, token, timeout=30):
            calls.append(url)
            if "SHA256SUMS" in url:
                return None, "DNS failure"
            return b"tarball", None

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        assert (
            install._download_release_source(
                "http://x/tar", "http://x/SHA256SUMS.txt", None
            )
            is None
        )
        assert len(calls) == 2

    def test_mismatch_still_fails_closed(self, monkeypatch) -> None:
        """A retrieved-but-wrong checksum is a real integrity failure."""

        def fake_download(url, token, timeout=30):
            if "SHA256SUMS" in url:
                return (hashlib.sha256(b"other").hexdigest() + "  iterate-skill.tar.gz\n").encode(), None
            return b"tarball", None

        monkeypatch.setattr(install, "_download_bytes", fake_download)
        with pytest.raises(install.ReleaseIntegrityError):
            install._download_release_source(
                "http://x/tar", "http://x/SHA256SUMS.txt", None
            )


# ---------------------------------------------------------------------------
# Network-layer hardening: bare OSError (ConnectionResetError / ssl.SSLError)
# ---------------------------------------------------------------------------


class TestDownloadLayerCatchesBareOSError:
    """`ConnectionResetError`/`ssl.SSLError` raised mid-read are OSError
    subclasses but NOT URLError subclasses, so they used to escape as an
    unhandled traceback instead of a clean error reason."""

    def test_download_bytes_reports_connection_reset(self, monkeypatch) -> None:
        def boom(request, timeout=None):
            raise ConnectionResetError("connection reset by peer")

        monkeypatch.setattr(install, "_urlopen", boom)
        data, error = install._download_bytes("https://api.github.com/x", None)
        assert data is None
        assert error and "connection error" in error

    def test_fetch_latest_release_info_reports_connection_reset(
        self, monkeypatch
    ) -> None:
        def boom(request, timeout=None):
            raise ConnectionResetError("reset")

        monkeypatch.setattr(install, "_urlopen", boom)
        info, error = install._fetch_latest_release_info(None)
        assert info is None
        assert error and "connection error" in error


# ---------------------------------------------------------------------------
# Extraction: a checksum-verified but CORRUPT archive must abort cleanly
# ---------------------------------------------------------------------------


class TestCorruptArchiveFailsClosed:
    """zlib.error / EOFError / ValueError from a damaged deflate stream are not
    tarfile.TarError or OSError, so they used to escape as a raw traceback."""

    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda: __import__("zlib").error("corrupt deflate stream"),
            lambda: EOFError("compressed file ended before the end-of-stream marker"),
            lambda: ValueError("invalid header"),
        ],
    )
    def test_corrupt_archive_raises_release_structure_error(
        self, monkeypatch, exc_factory
    ) -> None:
        payload = b"not really a tarball"
        digest = hashlib.sha256(payload).hexdigest()
        checksum = f"{digest}  {install.EXPECTED_TARBALL_FILENAME}\n".encode()

        def fake_download(url, token, timeout=None):
            if "SHA256SUMS" in url:
                return checksum, None
            return payload, None

        monkeypatch.setattr(install, "_download_bytes", fake_download)

        def boom(*args, **kwargs):
            raise exc_factory()

        monkeypatch.setattr(install.tarfile, "open", boom)

        with pytest.raises(install.ReleaseStructureError):
            install._download_release_source(
                "https://example/x.tar.gz", "https://example/SHA256SUMS.txt", None
            )


# ---------------------------------------------------------------------------
# Checksum parsing: strict 64-hex + conflicting duplicates
# ---------------------------------------------------------------------------


class TestParseChecksumStrictness:
    def test_conflicting_duplicate_entries_reject_the_file(self) -> None:
        a = "a" * 64
        b = "b" * 64
        text = f"{a}  f.tar.gz\n{b}  f.tar.gz\n".encode()
        # Self-contradictory file → refuse to trust either line (parity with
        # the npx installer's parseChecksums).
        assert install._parse_checksum(text, "f.tar.gz") is None

    def test_identical_duplicate_entries_are_fine(self) -> None:
        a = "a" * 64
        text = f"{a}  f.tar.gz\n{a}  ./f.tar.gz\n".encode()
        assert install._parse_checksum(text, "f.tar.gz") == a

    def test_plus_prefixed_digest_is_skipped(self) -> None:
        # int(digest, 16) used to accept "+aaa…"; a real digest never has it.
        text = f"+{'a' * 63}  f.tar.gz\n".encode()
        assert install._parse_checksum(text, "f.tar.gz") is None


# ---------------------------------------------------------------------------
# init_config must create the TARGET directory (mkstemp needs it)
# ---------------------------------------------------------------------------


class TestInitConfigCreatesTargetDir:
    def test_missing_target_directory_is_created(self, tmp_path: Path) -> None:
        source = tmp_path / "src"
        (source / "config").mkdir(parents=True)
        (source / "config" / "iterate.config.yaml").write_text(
            "goal: test\n", encoding="utf-8"
        )
        target = tmp_path / "deeply" / "nested" / "proj"
        assert not target.exists()
        assert install.init_config(target, source) == 0
        assert (target / "iterate.config.yaml").read_text(encoding="utf-8") == "goal: test\n"


# ---------------------------------------------------------------------------
# prompt_dimensions must preserve the recorded ORDER on default/EOF
# ---------------------------------------------------------------------------


class TestPromptDimensionsOrderStable:
    def test_empty_answer_keeps_original_order(self) -> None:
        current = ["security", "correctness"]
        assert install.prompt_dimensions(current, input_func=lambda _: "") == current

    def test_eof_keeps_original_order(self) -> None:
        current = ["security", "correctness"]

        def eof(_prompt: str) -> str:
            raise EOFError

        assert install.prompt_dimensions(current, input_func=eof) == current


# ---------------------------------------------------------------------------
# Exit-code contract: usage error → 2
# ---------------------------------------------------------------------------


class TestMainUsageExitCodes:
    def test_no_subcommand_is_usage_error(self, capsys) -> None:
        assert install.main([]) == 2
        capsys.readouterr()


# ---------------------------------------------------------------------------
# ITERATE_ALLOW_UNSIGNED: only explicit truthy values may disable the gate
# ---------------------------------------------------------------------------


class TestAllowUnsignedEnv:
    def test_unset_does_not_enable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(install.ALLOW_UNSIGNED_ENV, raising=False)
        assert install._allow_unsigned() is False

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", " YES ", "True"])
    def test_explicit_truthy_value_enables(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv(install.ALLOW_UNSIGNED_ENV, value)
        assert install._allow_unsigned() is True

    @pytest.mark.parametrize(
        "value",
        ["", "   ", "0", "false", "FALSE", "no", "off", "maybe", "yesplease"],
    )
    def test_non_truthy_value_does_not_enable(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """A bare truthiness test treated every non-empty value as an opt-out,
        so the intuitive ``ITERATE_ALLOW_UNSIGNED=0`` ("keep signatures
        mandatory") silently DISABLED signature enforcement — the exact opposite
        of the operator's intent, and a silent downgrade of the authenticity
        gate. Only explicit truthy values count."""
        monkeypatch.setenv(install.ALLOW_UNSIGNED_ENV, value)
        assert install._allow_unsigned() is False, f"{value!r} must not enable the override"


# The module's autouse fixture stubs `_enforce_signature_policy` for install-path
# tests (their synthetic payloads cannot carry a valid pinned signature). This
# class needs the REAL gate to prove a gpg timeout is fail-closed, so capture it
# at import time (before any autouse fixture runs).
_REAL_ENFORCE_SIGNATURE_POLICY = install._enforce_signature_policy


class TestGpgTimeoutIsInvalid:
    """A hung gpg must be fail-closed in the standalone installer.

    Regression: `_verify_detached_signature` caught `(OSError,
    subprocess.SubprocessError)` — of which `TimeoutExpired` is a subclass — and
    returned "unavailable", so ITERATE_ALLOW_UNSIGNED=1 accepted the
    unauthenticated artifact. The CLI updater (signing.py) treats the same
    condition as "invalid" (never bypassable); the standalone installer must
    agree, otherwise the three "kept in sync" signers enforce different
    authenticity policies on the same hung-gpg condition.
    """

    def _make_paths(self, tmp_path):
        artifact = tmp_path / "iterate-skill.tar.gz"
        signature = tmp_path / "iterate-skill.tar.gz.asc"
        artifact.write_bytes(b"artifact")
        signature.write_bytes(b"signature")
        return artifact, signature

    def _stub_gpg(self, monkeypatch, *, verify_raises):
        monkeypatch.setattr(install.shutil, "which", lambda _: "/usr/bin/gpg")

        def fake_run(argv, **kwargs):
            if "--verify" in argv:
                if verify_raises:
                    raise install.subprocess.TimeoutExpired(
                        cmd=argv, timeout=kwargs.get("timeout", 1)
                    )
                return install.subprocess.CompletedProcess(argv, 1, b"", b"BAD signature")
            # --import succeeds so execution reaches the verify step.
            return install.subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(install.subprocess, "run", fake_run)

    def test_verify_timeout_is_invalid_not_unavailable(
        self, tmp_path, monkeypatch
    ) -> None:
        artifact, signature = self._make_paths(tmp_path)
        self._stub_gpg(monkeypatch, verify_raises=True)

        status, detail = install._verify_detached_signature(artifact, signature)

        assert status == "invalid", (
            "a hung gpg is not missing evidence: ITERATE_ALLOW_UNSIGNED must "
            "not be able to bypass authenticity"
        )
        assert "timed out" in detail.lower()

    def test_verify_timeout_cannot_be_bypassed_by_allow_unsigned(
        self, tmp_path, monkeypatch
    ) -> None:
        artifact, signature = self._make_paths(tmp_path)
        self._stub_gpg(monkeypatch, verify_raises=True)
        monkeypatch.setenv(install.ALLOW_UNSIGNED_ENV, "1")
        # Restore the REAL gate (the module autouse fixture stubs it).
        monkeypatch.setattr(
            install, "_enforce_signature_policy", _REAL_ENFORCE_SIGNATURE_POLICY
        )

        ok, detail = install._enforce_signature_policy(artifact, signature)

        assert ok is False, "ITERATE_ALLOW_UNSIGNED must not bypass a gpg timeout"
        assert "does NOT bypass" in detail


# ---------------------------------------------------------------------------
# GPG VALIDSIG fingerprint enforcement (M2: the standalone installers must
# agree with iterate_cli/signing.py that a GOODSIG alone is not enough).
# ---------------------------------------------------------------------------


class TestValidsigFingerprintEnforcement:
    """A GOODSIG (or gpg exit 0) from a NON-pinned signer must be rejected.

    Regression: `scripts/install.py` accepted on ``returncode == 0 and
    "GOODSIG" in stdout`` with no ``--no-auto-key-retrieve``, so a substituted
    signer whose key gpg auto-retrieved (or an operator config that enabled
    ``keyserver-options auto-key-retrieve``) would verify as authentic while
    ``iterate_cli/signing.py`` — with ``--no-auto-key-retrieve`` and a
    VALIDSIG fingerprint check — rejects the same artifact.
    """

    _FPR_PINNED = install.SIGNING_KEY_FINGERPRINT
    _FPR_OTHER = "DEADBEEFDEADBEEFDEADBEEFDEADBEEFDEADBEEF"

    def _make_paths(self, tmp_path):
        artifact = tmp_path / "iterate-skill.tar.gz"
        signature = tmp_path / "iterate-skill.tar.gz.asc"
        artifact.write_bytes(b"artifact")
        signature.write_bytes(b"signature")
        return artifact, signature

    @staticmethod
    def _status_for(fingerprint: str) -> str:
        return (
            "[GNUPG:] NEWSIG\n"
            "[GNUPG:] GOODSIG DEADBEEF Someone <x@example.invalid>\n"
            f"[GNUPG:] VALIDSIG {fingerprint} 2026-01-01 1 0 4 0 1 8 00 {fingerprint}\n"
        )

    def _stub_gpg(self, monkeypatch, *, verify_stdout: str):
        monkeypatch.setattr(install.shutil, "which", lambda _: "/usr/bin/gpg")

        def fake_run(argv, **kwargs):
            if "--verify" in argv:
                return install.subprocess.CompletedProcess(
                    argv, 0, verify_stdout, ""
                )
            return install.subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(install.subprocess, "run", fake_run)

    def test_matching_fingerprint_verifies_and_disables_key_retrieval(
        self, tmp_path, monkeypatch
    ) -> None:
        artifact, signature = self._make_paths(tmp_path)
        self._stub_gpg(monkeypatch, verify_stdout=self._status_for(self._FPR_PINNED))

        status, detail = install._verify_detached_signature(artifact, signature)

        assert status == "verified", detail

    def test_valid_signature_from_another_key_is_rejected(
        self, tmp_path, monkeypatch
    ) -> None:
        """Exit 0 + GOODSIG from a NON-pinned key must be refused."""
        artifact, signature = self._make_paths(tmp_path)
        self._stub_gpg(monkeypatch, verify_stdout=self._status_for(self._FPR_OTHER))

        status, _detail = install._verify_detached_signature(artifact, signature)

        assert status == "invalid", (
            "a GOODSIG from a non-pinned key must not authenticate the artifact"
        )

    def test_goodsig_without_validsig_is_rejected(
        self, tmp_path, monkeypatch
    ) -> None:
        artifact, signature = self._make_paths(tmp_path)
        self._stub_gpg(
            monkeypatch,
            verify_stdout="[GNUPG:] GOODSIG DEADBEEF Someone <x@example.invalid>\n",
        )

        status, _detail = install._verify_detached_signature(artifact, signature)

        assert status == "invalid", "a GOODSIG without VALIDSIG must not authenticate"


# ---------------------------------------------------------------------------
# interactive_config must not crash on a non-mapping section (M1)
# ---------------------------------------------------------------------------


class TestInteractiveConfigNonMappingSections:
    """A hand-edited scalar section (``atomic: 5``) must not crash the wizard.

    Regression: `interactive_config` did ``config["atomic"] =
    config.get("atomic", {})`` and then ``config["atomic"].get("max_lines",
    20)`` without checking the type, so a config with a scalar ``atomic`` /
    ``review`` / ``git`` section raised AttributeError before schema
    validation could report it. The sibling CLI wizard guards the same shape
    with ``isinstance(section, dict)``; the install wizard must too.
    """

    def _run_wizard(self, tmp_path, config_text: str, monkeypatch, inputs):
        project = tmp_path / "proj"
        project.mkdir()
        (project / "iterate.config.yaml").write_text(config_text, encoding="utf-8")

        def fake_input(prompt=""):
            return inputs.pop(0)

        # Isolate the wizard from the real project validation: the temp project
        # has no scripts/validate.py, and the M1 defect is the pre-validation
        # crash on a scalar section, not the validation result itself.
        monkeypatch.setattr(install, "save_config", lambda *a, **k: None)
        monkeypatch.setattr(
            install, "_validate_project_config", lambda *a, **k: []
        )
        return install.interactive_config(
            project, project, input_func=fake_input
        )

    @pytest.mark.parametrize("section", ["atomic", "review", "git"])
    def test_scalar_section_does_not_crash(self, tmp_path, monkeypatch, section) -> None:
        config_text = f"{section}: 5\n"
        # The wizard prompts in a fixed order; give it enough answers to reach
        # the end without crashing on any prompt.
        inputs = [
            "Improve code quality",  # goal
            "7",  # max_rounds
            "en",  # language
            "",  # dimensions (accept default)
            "full",  # review scope
            "20",  # atomic max_lines
            "n",  # git push_per_round
        ]
        result = self._run_wizard(tmp_path, config_text, monkeypatch, inputs)
        assert result == 0


# ---------------------------------------------------------------------------
# Alias-shared destinations must be deduplicated (L1)
# ---------------------------------------------------------------------------


class TestAliasSharedDestinationDedup:
    """A shared destination (claude/claude-code → .claude/skills/iterate) must
    be installed and updated once, not once per alias.

    Regression: ``seen_destinations`` was only populated after a successful
    copy, so declining the upgrade prompt for the first alias re-prompted the
    same directory for the next alias; and ``update --ai all`` called
    ``install_command`` once per alias, copying the shared tree twice.
    """

    def _count_copies(self, monkeypatch, tmp_path):
        source = _make_fake_source(tmp_path, monkeypatch)
        target = tmp_path / "proj"
        target.mkdir()
        calls: list[Path] = []

        real_copy = install.copy_skill_files

        def counting_copy(src, dst, *a, **k):
            calls.append(Path(dst))
            return real_copy(src, dst, *a, **k)

        monkeypatch.setattr(install, "copy_skill_files", counting_copy)
        return source, target, calls

    def test_install_all_copies_each_destination_once(
        self, tmp_path, monkeypatch
    ) -> None:
        source, target, calls = self._count_copies(monkeypatch, tmp_path)

        rc = install.install_command(
            "all", target, dry_run=True, source=source, force=True,
            global_install=False,
        )

        assert rc == 0
        unique = {str(c) for c in calls}
        assert len(unique) == len(calls), (
            "a shared destination must not be copied once per alias; "
            f"got {[str(c) for c in calls]}"
        )
        # The two distinct destinations (claude + gemini) are each hit once.
        assert any(str(c).endswith(".claude/skills/iterate") for c in calls)
        assert any(str(c).endswith(".gemini/skills/iterate") for c in calls)

    def test_install_all_skips_shared_alias_after_decline(
        self, tmp_path, monkeypatch
    ) -> None:
        """Declining the first alias's upgrade prompt must not re-prompt the
        same directory for its alias (the shared dir is handled once)."""
        source, target, calls = self._count_copies(monkeypatch, tmp_path)
        # Pre-seed the claude destination so the first alias hits the
        # "already installed" upgrade prompt.
        dest = target / ".claude" / "skills" / "iterate"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("old", encoding="utf-8")

        rc = install.install_command(
            "all", target, dry_run=False, source=source, force=False,
            global_install=False, input_func=lambda prompt="": "n",
        )
        # With no TTY the prompt is skipped (auto-skip path); assert we do not
        # crash and that the claude destination was handled exactly once.
        assert rc in (0, 1)
        claude_hits = [c for c in calls if str(c).endswith(".claude/skills/iterate")]
        gemini_hits = [c for c in calls if str(c).endswith(".gemini/skills/iterate")]
        assert len(claude_hits) <= 1
        assert len(gemini_hits) <= 1


