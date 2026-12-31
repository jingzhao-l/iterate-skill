// Project-scope helpers for the chat panel / dashboard (design §18.3).
//
// The run manager is a process singleton, so the live run (and any pending
// prompt) may belong to a different project than the one selected in the
// sidebar. The server echoes the canonical selected root (``selected_root``)
// so comparisons survive relative paths and trailing slashes, and reports the
// selected project's own foreign driver separately.

import type { ChatRunStatus, RunDriver } from "./types";

/** Normalize a project path for display-comparison (trim + collapse slashes). */
export function normalizeProjectPath(path: string | null | undefined): string {
  const trimmed = (path ?? "").trim();
  if (!trimmed) return "";
  let normalized = trimmed.replace(/\/+/g, "/");
  if (normalized.length > 1) normalized = normalized.replace(/\/+$/, "");
  return normalized;
}

/** True when the panel run belongs to the selected project (empty = unknown). */
export function isPanelOnProject(
  panelRoot: string | null | undefined,
  selectedRoot: string | null | undefined,
): boolean {
  const panel = normalizeProjectPath(panelRoot);
  const selected = normalizeProjectPath(selectedRoot);
  if (!panel || !selected) return true;
  return panel === selected;
}

/** Canonical selected root echoed by the server, falling back to sidebar text. */
export function selectedProjectRoot(
  chatStatus: ChatRunStatus | null | undefined,
  sidebarRoot: string | null | undefined,
): string {
  return chatStatus?.selected_root || sidebarRoot || "";
}

/** Foreign driver lease relevant to the selected project (not another run). */
export function driverForSelectedProject(
  chatStatus: ChatRunStatus | null | undefined,
  selectedRoot: string | null | undefined,
): RunDriver | null {
  if (!chatStatus) return null;
  const selected = selectedProjectRoot(chatStatus, selectedRoot);
  if (isPanelOnProject(chatStatus.project_root, selected)) {
    return chatStatus.driver ?? null;
  }
  return chatStatus.selected_driver ?? null;
}
