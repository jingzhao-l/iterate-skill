"""Prompt & context workbench routes (design §17.3 P28).

Read-only console projection of the CLI prompt workbench (``ih prompts
status|list|show|validate|export``): every runtime prompt section with its
source/char/line counts and truncation flag, the kickoff template presets,
readiness issues with copyable remedies, and an export endpoint. Everything is
served from ``iterate_harness.prompts.inventory`` so the console, CLI and
doctor cannot drift; reads never create config/data/memory/``.iterate-harness``
directories.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Query, Request, Response

from ...prompts.inventory import (
    build_prompt_detail,
    build_prompt_inventory,
    prompts_to_markdown,
    suggest_prompt_names,
)
from ..roots import resolve_project_root
from ..schemas import PromptDetailView, PromptsView

router = APIRouter(tags=["prompts"])


def _prompt_suggestions(name: str) -> str:
    """Build a 404 remedy naming close matches and available sections."""
    matches = suggest_prompt_names(name)
    if matches:
        return "您是否想找：" + ", ".join(matches) + "？"
    return "使用 `ih prompts list` / `ih prompts templates` 查看可用名称。"


@router.get("/prompts", response_model=PromptsView)
def get_prompts(
    request: Request,
    project_root: str = "",
    prompt: str = "",
) -> PromptsView:
    """Read the prompt & context inventory (read-only, never creates dirs)."""
    root = resolve_project_root(request, project_root)
    inventory = build_prompt_inventory(
        root, latest_user_prompt=prompt.strip() or None
    )
    return PromptsView(**inventory)


@router.get("/prompts/detail", response_model=PromptDetailView)
def get_prompt_detail(
    request: Request,
    name: str = Query(..., min_length=1),
    project_root: str = "",
    prompt: str = "",
) -> PromptDetailView:
    """Show one prompt section's full text or one kickoff template."""
    root = resolve_project_root(request, project_root)
    target = name.strip()
    if not target:
        raise HTTPException(status_code=422, detail="prompt name must not be blank")
    detail = build_prompt_detail(
        target, root, latest_user_prompt=prompt.strip() or None
    )
    if detail is None:
        raise HTTPException(
            status_code=404,
            detail=f"找不到提示词段或模板 {target!r}。{_prompt_suggestions(target)}",
        )
    return PromptDetailView(**detail)


@router.get("/prompts/export")
def export_prompts(
    request: Request,
    format: str = Query("json", description="json|markdown (alias: md)"),
    project_root: str = "",
    prompt: str = "",
) -> Response:
    """Export the prompt & context inventory as JSON or Markdown."""
    normalized = format.strip().lower()
    if normalized not in {"json", "markdown", "md"}:
        raise HTTPException(
            status_code=422,
            detail="format must be json|markdown (alias: md)",
        )
    root = resolve_project_root(request, project_root)
    inventory = build_prompt_inventory(
        root, latest_user_prompt=prompt.strip() or None
    )
    if normalized == "json":
        body = json.dumps(inventory, ensure_ascii=False, indent=2) + "\n"
        media_type = "application/json"
        filename = "prompt-context.json"
    else:
        body = prompts_to_markdown(inventory)
        media_type = "text/markdown; charset=utf-8"
        filename = "prompt-context.md"
    return Response(
        content=body,
        media_type=media_type,
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )
