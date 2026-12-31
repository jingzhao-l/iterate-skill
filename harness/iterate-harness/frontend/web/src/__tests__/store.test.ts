// Store unit tests — live hub event mapping (snake_case patch), chat-message
// dedup and the toast lifecycle (design §18 / §17.9 quality gates). The API
// layer is mocked because api.ts touches window/sessionStorage at import time.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { applyProgressEvent, applyRunStateEvent, useWebUi } from "../store";

vi.mock("../api", () => ({
  api: {
    status: vi.fn(),
    timeline: vi.fn(),
    findings: vi.fn(),
    triageDecisions: vi.fn(),
    triageFinding: vi.fn(),
    clearTriage: vi.fn(),
    chatStatus: vi.fn(),
    chatHistory: vi.fn(),
    chatStart: vi.fn(),
    chatSend: vi.fn(),
    chatControl: vi.fn(),
  },
  webuiToken: () => "",
}));

describe("applyRunStateEvent", () => {
  it("maps state and waitingFor onto snake_case fields", () => {
    expect(applyRunStateEvent({ state: "running", waitingFor: "permission" })).toEqual({
      state: "running",
      waiting_for: "permission",
    });
  });

  it("maps question/options and nulls them explicitly", () => {
    const patch = applyRunStateEvent({
      question: "继续？",
      options: [{ value: "y", label: "是" }],
    });
    expect(patch.question).toBe("继续？");
    expect(patch.options).toEqual([{ value: "y", label: "是" }]);

    expect(applyRunStateEvent({ question: null, options: null })).toEqual({
      question: null,
      options: null,
    });
  });

  it("combines tool/reason into a permission object", () => {
    expect(applyRunStateEvent({ tool: "bash", reason: "exec" })).toEqual({
      permission: { tool: "bash", reason: "exec" },
    });
    expect(applyRunStateEvent({ tool: "bash" })).toEqual({
      permission: { tool: "bash", reason: undefined },
    });
  });

  it("maps message and ignores an empty event", () => {
    expect(applyRunStateEvent({ message: "hi" })).toEqual({ message: "hi" });
    expect(applyRunStateEvent({})).toEqual({});
  });

  it("clears stale prompt state when no longer waiting (resume/stop frames)", () => {
    // The backend's resume frame is just {state: "running", waitingFor: "none"}.
    // A shallow merge used to leave the old options/permission on screen, so
    // the decision buttons stayed live and sent a bare nudge instead of an
    // answer, and a stopped run kept a permanent "需要你的输入" badge.
    const resumed = applyRunStateEvent({ state: "running", waitingFor: "none" });
    expect(resumed.question).toBeNull();
    expect(resumed.options).toBeNull();
    expect(resumed.permission).toBeNull();

    const stopped = applyRunStateEvent({ state: "stopped", message: "已停止" });
    expect(stopped.question).toBeNull();
    expect(stopped.options).toBeNull();
    expect(stopped.permission).toBeNull();

    // An explicit prompt in the same frame still wins.
    const prompt = applyRunStateEvent({
      state: "paused",
      waitingFor: "user_select",
      options: [{ value: "ok", label: "继续" }],
    });
    expect(prompt.options).toEqual([{ value: "ok", label: "继续" }]);
  });
});

describe("applyProgressEvent", () => {
  it("maps camelCase progress fields to snake_case", () => {
    expect(
      applyProgressEvent({
        round: 3,
        newFindings: 2,
        totalFindings: 10,
        costUsd: 1.25,
        converged: true,
        mode: "run",
      }),
    ).toEqual({
      round: 3,
      new_findings: 2,
      total_findings: 10,
      cost_usd: 1.25,
      converged: true,
      mode: "run",
    });
  });

  it("maps partial updates and ignores an empty event", () => {
    expect(applyProgressEvent({ converged: false })).toEqual({ converged: false });
    expect(applyProgressEvent({})).toEqual({});
  });
});

describe("store chat state", () => {
  beforeEach(() => {
    useWebUi.setState({ chatMessages: [], toasts: [], chatStatus: null });
  });

  it("deduplicates chat messages by id", () => {
    const message = {
      id: "m1",
      role: "user" as const,
      kind: "text",
      content: "hello",
      timestamp: "2026-01-01T00:00:00Z",
    };
    useWebUi.getState().pushChatMessage(message);
    useWebUi.getState().pushChatMessage(message);
    useWebUi.getState().pushChatMessage({ ...message, id: "m2" });
    expect(useWebUi.getState().chatMessages).toHaveLength(2);
    expect(useWebUi.getState().chatMessages.map((entry) => entry.id)).toEqual([
      "m1",
      "m2",
    ]);
  });
});

describe("project switching", () => {
  beforeEach(() => {
    useWebUi.setState({
      projectRoot: "/a",
      chatMessages: [
        { id: "a1", role: "user", kind: "text", content: "A", timestamp: "t" },
      ],
      chatStatus: {
        state: "running",
        run_id: "run-a",
        mode: "run",
        project_root: "/a",
        round: 1,
        new_findings: 0,
        total_findings: 0,
        cost_usd: 0,
        converged: false,
        waiting_for: "none",
        question: null,
        options: null,
        permission: null,
        error: null,
        message: "",
      },
      chatError: "old error",
      chatLoading: true,
      chatSending: true,
    });
    vi.mocked(api.chatStatus).mockReset();
    vi.mocked(api.chatHistory).mockReset();
  });

  it("clears chat transcript, status and flags when switching projects", () => {
    useWebUi.getState().setProjectRoot("/b");
    const state = useWebUi.getState();
    expect(state.projectRoot).toBe("/b");
    expect(state.chatMessages).toEqual([]);
    expect(state.chatStatus).toBeNull();
    expect(state.chatError).toBeNull();
    expect(state.chatLoading).toBe(false);
    expect(state.chatSending).toBe(false);
  });

  it("drops a chat status response that arrives after switching projects", async () => {
    let resolveA!: (value: unknown) => void;
    const pendingA = new Promise((resolve) => {
      resolveA = resolve;
    });
    vi.mocked(api.chatStatus).mockReturnValueOnce(pendingA as never);
    const stale = useWebUi.getState().refreshChatStatus();
    useWebUi.getState().setProjectRoot("/b");
    resolveA({
      state: "running",
      run_id: "run-a",
      mode: "run",
      project_root: "/a",
      round: 1,
      new_findings: 0,
      total_findings: 0,
      cost_usd: 0,
      converged: false,
      waiting_for: "none",
      question: null,
      options: null,
      permission: null,
      error: null,
      message: "",
    });
    await stale;
    expect(useWebUi.getState().chatStatus).toBeNull();
  });

  it("drops a chat history response that arrives after switching projects", async () => {
    let resolveA!: (value: unknown) => void;
    const pendingA = new Promise((resolve) => {
      resolveA = resolve;
    });
    vi.mocked(api.chatHistory).mockReturnValueOnce(pendingA as never);
    const stale = useWebUi.getState().loadChatHistory();
    useWebUi.getState().setProjectRoot("/b");
    resolveA([{ id: "a1", role: "user", kind: "text", content: "A", timestamp: "t" }]);
    await stale;
    expect(useWebUi.getState().chatMessages).toEqual([]);
  });

  it("applies a chat history response for the still-selected project", async () => {
    vi.mocked(api.chatHistory).mockResolvedValueOnce([
      { id: "b1", role: "user", kind: "text", content: "B", timestamp: "t" },
    ]);
    useWebUi.getState().setProjectRoot("/b");
    await useWebUi.getState().loadChatHistory();
    expect(useWebUi.getState().chatMessages.map((m) => m.content)).toEqual(["B"]);
    expect(api.chatHistory).toHaveBeenCalledWith("/b");
  });
});

describe("toast lifecycle", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useWebUi.setState({ toasts: [] });
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it("appends a toast and auto-dismisses it after 4s", () => {
    useWebUi.getState().pushToast("info", "已保存");
    expect(useWebUi.getState().toasts).toHaveLength(1);
    expect(useWebUi.getState().toasts[0]).toMatchObject({
      kind: "info",
      message: "已保存",
    });

    vi.advanceTimersByTime(4000);
    expect(useWebUi.getState().toasts).toHaveLength(0);
  });

  it("dismisses only the targeted toast", () => {
    useWebUi.getState().pushToast("success", "a");
    useWebUi.getState().pushToast("error", "b");
    const firstId = useWebUi.getState().toasts[0].id;
    useWebUi.getState().dismissToast(firstId);
    expect(useWebUi.getState().toasts.map((t) => t.message)).toEqual(["b"]);
  });
});
