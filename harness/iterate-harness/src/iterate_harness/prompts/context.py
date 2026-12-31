"""Higher-level system prompt assembly.

The runtime prompt is assembled from independent, named *sections* (system
prompt, mode flags, skills, delegation, project instructions, local rules,
issue/PR context and memory). :func:`build_runtime_system_sections` exposes
that decomposition as :class:`PromptSection` values so the prompt & context
workbench (``ih prompts`` / ``GET /api/v1/prompts``) can describe exactly what
the model is told, in order, with the same code path that builds the runtime
prompt. :func:`build_runtime_system_prompt` joins the non-empty sections and
produces byte-identical output to the historical single-string builder.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from iterate_harness.config.settings import Settings
from iterate_harness.coordinator.coordinator_mode import get_coordinator_system_prompt, is_coordinator_mode
from iterate_harness.memory.inject import build_memory_injection
from iterate_harness.memory.paths import project_memory_dir
from iterate_harness.personalization.rules import load_local_rules, rules_path
from iterate_harness.prompts.claudemd import discover_claude_md_files, load_claude_md_prompt
from iterate_harness.prompts.system_prompt import build_system_prompt
from iterate_harness.skills.loader import load_skill_registry
from iterate_harness.utils.fs import is_regular_file

#: Per-file cap for instruction files (CLAUDE.md / rules / ITERATE.md copies).
INSTRUCTION_FILE_MAX_CHARS = 12000
#: Cap for ITERATE.md's injected prefix.
ITERATE_MD_MAX_CHARS = 4000
#: Cap for issue / PR comment context files.
CONTEXT_FILE_MAX_CHARS = 12000


@dataclass(frozen=True)
class PromptSection:
    """One named section of the runtime system prompt."""

    name: str
    kind: str
    title: str
    source: str
    text: str
    meta: dict[str, object] = field(default_factory=dict)


def _build_skills_section(
    cwd: str | Path,
    *,
    extra_skill_dirs: Iterable[str | Path] | None = None,
    extra_plugin_roots: Iterable[str | Path] | None = None,
    settings: Settings | None = None,
) -> str | None:
    """Build a system prompt section listing available skills."""
    registry = load_skill_registry(
        cwd,
        extra_skill_dirs=extra_skill_dirs,
        extra_plugin_roots=extra_plugin_roots,
        settings=settings,
    )
    skills = [skill for skill in registry.list_skills() if not skill.disable_model_invocation]
    if not skills:
        return None
    lines = [
        "# Available Skills",
        "",
        "The following skills are available via the `skill` tool. "
        "When a user's request matches a skill, invoke it with `skill(name=\"<skill_name>\")` "
        "to load detailed instructions before proceeding. "
        "User-invocable skills can also be run directly by the user as `/<skill-name>`.",
        "",
    ]
    for skill in skills:
        command_name = skill.command_name or skill.name
        display = f" ({skill.display_name})" if skill.display_name else ""
        lines.append(f"- **{command_name}**{display}: {skill.description}")
    return "\n".join(lines)


def _build_delegation_section() -> str:
    """Build a concise section describing delegation and worker usage."""
    return "\n".join(
        [
            "# Delegation And Subagents",
            "",
            "IterateHarness can delegate background work with the `agent` tool.",
            "Use it when the user explicitly asks for a subagent, background worker, or parallel investigation, "
            "or when the task clearly benefits from splitting off a focused worker.",
            "",
            "Default pattern:",
            '- Spawn with `agent(description=..., prompt=..., subagent_type=\"worker\")`.',
            "- Inspect running or recorded workers with `/agents`.",
            "- Inspect one worker in detail with `/agents show TASK_ID`.",
            "- Send follow-up instructions with `send_message(task_id=..., message=...)`.",
            "- Read worker output with `task_output(task_id=...)`.",
            "",
            "Prefer a normal direct answer for simple tasks. Use subagents only when they materially help.",
        ]
    )


def project_context_path(cwd: str | Path, filename: str) -> Path:
    """Resolve ``<cwd>/.iterate-harness/<filename>`` WITHOUT creating the dir.

    Prompt assembly and read-only inventories must not leave a
    ``.iterate-harness`` directory behind just because they looked.
    """
    return Path(cwd).resolve() / ".iterate-harness" / filename


def find_iterate_md(cwd: str | Path) -> Path | None:
    """Return the nearest ``ITERATE.md`` walking UP from *cwd* (or ``None``)."""
    root = Path(cwd).resolve()
    for candidate_dir in (root, *root.parents):
        path = candidate_dir / "ITERATE.md"
        if path.is_file():
            return path
    return None


def _build_iterate_project_section(cwd: str | Path) -> str:
    """Inject the project's ITERATE.md knowledge base (truncated) when present.

    The file is located by walking UP from ``cwd`` — same discovery rule as
    the ``iterate_context`` tool — so loop kickoffs started in a subdirectory
    still see the root knowledge base. Only a summary-sized prefix is
    inlined; the full file stays available via the ``iterate_context`` tool.
    """
    max_chars = ITERATE_MD_MAX_CHARS
    path = find_iterate_md(cwd)
    if path is None:
        return ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not content:
        return ""
    clipped = content[:max_chars]
    suffix = "" if len(content) <= max_chars else "\n…[truncated — full file via iterate_context]"
    return (
        "# Iterate Project Knowledge (ITERATE.md)\n\n"
        "The project knowledge base below was generated by iterate "
        "onboarding. Respect its module map, conventions and protected "
        "areas during any review or fix.\n\n```md\n"
        + clipped
        + suffix
        + "\n```"
    )


def _read_context_file(path: Path) -> tuple[str, int]:
    """Return ``(stripped_content, total_chars)`` for a context file, safely.

    Non-regular files (directories, FIFOs, devices, symlinks) and unreadable
    files yield ``("", 0)`` instead of hanging or raising.
    """
    if path.is_symlink() or not is_regular_file(path):
        return "", 0
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", 0
    content = raw.strip()
    return content, len(content)


def _instruction_files_meta(cwd: str | Path) -> tuple[list[str], bool]:
    """Return readable instruction file paths and whether any exceed the cap."""
    files: list[str] = []
    truncated = False
    for path in discover_claude_md_files(cwd):
        if path.is_symlink() or not is_regular_file(path):
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files.append(str(path))
        if len(content) > INSTRUCTION_FILE_MAX_CHARS:
            truncated = True
    return files, truncated


def build_runtime_system_sections(
    settings: Settings,
    *,
    cwd: str | Path,
    latest_user_prompt: str | None = None,
    extra_skill_dirs: Iterable[str | Path] | None = None,
    extra_plugin_roots: Iterable[str | Path] | None = None,
    include_project_memory: bool = True,
) -> list[PromptSection]:
    """Build the named runtime system-prompt sections, in injection order.

    The returned sections include empty-text placeholders only when a source
    was found but produced no text (for example an empty local rules file is
    omitted); :func:`build_runtime_system_prompt` filters on ``text.strip()``
    so callers that join them get the exact runtime prompt.
    """
    sections: list[PromptSection] = []
    coordinator = is_coordinator_mode()

    if coordinator:
        sections.append(
            PromptSection(
                name="system",
                kind="coordinator",
                title="Coordinator System Prompt",
                source="coordinator mode",
                text=get_coordinator_system_prompt(),
                meta={
                    "coordinator_mode": True,
                    "custom_prompt": False,
                    "truncated": False,
                },
            )
        )
    else:
        custom = settings.system_prompt is not None
        sections.append(
            PromptSection(
                name="system",
                kind="base",
                title="System Prompt",
                source="settings.system_prompt" if custom else "builtin",
                text=build_system_prompt(custom_prompt=settings.system_prompt, cwd=str(cwd)),
                meta={
                    "coordinator_mode": False,
                    "custom_prompt": custom,
                    "truncated": False,
                },
            )
        )

    if settings.fast_mode:
        sections.append(
            PromptSection(
                name="fast_mode",
                kind="mode",
                title="Session Mode",
                source="settings.fast_mode",
                text=(
                    "# Session Mode\nFast mode is enabled. Prefer concise replies, "
                    "minimal tool use, and quicker progress over exhaustive exploration."
                ),
                meta={"enabled": True, "truncated": False},
            )
        )

    sections.append(
        PromptSection(
            name="reasoning_settings",
            kind="settings",
            title="Reasoning Settings",
            source="settings.effort / settings.passes",
            text=(
                "# Reasoning Settings\n"
                f"- Effort: {settings.effort}\n"
                f"- Passes: {settings.passes}\n"
                "Adjust depth and iteration count to match these settings while still completing the task."
            ),
            meta={
                "effort": settings.effort,
                "passes": settings.passes,
                "truncated": False,
            },
        )
    )

    if not coordinator:
        skills_section = _build_skills_section(
            cwd,
            extra_skill_dirs=extra_skill_dirs,
            extra_plugin_roots=extra_plugin_roots,
            settings=settings,
        )
        if skills_section:
            sections.append(
                PromptSection(
                    name="skills",
                    kind="skills",
                    title="Available Skills",
                    source="skill registry",
                    text=skills_section,
                    meta={"truncated": False},
                )
            )
        sections.append(
            PromptSection(
                name="delegation",
                kind="delegation",
                title="Delegation And Subagents",
                source="builtin",
                text=_build_delegation_section(),
                meta={"truncated": False},
            )
        )

    claude_md = load_claude_md_prompt(cwd)
    if claude_md:
        files, truncated = _instruction_files_meta(cwd)
        sections.append(
            PromptSection(
                name="claude_md",
                kind="instructions",
                title="Project Instructions",
                source="discovered instruction files",
                text=claude_md,
                meta={
                    "files": files,
                    "max_chars_per_file": INSTRUCTION_FILE_MAX_CHARS,
                    "truncated": truncated,
                },
            )
        )

    iterate_section = _build_iterate_project_section(cwd)
    if iterate_section:
        iterate_path = find_iterate_md(cwd)
        iterate_total = 0
        if iterate_path is not None:
            try:
                iterate_total = len(
                    iterate_path.read_text(encoding="utf-8", errors="replace").strip()
                )
            except OSError:
                iterate_total = 0
        sections.append(
            PromptSection(
                name="iterate_md",
                kind="project",
                title="Iterate Project Knowledge (ITERATE.md)",
                source=str(iterate_path) if iterate_path is not None else "ITERATE.md",
                text=iterate_section,
                meta={
                    "path": str(iterate_path) if iterate_path is not None else "",
                    "max_chars": ITERATE_MD_MAX_CHARS,
                    "source_chars": iterate_total,
                    "truncated": iterate_total > ITERATE_MD_MAX_CHARS,
                },
            )
        )

    local_rules = load_local_rules()
    if local_rules:
        sections.append(
            PromptSection(
                name="local_rules",
                kind="rules",
                title="Local Environment Rules",
                source=str(rules_path()),
                text=f"# Local Environment Rules\n\n{local_rules}",
                meta={"path": str(rules_path()), "truncated": False},
            )
        )

    for name, title, path in (
        ("issue_context", "Issue Context", project_context_path(cwd, "issue.md")),
        ("pr_comments", "Pull Request Comments", project_context_path(cwd, "pr_comments.md")),
    ):
        content, total_chars = _read_context_file(path)
        if content:
            sections.append(
                PromptSection(
                    name=name,
                    kind="issue" if name == "issue_context" else "pull_request",
                    title=title,
                    source=str(path),
                    text=f"# {title}\n\n```md\n{content[:CONTEXT_FILE_MAX_CHARS]}\n```",
                    meta={
                        "path": str(path),
                        "source_chars": total_chars,
                        "max_chars": CONTEXT_FILE_MAX_CHARS,
                        "truncated": total_chars > CONTEXT_FILE_MAX_CHARS,
                    },
                )
            )

    if include_project_memory and settings.memory.enabled:
        # One shared builder with `ih memory preview` / the console memory
        # page, so the preview cannot drift from what the model is told.
        injection = build_memory_injection(
            cwd,
            latest_user_prompt,
            max_entrypoint_lines=settings.memory.max_entrypoint_lines,
            max_files=settings.memory.max_files,
        )
        entrypoint = project_memory_dir(cwd) / "MEMORY.md"
        for text in injection.sections:
            if text.startswith("# Relevant Memories"):
                sections.append(
                    PromptSection(
                        name="memory_relevant",
                        kind="memory",
                        title="Relevant Memories",
                        source="memory relevance search",
                        text=text,
                        meta={
                            "files": [item.name for item in injection.files],
                            "truncated_files": [
                                item.name for item in injection.files if item.truncated
                            ],
                            "max_entry_chars": injection.max_entry_chars,
                            "truncated": any(item.truncated for item in injection.files),
                        },
                    )
                )
            else:
                sections.append(
                    PromptSection(
                        name="memory",
                        kind="memory",
                        title="Memory",
                        source=str(entrypoint),
                        text=text,
                        meta={
                            "path": str(entrypoint),
                            "entrypoint_truncated": bool(
                                injection.entrypoint is not None
                                and injection.entrypoint.truncated
                            ),
                            "truncated": bool(
                                injection.entrypoint is not None
                                and injection.entrypoint.truncated
                            ),
                            "entrypoint_lines_total": injection.entrypoint_lines_total,
                            "entrypoint_lines_included": injection.entrypoint_lines_included,
                        },
                    )
                )

    return sections


def build_runtime_system_prompt(
    settings: Settings,
    *,
    cwd: str | Path,
    latest_user_prompt: str | None = None,
    extra_skill_dirs: Iterable[str | Path] | None = None,
    extra_plugin_roots: Iterable[str | Path] | None = None,
    include_project_memory: bool = True,
) -> str:
    """Build the runtime system prompt with project instructions and memory."""
    sections = build_runtime_system_sections(
        settings,
        cwd=cwd,
        latest_user_prompt=latest_user_prompt,
        extra_skill_dirs=extra_skill_dirs,
        extra_plugin_roots=extra_plugin_roots,
        include_project_memory=include_project_memory,
    )
    return "\n\n".join(section.text for section in sections if section.text.strip())
