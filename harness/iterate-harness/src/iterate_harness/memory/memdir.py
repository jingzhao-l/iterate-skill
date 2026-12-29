"""Memory prompt helpers."""

from __future__ import annotations

from pathlib import Path

from iterate_harness.memory.paths import project_memory_dir
from iterate_harness.utils.fs import is_regular_file


def load_memory_prompt(cwd: str | Path, *, max_entrypoint_lines: int = 200) -> str | None:
    """Return the memory prompt section for the current project.

    Reads without creating the memory directory (read-only inventories and
    prompt previews must not leave a trace) and degrades to the empty placeholder
    when ``MEMORY.md`` is not a readable regular file.
    """
    memory_dir = project_memory_dir(cwd)
    entrypoint = memory_dir / "MEMORY.md"
    lines = [
        "# Memory",
        f"- Persistent memory directory: {memory_dir}",
        "- Use this directory to store durable user or project context that should survive future sessions.",
        "- Prefer concise topic files plus an index entry in MEMORY.md.",
    ]

    content_lines: list[str] | None = None
    if is_regular_file(entrypoint):
        try:
            content_lines = entrypoint.read_text(encoding="utf-8").splitlines()[
                :max_entrypoint_lines
            ]
        except (OSError, UnicodeDecodeError):
            content_lines = None
    if content_lines:
        lines.extend(["", "## MEMORY.md", "```md", *content_lines, "```"])
    else:
        lines.extend(
            [
                "",
                "## MEMORY.md",
                "(not created yet)",
            ]
        )

    return "\n".join(lines)
