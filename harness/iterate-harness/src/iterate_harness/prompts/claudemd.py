"""CLAUDE.md discovery and loading."""

from __future__ import annotations

from pathlib import Path

from iterate_harness.utils.fs import is_regular_file


def discover_claude_md_files(cwd: str | Path) -> list[Path]:
    """Discover relevant CLAUDE.md instruction files from the cwd upward."""
    current = Path(cwd).resolve()
    results: list[Path] = []
    seen: set[Path] = set()

    for directory in [current, *current.parents]:
        for candidate in (
            directory / "CLAUDE.md",
            directory / ".claude" / "CLAUDE.md",
            directory / "ITERATE.md",
        ):
            if candidate.exists() and candidate not in seen:
                results.append(candidate)
                seen.add(candidate)

        rules_dir = directory / ".claude" / "rules"
        if rules_dir.is_dir():
            for rule in sorted(rules_dir.glob("*.md")):
                if rule not in seen:
                    results.append(rule)
                    seen.add(rule)

        if directory.parent == directory:
            break

    return results


def _read_instruction_file(path: Path) -> str | None:
    """Read one instruction file, skipping symlinks, non-regular and unreadable files."""
    if path.is_symlink() or not is_regular_file(path):
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def load_claude_md_prompt(cwd: str | Path, *, max_chars_per_file: int = 12000) -> str | None:
    """Load discovered instruction files into one prompt section.

    A directory, FIFO, device, symlink or unreadable file at a discovered path
    is skipped instead of aborting prompt assembly; if no file could be read
    the section is omitted (``None``).
    """
    files = discover_claude_md_files(cwd)
    if not files:
        return None

    lines = ["# Project Instructions"]
    rendered = 0
    for path in files:
        content = _read_instruction_file(path)
        if content is None:
            continue
        if len(content) > max_chars_per_file:
            content = content[:max_chars_per_file] + "\n...[truncated]..."
        lines.extend(["", f"## {path}", "```md", content.strip(), "```"])
        rendered += 1
    if rendered == 0:
        return None
    return "\n".join(lines)
