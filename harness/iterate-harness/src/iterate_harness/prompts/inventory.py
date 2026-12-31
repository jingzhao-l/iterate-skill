"""Read-only prompt & context workbench inventory (design §17.3 P28).

The runtime system prompt is assembled from independent, named sections
(``iterate_harness.prompts.context.build_runtime_system_sections``) plus the
kickoff template presets in :mod:`iterate_harness.iterate.prompts`. Before this
module an operator could only see the final concatenated prompt from inside the
REPL; a branch that silently dropped a section (coordinator mode), a truncated
``CLAUDE.md`` / ``ITERATE.md`` / issue context, missing ``ITERATE.md`` with
onboarding drift, or a corrupt local-rules store was invisible from the CLI and
the console.

:func:`build_prompt_inventory` projects the same section builder into a
normalized, JSON-ready model shared by ``ih prompts`` and
``GET /api/v1/prompts``. It is strictly read-only: loading settings uses
:func:`load_settings_readonly`, and no directory (config/data/memory/
``.iterate-harness``) is created just because someone looked. Issues never
auto-fix; each carries a copyable remedy using commands that actually exist.
"""

from __future__ import annotations

import datetime
import difflib
from pathlib import Path
from typing import Any, Iterable

from iterate_harness.config.settings import Settings, load_settings_readonly
from iterate_harness.iterate.onboarding import check_onboarding_drift
from iterate_harness.iterate.prompts import DEFAULT_TEMPLATE, TEMPLATE_PRESETS
from iterate_harness.memory.inject import (
    DEFAULT_MAX_ENTRY_CHARS,
    build_memory_injection,
)
from iterate_harness.memory.paths import project_memory_dir
from iterate_harness.personalization.rules import (
    facts_path,
    load_facts_with_problem,
    rules_path,
)
from iterate_harness.prompts.claudemd import discover_claude_md_files
from iterate_harness.prompts.context import (
    CONTEXT_FILE_MAX_CHARS,
    INSTRUCTION_FILE_MAX_CHARS,
    ITERATE_MD_MAX_CHARS,
    PromptSection,
    build_runtime_system_sections,
    project_context_path,
)
from iterate_harness.utils.fs import is_regular_file

UTC = datetime.timezone.utc

#: Characters of each section shown in the inventory row preview.
PREVIEW_CHARS = 240

#: Known runtime prompt section names, in canonical injection order, with the
#: metadata an absent section still needs for ``show`` / the detail pane.
SECTION_CATALOG: dict[str, dict[str, str]] = {
    "system": {"kind": "base", "title": "System Prompt"},
    "fast_mode": {"kind": "mode", "title": "Session Mode"},
    "reasoning_settings": {"kind": "settings", "title": "Reasoning Settings"},
    "skills": {"kind": "skills", "title": "Available Skills"},
    "delegation": {"kind": "delegation", "title": "Delegation And Subagents"},
    "claude_md": {"kind": "instructions", "title": "Project Instructions"},
    "iterate_md": {
        "kind": "project",
        "title": "Iterate Project Knowledge (ITERATE.md)",
    },
    "local_rules": {"kind": "rules", "title": "Local Environment Rules"},
    "issue_context": {"kind": "issue", "title": "Issue Context"},
    "pr_comments": {"kind": "pull_request", "title": "Pull Request Comments"},
    "memory": {"kind": "memory", "title": "Memory"},
    "memory_relevant": {"kind": "memory", "title": "Relevant Memories"},
}

_SECTION_ISSUE_PREFIXES: dict[str, tuple[str, ...]] = {
    "system": ("custom_system_prompt_blank", "coordinator_mode"),
    "fast_mode": ("fast_mode",),
    "skills": ("coordinator_mode",),
    "delegation": ("coordinator_mode",),
    "claude_md": ("instruction_",),
    "iterate_md": ("iterate_md_",),
    "issue_context": ("issue_context_",),
    "pr_comments": ("pr_comments_",),
    "local_rules": ("local_rules_", "facts_"),
    "memory": ("memory_",),
    "memory_relevant": ("memory_",),
}


def _issue(
    kind: str,
    target: str,
    detail: str,
    remedy: str,
    *,
    severity: str = "warning",
) -> dict[str, str]:
    return {
        "section": "prompts",
        "kind": kind,
        "target": target,
        "severity": severity,
        "detail": detail,
        "remedy": remedy,
    }


def _template_rows() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": str(data.get("description") or ""),
            "default": name == DEFAULT_TEMPLATE,
            "dry_run_suffix": str(data.get("dry_run_suffix") or ""),
            "normal_suffix": str(data.get("normal_suffix") or ""),
        }
        for name, data in TEMPLATE_PRESETS.items()
    ]


def list_prompt_templates() -> list[dict[str, Any]]:
    """Return the registered kickoff template presets with suffix text."""
    return _template_rows()


def _section_row(
    index: int,
    section: PromptSection,
    *,
    preview_chars: int = PREVIEW_CHARS,
) -> dict[str, Any]:
    text = section.text or ""
    truncated = bool(section.meta.get("truncated", False))
    return {
        "index": index,
        "name": section.name,
        "kind": section.kind,
        "title": section.title,
        "source": section.source,
        "chars": len(text),
        "lines": len(text.splitlines()) if text else 0,
        "preview": text[:preview_chars],
        "truncated": truncated,
    }


def _check_instruction_files(cwd: Path, issues: list[dict[str, str]]) -> None:
    for path in discover_claude_md_files(cwd):
        target = str(path)
        if path.is_symlink():
            issues.append(
                _issue(
                    "instruction_symlink",
                    target,
                    "发现的指令文件是符号链接，提示词组装会跳过它。",
                    "改用普通文件（复制内容到真实文件并移走符号链接）后重试。",
                )
            )
            continue
        if not is_regular_file(path):
            issues.append(
                _issue(
                    "instruction_not_regular",
                    target,
                    "发现的指令文件不是普通文件（目录/FIFO/设备），提示词组装会跳过它。",
                    "移走该路径或替换为普通 Markdown 文件后重试。",
                )
            )
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            issues.append(
                _issue(
                    "instruction_unreadable",
                    target,
                    f"无法读取指令文件：{exc}",
                    f"运行 `chmod +r {target}`（或移走该文件）后重试。",
                )
            )
            continue
        if len(text) > INSTRUCTION_FILE_MAX_CHARS:
            issues.append(
                _issue(
                    "instruction_truncated",
                    target,
                    (
                        f"指令文件 {len(text)} 字符，超过单文件 "
                        f"{INSTRUCTION_FILE_MAX_CHARS} 字符上限，注入内容被截断。"
                    ),
                    (
                        f"精简该文件到 {INSTRUCTION_FILE_MAX_CHARS} 字符以内，"
                        "或拆分到 `.claude/rules/*.md`。"
                    ),
                )
            )


def _find_iterate_md_candidate(cwd: Path) -> Path | None:
    for directory in (cwd, *cwd.parents):
        candidate = directory / "ITERATE.md"
        if candidate.exists() or candidate.is_symlink():
            return candidate
    return None


def _check_iterate_md(cwd: Path, issues: list[dict[str, str]]) -> None:
    path = _find_iterate_md_candidate(cwd)
    if path is None:
        issues.append(
            _issue(
                "iterate_md_missing",
                "ITERATE.md",
                "未找到 ITERATE.md：运行提示词缺少项目模块地图与约定（iterate_context 也无内容）。",
                "运行 `ih iterate onboard` 生成 ITERATE.md。",
            )
        )
    elif not is_regular_file(path):
        issues.append(
            _issue(
                "iterate_md_unreadable",
                str(path),
                "ITERATE.md 不是可读的普通文件（目录/FIFO/悬空符号链接），不会被注入提示词。",
                f"移走或替换 {path} 为普通 Markdown 文件，然后运行 `ih iterate onboard`。",
            )
        )
    else:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            issues.append(
                _issue(
                    "iterate_md_unreadable",
                    str(path),
                    f"无法读取 ITERATE.md：{exc}",
                    f"运行 `chmod +r {path}` 后重试；或重新生成：`ih iterate refresh`。",
                )
            )
        else:
            stripped = text.strip()
            if not stripped:
                issues.append(
                    _issue(
                        "iterate_md_empty",
                        str(path),
                        "ITERATE.md 内容为空：提示词不会注入项目知识，iterate_context 也没有可用内容。",
                        "运行 `ih iterate refresh` 或 `ih iterate onboard` 重新生成 ITERATE.md。",
                    )
                )
            elif len(stripped) > ITERATE_MD_MAX_CHARS:
                issues.append(
                    _issue(
                        "iterate_md_truncated",
                        str(path),
                        (
                            f"ITERATE.md 共 {len(stripped)} 字符，运行提示词只注入前 "
                            f"{ITERATE_MD_MAX_CHARS} 字符，其余内容需通过 iterate_context 工具读取。"
                        ),
                        (
                            f"精简 ITERATE.md 的 AI 维护区到 {ITERATE_MD_MAX_CHARS} 字符以内"
                            "（或依赖 iterate_context 读取完整文件）。"
                        ),
                    )
                )

    try:
        drift = check_onboarding_drift(cwd)
    except Exception as exc:  # noqa: BLE001 - a broken config must not crash the workbench
        issues.append(
            _issue(
                "iterate_md_drift_error",
                str(cwd / "iterate.config.yaml"),
                f"无法检查 onboarding drift：{type(exc).__name__}: {exc}",
                "检查 iterate.config.yaml 的 onboarding 配置后运行 `ih iterate refresh`。",
            )
        )
        return
    if drift is not None and drift.has_drift:
        issues.append(
            _issue(
                "iterate_md_drift",
                str(path) if path is not None else "ITERATE.md",
                f"Onboarding drift 已检测到 manifest 变更：{drift.summary()}",
                "运行 `ih iterate refresh` 更新 ITERATE.md，或 `ih iterate reonboard` 重新梳理项目。",
            )
        )


def _check_context_files(cwd: Path, issues: list[dict[str, str]]) -> None:
    for name, filename in (
        ("issue_context", "issue.md"),
        ("pr_comments", "pr_comments.md"),
    ):
        path = project_context_path(cwd, filename)
        if not (path.exists() or path.is_symlink()):
            continue
        target = str(path)
        if path.is_symlink():
            issues.append(
                _issue(
                    f"{name}_symlink",
                    target,
                    f"{filename} 是符号链接，提示词组装会跳过它。",
                    f"复制内容到普通文件并移走符号链接：{path}",
                )
            )
            continue
        if not is_regular_file(path):
            issues.append(
                _issue(
                    f"{name}_not_regular",
                    target,
                    f"{filename} 不是普通文件（目录/FIFO/设备），提示词组装会跳过它。",
                    f"移走或替换 {path} 为普通 Markdown 文件后重试。",
                )
            )
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            issues.append(
                _issue(
                    f"{name}_unreadable",
                    target,
                    f"无法读取 {filename}：{exc}",
                    f"运行 `chmod +r {path}`（或移走该文件）后重试。",
                )
            )
            continue
        stripped = text.strip()
        if len(stripped) > CONTEXT_FILE_MAX_CHARS:
            issues.append(
                _issue(
                    f"{name}_truncated",
                    target,
                    (
                        f"{filename} 共 {len(stripped)} 字符，超过 "
                        f"{CONTEXT_FILE_MAX_CHARS} 字符上限，注入内容被截断。"
                    ),
                    f"精简 {path} 到 {CONTEXT_FILE_MAX_CHARS} 字符以内后重试。",
                )
            )


def _check_local_rules(issues: list[dict[str, str]]) -> None:
    path = rules_path()
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not is_regular_file(path):
            issues.append(
                _issue(
                    "local_rules_not_regular",
                    str(path),
                    "本地规则路径不是普通文件（目录/FIFO/符号链接），运行提示词会忽略它。",
                    (
                        f"移走该路径（例如 `mv {path} {path}.bak`），"
                        "再运行 `ih personalization list --rules` 检查本地规则。"
                    ),
                )
            )
        else:
            try:
                path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                issues.append(
                    _issue(
                        "local_rules_unreadable",
                        str(path),
                        f"无法读取本地规则文件：{exc}",
                        (
                            f"运行 `chmod +r {path}`；或移走该文件并用 "
                            "`ih personalization clear --yes` 重建本地规则。"
                        ),
                    )
                )

    _, problem = load_facts_with_problem()
    if problem:
        issues.append(
            _issue(
                "facts_invalid",
                str(facts_path()),
                f"本地环境事实不可用：{problem}",
                (
                    "运行 `ih personalization list` 检查事实；"
                    "修复或移走损坏的 facts.json，或运行 "
                    "`ih personalization clear --yes` 清空本地规则与事实后重试。"
                ),
            )
        )


def _memory_file_issue(name: str, chars_total: int, chars_included: int | None = None) -> dict[str, str]:
    included = chars_included if chars_included is not None else DEFAULT_MAX_ENTRY_CHARS
    return _issue(
        "memory_file_truncated",
        name,
        (
            f"记忆文件 {name} 共 {chars_total} 字符，超过单文件 "
            f"{DEFAULT_MAX_ENTRY_CHARS} 字符上限，注入时只保留前 {included} 字符。"
        ),
        (
            f"精简该记忆文件到 {DEFAULT_MAX_ENTRY_CHARS} 字符以内"
            f"（`ih memory show {Path(name).stem}` 查看）。"
        ),
    )


def _check_memory(
    cwd: Path,
    settings: Settings,
    latest_user_prompt: str | None,
    issues: list[dict[str, str]],
) -> None:
    if not settings.memory.enabled:
        return
    memory_dir = project_memory_dir(cwd)
    entrypoint = memory_dir / "MEMORY.md"
    if entrypoint.exists() or entrypoint.is_symlink():
        target = str(entrypoint)
        if entrypoint.is_symlink() or not is_regular_file(entrypoint):
            issues.append(
                _issue(
                    "memory_entrypoint_not_regular",
                    target,
                    "MEMORY.md 不是普通文件（目录/FIFO/符号链接），记忆索引不会被注入。",
                    f"移走或替换 {entrypoint} 为普通 Markdown 文件，然后运行 `ih memory list`。",
                )
            )
        else:
            try:
                entrypoint.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                issues.append(
                    _issue(
                        "memory_entrypoint_unreadable",
                        target,
                        f"无法读取 MEMORY.md：{exc}",
                        f"运行 `chmod +r {entrypoint}` 后重试。",
                    )
                )

    injection = build_memory_injection(
        cwd,
        latest_user_prompt,
        max_entrypoint_lines=settings.memory.max_entrypoint_lines,
        max_files=settings.memory.max_files,
    )
    summary = injection.summary()
    if summary.get("entrypoint_truncated"):
        issues.append(
            _issue(
                "memory_entrypoint_truncated",
                "MEMORY.md",
                (
                    f"MEMORY.md 共 {summary.get('entrypoint_lines_total', 0)} 行，超过 "
                    f"{settings.memory.max_entrypoint_lines} 行上限，仅注入前 "
                    f"{summary.get('entrypoint_lines_included', 0)} 行。"
                ),
                (
                    f"精简 MEMORY.md 到 {settings.memory.max_entrypoint_lines} 行以内"
                    "（`ih memory list` 可查看记忆条目）。"
                ),
            )
        )

    seen: set[str] = set()
    truncated_files = summary.get("truncated_files") or []
    if isinstance(truncated_files, list):
        for item in truncated_files:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name:
                continue
            seen.add(name)
            issues.append(
                _memory_file_issue(
                    name,
                    int(item.get("chars_total") or 0),
                    int(item.get("chars_included") or 0),
                )
            )

    if not memory_dir.is_dir():
        return
    for path in sorted(memory_dir.glob("*.md")):
        if path.name == "MEMORY.md" or path.name in seen:
            continue
        if path.is_symlink() or not is_regular_file(path):
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if len(content) > DEFAULT_MAX_ENTRY_CHARS:
            seen.add(path.name)
            issues.append(_memory_file_issue(path.name, len(content)))


def _build_state(
    cwd: str | Path,
    settings: Settings | None,
    *,
    latest_user_prompt: str | None,
    extra_skill_dirs: Iterable[str | Path] | None,
    extra_plugin_roots: Iterable[str | Path] | None,
    max_preview_chars: int,
    include_project_memory: bool,
) -> tuple[dict[str, Any], list[PromptSection], Settings]:
    project = Path(cwd).expanduser().resolve()
    resolved_settings = settings or load_settings_readonly()
    sections = build_runtime_system_sections(
        resolved_settings,
        cwd=project,
        latest_user_prompt=latest_user_prompt,
        extra_skill_dirs=extra_skill_dirs,
        extra_plugin_roots=extra_plugin_roots,
        include_project_memory=include_project_memory,
    )
    rows = [
        _section_row(index, section, preview_chars=max_preview_chars)
        for index, section in enumerate(sections)
    ]
    templates = _template_rows()
    coordinator = any(
        section.name == "system" and bool(section.meta.get("coordinator_mode"))
        for section in sections
    )

    issues: list[dict[str, str]] = []
    custom_prompt = resolved_settings.system_prompt
    if custom_prompt is not None and not custom_prompt.strip():
        issues.append(
            _issue(
                "custom_system_prompt_blank",
                "settings.system_prompt",
                "自定义 system_prompt 全为空白：模型只收到环境信息，没有系统指令。",
                "在 `ih config` 中填写有效的 system_prompt，或将其清空为 null 以恢复内置提示词。",
            )
        )
    if coordinator:
        issues.append(
            _issue(
                "coordinator_mode",
                "CLAUDE_CODE_COORDINATOR_MODE",
                "协调者模式已启用：使用协调者系统说明，不注入可用技能与委派段。",
                "取消设置环境变量 CLAUDE_CODE_COORDINATOR_MODE 可恢复完整运行提示词。",
                severity="info",
            )
        )
    if resolved_settings.fast_mode:
        issues.append(
            _issue(
                "fast_mode",
                "settings.fast_mode",
                "快速模式已启用：运行提示词包含简洁回复/最少工具调用的会话模式段。",
                "在 `ih config` 中关闭 fast_mode 可获得完整探索提示词。",
                severity="info",
            )
        )
    _check_instruction_files(project, issues)
    _check_iterate_md(project, issues)
    _check_context_files(project, issues)
    _check_local_rules(issues)
    if include_project_memory:
        _check_memory(project, resolved_settings, latest_user_prompt, issues)

    error_count = sum(1 for item in issues if item.get("severity") == "error")
    warning_count = sum(1 for item in issues if item.get("severity") == "warning")
    info_count = sum(1 for item in issues if item.get("severity") == "info")
    severity = "error" if error_count else ("warning" if warning_count else "ok")
    summary = {
        "section_count": len(rows),
        "total_chars": sum(int(row["chars"]) for row in rows),
        "truncated_section_count": sum(1 for row in rows if row["truncated"]),
        "template_count": len(templates),
        "issue_count": len(issues),
        "error_count": error_count,
        "warning_count": warning_count,
        "info_count": info_count,
        "severity": severity,
        "coordinator_mode": coordinator,
        "fast_mode": bool(resolved_settings.fast_mode),
        "memory_enabled": bool(resolved_settings.memory.enabled),
        "custom_system_prompt": custom_prompt is not None,
    }
    commands = {
        "overview": "ih prompts",
        "list": "ih prompts list",
        "templates": "ih prompts templates",
        "show": "ih prompts show system",
        "validate": "ih prompts validate --strict",
        "export": "ih prompts export --format markdown",
    }
    inventory: dict[str, Any] = {
        "project_root": str(project),
        "generated_at": datetime.datetime.now(UTC).isoformat(),
        "latest_user_prompt": latest_user_prompt or "",
        "sections": rows,
        "templates": templates,
        "issues": issues,
        "summary": summary,
        "commands": commands,
    }
    return inventory, sections, resolved_settings


def build_prompt_inventory(
    cwd: str | Path,
    settings: Settings | None = None,
    *,
    latest_user_prompt: str | None = None,
    extra_skill_dirs: Iterable[str | Path] | None = None,
    extra_plugin_roots: Iterable[str | Path] | None = None,
    max_preview_chars: int = PREVIEW_CHARS,
    include_project_memory: bool = True,
) -> dict[str, Any]:
    """Build the read-only prompt & context inventory for *cwd*.

    Uses the same section builder as the runtime prompt. Diagnostics always
    report what the model is actually told (blank custom prompt, coordinator
    mode, truncation, missing ITERATE.md, drift, corrupt local rules/memory);
    reads never create config/data/``.iterate-harness`` directories.
    """
    inventory, _, _ = _build_state(
        cwd,
        settings,
        latest_user_prompt=latest_user_prompt,
        extra_skill_dirs=extra_skill_dirs,
        extra_plugin_roots=extra_plugin_roots,
        max_preview_chars=max_preview_chars,
        include_project_memory=include_project_memory,
    )
    return inventory


def suggest_prompt_names(
    name: str,
    inventory: dict[str, Any] | None = None,
    *,
    limit: int = 3,
) -> list[str]:
    """Return close matches among section and template names for a typo."""
    candidates = list(SECTION_CATALOG)
    if inventory is not None:
        candidates.extend(
            str(row.get("name") or "")
            for row in inventory.get("sections") or []
            if row.get("name")
        )
    candidates.extend(TEMPLATE_PRESETS)
    unique = list(dict.fromkeys(candidates))
    matches = difflib.get_close_matches(name, unique, n=limit, cutoff=0.35)
    if not matches:
        needle = name.lower()
        matches = [item for item in unique if needle and needle in item.lower()][:limit]
    return matches


def _issues_for_section(
    name: str, issues: list[dict[str, str]]
) -> list[dict[str, str]]:
    prefixes = _SECTION_ISSUE_PREFIXES.get(name, ())
    if not prefixes:
        return []
    return [
        item
        for item in issues
        if any(str(item.get("kind") or "").startswith(prefix) for prefix in prefixes)
    ]


def build_prompt_detail(
    name: str,
    cwd: str | Path,
    settings: Settings | None = None,
    *,
    latest_user_prompt: str | None = None,
    extra_skill_dirs: Iterable[str | Path] | None = None,
    extra_plugin_roots: Iterable[str | Path] | None = None,
    max_preview_chars: int = PREVIEW_CHARS,
    include_project_memory: bool = True,
) -> dict[str, Any] | None:
    """Describe one prompt section (preferred) or kickoff template by *name*.

    A known section that is not currently injected still returns a detail
    object with ``present: false`` so callers can explain why (coordinator
    mode, no issue context file, or a missing ``--prompt`` for relevance).
    Unknown names return ``None``.
    """
    normalized = name.strip()
    if not normalized:
        return None
    inventory, sections, _ = _build_state(
        cwd,
        settings,
        latest_user_prompt=latest_user_prompt,
        extra_skill_dirs=extra_skill_dirs,
        extra_plugin_roots=extra_plugin_roots,
        max_preview_chars=max_preview_chars,
        include_project_memory=include_project_memory,
    )
    by_name = {section.name: section for section in sections}
    section = by_name.get(normalized)
    if section is not None:
        row = next(
            item for item in inventory["sections"] if item["name"] == normalized
        )
        detail_section: dict[str, Any] = {
            **row,
            "text": section.text or "",
            "meta": dict(section.meta),
        }
        return {
            "generated_at": inventory["generated_at"],
            "project_root": inventory["project_root"],
            "kind": "section",
            "name": normalized,
            "present": True,
            "note": "",
            "section": detail_section,
            "template": None,
            "issues": _issues_for_section(normalized, inventory["issues"]),
            "commands": {
                **inventory["commands"],
                "show": f"ih prompts show {normalized}",
            },
        }

    template = next(
        (item for item in inventory["templates"] if item["name"] == normalized),
        None,
    )
    if template is not None:
        return {
            "generated_at": inventory["generated_at"],
            "project_root": inventory["project_root"],
            "kind": "template",
            "name": normalized,
            "present": True,
            "note": (
                "Kickoff 模板后缀：用于 `ih iterate review --template <name>` / "
                "`ih iterate run --template <name>`。"
            ),
            "section": None,
            "template": template,
            "issues": [],
            "commands": {
                **inventory["commands"],
                "show": f"ih prompts show {normalized}",
            },
        }

    catalog = SECTION_CATALOG.get(normalized)
    if catalog is not None:
        note = "该提示词段当前未被注入：缺少对应来源文件，或已被当前模式/配置禁用。"
        if normalized == "memory_relevant":
            note = (
                "该提示词段当前未被注入：没有提供用户提示词（CLI 使用 `--prompt`），"
                "或没有匹配的记忆文件。"
            )
        return {
            "generated_at": inventory["generated_at"],
            "project_root": inventory["project_root"],
            "kind": "section",
            "name": normalized,
            "present": False,
            "note": note,
            "section": {
                "index": -1,
                "name": normalized,
                "kind": catalog["kind"],
                "title": catalog["title"],
                "source": "",
                "chars": 0,
                "lines": 0,
                "preview": "",
                "truncated": False,
                "text": "",
                "meta": {},
            },
            "template": None,
            "issues": _issues_for_section(normalized, inventory["issues"]),
            "commands": {
                **inventory["commands"],
                "show": f"ih prompts show {normalized}",
            },
        }
    return None


def render_prompts_inventory(inventory: dict[str, Any]) -> str:
    """Render the inventory as human-readable terminal text."""
    summary = inventory.get("summary") or {}
    lines = [
        f"IterateHarness prompt & context — {inventory.get('project_root', '')}",
        (
            f"sections: {summary.get('section_count', 0)} · "
            f"chars: {summary.get('total_chars', 0)} · "
            f"truncated: {summary.get('truncated_section_count', 0)} · "
            f"templates: {summary.get('template_count', 0)} · "
            f"issues: {summary.get('issue_count', 0)} "
            f"({summary.get('warning_count', 0)} warning, "
            f"{summary.get('info_count', 0)} info)"
        ),
    ]
    if inventory.get("latest_user_prompt"):
        lines.append(f"latest user prompt: {inventory.get('latest_user_prompt')}")

    sections = inventory.get("sections") or []
    lines.append("")
    lines.append(f"Sections ({len(sections)}):")
    if not sections:
        lines.append("  (none)")
    for row in sections:
        flags = " · truncated" if row.get("truncated") else ""
        lines.append(
            f"  [{row.get('index')}] {row.get('name')} ({row.get('kind')}) — "
            f"{row.get('title')}"
        )
        lines.append(
            f"      {row.get('chars')} chars · {row.get('lines')} lines · "
            f"source: {row.get('source')}{flags}"
        )
    if sections:
        lines.append("  (use `ih prompts show <name>` for the full text)")

    templates = inventory.get("templates") or []
    lines.append("")
    lines.append(f"Templates ({len(templates)}):")
    for row in templates:
        default = " · default" if row.get("default") else ""
        lines.append(
            f"  * {row.get('name')}{default} — {row.get('description')}"
        )
        lines.append(
            f"      dry-run suffix: +{len(str(row.get('dry_run_suffix') or ''))} chars · "
            f"normal suffix: +{len(str(row.get('normal_suffix') or ''))} chars"
        )

    issues = inventory.get("issues") or []
    lines.append("")
    lines.append(f"Issues ({len(issues)}):")
    if not issues:
        lines.append("  (none)")
    for item in issues:
        lines.append(
            f"  [{item.get('severity', 'warning')}] prompts/{item.get('kind')} "
            f"{item.get('target')}: {item.get('detail')}"
        )
        if item.get("remedy"):
            lines.append(f"    remedy: {item.get('remedy')}")

    commands = inventory.get("commands") or {}
    if commands:
        lines.append("")
        lines.append("Commands:")
        for key, command in commands.items():
            lines.append(f"  {key}: {command}")
    return "\n".join(lines)


def _code_block(text: str, lang: str = "text") -> list[str]:
    longest = 0
    run = 0
    for char in text:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    fence = "`" * max(3, longest + 1)
    return [f"{fence}{lang}", text.rstrip("\n"), fence]


def prompts_to_markdown(inventory: dict[str, Any]) -> str:
    """Render the inventory as a shareable Markdown report."""
    summary = inventory.get("summary") or {}
    lines = [
        "# Prompt & Context Report",
        "",
        f"- Project: `{inventory.get('project_root', '')}`",
        f"- Generated: {inventory.get('generated_at', '')}",
        (
            f"- Sections: {summary.get('section_count', 0)} "
            f"({summary.get('total_chars', 0)} chars, "
            f"{summary.get('truncated_section_count', 0)} truncated)"
        ),
        f"- Templates: {summary.get('template_count', 0)}",
        (
            f"- Issues: {summary.get('issue_count', 0)} "
            f"({summary.get('warning_count', 0)} warning, "
            f"{summary.get('info_count', 0)} info)"
        ),
    ]
    if inventory.get("latest_user_prompt"):
        lines.append(f"- Latest user prompt: {inventory.get('latest_user_prompt')}")
    lines.extend(["", "## Issues", ""])
    issues = inventory.get("issues") or []
    if not issues:
        lines.append("No prompt or context issues detected.")
    for item in issues:
        lines.append(
            f"### [{item.get('severity', 'warning')}] `{item.get('kind')}` — "
            f"`{item.get('target')}`"
        )
        lines.append("")
        lines.append(str(item.get("detail") or ""))
        if item.get("remedy"):
            lines.append("")
            lines.append(f"Remedy: `{item.get('remedy')}`")
        lines.append("")

    lines.extend(["## Sections", ""])
    sections = inventory.get("sections") or []
    if not sections:
        lines.append("No prompt sections are currently injected.")
        lines.append("")
    for row in sections:
        lines.append(f"### {row.get('index')}. `{row.get('name')}` — {row.get('title')}")
        lines.append("")
        lines.append(f"- Kind: `{row.get('kind')}`")
        lines.append(f"- Source: `{row.get('source')}`")
        lines.append(
            f"- Size: {row.get('chars')} chars · {row.get('lines')} lines · "
            f"truncated: {'yes' if row.get('truncated') else 'no'}"
        )
        lines.append("")
        preview = str(row.get("preview") or "")
        if preview:
            lines.extend(_code_block(preview))
            if int(row.get("chars") or 0) > len(preview):
                lines.append("")
                lines.append(
                    f"_Preview of {row.get('chars')} chars; "
                    f"run `ih prompts show {row.get('name')}` for the full text._"
                )
        else:
            lines.append("_(empty)_")
        lines.append("")

    lines.extend(["## Templates", ""])
    templates = inventory.get("templates") or []
    if not templates:
        lines.append("No kickoff templates are registered.")
        lines.append("")
    for row in templates:
        label = " (default)" if row.get("default") else ""
        lines.append(f"### `{row.get('name')}`{label}")
        lines.append("")
        lines.append(str(row.get("description") or ""))
        lines.append("")
        lines.append(
            f"- Dry-run suffix: `{row.get('dry_run_suffix') or '(none)'}`"
        )
        lines.append(
            f"- Normal suffix: `{row.get('normal_suffix') or '(none)'}`"
        )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_prompt_detail(detail: dict[str, Any]) -> str:
    """Render one ``show`` detail (section text or template suffixes)."""
    kind = detail.get("kind")
    if kind == "template":
        template = detail.get("template") or {}
        default = " · default" if template.get("default") else ""
        lines = [
            f"Prompt template: {detail.get('name')}{default}",
            f"description: {template.get('description') or ''}",
        ]
        if detail.get("note"):
            lines.append(f"note: {detail.get('note')}")
        lines.append("")
        lines.append(
            "dry-run suffix: "
            + (str(template.get("dry_run_suffix") or "") or "(none)")
        )
        lines.append(
            "normal suffix: "
            + (str(template.get("normal_suffix") or "") or "(none)")
        )
        return "\n".join(lines)

    section = detail.get("section") or {}
    present = bool(detail.get("present"))
    header = (
        f"Prompt section: {section.get('name')} ({section.get('title')}) · "
        + ("present" if present else "not injected")
    )
    lines = [
        header,
        (
            f"kind: {section.get('kind', '')} · index: {section.get('index')} · "
            f"source: {section.get('source') or '—'} · "
            f"{section.get('chars', 0)} chars · {section.get('lines', 0)} lines · "
            f"truncated: {'yes' if section.get('truncated') else 'no'}"
        ),
    ]
    if detail.get("note"):
        lines.append(f"note: {detail.get('note')}")
    issues = detail.get("issues") or []
    if issues:
        lines.append("")
        lines.append(f"Issues ({len(issues)}):")
        for item in issues:
            lines.append(
                f"  [{item.get('severity', 'warning')}] {item.get('kind')}: "
                f"{item.get('detail')}"
            )
            if item.get("remedy"):
                lines.append(f"    remedy: {item.get('remedy')}")
    lines.append("")
    lines.append("---")
    if present:
        lines.append(str(section.get("text") or ""))
    else:
        lines.append("(section not currently injected)")
    return "\n".join(lines)


__all__ = [
    "PREVIEW_CHARS",
    "SECTION_CATALOG",
    "build_prompt_detail",
    "build_prompt_inventory",
    "list_prompt_templates",
    "prompts_to_markdown",
    "render_prompt_detail",
    "render_prompts_inventory",
    "suggest_prompt_names",
]
