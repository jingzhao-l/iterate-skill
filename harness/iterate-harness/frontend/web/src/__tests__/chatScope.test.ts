// Project-scope helpers for the chat panel / dashboard (design §18.3).
// The run manager is a process singleton, so a run bound to project A must
// never be presented as project B's run or offered controls from B's page.

import { describe, expect, it } from "vitest";
import {
  driverForSelectedProject,
  isPanelOnProject,
  normalizeProjectPath,
  selectedProjectRoot,
} from "../chatScope";
import type { ChatRunStatus, RunDriver } from "../types";

function status(overrides: Partial<ChatRunStatus> = {}): ChatRunStatus {
  return {
    state: "idle",
    mode: "run",
    project_root: "",
    run_id: "",
    round: 0,
    new_findings: 0,
    total_findings: 0,
    cost_usd: 0,
    converged: false,
    waiting_for: "none",
    question: null,
    options: null,
    permission: null,
    permission_mode: "default",
    driver: null,
    error: null,
    message: "",
    ...overrides,
  };
}

const consoleDriver: RunDriver = {
  role: "console",
  pid: 999,
  host: "host",
  acquired_at: 1,
};

describe("normalizeProjectPath", () => {
  it("trims and collapses duplicate/trailing slashes", () => {
    expect(normalizeProjectPath("  /tmp//proj/  ")).toBe("/tmp/proj");
    expect(normalizeProjectPath("/tmp/proj///")).toBe("/tmp/proj");
    expect(normalizeProjectPath("/")).toBe("/");
  });

  it("maps empty-ish values to an empty string", () => {
    expect(normalizeProjectPath("")).toBe("");
    expect(normalizeProjectPath("   ")).toBe("");
    expect(normalizeProjectPath(null)).toBe("");
    expect(normalizeProjectPath(undefined)).toBe("");
  });
});

describe("isPanelOnProject", () => {
  it("treats empty roots as unknown and allows the panel", () => {
    expect(isPanelOnProject("", "")).toBe(true);
    expect(isPanelOnProject("/a", "")).toBe(true);
    expect(isPanelOnProject("", "/a")).toBe(true);
    expect(isPanelOnProject(null, undefined)).toBe(true);
  });

  it("compares normalized paths", () => {
    expect(isPanelOnProject("/a/b/", "/a/b")).toBe(true);
    expect(isPanelOnProject("/a/b", "/a/b/")).toBe(true);
    expect(isPanelOnProject("/a/b", "/a/c")).toBe(false);
  });
});

describe("selectedProjectRoot", () => {
  it("prefers the server canonical root over raw sidebar text", () => {
    expect(selectedProjectRoot(status({ selected_root: "/real/b" }), "/b/")).toBe("/real/b");
  });

  it("falls back to the sidebar text and then empty", () => {
    expect(selectedProjectRoot(status(), "/b")).toBe("/b");
    expect(selectedProjectRoot(null, "/b")).toBe("/b");
    expect(selectedProjectRoot(null, "")).toBe("");
  });
});

describe("driverForSelectedProject", () => {
  it("uses the panel driver when the run belongs to the selected project", () => {
    const s = status({ project_root: "/a", driver: consoleDriver, selected_root: "/a" });
    expect(driverForSelectedProject(s, "/a")).toEqual(consoleDriver);
  });

  it("uses selected_driver when the active run belongs to another project", () => {
    const selectedDriver: RunDriver = { ...consoleDriver, pid: 123 };
    const s = status({
      project_root: "/a",
      driver: consoleDriver,
      selected_root: "/b/",
      selected_driver: selectedDriver,
    });
    expect(driverForSelectedProject(s, "/b")).toEqual(selectedDriver);
    expect(driverForSelectedProject(s, "/b")).not.toEqual(consoleDriver);
  });

  it("returns null when another project's run has no driver on the selected one", () => {
    const s = status({ project_root: "/a", driver: consoleDriver, selected_root: "/b" });
    expect(driverForSelectedProject(s, "/b")).toBeNull();
  });

  it("returns null for missing status", () => {
    expect(driverForSelectedProject(null, "/a")).toBeNull();
  });
});
