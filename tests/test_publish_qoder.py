"""Tests for scripts/publish_qoder.py.

Covers the dependencies/self-containment section idempotency marker: a marker
appended to a staged SKILL.md must be detected verbatim on a later build, so it
is never appended twice when the same annotated file is reused (``--source``).
Also covers the safe zip extraction guard (``_safe_members``) that replaces the
previous unsafe ``os.system`` + bare ``extract`` path.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT))

import publish_qoder
import pytest


class TestAppendDependenciesIdempotent:
    def test_marker_written_verbatim_matches_guard(self, tmp_path: Path) -> None:
        """The appended marker must equal the guard marker character-for-character.

        Regression: the section wrote ``_DEP_MARKER`` through a pair of str
        ``replace()`` calls that produced a *two-space* ``<!-- QODER:DEPENDENCIES
         -->``, while the guard ``if _DEP_MARKER in text`` checked the *one-space*
        form. Reusing the annotated SKILL.md then never detected the marker and
        appended a duplicate section on every build.
        """
        skill = tmp_path / "SKILL.md"
        skill.write_text("# Iterate\n", encoding="utf-8")

        first = publish_qoder._append_dependencies_section(str(skill))
        assert first  # appended once

        after_one = skill.read_text(encoding="utf-8")
        # The marker is present in its canonical, single-space form.
        assert publish_qoder._DEP_MARKER in after_one
        # Only one occurrence of the marker (no duplicate section yet).
        assert after_one.count(publish_qoder._DEP_MARKER) == 1

        second = publish_qoder._append_dependencies_section(str(skill))
        assert second == []  # idempotent: no second append

        after_two = skill.read_text(encoding="utf-8")
        assert after_two == after_one  # unchanged by the second call
        assert after_two.count(publish_qoder._DEP_MARKER) == 1

    def test_plain_skill_without_marker_appends_once(self, tmp_path: Path) -> None:
        skill = tmp_path / "SKILL.md"
        skill.write_text("# Iterate\n", encoding="utf-8")
        result = publish_qoder._append_dependencies_section(str(skill))
        assert result
        assert publish_qoder._DEP_MARKER in skill.read_text(encoding="utf-8")


def _zip_with_members(
    dst: Path, entries: list[tuple[str, bytes, bool]]
) -> zipfile.ZipFile:
    """Write ``entries`` (name, data, is_symlink) into a zip under ``dst``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
        for name, data, is_symlink in entries:
            info = zipfile.ZipInfo(name)
            if is_symlink:
                # External attr mode 0xA000 == S_IFLNK (symlink).
                info.create_system = 3
                info.external_attr = (0xA000 | 0o777) << 16
            archive.writestr(info, data)
    buf.seek(0)
    path = dst / "members.zip"
    path.write_bytes(buf.getvalue())
    return zipfile.ZipFile(path)


class TestSafeMembers:
    def test_accepts_normal_nested_members(self, tmp_path: Path) -> None:
        with _zip_with_members(
            tmp_path, [("iterate/SKILL.md", b"# skill", False)]
        ) as archive:
            names = [
                m.filename for m in publish_qoder._safe_members(archive, str(tmp_path))
            ]
        assert names == ["iterate/SKILL.md"]

    def test_rejects_path_traversal_member(self, tmp_path: Path) -> None:
        with _zip_with_members(
            tmp_path, [("../escape.txt", b"pwn", False)]
        ) as archive, pytest.raises(ValueError, match="unsafe member path"):
            list(publish_qoder._safe_members(archive, str(tmp_path)))

    def test_rejects_absolute_member(self, tmp_path: Path) -> None:
        with _zip_with_members(
            tmp_path, [("/etc/passwd", b"x", False)]
        ) as archive, pytest.raises(ValueError, match="unsafe member path"):
            list(publish_qoder._safe_members(archive, str(tmp_path)))

    def test_rejects_duplicate_members(self, tmp_path: Path) -> None:
        with _zip_with_members(
            tmp_path,
            [("iterate/SKILL.md", b"a", False), ("iterate/SKILL.md", b"b", False)],
        ) as archive, pytest.raises(ValueError, match="duplicate member"):
            list(publish_qoder._safe_members(archive, str(tmp_path)))

    def test_rejects_symlink_escaping_destination(self, tmp_path: Path) -> None:
        with _zip_with_members(
            tmp_path, [("iterate/link", b"../../out", True)]
        ) as archive, pytest.raises(ValueError, match="unsafe symlink target"):
            list(publish_qoder._safe_members(archive, str(tmp_path)))

    def test_accepts_safe_symlink_within_destination(self, tmp_path: Path) -> None:
        with _zip_with_members(
            tmp_path, [("iterate/link", b"SKILL.md", True)]
        ) as archive:
            names = [
                m.filename for m in publish_qoder._safe_members(archive, str(tmp_path))
            ]
        assert names == ["iterate/link"]


def _zip_with_modes(
    path: Path, entries: list[tuple[str, bytes, int | None]]
) -> Path:
    """Write ``entries`` (name, data, unix type/mode bits or None) to ``path``."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.create_system = 3
                info.external_attr = mode << 16
            archive.writestr(info, data)
    return path


class TestValidateZipSafety:
    """``validate_zip`` must reject traversal, symlinks and special entries.

    Regression: validation checked only the first path component, so
    ``iterate/../../evil.txt`` and symlink members passed ``check`` (exit 0).
    """

    def _valid_entries(self) -> list[tuple[str, bytes, int | None]]:
        return [
            ("iterate/SKILL.md", b"---\nname: iterate\n---\n", 0o100644),
            ("iterate/a.txt", b"a", None),
        ]

    def test_normal_zip_and_directory_entry_accepted(self, tmp_path: Path) -> None:
        entries = [
            ("iterate/", b"", 0o040755),
            ("iterate/SKILL.md", b"---\nname: iterate\n---\n", 0o100644),
            ("iterate/a.txt", b"a", None),
        ]
        path = _zip_with_modes(tmp_path / "good.zip", entries)
        errors, _warnings, _size = publish_qoder.validate_zip(str(path))
        assert errors == []

    @pytest.mark.parametrize(
        "name",
        [
            "iterate/../../evil.txt",
            "iterate/../evil.txt",
            "iterate/./dot.txt",
            "/etc/passwd",
            "iterate/../SKILL.md",
        ],
    )
    def test_rejects_traversal_dot_and_absolute_paths(
        self, tmp_path: Path, name: str
    ) -> None:
        path = _zip_with_modes(
            tmp_path / "bad.zip",
            [*self._valid_entries(), (name, b"x", 0o100644)],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(str(path))
        assert any("unsafe member path" in error for error in errors), errors

    def test_rejects_backslash_member(self, tmp_path: Path) -> None:
        path = _zip_with_modes(
            tmp_path / "bad.zip",
            [*self._valid_entries(), ("iterate\\..\\evil.txt", b"x", 0o100644)],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(str(path))
        assert any("unsafe member path" in error for error in errors), errors

    def test_rejects_symlink_member(self, tmp_path: Path) -> None:
        path = _zip_with_modes(
            tmp_path / "bad.zip",
            [*self._valid_entries(), ("iterate/link", b"../../etc/passwd", 0o120777)],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(str(path))
        assert any("symlink member" in error for error in errors), errors

    def test_rejects_special_file_member(self, tmp_path: Path) -> None:
        path = _zip_with_modes(
            tmp_path / "bad.zip",
            [*self._valid_entries(), ("iterate/fifo", b"", 0o010644)],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(str(path))
        assert any("non-regular member" in error for error in errors), errors

    def test_rejects_file_entry_with_trailing_slash(self, tmp_path: Path) -> None:
        path = _zip_with_modes(
            tmp_path / "bad.zip",
            [*self._valid_entries(), ("iterate/not-a-dir/", b"", 0o100644)],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(str(path))
        assert any("must not end with '/'" in error for error in errors), errors

    def test_check_package_fails_on_traversal_zip(
        self, tmp_path: Path, capsys
    ) -> None:
        path = _zip_with_modes(
            tmp_path / "bad.zip",
            [*self._valid_entries(), ("iterate/../../evil.txt", b"x", 0o100644)],
        )
        rc = publish_qoder.check_package(str(path))
        captured = capsys.readouterr()
        assert rc == 1
        assert "unsafe member path" in captured.err
        assert "ok:" not in captured.out


def _minimal_source(tmp_path: Path) -> Path:
    """A minimal publishable skill tree (SKILL.md + one file)."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: iterate\ndescription: d\nversion: 9.9.9\n---\n# body\n",
        encoding="utf-8",
    )
    (source / "a.txt").write_text("a", encoding="utf-8")
    (source / "b").mkdir(parents=True)
    (source / "b" / "nested.txt").write_text("b", encoding="utf-8")
    return source


class TestFindHarness:
    def test_finds_harness_dir_at_any_depth(self, tmp_path: Path) -> None:
        tree = tmp_path / "iterate"
        (tree / "nested").mkdir(parents=True)
        (tree / "nested" / "harness").mkdir()
        (tree / "nested" / "harness" / "x").write_text("x", encoding="utf-8")
        hits = publish_qoder._find_harness(str(tree))
        assert hits == [os.path.join("nested", "harness")]

    def test_finds_file_named_harness(self, tmp_path: Path) -> None:
        tree = tmp_path / "iterate"
        tree.mkdir()
        (tree / "harness").write_text("x", encoding="utf-8")
        hits = publish_qoder._find_harness(str(tree))
        assert hits == ["harness"]

    def test_clean_tree_has_no_hits(self, tmp_path: Path) -> None:
        tree = tmp_path / "iterate"
        (tree / "scripts").mkdir(parents=True)
        (tree / "scripts" / "harness_guard.txt").write_text("x", encoding="utf-8")
        assert publish_qoder._find_harness(str(tree)) == []


def _zip_path_with_members(tmp_path: Path, entries: list[tuple[str, bytes]]) -> str:
    """Write ``entries`` into a zip file and return its path."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    buf.seek(0)
    path = tmp_path / "members.zip"
    path.write_bytes(buf.getvalue())
    return str(path)


class TestValidateZipTopLevel:
    def test_foreign_top_level_entry_rejected(self, tmp_path: Path) -> None:
        """A zip smuggling a rival top-level dir under a sorted-later name must
        fail: checking only names[0] would let 'z-pwn/evil' slip past."""
        zip_path = _zip_path_with_members(
            tmp_path,
            [("iterate/SKILL.md", b"# skill"), ("z-pwn/evil.sh", b"pwn")],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(zip_path)
        assert any("z-pwn" in e and "iterate" in e for e in errors), errors
        assert any("harness" in e for e in errors) is False

    def test_only_iterate_top_passes(self, tmp_path: Path) -> None:
        zip_path = _zip_path_with_members(
            tmp_path,
            [("iterate/SKILL.md", b"# skill"), ("iterate/config/iterate.config.yaml", b"goal: x")],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(zip_path)
        assert errors == []

    def test_harness_entry_anywhere_rejected(self, tmp_path: Path) -> None:
        zip_path = _zip_path_with_members(
            tmp_path,
            [("iterate/SKILL.md", b"# skill"), ("iterate/harness/x", b"x")],
        )
        errors, _warnings, _size = publish_qoder.validate_zip(zip_path)
        assert any("harness" in e for e in errors), errors


class TestBuildPackageDefaultOut:
    def test_build_without_out_survives(self, tmp_path: Path, monkeypatch) -> None:
        """Building without --out must leave the zip on disk.

        Regression: the default zip path lived inside the temp staging dir and
        was deleted when the context manager exited — a build with no --out
        silently produced nothing.
        """
        # `out=None` writes the zip to the process CWD; pin that to a temp dir
        # so the artifact never leaks into the repo working tree.
        monkeypatch.chdir(tmp_path)
        source = _minimal_source(tmp_path)
        zip_path, _warnings, meta = publish_qoder.build_package(
            "9.9.9", source=str(source), out=None
        )
        assert zip_path == meta["zip"]
        assert Path(zip_path).is_file()
        assert Path(zip_path).stat().st_size > 0

    def test_deterministic_zip_bytes(self, tmp_path: Path) -> None:
        """Two builds of the same tree produce byte-identical zips.

        Regression: the zip walk did not sort file entries, so ordering (and
        therefore the archive bytes) was filesystem-dependent, breaking
        checksum-and-upload flows.
        """
        source = _minimal_source(tmp_path)
        first, _w1, _m1 = publish_qoder.build_package(
            "9.9.9", source=str(source), out=str(tmp_path / "one.zip")
        )
        second, _w2, _m2 = publish_qoder.build_package(
            "9.9.9", source=str(source), out=str(tmp_path / "two.zip")
        )
        assert Path(first).read_bytes() == Path(second).read_bytes()


    def test_build_aborts_when_the_produced_zip_fails_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The zip-level verdict must be honoured, not just the staged tree's.

        The staged tree is checked before zipping, but the archive is what a
        consumer actually downloads: it is checked on its own, and a failure
        there must abort the build instead of publishing a broken package.
        """
        source = _minimal_source(tmp_path)
        monkeypatch.setattr(
            publish_qoder,
            "validate_zip",
            lambda _zip_path: (["duplicate member in package: iterate/SKILL.md"], [], 0),
        )

        with pytest.raises(ValueError, match="failed Qoder checks"):
            publish_qoder.build_package(
                "9.9.9", source=str(source), out=str(tmp_path / "bad.zip")
            )


class TestMinimalFrontmatterDescription:
    """`--frontmatter minimal` must always install the Qoder description.

    Regression: when SKILL.md already had only name/description/version, the
    rewrite branch was skipped and the author's generic description survived —
    the exact case the flag exists to normalise.
    """

    @staticmethod
    def _skill_from(zip_path: str) -> str:
        with zipfile.ZipFile(zip_path) as archive:
            return archive.read("iterate/SKILL.md").decode("utf-8")

    def test_already_clean_frontmatter_is_still_rewritten(self, tmp_path: Path) -> None:
        source = _minimal_source(tmp_path)
        zip_path, _warnings, _meta = publish_qoder.build_package(
            "9.9.9", source=str(source), out=str(tmp_path / "q.zip"), frontmatter="minimal"
        )
        skill = self._skill_from(zip_path)
        assert f"description: {publish_qoder.QODER_DESCRIPTION}" in skill
        assert "description: d\n" not in skill

    def test_explicit_description_override_wins(self, tmp_path: Path) -> None:
        source = _minimal_source(tmp_path)
        zip_path, _warnings, _meta = publish_qoder.build_package(
            "9.9.9",
            source=str(source),
            out=str(tmp_path / "q.zip"),
            frontmatter="minimal",
            description="Custom trigger text.",
        )
        skill = self._skill_from(zip_path)
        assert "description: Custom trigger text.\n" in skill

    def test_keep_preserves_the_author_description(self, tmp_path: Path) -> None:
        source = _minimal_source(tmp_path)
        zip_path, _warnings, _meta = publish_qoder.build_package(
            "9.9.9", source=str(source), out=str(tmp_path / "q.zip"), frontmatter="keep"
        )
        skill = self._skill_from(zip_path)
        assert "description: d\n" in skill


class TestCopyTreeDotfiles:
    def test_copy_tree_keeps_dotfiles_drops_only_git_and_excludes(
        self, tmp_path: Path
    ) -> None:
        """--source builds must match git-archive output on dotfiles.

        Regression: _copy_tree skipped every top-level dotfile, so --source
        trees dropped .gitignore / CI files that the canonical git-archive path
        ships — the fleet of distributions disagreed on the same skill body.
        """
        src = tmp_path / "src"
        src.mkdir()
        (src / ".gitignore").write_text("x", encoding="utf-8")
        (src / ".someconfig").write_text("y", encoding="utf-8")
        (src / ".git").mkdir(parents=True)
        (src / ".git" / "HEAD").write_text("ref", encoding="utf-8")
        (src / "harness").mkdir()
        (src / "harness" / "x.txt").write_text("h", encoding="utf-8")
        (src / "plain.txt").write_text("z", encoding="utf-8")

        dst = tmp_path / "dst"
        dst.mkdir()
        publish_qoder._copy_tree(str(src), str(dst), ("harness",))
        names = sorted(p.name for p in dst.iterdir())
        assert ".gitignore" in names
        assert ".someconfig" in names
        assert "plain.txt" in names
        assert ".git" not in names
        assert "harness" not in names


class TestCopyTrackedTree:
    def _git(self, repo: Path, args: list[str], env: dict) -> None:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            env=env,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode()

    def test_only_committed_files_copied_scratch_never_leaks(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Tracked-tree fallback must equal git archive: untracked dev/scratch
        artifacts in the working tree must never ship in the package body."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        (repo / "shipped.txt").write_text("s", encoding="utf-8")
        (repo / "scripts").mkdir()
        (repo / "scripts" / "install.py").write_text("ok", encoding="utf-8")
        (repo / ".gitignore").write_text("scratch.\n", encoding="utf-8")
        (repo / "scratch.py").write_text("untracked wat", encoding="utf-8")
        (repo / "dev").mkdir()
        (repo / "dev" / "experiments.py").write_text("dev only", encoding="utf-8")

        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        self._git(repo, ["init", "-q", "-b", "main"], env)
        self._git(repo, ["add", "SKILL.md", "shipped.txt", "scripts/install.py", ".gitignore"], env)
        self._git(repo, ["commit", "-q", "-m", "seed"], env)

        monkeypatch.setattr(publish_qoder, "REPO_ROOT", str(repo))
        dst = tmp_path / "dst"
        dst.mkdir()
        publish_qoder._copy_tracked_tree(str(dst), ("dev",))
        names = sorted(str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file())
        assert "SKILL.md" in names
        assert "shipped.txt" in names
        assert "scripts/install.py" in names
        assert ".gitignore" in names
        # Untracked scratch and excluded dir never ship.
        assert all("scratch.py" not in n for n in names)
        assert all("dev" not in n for n in names)

# ---------------------------------------------------------------------------
# Deterministic zip output + check-stream routing
# ---------------------------------------------------------------------------


class TestDeterministicZip:
    def _make_tree(self, root: Path) -> Path:
        tree = root / "iterate"
        tree.mkdir(parents=True)
        (tree / "SKILL.md").write_text("# iterate\n", encoding="utf-8")
        (tree / "scripts").mkdir()
        (tree / "scripts" / "a.py").write_text("print('x')\n", encoding="utf-8")
        return tree

    def test_identical_tree_with_different_mtimes_is_byte_identical(
        self, tmp_path: Path
    ) -> None:
        """`archive.write` copied each file's mtime into the zip entry.

        So `touch`/`git clone` changed the SHA-256 of an otherwise identical
        package, breaking the checksummed upload the docstring promised.
        """
        import hashlib

        tree1 = self._make_tree(tmp_path / "one")
        tree2 = self._make_tree(tmp_path / "two")
        # Differing mtimes: this is exactly what a fresh checkout vs a
        # working tree produce for the same content.
        os.utime(tree1 / "SKILL.md", (1_600_000_000, 1_600_000_000))
        os.utime(tree2 / "SKILL.md", (1_700_000_000, 1_700_000_000))
        os.utime(tree1 / "scripts" / "a.py", (1_500_000_000, 1_500_000_000))
        os.utime(tree2 / "scripts" / "a.py", (1_400_000_000, 1_400_000_000))

        zip1, zip2 = tmp_path / "a.zip", tmp_path / "b.zip"
        publish_qoder._zip_dir(str(tree1), str(zip1))
        publish_qoder._zip_dir(str(tree2), str(zip2))

        h1 = hashlib.sha256(zip1.read_bytes()).hexdigest()
        h2 = hashlib.sha256(zip2.read_bytes()).hexdigest()
        assert h1 == h2, "same content, different bytes — checksum will drift"

    def test_members_sorted_and_top_level_entry(self, tmp_path: Path) -> None:
        tree = self._make_tree(tmp_path)
        out = tmp_path / "pkg.zip"
        publish_qoder._zip_dir(str(tree), str(out))
        with zipfile.ZipFile(out) as archive:
            names = archive.namelist()
        assert names == sorted(names)
        assert all(name.startswith("iterate/") for name in names)

    def test_entry_timestamps_are_pinned(self, tmp_path: Path) -> None:
        tree = self._make_tree(tmp_path)
        out = tmp_path / "pkg.zip"
        publish_qoder._zip_dir(str(tree), str(out))
        with zipfile.ZipFile(out) as archive:
            for info in archive.infolist():
                assert info.date_time == (1980, 1, 1, 0, 0, 0), info.filename

    def test_file_members_are_marked_as_regular_files(self, tmp_path: Path) -> None:
        """Regression: entries used S_IFDIR (0o40000) instead of S_IFREG."""
        tree = self._make_tree(tmp_path)
        out = tmp_path / "pkg.zip"
        publish_qoder._zip_dir(str(tree), str(out))
        with zipfile.ZipFile(out) as archive:
            for info in archive.infolist():
                mode = (info.external_attr >> 16) & 0o170000
                assert mode == 0o100000, (info.filename, oct(mode))

    def test_content_round_trips(self, tmp_path: Path) -> None:
        tree = self._make_tree(tmp_path)
        out = tmp_path / "pkg.zip"
        publish_qoder._zip_dir(str(tree), str(out))
        with zipfile.ZipFile(out) as archive:
            assert archive.read("iterate/SKILL.md") == b"# iterate\n"
            assert archive.read("iterate/scripts/a.py") == b"print('x')\n"


class TestCheckStreamRouting:
    def test_errors_go_to_stderr(self, tmp_path: Path, capsys) -> None:
        """Failures must not be swallowed by `check ... > out`."""
        broken = tmp_path / "not-a-package"
        broken.mkdir()
        code = publish_qoder.main(["check", str(broken)])
        captured = capsys.readouterr()
        assert code == 1
        assert captured.out == "" or "ok:" not in captured.out
        assert "error: " in captured.err

    def test_pass_verdict_goes_to_stdout(self, tmp_path: Path, capsys) -> None:
        """A passing package must print its verdict to stdout only."""
        tree = tmp_path / "iterate"
        tree.mkdir()
        (tree / "SKILL.md").write_text("# x\n", encoding="utf-8")
        code = publish_qoder.main(["check", str(tree)])
        captured = capsys.readouterr()
        assert code in (0, 1)
        if code == 0:
            assert captured.out.startswith("ok:")
            assert captured.err == ""


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


class TestCheckPackageMissingPath:
    def test_nonexistent_path_reports_cleanly(self, capsys) -> None:
        # Used to reach os.path.getsize() inside validate_zip and surface a
        # bare FileNotFoundError traceback instead of a verdict.
        rc = publish_qoder.check_package("/definitely/not/here/package.zip")
        captured = capsys.readouterr()
        assert rc == 1
        assert "no such file or directory" in (captured.out + captured.err)


class TestArchiveScratchFileStaysOutOfPackage:
    def test_no_archive_scratch_file_left_in_destination(self, tmp_path) -> None:
        """The `git archive -o` scratch zip must not land inside the staged tree.

        It used to be written as ``<dst>/.archive-src.zip``; an interrupted run
        left it in the very tree that gets packaged.
        """
        dst = tmp_path / "stage"
        dst.mkdir()
        publish_qoder._git_archive_extract(str(dst), [])
        assert (dst / "SKILL.md").is_file()
        assert not (dst / ".archive-src.zip").exists()
        assert list(dst.glob("*.zip")) == []

    def test_failed_archive_leaves_destination_clean(self, tmp_path, monkeypatch) -> None:
        dst = tmp_path / "stage"
        dst.mkdir()

        class _Result:
            returncode = 1
            stderr = b"boom"
            stdout = b""

        monkeypatch.setattr(publish_qoder.subprocess, "run", lambda *a, **k: _Result())
        with pytest.raises(RuntimeError):
            publish_qoder._git_archive_extract(str(dst), [])
        assert list(dst.iterdir()) == []


class TestVersionAndZipNameSafety:
    def test_safe_versions_accepted(self) -> None:
        for version in ("3.27.0", "v1.2.3", "local", "3.27.0-rc.1+build.5"):
            assert publish_qoder._validate_version_name(version) == version

    @pytest.mark.parametrize(
        "bad",
        ["", "   ", "..", "../escape", "1/2", "1\\2", "a b", ".hidden", "v..1"],
    )
    def test_unsafe_versions_rejected(self, bad: str) -> None:
        with pytest.raises(ValueError, match="invalid version"):
            publish_qoder._validate_version_name(bad)

    def test_build_package_rejects_path_traversal_version(
        self, tmp_path: Path
    ) -> None:
        source = _minimal_source(tmp_path)
        out = tmp_path / "x.zip"
        with pytest.raises(ValueError, match="invalid version"):
            publish_qoder.build_package(
                "../escape", source=str(source), out=str(out)
            )
        assert not out.exists()

    def test_cli_build_bad_version_returns_1(
        self, tmp_path: Path, capsys
    ) -> None:
        source = _minimal_source(tmp_path)
        out = tmp_path / "x.zip"
        code = publish_qoder.main(
            ["build", "--version", "../bad", "--source", str(source), "--out", str(out)]
        )
        captured = capsys.readouterr()
        assert code == 1
        assert "invalid version" in captured.err
        assert not out.exists()

    def test_zip_arcname_forces_forward_slashes(self) -> None:
        assert (
            publish_qoder._zip_arcname("iterate", "config\\a.yml")
            == "iterate/config/a.yml"
        )
        assert (
            publish_qoder._zip_arcname("iterate", "config/a.yml")
            == "iterate/config/a.yml"
        )

    def test_zip_dir_members_use_forward_slashes_and_validate(
        self, tmp_path: Path
    ) -> None:
        tree = tmp_path / "iterate"
        (tree / "config").mkdir(parents=True)
        (tree / "SKILL.md").write_text("# iterate\n", encoding="utf-8")
        (tree / "config" / "a.yml").write_text("goal: x\n", encoding="utf-8")
        zip_path = tmp_path / "pkg.zip"
        publish_qoder._zip_dir(str(tree), str(zip_path))
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
        assert "iterate/SKILL.md" in names
        assert "iterate/config/a.yml" in names
        assert all("\\" not in name for name in names)
        errors, _warnings, _size = publish_qoder.validate_zip(str(zip_path))
        assert errors == []
