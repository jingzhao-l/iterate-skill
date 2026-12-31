// Presentation helpers for the Prompt & context workbench (design §17.3 P28).
// Pure so severity ordering, truncation tones, section/template filtering and
// copyable commands are unit-tested without a DOM. A truncated or absent
// section must never look healthy, warnings sort before info, and every
// copyable command is shell-quoted.

import type {
  PromptDetailView,
  PromptIssueView,
  PromptSectionView,
  PromptTemplateView,
  PromptsSummary,
  PromptsView,
} from "./types";

export const PROMPTS_VALIDATE_COMMAND = "ih prompts validate --strict";
export const PROMPTS_EXPORT_COMMAND = "ih prompts export --format markdown";

/** One-line headline: errors first, then warnings, info, or healthy totals. */
export function promptsHeadline(view: PromptsView): string {
  const summary = view.summary;
  if ((summary.error_count ?? 0) > 0) {
    return `${summary.error_count} 个错误需要处理 · ${summary.section_count ?? 0} 个提示词段`;
  }
  if ((summary.warning_count ?? 0) > 0) {
    return `${summary.warning_count} 条警告 · ${summary.section_count ?? 0} 个提示词段 · ${summary.total_chars ?? 0} 字符`;
  }
  if ((summary.info_count ?? 0) > 0) {
    return `${summary.section_count ?? 0} 个提示词段 · ${summary.total_chars ?? 0} 字符 · ${summary.info_count} 条提示`;
  }
  return `${summary.section_count ?? 0} 个提示词段 · ${summary.total_chars ?? 0} 字符 · ${summary.template_count ?? 0} 个模板 · 无问题`;
}

/** Human label for a prompt issue severity. */
export function promptSeverityLabel(severity: string): string {
  switch (severity) {
    case "error":
      return "错误";
    case "warning":
      return "警告";
    case "info":
      return "提示";
    default:
      return severity || "未知";
  }
}

/** Badge class for a prompt issue severity. */
export function promptSeverityBadgeClass(severity: string): string {
  switch (severity) {
    case "error":
      return "badge severity-critical";
    case "warning":
      return "badge severity-medium";
    case "info":
      return "badge neutral";
    default:
      return "badge neutral";
  }
}

/** Sorted issues: errors, then warnings, then info (stable). */
export function sortedPromptIssues(
  issues: PromptIssueView[],
): PromptIssueView[] {
  const order: Record<string, number> = { error: 0, warning: 1, info: 2 };
  return [...issues].sort(
    (left, right) => (order[left.severity] ?? 3) - (order[right.severity] ?? 3),
  );
}

/** Human label for one runtime prompt section / template kind. */
export function promptKindLabel(kind: string): string {
  switch (kind) {
    case "base":
      return "基础系统提示词";
    case "coordinator":
      return "协调者提示词";
    case "mode":
      return "会话模式";
    case "settings":
      return "推理设置";
    case "skills":
      return "可用技能";
    case "delegation":
      return "委派与子代理";
    case "instructions":
      return "指令文件";
    case "project":
      return "项目知识";
    case "rules":
      return "本地规则";
    case "issue":
      return "Issue 上下文";
    case "pull_request":
      return "PR 评论";
    case "memory":
      return "记忆";
    case "template":
      return "Kickoff 模板";
    default:
      return kind || "其它";
  }
}

/** Truncation label for one section row. */
export function promptTruncatedLabel(row: PromptSectionView): string {
  return row.truncated ? "已截断" : "完整";
}

/** Badge class for one section row's truncation state. */
export function promptTruncatedBadgeClass(row: PromptSectionView): string {
  return row.truncated ? "badge amber" : "badge green";
}

/** Filter section rows by free text and the truncated-only toggle (stable). */
export function filterPromptSections(
  rows: PromptSectionView[],
  query: string,
  onlyTruncated = false,
): PromptSectionView[] {
  const needle = query.trim().toLowerCase();
  return rows.filter((row) => {
    if (onlyTruncated && !row.truncated) return false;
    if (!needle) return true;
    const haystack = [
      row.name,
      row.title,
      row.kind,
      promptKindLabel(row.kind),
      row.source,
      row.preview,
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(needle);
  });
}

/** Filter kickoff templates by free text (stable). */
export function filterPromptTemplates(
  rows: PromptTemplateView[],
  query: string,
): PromptTemplateView[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [...rows];
  return rows.filter((row) =>
    [row.name, row.description, row.dry_run_suffix, row.normal_suffix]
      .join(" ")
      .toLowerCase()
      .includes(needle),
  );
}

/** Active mode flags for one inventory summary, in canonical order. */
export function promptModes(summary: PromptsSummary): string[] {
  const modes: string[] = [];
  if (summary.coordinator_mode) modes.push("协调者模式");
  if (summary.fast_mode) modes.push("快速模式");
  if (summary.memory_enabled) modes.push("记忆已启用");
  if (summary.custom_system_prompt) modes.push("自定义系统提示词");
  return modes;
}

/** Shell-quote one argument for a copyable CLI command. */
function quoteArg(value: string): string {
  if (/^[A-Za-z0-9_./:@%+=,-]+$/.test(value)) return value;
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/** Copyable inspect command for one section or template name. */
export function promptShowCommand(name: string): string {
  return `ih prompts show ${quoteArg(name)}`;
}

/** Copyable inspect command from a detail payload (falls back to the name). */
export function promptDetailCommand(detail: PromptDetailView): string {
  return detail.commands?.show || promptShowCommand(detail.name);
}

/** Short preview of a kickoff template suffix, or a placeholder when empty. */
export function promptSuffixPreview(text: string, max = 72): string {
  const trimmed = text.trim();
  if (!trimmed) return "(无)";
  if (trimmed.length <= max) return trimmed;
  return `${trimmed.slice(0, max - 1)}…`;
}

/** Human meta line for one detail payload (section text or template sizes). */
export function promptDetailMeta(detail: PromptDetailView): string {
  if (detail.kind === "template" && detail.template) {
    return `dry-run +${detail.template.dry_run_suffix.length} 字符 · normal +${detail.template.normal_suffix.length} 字符`;
  }
  const section = detail.section;
  if (!section) return "";
  if (!detail.present) return "当前未注入";
  return `${section.chars} 字符 · ${section.lines} 行 · ${section.truncated ? "已截断" : "未截断"}`;
}
