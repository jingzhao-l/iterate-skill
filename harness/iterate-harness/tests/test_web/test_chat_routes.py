"""Integration tests for the WebUI chat routes (design §18.3).

Uses FastAPI's TestClient against ``create_app()``. The real iterate engine
is never launched here: the module-level ``run_manager`` singleton's engine-
touching methods are monkeypatched so we exercise routing, status-code
mapping and response shapes without spinning up an LLM loop.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import iterate_harness.web.run_manager as run_manager_module
from iterate_harness.web.api import create_app
from iterate_harness.web.run_manager import RunManagerError, run_manager


@pytest.fixture()
def client():
    return TestClient(create_app())


@pytest.fixture(autouse=True)
async def _reset_run_manager():
    yield
    await run_manager.reset()


class TestStart:
    def test_start_returns_run_id(self, client: TestClient, tmp_path, monkeypatch):
        async def fake_start(project_root, mode, changed, ref, permission_mode="full_auto"):
            return "run-abc123"

        monkeypatch.setattr(run_manager_module.run_manager, "start", fake_start)
        monkeypatch.setattr(run_manager_module.run_manager, "state", "running")

        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={"mode": "run", "changed": False, "ref": "HEAD"},
        )
        assert body.status_code == 200
        assert body.json() == {"runId": "run-abc123", "status": "running"}

    def test_start_conflict_when_active(self, client: TestClient, tmp_path, monkeypatch):
        async def fake_start(project_root, mode, changed, ref, permission_mode="full_auto"):
            raise RunManagerError("已有运行中的 iterate 循环，请先停止或等待结束")

        monkeypatch.setattr(run_manager_module.run_manager, "start", fake_start)
        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={"mode": "run"},
        )
        assert body.status_code == 409
        assert "运行中" in body.json()["detail"]

    def test_start_bad_request_for_other_errors(self, client: TestClient, tmp_path, monkeypatch):
        async def fake_start(project_root, mode, changed, ref, permission_mode="full_auto"):
            raise RunManagerError("无效的 --ref：bogus")

        monkeypatch.setattr(run_manager_module.run_manager, "start", fake_start)
        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={"mode": "run", "changed": True, "ref": "bogus"},
        )
        assert body.status_code == 400
        assert "bogus" in body.json()["detail"]

    def test_start_missing_project_root_404(self, client: TestClient, tmp_path):
        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path / "nope")},
            json={"mode": "run"},
        )
        assert body.status_code == 404

    def test_start_invalid_mode_422(self, client: TestClient, tmp_path):
        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={"mode": "explode"},
        )
        assert body.status_code == 422

    def test_start_defaults_to_review(self, client: TestClient, tmp_path, monkeypatch):
        captured: dict[str, object] = {}

        async def fake_start(project_root, mode, changed, ref, permission_mode="full_auto"):
            captured["mode"] = mode
            captured["changed"] = changed
            captured["ref"] = ref
            captured["permission_mode"] = permission_mode
            return "run-1"

        monkeypatch.setattr(run_manager_module.run_manager, "start", fake_start)
        client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={},
        )
        assert captured == {
            "mode": "review",
            "changed": False,
            "ref": "HEAD",
            # The WebUI must not silently escalate the permission posture: an
            # omitted body defers to the configured mode instead of the old
            # hard-coded "full_auto" (write-without-asking).
            "permission_mode": "default",
        }

    def test_start_forwards_permission_mode(self, client: TestClient, tmp_path, monkeypatch):
        captured: dict[str, object] = {}

        async def fake_start(project_root, mode, changed, ref, permission_mode="full_auto"):
            captured["permission_mode"] = permission_mode
            return "run-1"

        monkeypatch.setattr(run_manager_module.run_manager, "start", fake_start)
        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={"mode": "run", "permission_mode": "plan"},
        )
        assert body.status_code == 200
        assert captured["permission_mode"] == "plan"

    def test_start_invalid_permission_mode_422(self, client: TestClient, tmp_path):
        body = client.post(
            "/api/v1/chat/start",
            params={"project_root": str(tmp_path)},
            json={"mode": "run", "permission_mode": "explode"},
        )
        assert body.status_code == 422


class TestStatus:
    def test_status_idle_shape(self, client: TestClient):
        body = client.get("/api/v1/chat/status")
        assert body.status_code == 200
        payload = body.json()
        assert payload["state"] == "idle"
        assert payload["waiting_for"] == "none"
        assert payload["run_id"] == ""
        for key in (
            "mode", "project_root", "round", "new_findings", "total_findings",
            "cost_usd", "converged", "question", "options", "permission",
            "permission_mode", "driver", "error", "message",
        ):
            assert key in payload
        assert payload["driver"] is None

    def test_status_surfaces_foreign_console_driver(self, client: TestClient, tmp_path):
        """Idle must not be reported for a project the console is iterating."""
        import time

        from iterate_harness.iterate.run_lock import lease_path

        (tmp_path / ".iterate").mkdir(parents=True)
        lease_path(tmp_path).write_text(
            '{"holder": "console:999@another-host", "role": "console",'
            ' "pid": 999, "host": "another-host", "acquired_at": %f}' % time.time(),
            encoding="utf-8",
        )
        run_manager.project_root = str(tmp_path)
        body = client.get("/api/v1/chat/status")
        assert body.status_code == 200
        payload = body.json()
        assert payload["state"] == "idle"
        driver = payload["driver"]
        assert driver is not None
        assert driver["role"] == "console"
        assert driver["pid"] == 999


class TestHistory:
    def test_history_empty(self, client: TestClient):
        body = client.get("/api/v1/chat/history")
        assert body.status_code == 200
        assert body.json() == []

    def test_history_echoes_persisted_chat(self, client: TestClient, tmp_path, monkeypatch):
        run_manager._chat_dir = tmp_path / ".iterate"
        import asyncio

        async def persist():
            await run_manager._publish_chat("user", "继续", kind="decision")

        asyncio.run(persist())
        body = client.get("/api/v1/chat/history", params={"project_root": str(tmp_path)})
        assert body.status_code == 200
        entries = body.json()
        assert len(entries) == 1
        assert entries[0]["role"] == "user"
        assert entries[0]["content"] == "继续"
        assert entries[0]["kind"] == "decision"

    def test_history_explicit_root_wins_over_cached_chat_dir(
        self, client: TestClient, tmp_path
    ):
        """Switching the sidebar project must not return the previous
        project's transcript just because ``_chat_dir`` still points there."""
        import asyncio
        import json

        project_a = tmp_path / "a"
        project_b = tmp_path / "b"
        (project_a / ".iterate").mkdir(parents=True)
        (project_b / ".iterate").mkdir(parents=True)
        run_manager._chat_dir = project_a / ".iterate"

        async def persist_a():
            await run_manager._publish_chat("user", "A 的消息")

        asyncio.run(persist_a())
        (project_b / ".iterate" / "web-chat.jsonl").write_text(
            json.dumps(
                {
                    "id": "b-1",
                    "role": "user",
                    "kind": "text",
                    "content": "B 的消息",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        body = client.get("/api/v1/chat/history", params={"project_root": str(project_b)})
        assert body.status_code == 200
        assert [entry["content"] for entry in body.json()] == ["B 的消息"]


class TestRunScope:
    """Mutating chat routes must reject a request naming another project than
    the one the in-process run is bound to (HTTP 409)."""

    @pytest.fixture()
    def bound_a(self, tmp_path):
        project_a = tmp_path / "a"
        project_b = tmp_path / "b"
        project_a.mkdir()
        project_b.mkdir()
        run_manager.project_root = str(project_a)
        return project_a, project_b

    def test_message_other_project_409(self, client: TestClient, bound_a, monkeypatch):
        project_a, project_b = bound_a
        called = []

        async def fake_send(content):
            called.append(content)
            return {"answered": True}

        monkeypatch.setattr(run_manager_module.run_manager, "send_message", fake_send)
        response = client.post(
            "/api/v1/chat/message",
            params={"project_root": str(project_b)},
            json={"content": "你好"},
        )
        assert response.status_code == 409
        assert called == []
        ok = client.post(
            "/api/v1/chat/message",
            params={"project_root": str(project_a)},
            json={"content": "你好"},
        )
        assert ok.status_code == 200

    def test_control_other_project_409(self, client: TestClient, bound_a, monkeypatch):
        project_a, project_b = bound_a
        called = []

        async def fake_control(action):
            called.append(action)
            return {"ok": True, "message": "已暂停"}

        monkeypatch.setattr(run_manager_module.run_manager, "control", fake_control)
        response = client.post(
            "/api/v1/chat/control",
            params={"project_root": str(project_b)},
            json={"action": "pause"},
        )
        assert response.status_code == 409
        assert called == []
        ok = client.post(
            "/api/v1/chat/control",
            params={"project_root": str(project_a)},
            json={"action": "pause"},
        )
        assert ok.status_code == 200

    def test_reset_other_project_409_is_not_audited(
        self, client: TestClient, bound_a
    ):
        project_a, project_b = bound_a
        response = client.post(
            "/api/v1/chat/reset",
            params={"project_root": str(project_b), "confirm": "true"},
        )
        assert response.status_code == 409
        assert run_manager.project_root == str(project_a)
        assert not (project_b / ".iterate" / "web-audit.jsonl").exists()


class TestScopedStatus:
    def _write_lease(self, root, holder: str, role: str = "console", pid: int = 999):
        import time

        from iterate_harness.iterate.run_lock import lease_path

        (root / ".iterate").mkdir(parents=True, exist_ok=True)
        lease_path(root).write_text(
            f'{{"holder": "{holder}", "role": "{role}", "pid": {pid},'
            f' "host": "another-host", "acquired_at": {time.time()!r}}}',
            encoding="utf-8",
        )

    def test_selected_idle_project_reports_its_own_scope(
        self, client: TestClient, tmp_path
    ):
        project_a = tmp_path / "a"
        project_b = tmp_path / "b"
        project_a.mkdir()
        project_b.mkdir()
        self._write_lease(project_a, "console:111@host")
        run_manager.project_root = str(project_a)

        body = client.get("/api/v1/chat/status", params={"project_root": str(project_b)})
        assert body.status_code == 200
        payload = body.json()
        assert payload["state"] == "idle"
        assert payload["project_root"] == str(project_b.resolve())
        assert payload["selected_root"] == str(project_b.resolve())
        assert payload["driver"] is None
        assert payload["selected_driver"] is None

        self._write_lease(project_b, "console:222@host", pid=222)
        body = client.get("/api/v1/chat/status", params={"project_root": str(project_b)})
        payload = body.json()
        assert payload["driver"]["pid"] == 222
        assert payload["selected_driver"] is None

    def test_active_run_on_other_project_reports_selected_driver(
        self, client: TestClient, tmp_path, monkeypatch
    ):
        project_a = tmp_path / "a"
        project_b = tmp_path / "b"
        project_a.mkdir()
        project_b.mkdir()
        self._write_lease(project_b, "console:333@host", pid=333)
        run_manager.project_root = str(project_a)
        monkeypatch.setattr(run_manager, "state", "running")

        body = client.get("/api/v1/chat/status", params={"project_root": str(project_b)})
        assert body.status_code == 200
        payload = body.json()
        assert payload["state"] == "running"
        assert payload["project_root"] == str(project_a.resolve())
        assert payload["selected_root"] == str(project_b.resolve())
        assert payload["selected_driver"]["pid"] == 333


class TestMessage:
    def test_message_empty_content_422(self, client: TestClient):
        body = client.post("/api/v1/chat/message", json={"content": ""})
        assert body.status_code == 422

    def test_message_no_run_400(self, client: TestClient):
        body = client.post("/api/v1/chat/message", json={"content": "你好"})
        assert body.status_code == 400
        assert "没有运行中的循环" in body.json()["detail"]

    def test_message_nudge_routing(self, client: TestClient, monkeypatch):
        async def fake_send(content):
            return {"answered": True, "nudged": True}

        monkeypatch.setattr(run_manager_module.run_manager, "send_message", fake_send)
        body = client.post("/api/v1/chat/message", json={"content": "快点干"})
        assert body.status_code == 200
        assert body.json() == {"answered": True, "nudged": True}


class TestControl:
    def test_control_unknown_action_422(self, client: TestClient):
        body = client.post("/api/v1/chat/control", json={"action": "explode"})
        assert body.status_code == 422

    def test_control_conflict(self, client: TestClient, monkeypatch):
        async def fake_control(action):
            raise RunManagerError("当前状态无法暂停（仅在运行中可暂停）")

        monkeypatch.setattr(run_manager_module.run_manager, "control", fake_control)
        body = client.post("/api/v1/chat/control", json={"action": "pause"})
        assert body.status_code == 409

    def test_control_ok(self, client: TestClient, monkeypatch):
        async def fake_control(action):
            return {"ok": True, "message": "已继续运行"}

        monkeypatch.setattr(run_manager_module.run_manager, "control", fake_control)
        body = client.post("/api/v1/chat/control", json={"action": "resume"})
        assert body.status_code == 200
        assert body.json()["ok"] is True


class TestReset:
    def test_reset_requires_confirm(self, client: TestClient, tmp_path):
        """Reset tears down a live run, so it is a secondary-confirm operation
        like every other mutating route (a stray click / replayed request must
        not kill the loop)."""
        body = client.post("/api/v1/chat/reset", params={"project_root": str(tmp_path)})
        assert body.status_code == 422
        assert "confirm=true" in body.json()["detail"]

    def test_reset_returns_idle(self, client: TestClient, tmp_path):
        body = client.post(
            "/api/v1/chat/reset",
            params={"project_root": str(tmp_path), "confirm": "true"},
        )
        assert body.status_code == 200
        assert body.json() == {"ok": True, "status": "idle", "cancelledRunId": ""}

    def test_reset_is_audited(self, client: TestClient, tmp_path):
        body = client.post(
            "/api/v1/chat/reset",
            params={"project_root": str(tmp_path), "confirm": "true"},
        )
        assert body.status_code == 200
        audit = (tmp_path / ".iterate" / "web-audit.jsonl").read_text(encoding="utf-8")
        assert "run.reset" in audit

    def test_reset_audited_entry_names_the_cancelled_run(self, client: TestClient, tmp_path, monkeypatch):
        """The audit entry must identify the run it tore down — ``reset()``
        clears ``run_id``, so the id has to be captured before the reset."""
        monkeypatch.setattr(run_manager_module.run_manager, "run_id", "run-cancelled-1")
        client.post(
            "/api/v1/chat/reset",
            params={"project_root": str(tmp_path), "confirm": "true"},
        )
        audit = (tmp_path / ".iterate" / "web-audit.jsonl").read_text(encoding="utf-8")
        assert "run-cancelled-1" in audit

    def test_reset_unknown_project_root_404(self, client: TestClient, tmp_path):
        body = client.post(
            "/api/v1/chat/reset",
            params={"project_root": str(tmp_path / "nope"), "confirm": "true"},
        )
        assert body.status_code == 404
