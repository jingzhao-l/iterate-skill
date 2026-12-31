// Prompt & context workbench presentation rules (design §17.3 P28).
// Truncated sections must never look healthy, warnings sort before info,
// absent sections are explained rather than hidden, and copyable commands
// are shell-quoted.

import { describe, expect, it } from "vitest";
import {
  PROMPTS_EXPORT_COMMAND,
  PROMPTS_VALIDATE_COMMAND,
  filterPromptSections,
  filterPromptTemplates,
  promptDetailCommand,
  promptDetailMeta,
  promptKindLabel,
  promptModes,
  promptSeverityBadgeClass,
  promptSeverityLabel,
  promptShowCommand,
  promptSuffixPreview,
  promptTruncatedBadgeClass,
  promptTruncatedLabel,
  promptsHeadline,
  sortedPromptIssues,
} from "../prompts";
import type {
  PromptDetailView,
  PromptIssueView,
  PromptSectionView,
  PromptTemplateView,
  PromptsView,
} from "../types";

function section(overrides: Partial<PromptSectionView> = {}): PromptSectionView {
  return {
    index: 0,
    name: "system",
    kind: "base",
    title: "System Prompt",
    source: "builtin",
    chars: 1200,
    lines: 24,
    preview: "You are IterateHarness",
    truncated: false,
    ...overrides,
  };
}

function template(overrides: Partial<PromptTemplateView> = {}): PromptTemplateView {
  return {
    name: "standard",
    description: "Balanced depth — default behavior",
    default: true,
    dry_run_suffix: "",
    normal_suffix: "",
    ...overrides,
  };
}

function issue(overrides: Partial<PromptIssueView> = {}): PromptIssueView {
  return {
    section: "prompts",
    kind: "iterate_md_missing",
    target: "ITERATE.md",
    severity: "warning",
    detail: "未找到 ITERATE.md",
    remedy: "运行 `ih iterate onboard` 生成 ITERATE.md。",
    ...overrides,
  };
}

function view(overrides: Partial<PromptsView> = {}): PromptsView {
  return {
    project_root: "/repo",
    generated_at: "2026-12-29T12:00:00+00:00",
    latest_user_prompt: "",
    sections: [section()],
    templates: [template()],
    issues: [],
    summary: {
      section_count: 1,
      total_chars: 1200,
      truncated_section_count: 0,
      template_count: 1,
      issue_count: 0,
      error_count: 0,
      warning_count: 0,
      info_count: 0,
      severity: "ok",
      coordinator_mode: false,
      fast_mode: false,
      memory_enabled: true,
      custom_system_prompt: false,
    },
    commands: {
      validate: PROMPTS_VALIDATE_COMMAND,
      export: PROMPTS_EXPORT_COMMAND,
    },
    ...overrides,
  };
}

describe("prompt workbench helpers", () => {
  it("surfaces errors before warnings before info in headline and sort", () => {
    const info = issue({ severity: "info", kind: "fast_mode" });
    const warning = issue();
    const error = issue({ severity: "error", kind: "facts_invalid" });
    expect(sortedPromptIssues([info, error, warning])).toEqual([
      error,
      warning,
      info,
    ]);
    expect(promptSeverityLabel("error")).toBe("错误");
    expect(promptSeverityLabel("warning")).toBe("警告");
    expect(promptSeverityLabel("info")).toBe("提示");
    expect(promptSeverityLabel("weird")).toBe("weird");
    expect(promptSeverityBadgeClass("error")).toBe("badge severity-critical");
    expect(promptSeverityBadgeClass("warning")).toBe("badge severity-medium");
    expect(promptSeverityBadgeClass("info")).toBe("badge neutral");
    expect(promptSeverityBadgeClass("weird")).toBe("badge neutral");

    expect(
      promptsHeadline(
        view({ summary: { ...view().summary, error_count: 1 } }),
      ),
    ).toContain("1 个错误需要处理");
    const warned = promptsHeadline(
      view({ summary: { ...view().summary, warning_count: 2 } }),
    );
    expect(warned).toContain("2 条警告");
    expect(warned).toContain("1 个提示词段");
    expect(
      promptsHeadline(
        view({ summary: { ...view().summary, info_count: 1 } }),
      ),
    ).toContain("1 条提示");
    expect(promptsHeadline(view())).toContain("无问题");
  });

  it("maps section kinds without hiding unknown values", () => {
    expect(promptKindLabel("base")).toBe("基础系统提示词");
    expect(promptKindLabel("coordinator")).toBe("协调者提示词");
    expect(promptKindLabel("mode")).toBe("会话模式");
    expect(promptKindLabel("skills")).toBe("可用技能");
    expect(promptKindLabel("project")).toBe("项目知识");
    expect(promptKindLabel("issue")).toBe("Issue 上下文");
    expect(promptKindLabel("pull_request")).toBe("PR 评论");
    expect(promptKindLabel("memory")).toBe("记忆");
    expect(promptKindLabel("weird")).toBe("weird");
    expect(promptKindLabel("")).toBe("其它");
  });

  it("marks truncated sections as amber and complete ones as green", () => {
    const truncated = section({ truncated: true });
    expect(promptTruncatedLabel(truncated)).toBe("已截断");
    expect(promptTruncatedBadgeClass(truncated)).toBe("badge amber");
    const complete = section();
    expect(promptTruncatedLabel(complete)).toBe("完整");
    expect(promptTruncatedBadgeClass(complete)).toBe("badge green");
  });

  it("filters sections by query and truncated-only, preserving order", () => {
    const rows = [
      section(),
      section({
        index: 1,
        name: "iterate_md",
        kind: "project",
        title: "Iterate Project Knowledge (ITERATE.md)",
        source: "/repo/ITERATE.md",
        preview: "module map",
        truncated: true,
      }),
      section({
        index: 2,
        name: "memory",
        kind: "memory",
        title: "Memory",
        source: "/data/memory/MEMORY.md",
        preview: "Persistent memory",
      }),
    ];
    expect(filterPromptSections(rows, "").map((r) => r.name)).toEqual([
      "system",
      "iterate_md",
      "memory",
    ]);
    expect(filterPromptSections(rows, "", true).map((r) => r.name)).toEqual([
      "iterate_md",
    ]);
    expect(filterPromptSections(rows, "项目知识").map((r) => r.name)).toEqual([
      "iterate_md",
    ]);
    expect(filterPromptSections(rows, "MEMORY.MD").map((r) => r.name)).toEqual([
      "memory",
    ]);
    expect(filterPromptSections(rows, "no-such")).toHaveLength(0);
  });

  it("filters kickoff templates by name, description and suffixes", () => {
    const rows = [
      template(),
      template({
        name: "strict",
        description: "Conservative — emphasizes safety and thoroughness",
        default: false,
        dry_run_suffix: "Be thorough",
        normal_suffix: "Be conservative",
      }),
      template({
        name: "quick",
        description: "Fast — impacts only",
        default: false,
        dry_run_suffix: "Focus on impacts",
        normal_suffix: "Fast pass",
      }),
    ];
    expect(filterPromptTemplates(rows, "").map((r) => r.name)).toEqual([
      "standard",
      "strict",
      "quick",
    ]);
    expect(filterPromptTemplates(rows, "safety").map((r) => r.name)).toEqual([
      "strict",
    ]);
    expect(filterPromptTemplates(rows, "FAST PASS").map((r) => r.name)).toEqual([
      "quick",
    ]);
    expect(filterPromptTemplates(rows, "no-such")).toHaveLength(0);
  });

  it("lists active mode flags in canonical order", () => {
    expect(promptModes(view().summary)).toEqual(["记忆已启用"]);
    expect(
      promptModes({
        ...view().summary,
        coordinator_mode: true,
        fast_mode: true,
        custom_system_prompt: true,
      }),
    ).toEqual([
      "协调者模式",
      "快速模式",
      "记忆已启用",
      "自定义系统提示词",
    ]);
    expect(promptModes({ ...view().summary, memory_enabled: false })).toEqual([]);
  });

  it("builds shell-quoted show commands and detail meta", () => {
    expect(promptShowCommand("system")).toBe("ih prompts show system");
    expect(promptShowCommand("my prompt")).toBe("ih prompts show 'my prompt'");
    expect(promptShowCommand("a'b")).toBe("ih prompts show 'a'\\''b'");
    expect(PROMPTS_VALIDATE_COMMAND).toBe("ih prompts validate --strict");
    expect(PROMPTS_EXPORT_COMMAND).toBe("ih prompts export --format markdown");

    const sectionDetail: PromptDetailView = {
      generated_at: "2026-12-29T12:00:00+00:00",
      project_root: "/repo",
      kind: "section",
      name: "system",
      present: true,
      note: "",
      section: { ...section(), text: "full text", meta: {} },
      template: null,
      issues: [],
      commands: { show: "ih prompts show system" },
    };
    expect(promptDetailCommand(sectionDetail)).toBe("ih prompts show system");
    expect(promptDetailMeta(sectionDetail)).toBe("1200 字符 · 24 行 · 未截断");

    const truncated: PromptDetailView = {
      ...sectionDetail,
      section: {
        ...sectionDetail.section!,
        truncated: true,
      },
    };
    expect(promptDetailMeta(truncated)).toContain("已截断");

    const absent: PromptDetailView = {
      ...sectionDetail,
      present: false,
      section: {
        ...sectionDetail.section!,
        index: -1,
        chars: 0,
        lines: 0,
        text: "",
      },
    };
    expect(promptDetailMeta(absent)).toBe("当前未注入");

    const templateDetail: PromptDetailView = {
      ...sectionDetail,
      kind: "template",
      name: "strict",
      section: null,
      template: template({
        name: "strict",
        default: false,
        dry_run_suffix: "abc",
        normal_suffix: "defg",
      }),
      commands: {},
    };
    expect(promptDetailCommand(templateDetail)).toBe("ih prompts show strict");
    expect(promptDetailMeta(templateDetail)).toBe(
      "dry-run +3 字符 · normal +4 字符",
    );
  });

  it("previews kickoff suffixes without losing the placeholder", () => {
    expect(promptSuffixPreview("")).toBe("(无)");
    expect(promptSuffixPreview("   ")).toBe("(无)");
    expect(promptSuffixPreview("Be thorough")).toBe("Be thorough");
    expect(promptSuffixPreview("x".repeat(100), 10)).toBe(
      `${"x".repeat(9)}…`,
    );
  });
});
