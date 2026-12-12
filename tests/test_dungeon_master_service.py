import json
import time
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
from npc_sim.models import ExternalAgentConfig, LocalInferenceConfig, ProxyConfig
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
async def test_managed_dm_does_not_launch_a_remote_service(tmp_path):
    manager = ManagedDungeonMaster(tmp_path)
    config = DungeonMasterConfig(agent=ExternalAgentConfig(
        service_url="https://example.test:9104", service_token_environment="DM_TEST_TOKEN",
        local_inference=LocalInferenceConfig(enabled=True)))
    with pytest.raises(ValueError, match="loopback"):
        await manager.start(config)
    assert manager.process is None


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
