// Prompt & context workbench (design §17.3 P28). Before this page the runtime
// system prompt was only visible as one concatenated blob inside the REPL: a
// section silently dropped in coordinator mode, a truncated CLAUDE.md /
// ITERATE.md / issue context, missing ITERATE.md with onboarding drift, or a
// corrupt local-rules store was invisible from the console. This page is the
// read-only projection of `ih prompts status|list|show|validate|export`: every
// injected section with source/size/truncation, kickoff template suffixes,
// readiness issues with copyable remedies, and a full-text detail pane.

import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { useWebUi } from "../store";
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

function CopyButton({
  text,
  label = "复制",
}: {
  text: string;
  label?: string;
}): React.JSX.Element {
  const pushToast = useWebUi((state) => state.pushToast);
  const [copied, setCopied] = useState(false);
  return (
    <button
      className="btn small"
      type="button"
      onClick={() => {
        if (!navigator.clipboard?.writeText) {
          pushToast("error", "无法写入剪贴板，请手动选择文本");
          return;
        }
        void navigator.clipboard
          .writeText(text)
          .then(() => {
            setCopied(true);
            setTimeout(() => setCopied(false), 1500);
          })
          .catch(() => pushToast("error", "无法写入剪贴板，请手动选择文本"));
      }}
      disabled={!text}
    >
      {copied ? "已复制" : label}
    </button>
  );
}

function IssueItem({ issue }: { issue: PromptIssueView }): React.JSX.Element {
  return (
    <li>
      <span className={promptSeverityBadgeClass(issue.severity)}>
        {promptSeverityLabel(issue.severity)}
      </span>{" "}
      <strong className="mono">
        {issue.section}/{issue.kind}
      </strong>
      {issue.target && <span className="mono muted"> · {issue.target}</span>}
      ：{issue.detail}
      {issue.remedy && (
        <div className="remedy-row">
          <code className="remedy">{issue.remedy}</code>
          <CopyButton text={issue.remedy} label="复制修复方法" />
        </div>
      )}
    </li>
  );
}

function DetailPanel({
  detail,
  loading,
  error,
  onClose,
}: {
  detail: PromptDetailView | null;
  loading: boolean;
  error: string | null;
  onClose: () => void;
}): React.JSX.Element {
  if (loading) {
    return (
      <section className="panel">
        <div className="loading-block">
          <span className="spinner" /> 加载提示词详情…
        </div>
      </section>
    );
  }
  if (error) {
    return (
      <section className="panel">
        <div className="panel-head">
          <h2>提示词详情</h2>
          <button className="btn small" onClick={onClose}>
            关闭
          </button>
        </div>
        <p className="error-text">读取提示词详情失败：{error}</p>
      </section>
    );
  }
  if (!detail) return <></>;

  const isTemplate = detail.kind === "template";
  const section = detail.section;
  const template = detail.template;
  const issues = sortedPromptIssues(detail.issues || []);
  const showCommand = promptDetailCommand(detail);

  return (
    <section className="panel">
      <div className="panel-head">
        <h2>
          {isTemplate ? "Kickoff 模板详情" : "提示词段详情"}{" "}
          <span className="mono">{detail.name}</span>{" "}
          <span
            className={
              detail.present ? "badge green" : "badge amber"
            }
          >
            {detail.present ? "当前已注入" : "当前未注入"}
          </span>
        </h2>
        <button className="btn small" onClick={onClose}>
          关闭
        </button>
      </div>
      <p className="muted">{detail.note || "—"}</p>

      {isTemplate && template && (
        <>
          <dl className="permission-facts">
            <div>
              <dt>模板名称</dt>
              <dd className="mono">
                {template.name}
                {template.default ? " · 默认" : ""}
              </dd>
            </div>
            <div>
              <dt>描述</dt>
              <dd>{template.description || "—"}</dd>
            </div>
            <div>
              <dt>大小</dt>
              <dd className="mono">{promptDetailMeta(detail)}</dd>
            </div>
          </dl>
          <h3>Dry-run 后缀（{template.dry_run_suffix.length} 字符）</h3>
          <pre className="prompt-suffix">
            {template.dry_run_suffix || "(无)"}
          </pre>
          <h3>Normal 后缀（{template.normal_suffix.length} 字符）</h3>
          <pre className="prompt-suffix">
            {template.normal_suffix || "(无)"}
          </pre>
        </>
      )}

      {!isTemplate && section && (
        <>
          <dl className="permission-facts">
            <div>
              <dt>标题</dt>
              <dd>
                {section.title || "—"}{" "}
                <span className="badge neutral">
                  {promptKindLabel(section.kind)}
                </span>
              </dd>
            </div>
            <div>
              <dt>注入顺序</dt>
              <dd className="mono">
                {section.index >= 0 ? `#${section.index}` : "未注入"}
              </dd>
            </div>
            <div>
              <dt>来源</dt>
              <dd className="mono permission-path prompt-source">
                {section.source || "—"}
              </dd>
            </div>
            <div>
              <dt>大小 / 截断</dt>
              <dd className="mono">
                {promptDetailMeta(detail)}{" "}
                <span className={promptTruncatedBadgeClass(section)}>
                  {promptTruncatedLabel(section)}
                </span>
              </dd>
            </div>
          </dl>
          {Object.keys(section.meta || {}).length > 0 && (
            <>
              <h3>注入元数据</h3>
              <pre className="prompt-suffix">
                {JSON.stringify(section.meta, null, 2)}
              </pre>
            </>
          )}
          <h3>完整文本（{section.text.length} 字符）</h3>
          {detail.present ? (
            <pre className="prompt-text">{section.text}</pre>
          ) : (
            <p className="empty prompt-absent">
              该提示词段当前未被注入，因此没有文本。
            </p>
          )}
        </>
      )}

      <h3>相关问题（{issues.length}）</h3>
      {issues.length === 0 ? (
        <p className="empty">该提示词段没有关联问题。</p>
      ) : (
        <ul className="problem-list">
          {issues.map((issue, index) => (
            <li key={`${issue.kind}:${issue.target}:${index}`}>
              <IssueItem issue={issue} />
            </li>
          ))}
        </ul>
      )}

      <div className="remedy-row">
        <code className="remedy">{showCommand}</code>
        <CopyButton text={showCommand} label="复制查看命令" />
      </div>
      {detail.commands &&
        Object.entries(detail.commands)
          .filter(([key]) => key !== "show")
          .map(([key, command]) => (
            <div className="remedy-row" key={key}>
              <code className="remedy">{command}</code>
              <CopyButton text={command} label={`复制 ${key}`} />
            </div>
          ))}
    </section>
  );
}

function SectionRow({
  row,
  selected,
  busy,
  onOpen,
}: {
  row: PromptSectionView;
  selected: boolean;
  busy: boolean;
  onOpen: (name: string) => void;
}): React.JSX.Element {
  return (
    <tr className={row.truncated ? "row-dim" : ""}>
      <td className="mono small">#{row.index}</td>
      <td>
        <strong className="mono">{row.name}</strong>
        <div>{row.title}</div>
        <div className="muted small mono prompt-source">
          {row.source || "—"}
        </div>
      </td>
      <td>
        <span className="badge neutral">{promptKindLabel(row.kind)}</span>
      </td>
      <td className="mono small">
        {row.chars} 字符 · {row.lines} 行
      </td>
      <td>
        <span className={promptTruncatedBadgeClass(row)}>
          {promptTruncatedLabel(row)}
        </span>
      </td>
      <td>
        <div className="chip-row">
          <button
            className="btn small"
            onClick={() => onOpen(row.name)}
            disabled={busy && selected}
          >
            {selected ? "已选中" : "详情"}
          </button>
          <CopyButton
            text={promptShowCommand(row.name)}
            label="复制 show"
          />
        </div>
      </td>
    </tr>
  );
}

function TemplateRow({
  row,
  selected,
  busy,
  onOpen,
}: {
  row: PromptTemplateView;
  selected: boolean;
  busy: boolean;
  onOpen: (name: string) => void;
}): React.JSX.Element {
  return (
    <tr>
      <td>
        <strong className="mono">{row.name}</strong>{" "}
        {row.default && <span className="badge green">默认</span>}
        <div className="muted small">{row.description || "—"}</div>
      </td>
      <td className="mono small">
        +{row.dry_run_suffix.length} 字符
        <div className="muted prompt-source">
          {promptSuffixPreview(row.dry_run_suffix)}
        </div>
      </td>
      <td className="mono small">
        +{row.normal_suffix.length} 字符
        <div className="muted prompt-source">
          {promptSuffixPreview(row.normal_suffix)}
        </div>
      </td>
      <td>
        <div className="chip-row">
          <button
            className="btn small"
            onClick={() => onOpen(row.name)}
            disabled={busy && selected}
          >
            {selected ? "已选中" : "详情"}
          </button>
          <CopyButton
            text={promptShowCommand(row.name)}
            label="复制 show"
          />
        </div>
      </td>
    </tr>
  );
}

export default function Prompts(): React.JSX.Element {
  const projectRoot = useWebUi((state) => state.projectRoot);
  const pushToast = useWebUi((state) => state.pushToast);
  const [view, setView] = useState<PromptsView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [promptText, setPromptText] = useState("");
  const [appliedPrompt, setAppliedPrompt] = useState("");
  const [query, setQuery] = useState("");
  const [templateQuery, setTemplateQuery] = useState("");
  const [onlyTruncated, setOnlyTruncated] = useState(false);
  const [selectedName, setSelectedName] = useState<string | null>(null);
  const [detail, setDetail] = useState<PromptDetailView | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const load = useCallback(
    async (promptValue: string): Promise<void> => {
      setLoading(true);
      setError(null);
      try {
        const next = await api.prompts(projectRoot, promptValue);
        setView(next);
        setAppliedPrompt(next.latest_user_prompt || "");
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : String(caught);
        setError(message);
        pushToast("error", `读取提示词与上下文失败：${message}`);
      } finally {
        setLoading(false);
      }
    },
    [projectRoot, pushToast],
  );

  useEffect(() => {
    setPromptText("");
    setAppliedPrompt("");
    setQuery("");
    setTemplateQuery("");
    setOnlyTruncated(false);
    setSelectedName(null);
    setDetail(null);
    setDetailError(null);
    void load("");
  }, [load]);

  const resetDetail = (): void => {
    setSelectedName(null);
    setDetail(null);
    setDetailError(null);
  };

  const openDetail = useCallback(
    async (name: string): Promise<void> => {
      setSelectedName(name);
      setDetail(null);
      setDetailError(null);
      setDetailLoading(true);
      try {
        setDetail(
          await api.promptDetail(
            name,
            projectRoot,
            appliedPrompt || undefined,
          ),
        );
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : String(caught);
        setDetailError(message);
      } finally {
        setDetailLoading(false);
      }
    },
    [appliedPrompt, projectRoot],
  );

  const applyPrompt = (): void => {
    resetDetail();
    void load(promptText);
  };

  const refresh = (): void => {
    if (promptText.trim() !== appliedPrompt) resetDetail();
    void load(promptText);
  };

  const issues = useMemo(
    () => (view ? sortedPromptIssues(view.issues) : []),
    [view],
  );
  const sections = useMemo(
    () =>
      view
        ? filterPromptSections(view.sections, query, onlyTruncated)
        : [],
    [view, query, onlyTruncated],
  );
  const templates = useMemo(
    () => (view ? filterPromptTemplates(view.templates, templateQuery) : []),
    [view, templateQuery],
  );

  const header = (
    <div className="page-head">
      <div>
        <h1 className="page-title">提示词与上下文</h1>
        <p className="page-sub">
          运行提示词按注入顺序拆分的只读视图：每段来源、字符/行数与截断状态，Kickoff
          模板后缀，以及就绪问题与可复制修复方法（与 `ih prompts status` / `validate`
          同源；只读，不会创建配置、数据或记忆目录）
        </p>
        {view && <p className="muted small">{promptsHeadline(view)}</p>}
      </div>
      <div className="page-actions prompt-actions">
        <input
          type="text"
          value={promptText}
          placeholder="最新用户提示词（预览相关记忆段）"
          aria-label="最新用户提示词"
          onChange={(event) => setPromptText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              applyPrompt();
            }
          }}
        />
        <button className="btn" onClick={applyPrompt} disabled={loading}>
          应用
        </button>
        <button className="btn" onClick={refresh} disabled={loading}>
          {loading ? "读取中…" : "刷新"}
        </button>
      </div>
    </div>
  );

  if (loading && !view) {
    return (
      <>
        {header}
        <div className="loading-block">
          <span className="spinner" /> 加载提示词与上下文…
        </div>
      </>
    );
  }

  if (error && !view) {
    return (
      <>
        {header}
        <section className="panel">
          <p className="empty">读取提示词与上下文失败：{error}</p>
          <button className="btn primary" onClick={refresh}>
            重试
          </button>
        </section>
      </>
    );
  }

  if (!view) return <>{header}</>;

  const summary = view.summary;
  const validateCommand = view.commands.validate || PROMPTS_VALIDATE_COMMAND;
  const exportCommand = view.commands.export || PROMPTS_EXPORT_COMMAND;
  const modes = promptModes(summary);

  return (
    <>
      {header}

      {error && <p className="empty">刷新失败（显示上次结果）：{error}</p>}

      {view.latest_user_prompt && (
        <p className="muted small">
          当前按最新用户提示词预览相关记忆：<code>{view.latest_user_prompt}</code>
        </p>
      )}

      <div className="cards">
        <div className="card">
          <div className="k">提示词段</div>
          <div className="v small mono">{summary.section_count} 段</div>
          <div className="muted card-note">
            共 {summary.total_chars} 字符 · 已截断{" "}
            {summary.truncated_section_count} 段
          </div>
        </div>
        <div className="card">
          <div className="k">Kickoff 模板</div>
          <div className="v small mono">{summary.template_count} 个</div>
          <div className="muted card-note">
            用于 `ih iterate review --template` / `run --template`
          </div>
        </div>
        <div className="card">
          <div className="k">就绪问题</div>
          <div className="v small mono">
            {summary.error_count} 错误 / {summary.warning_count} 警告
          </div>
          <div className="muted card-note">
            {summary.info_count} 条提示 ·{" "}
            {summary.issue_count === 0
              ? "提示词与上下文完整"
              : "查看下方问题与可复制修复方法"}
          </div>
        </div>
        <div className="card">
          <div className="k">生效模式</div>
          <div className="v small mono">
            {modes.length === 0 ? "默认" : modes.join(" · ")}
          </div>
          <div className="muted card-note">
            协调者 / 快速模式 / 记忆 / 自定义系统提示词
          </div>
        </div>
        <div className="card">
          <div className="k">项目根目录</div>
          <div className="v small mono">
            {summary.severity === "ok"
              ? "健康"
              : summary.severity === "warning"
                ? "有警告"
                : "有错误"}
          </div>
          <div className="muted card-note mono prompt-source">
            {view.project_root}
          </div>
        </div>
      </div>

      <section className="panel">
        <div className="panel-head">
          <h2>需要处理的问题</h2>
          <span className="muted small">{issues.length} 项</span>
        </div>
        <p className="muted">
          缺失/空白/超长的 ITERATE.md、onboarding drift、被截断的指令/上下文/记忆文件、空白自定义系统提示词、协调者模式与损坏的本地规则集中在这里，每条都附可复制修复方法。
        </p>
        {issues.length === 0 ? (
          <p className="empty">没有发现提示词或上下文问题。</p>
        ) : (
          <ul className="problem-list">
            {issues.map((issue, index) => (
              <li key={`${issue.kind}:${issue.target}:${index}`}>
                <IssueItem issue={issue} />
              </li>
            ))}
          </ul>
        )}
        <div className="remedy-row">
          <code className="remedy">{validateCommand}</code>
          <CopyButton text={validateCommand} label="复制校验命令" />
        </div>
        <div className="remedy-row">
          <code className="remedy">{exportCommand}</code>
          <CopyButton text={exportCommand} label="复制导出命令" />
        </div>
      </section>

      <section className="panel">
        <div className="panel-head">
          <h2>运行提示词段</h2>
          <span className="muted small">
            {view.sections.length} 段 · 显示 {sections.length} 段（按注入顺序）
          </span>
        </div>
        <div className="filter-row">
          <input
            type="search"
            value={query}
            placeholder="按名称 / 标题 / 类型 / 来源 / 预览搜索"
            onChange={(event) => setQuery(event.target.value)}
          />
          <label>
            <input
              type="checkbox"
              checked={onlyTruncated}
              onChange={(event) => setOnlyTruncated(event.target.checked)}
            />
            仅看已截断
          </label>
        </div>

        {view.sections.length === 0 ? (
          <p className="empty">当前没有注入任何提示词段。</p>
        ) : sections.length === 0 ? (
          <p className="empty">
            当前筛选没有匹配的提示词段（共 {view.sections.length} 段）。
            <button
              className="btn small"
              onClick={() => {
                setQuery("");
                setOnlyTruncated(false);
              }}
            >
              清除筛选
            </button>
          </p>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>#</th>
                  <th>段 / 来源</th>
                  <th>类型</th>
                  <th>大小</th>
                  <th>截断</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {sections.map((row) => (
                  <SectionRow
                    key={row.name}
                    row={row}
                    selected={selectedName === row.name}
                    busy={detailLoading}
                    onOpen={(name) => void openDetail(name)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
        <p className="muted small">
          点击“详情”查看该段的完整注入文本与元数据；不存在/被模式禁用的段会说明未注入原因。
        </p>
      </section>

      <section className="panel">
        <div className="panel-head">
          <h2>Kickoff 模板</h2>
          <span className="muted small">
            {view.templates.length} 个 · 显示 {templates.length} 个
          </span>
        </div>
        <div className="filter-row">
          <input
            type="search"
            value={templateQuery}
            placeholder="按模板名 / 描述 / 后缀搜索"
            onChange={(event) => setTemplateQuery(event.target.value)}
          />
        </div>
        {view.templates.length === 0 ? (
          <p className="empty">没有注册 Kickoff 模板。</p>
        ) : templates.length === 0 ? (
          <p className="empty">
            当前筛选没有匹配的模板（共 {view.templates.length} 个）。
            <button
              className="btn small"
              onClick={() => setTemplateQuery("")}
            >
              清除筛选
            </button>
          </p>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>模板</th>
                  <th>Dry-run 后缀</th>
                  <th>Normal 后缀</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {templates.map((row) => (
                  <TemplateRow
                    key={row.name}
                    row={row}
                    selected={selectedName === row.name}
                    busy={detailLoading}
                    onOpen={(name) => void openDetail(name)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {selectedName && (
        <DetailPanel
          detail={detail}
          loading={detailLoading}
          error={detailError}
          onClose={resetDetail}
        />
      )}
    </>
  );
}
