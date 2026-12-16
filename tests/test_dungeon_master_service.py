import json
import os
import socket
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from npc_sim.assessment import Finding, StoryReview, grade
from npc_sim.controller import Controller
from npc_sim.agent_executors import ExternalAgentExecutor
from npc_sim.dm_lora_experiment import prepare
from npc_sim.dungeon_master import DungeonMasterConfig, DungeonMasterReview, validate_review
from npc_sim.dungeon_master_service import DungeonMasterClient, ManagedDungeonMaster, create_app
from npc_sim.models import ActionContext, ExternalAgentConfig, LocalInferenceConfig, ProxyConfig
from npc_sim.proxy import Proxy
from test_controller import ROOT, configuration


def test_dm_dataset_preserves_citations_and_authoritative_completion(tmp_path):
    prepare(tmp_path)
    train = [json.loads(line) for line in (tmp_path / "train.jsonl").read_text().splitlines()]
    validation = [json.loads(line) for line in (tmp_path / "validation.jsonl").read_text().splitlines()]
    assert {row["messages"][-2]["content"] for row in train}.isdisjoint(
        row["messages"][-2]["content"] for row in validation)
    for row in train + validation:
        content = row["messages"][-1]["content"]
        if row["task"] == "review":
            validate_review(DungeonMasterReview.model_validate_json(content), row["evidence"],
                            DungeonMasterConfig.model_validate(row["config"]))
        elif row["task"] == "assessment":
            payload = json.loads(row["messages"][-2]["content"])
            final = payload["final_verification"]
            review = StoryReview.model_validate_json(content)
            verdict, _ = grade(review, final["result"], final["event_id"], [])
            assert verdict == review.verdict


def test_dm_service_revalidates_permissions_citations_and_authentication():
    app = create_app(proxy_config=ProxyConfig(model="dm"), service_token="test-token")
    app.state.proxy.review_progress = AsyncMock(return_value=(
        DungeonMasterReview(verdict="defeat", findings=[Finding(reason="Confirmed blocked.", evidence_ids=["e1"])]),
        {"model": "dm"}))
    body = {"task": "review", "request_id": "review:1", "messages": [{"role": "user", "content": "{}"}],
            "timeout_seconds": 5, "config": DungeonMasterConfig().model_dump(mode="json"),
            "evidence_ids": ["e1"]}
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        assert client.post("/tasks", json=body).status_code == 401
        response = client.post("/tasks", json=body, headers=headers)
        assert response.status_code == 200
        assert response.json()["request_id"] == "review:1"
        body["evidence_ids"] = ["other-event"]
        assert client.post("/tasks", json=body, headers=headers).status_code == 422
        body["evidence_ids"] = ["e1"]
        body["config"]["capabilities"].remove("declare_defeat")
        denied = client.post("/tasks", json=body, headers=headers)
        assert denied.status_code == 422 and "declare_defeat" in denied.text


def test_dm_service_uses_lightweight_task_model_for_narration():
    app = create_app(proxy_config=ProxyConfig(model="dm"))
    app.state.proxy.adjudication_context = AsyncMock(return_value=(
        ActionContext(description="Repeated result; cached next time."), {}))
    body = {
        "task": "adjudication", "request_id": "adjudication:1",
        "messages": [{"role": "user", "content": "{}"}],
        "timeout_seconds": 5, "model": "dm-fast",
    }

    with TestClient(app) as client:
        response = client.post("/tasks", json=body)

    assert response.status_code == 200
    assert app.state.proxy.adjudication_context.await_args.args[0] == "dm-fast"


@pytest.mark.asyncio
async def test_dm_client_checks_response_identity_and_never_uses_shared_proxy(monkeypatch):
    app = create_app(proxy_config=ProxyConfig(model="dm"))
    app.state.proxy.models = AsyncMock(return_value=["dm"])
    app.state.proxy.assess = AsyncMock(return_value=(
        StoryReview(verdict="pass", findings=[Finding(reason="Verified exit.", evidence_ids=["final"])]), {}))
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.ASGITransport(app=app), **kwargs))
    client = DungeonMasterClient(ExternalAgentConfig(
        service_url="http://127.0.0.1:9104", llm=ProxyConfig(model="dm")))
    assert (await client.health())["model"] == "dm"
    review, metadata = await client.assess([{"role": "user", "content": "{}"}], "assessment:1", 5, ["final"])
    assert review.verdict == "pass" and metadata["service_url"] == "http://127.0.0.1:9104"
    with pytest.raises(ValueError, match="outside"):
        await client.assess([{"role": "user", "content": "{}"}], "assessment:2", 5, ["other"])

    def wrong_request(request):
        return httpx.Response(200, json={"request_id": "wrong", "result": {}, "metadata": {}})
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(wrong_request), **kwargs))
    with pytest.raises(ValueError, match="another request"):
        await client.assess([{"role": "user", "content": "{}"}], "assessment:3", 5, ["final"])


@pytest.mark.asyncio
async def test_dm_client_repairs_a_fail_that_contradicts_achieved_world_verification(monkeypatch):
    client = DungeonMasterClient(ExternalAgentConfig(
        service_url="http://127.0.0.1:9104", llm=ProxyConfig(model="dm")))
    fail = StoryReview(verdict="fail", findings=[
        Finding(reason="The match was not completed.", evidence_ids=["final"])])
    passed = StoryReview(verdict="pass", findings=[
        Finding(reason="The final verification completed five rounds.", evidence_ids=["final"])])
    requests = AsyncMock(side_effect=[
        SimpleNamespace(result=fail.model_dump(mode="json"), metadata={}),
        SimpleNamespace(result=passed.model_dump(mode="json"), metadata={}),
    ])
    monkeypatch.setattr(client, "_request", requests)
    messages = [{"role": "user", "content": json.dumps({
        "final_verification": {
            "event_id": "final", "result": {"status": "achieved", "evidence": {"complete": True}},
        },
    })}]

    review, metadata = await client.assess(messages, "assessment:repair", 5, ["final"])

    assert review.verdict == "pass"
    assert metadata["model_calls"] == 2
    assert requests.await_count == 2
    assert "contradicts authoritative" in requests.await_args_list[1].args[1][-1]["content"]


@pytest.mark.asyncio
async def test_managed_dm_does_not_launch_a_remote_service(tmp_path):
    manager = ManagedDungeonMaster(tmp_path)
    config = DungeonMasterConfig(agent=ExternalAgentConfig(
        service_url="https://example.test:9104", service_token_environment="DM_TEST_TOKEN",
        local_inference=LocalInferenceConfig(enabled=True)))
    with pytest.raises(ValueError, match="loopback"):
        await manager.start(config)
    assert manager.process is None


@pytest.mark.asyncio
async def test_managed_dm_starts_without_a_console_and_closes_its_log(tmp_path, monkeypatch):
    manager = ManagedDungeonMaster(tmp_path)
    manager.inference.start = AsyncMock(return_value="http://127.0.0.1:9204/v1")
    manager.inference.stop_all = AsyncMock()
    monkeypatch.setattr(DungeonMasterClient, "health", AsyncMock(return_value={"status": "ready"}))
    calls = []

    class Process:
        running = True

        def poll(self):
            return None if self.running else 0

        def terminate(self):
            self.running = False

        def wait(self):
            return 0

    monkeypatch.setattr(
        "npc_sim.dungeon_master_service.subprocess.Popen",
        lambda *args, **kwargs: calls.append((args, kwargs)) or Process())
    config = DungeonMasterConfig(agent=ExternalAgentConfig(
        service_url="http://127.0.0.1:9104",
        local_inference=LocalInferenceConfig(enabled=True, port_start=9204)))

    await manager.start(config)

    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
    assert calls[0][1]["creationflags"] == flags
    log = manager.log
    assert log is not None and not log.closed
    await manager.stop()
    assert log.closed
    manager.inference.stop_all.assert_awaited_once()


@pytest.mark.skipif(os.name != "nt", reason="Verifies Windows process cleanup")
@pytest.mark.asyncio
async def test_real_managed_dm_stops_its_service_process(monkeypatch):
    class ModelHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = b'{"data":[{"id":"test-dm"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    model = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
    thread = Thread(target=model.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    manager = ManagedDungeonMaster(ROOT)
    manager.inference.start = AsyncMock(return_value=f"http://127.0.0.1:{model.server_port}/v1")
    manager.inference.stop_all = AsyncMock()
    config = DungeonMasterConfig(agent=ExternalAgentConfig(
        service_url=f"http://127.0.0.1:{port}", llm=ProxyConfig(model="test-dm"),
        local_inference=LocalInferenceConfig(enabled=True, port_start=model.server_port, model_alias="test-dm")))
    child_pids = []
    try:
        await manager.start(config)
        parent_pid = manager.process.pid
        query = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={parent_pid}' | "
             "Select-Object -ExpandProperty ProcessId"],
            capture_output=True, text=True, timeout=15, check=True)
        child_pids = [int(value) for value in query.stdout.split()]
        check_console = """
import ctypes, sys
k = ctypes.WinDLL('kernel32', use_last_error=True)
k.FreeConsole()
if not k.AttachConsole(int(sys.argv[1])):
    if ctypes.get_last_error() != 6:
        raise ctypes.WinError(ctypes.get_last_error())
    print(0)
else:
    k.GetConsoleWindow.restype = ctypes.c_void_p
    ctypes.windll.user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    print(ctypes.windll.user32.IsWindowVisible(k.GetConsoleWindow()))
    k.FreeConsole()
"""
        for pid in [parent_pid, *child_pids]:
            result = subprocess.run(
                [os.sys.executable, "-c", check_console, str(pid)],
                capture_output=True, text=True, timeout=10)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "0"
        await manager.stop()
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{port}/health", trust_env=False)
    finally:
        await manager.stop()
        for pid in child_pids:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}'; "
                 f"if ($p -and $p.CommandLine -match 'npc_sim.dungeon_master_service' "
                 f"-and $p.CommandLine -match '--port {port}') {{ Stop-Process -Id {pid} }}"],
                capture_output=True, text=True, timeout=15)
        model.shutdown()
        model.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["assessment", "review"])
async def test_dm_schema_bounds_findings_and_citations(monkeypatch, task):
    evidence_ids = [f"run:{index}" for index in range(40)]
    verdict = "pass" if task == "assessment" else "continue"

    def completion(request):
        body = json.loads(request.content)
        schema = body["response_format"]["json_schema"]["schema"]
        assert body["max_tokens"] == 512
        assert schema["properties"]["findings"]["maxItems"] == 2
        citations = schema["$defs"]["Finding"]["properties"]["evidence_ids"]
        assert citations["maxItems"] == 2
        assert citations["items"]["enum"] == evidence_ids
        return httpx.Response(200, json={"choices": [{"message": {
            "content": json.dumps({"verdict": verdict, "findings": [
                {"reason": "Verified.", "evidence_ids": [evidence_ids[-1]]}]})
        }}]})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(completion), **kwargs))
    proxy = create_app(proxy_config=ProxyConfig(model="dm")).state.proxy
    messages = [{"role": "user", "content": json.dumps({"citation_ids": evidence_ids})}]
    if task == "assessment":
        review, _ = await proxy.assess("dm", messages, "assessment:1", 5, evidence_ids=evidence_ids)
    else:
        review, _ = await proxy.review_progress("dm", messages, "review:1", 5)
    assert review.verdict == verdict


@pytest.mark.asyncio
async def test_legacy_dm_citations_remain_unbounded(monkeypatch):
    def completion(request):
        body = json.loads(request.content)
        schema = body["response_format"]["json_schema"]["schema"]
        assert "max_tokens" not in body
        assert "maxItems" not in schema["properties"]["findings"]
        assert "maxItems" not in schema["$defs"]["Finding"]["properties"]["evidence_ids"]
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '{"verdict":"continue","findings":[{"reason":"Exploring.","evidence_ids":["e1"]}]}'
        }}]})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(completion), **kwargs))
    review, _ = await Proxy(ProxyConfig(model="dm")).review_progress(
        "dm", [{"role": "user", "content": '{"citation_ids":["e1"]}'}], "review:1", 5)
    assert review.verdict == "continue"


@pytest.mark.asyncio
async def test_dm_outage_retries_its_own_health_not_the_shared_proxy(configuration, monkeypatch):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    dm = DungeonMasterConfig(agent=ExternalAgentConfig(llm=ProxyConfig(model="dm")))
    controller.run = {
        "id": "test-run", "actor_id": "npc-001", "status": "paused",
        "pending_dungeon_master_review": True,
        "dungeon_master": {"config": dm.model_dump(mode="json")},
    }
    controller._llm_retry_at = time.monotonic()
    controller._command = AsyncMock()
    controller.proxy.models = AsyncMock(side_effect=AssertionError("Shared proxy must not be probed"))
    health = AsyncMock(side_effect=httpx.ConnectError(
        "Unavailable", request=httpx.Request("GET", "http://127.0.0.1:9104/health")))
    monkeypatch.setattr(DungeonMasterClient, "health", health)

    await controller._retry_llm()

    assert controller._llm_retry_at > time.monotonic()
    assert controller.run["pending_dungeon_master_review"]
    controller._command.assert_not_called()
    health.side_effect = None
    health.return_value = {"status": "ready"}
    await controller._retry_llm()
    controller._command.assert_awaited_once_with("resume", {})
    controller.proxy.models.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_dm_retry_does_not_probe_an_unrelated_external_npc(configuration, monkeypatch):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {
        "id": "test-run", "actor_id": "npc-001", "status": "paused",
        "pending_dungeon_master_review": True,
        "dungeon_master": {"config": DungeonMasterConfig().model_dump(mode="json")},
    }
    controller._llm_retry_at = time.monotonic()
    controller.proxy.models = AsyncMock(side_effect=httpx.ConnectError(
        "Unavailable", request=httpx.Request("GET", "http://127.0.0.1:9080/v1/models")))
    unrelated = AsyncMock(side_effect=AssertionError("NPC health cannot prove the legacy DM is ready"))
    monkeypatch.setattr(ExternalAgentExecutor, "health", unrelated)
    await controller._retry_llm()
    controller.proxy.models.assert_awaited_once()
    unrelated.assert_not_called()
