import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from npc_sim.models import (
    AppConfig,
    CognitiveCheckpoint,
    ExternalAgentConfig,
    NpcServiceError,
    TurnLease,
    TurnLeaseResult,
)
from npc_sim.agent_executors import InProcessAgentExecutor
from npc_sim.agent_service import create_app
from npc_sim.models import Decision
from npc_sim.agent_executors import AgentExecutor, ExternalAgentExecutor
from npc_sim.models import TurnLeaseResult
from test_controller import configuration
from npc_sim.storage import read_json


ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "generation27-protocol-0.1.json"


def test_existing_config_defaults_are_backward_compatible():
    raw = read_json(ROOT / "data" / "config.json")
    config = AppConfig.model_validate(raw)
    raw.pop("external_agents")
    assert AppConfig.model_validate(raw).external_agents == {}
    assert set(config.external_agents) == {"raven", "badger", "otter"}


def test_external_agent_config_preserves_only_environment_names():
    value = {
        "external_agents": {
            "jory": {
                "service_url": "https://npc.example.test",
                "service_token_environment": "JORY_SERVICE_TOKEN",
                "llm": {
                    "base_url": "http://127.0.0.1:9911/v1",
                    "model": "qwen3-4b",
                    "token_environment": "JORY_LLM_TOKEN",
                },
            }
        }
    }
    raw = read_json(ROOT / "data" / "config.json")
    raw.update(value)

    config = AppConfig.model_validate(raw)
    assert config.external_agents["jory"].llm.model == "qwen3-4b"
    assert config.external_agents["jory"].service_token_environment == "JORY_SERVICE_TOKEN"
    assert "token" not in config.model_dump()["external_agents"]["jory"]["llm"]


@pytest.mark.parametrize("service_url", [
    "file:///tmp/npc-service",
    "http://user:secret@127.0.0.1:9101",
    "not-a-url",
])
def test_external_agent_config_rejects_invalid_service_urls(service_url):
    with pytest.raises(ValidationError):
        ExternalAgentConfig(service_url=service_url)


def test_external_agent_config_requires_authentication_off_loopback():
    with pytest.raises(ValidationError, match="Non-loopback"):
        ExternalAgentConfig(service_url="https://npc.example.test")


def test_generation_27_accepts_multiple_external_actors():
    raw = read_json(ROOT / "data" / "config.json")
    raw["external_agents"] = {
        "jory": {"service_url": "http://127.0.0.1:9101"},
        "elsie": {"service_url": "http://127.0.0.1:9102"},
    }
    config = AppConfig.model_validate(raw)
    assert set(config.external_agents) == {"jory", "elsie"}


def protocol_fixture():
    with FIXTURE.open(encoding="utf-8") as source:
        return json.load(source)


def test_generation_27_protocol_fixture_round_trips():
    fixture = protocol_fixture()
    lease = TurnLease.model_validate(fixture["lease"])
    checkpoint = CognitiveCheckpoint.model_validate(fixture["checkpoint"])
    result = TurnLeaseResult.model_validate({
        "lease_id": lease.lease_id,
        "run_id": lease.run_id,
        "world_id": lease.world_id,
        "actor_id": lease.actor_id,
        "status": "completed",
        "decision": fixture["decision"],
        "checkpoint": checkpoint,
        "model": "qwen3-4b",
        "model_calls": 1,
    })

    assert TurnLease.model_validate(lease.model_dump()) == lease
    assert TurnLeaseResult.model_validate(result.model_dump()) == result


def test_checkpoint_requires_exact_revision_predecessor():
    value = protocol_fixture()["checkpoint"]
    value["predecessor_revision"] = 5
    with pytest.raises(ValidationError, match="immediately precede"):
        CognitiveCheckpoint.model_validate(value)


def test_completed_lease_requires_a_decision():
    lease = protocol_fixture()["lease"]
    with pytest.raises(ValidationError, match="require a decision"):
        TurnLeaseResult.model_validate({
            "lease_id": lease["lease_id"], "run_id": lease["run_id"],
            "world_id": lease["world_id"], "actor_id": lease["actor_id"],
            "status": "completed",
        })


def test_failed_lease_requires_an_error_and_rejects_a_decision():
    lease = protocol_fixture()["lease"]
    with pytest.raises(ValidationError, match="require an error"):
        TurnLeaseResult.model_validate({
            "lease_id": lease["lease_id"], "run_id": lease["run_id"],
            "world_id": lease["world_id"], "actor_id": lease["actor_id"],
            "status": "failed",
        })

    failed = TurnLeaseResult.model_validate({
        "lease_id": lease["lease_id"], "run_id": lease["run_id"],
        "world_id": lease["world_id"], "actor_id": lease["actor_id"],
        "status": "failed",
        "error": NpcServiceError(code="model_unavailable", message="Model is offline", retryable=True),
    })
    assert failed.error is not None
    assert failed.error.retryable is True


def test_lease_result_rejects_checkpoint_for_another_actor():
    fixture = protocol_fixture()
    checkpoint = fixture["checkpoint"]
    checkpoint["actor_id"] = "elsie"
    with pytest.raises(ValidationError, match="identity does not match"):
        TurnLeaseResult.model_validate({
            "lease_id": fixture["lease"]["lease_id"],
            "run_id": fixture["lease"]["run_id"],
            "world_id": fixture["lease"]["world_id"],
            "actor_id": fixture["lease"]["actor_id"],
            "status": "completed",
            "decision": fixture["decision"],
            "checkpoint": checkpoint,
        })


def test_generation_27_models_publish_json_schema():
    for model in (ExternalAgentConfig, TurnLease, CognitiveCheckpoint, TurnLeaseResult):
        schema = model.model_json_schema()
        assert schema["type"] == "object"
        assert "$defs" in schema or "properties" in schema


@pytest.mark.asyncio
async def test_in_process_executor_preserves_proxy_decision_path(monkeypatch):
    decision = Decision(
        action_id="look", arguments={}, justification="Inspect nearby facts.",
        expected_outcome="Current surroundings are observed.")

    class StubProxy:
        async def choose(self, model, messages, request_id, timeout):
            assert model == "small-model"
            assert messages == [{"role": "user", "content": "{}"}]
            assert request_id == "request-1"
            assert timeout == 10
            return decision, {"usage": {"total_tokens": 12}}

    result, metadata = await InProcessAgentExecutor(StubProxy()).choose(
        "small-model", [{"role": "user", "content": "{}"}], "request-1", 10)
    assert result == decision
    assert metadata == {"usage": {"total_tokens": 12}}


def test_raven_service_executes_only_raven_leases():
    fixture = protocol_fixture()
    lease = fixture["lease"]
    app = create_app(actor_id="raven", proxy_config=ExternalAgentConfig().llm.model_copy(
        update={"decision_model": "raven-model"}))

    async def models():
        return ["raven-model"]

    async def choose(model, messages, request_id, timeout):
        assert model == "qwen3-4b"
        return Decision.model_validate(fixture["decision"]), {"usage": {"total_tokens": 8}}

    app.state.proxy.choose = choose
    app.state.proxy.models = models
    client = TestClient(app)
    raven_lease = {**lease, "actor_id": "raven", "messages": lease["messages"]}
    raven_checkpoint_actor = raven_lease["actor_id"]
    response = client.post("/leases/lease-001/execute", json=raven_lease)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed"
    assert result["actor_id"] == raven_checkpoint_actor
    assert result["checkpoint"]["actor_id"] == raven_checkpoint_actor

    assert client.post("/leases/lease-001/execute", json=raven_lease).json() == result
    badger = {**lease, "lease_id": "lease-002", "actor_id": "badger"}
    rejected = client.post("/leases/lease-002/execute", json=badger).json()
    assert rejected["status"] == "failed"
    assert rejected["error"]["code"] == "actor_mismatch"

    assert client.get("/health").json()["status"] == "ready"
    acknowledgement = client.post("/leases/lease-001/acknowledge", json={
        "outcome": "APPLIED", "code": "LENS_RELEASED",
        "explanation": "The signal lens is now exposed.",
        "observation": {
            "self": {"actor_id": "raven", "location_id": "rookery", "inventory": []},
            "location": {"id": "rookery", "description": "The cache is open."},
            "narrative": "The released optical cache is visible.",
            "actions": [], "visible_entities": [],
        },
    })
    assert acknowledgement.status_code == 200
    status = client.get("/api/status").json()
    assert status["actor_id"] == "raven"
    assert status["completed_leases"] == 2
    assert status["failed_leases"] == 1
    assert status["checkpoint_revision"] == 8
    assert status["current"]["state"] == "action_applied"
    assert status["current"]["last_result"] == "APPLIED"
    assert status["current"]["last_result_explanation"] == "The signal lens is now exposed."
    assert status["current"]["location_id"] == "rookery"
    assert status["current"]["decision"]["action_id"] == "look"
    assert status["current"]["decision"]["justification"] == fixture["decision"]["justification"]
    assert status["current"]["available_actions"] == []
    assert "decision_completed" in {item["event"] for item in status["activity"]}
    serialized = str(status)
    assert "Return one strict NPCSIM decision" not in serialized
    assert "recent" not in serialized
    page = client.get("/admin")
    assert page.status_code == 200
    assert "raven monitor" in page.text.lower()
    assert "Latest decision" in page.text
    assert "Available actions" in page.text
    assert "Current scene" in page.text


@pytest.mark.asyncio
async def test_storm_signal_routes_only_raven_through_external_executor(configuration, monkeypatch):
    from npc_sim.controller import Controller
    from test_controller import ROOT, TestProxy

    data, config = configuration
    config.world.scenario = "storm-signal"
    config.external_agents = {
        "raven": ExternalAgentConfig(
            service_url="http://127.0.0.1:9101",
            llm={"base_url": "http://127.0.0.1:9080/v1", "decision_model": "raven-small"},
        )
    }
    controller = Controller(ROOT, data, config)
    internal = TestProxy(controller.proxy, [
        ("take", {"target": "mast-weight"}),
        ("go", {"target": "service-channel"}),
    ])
    controller.proxy = internal
    seen_lease_ids: list[str] = []

    class RavenExecutor:
        async def choose_lease(self, lease):
            assert lease.actor_id == "raven"
            assert lease.model == "raven-small"
            assert lease.observation["self"]["actor_id"] == "raven"
            assert lease.observation["observation_revision"] == lease.observation_revision
            seen_lease_ids.append(lease.lease_id)
            return TurnLeaseResult(
                lease_id=lease.lease_id, run_id=lease.run_id, world_id=lease.world_id,
                actor_id=lease.actor_id, status="completed",
                decision=Decision(
                    action_id="release_lens", arguments={"target": "optical-cache"},
                    justification="Release the lens from the high cache.",
                    expected_outcome="The signal lens becomes available."),
                model="raven-small", model_calls=1,
            )

    original = controller.agent_executor
    controller.agent_executor = lambda actor_id: RavenExecutor() if actor_id == "raven" else original(actor_id)
    await controller.start_worker()
    try:
        await controller.command("start", {"turn_mode": "shared_round", "decision_mode": "llm"})
        await controller.command("step")
        assert controller.run["actions"] == 3
        assert controller.status()["world"]["actors"]["raven"]["location_id"] == "rookery"
        assert len(seen_lease_ids) == 1
        # Prompt construction is still coordinator-owned in P0; only Raven's
        # completion request is dispatched externally.
        assert len(internal.contexts) == 3
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_storm_signal_routes_all_three_agents_to_distinct_services(configuration, monkeypatch):
    from npc_sim.controller import Controller
    from test_controller import ROOT, TestProxy

    data, config = configuration
    config.world.scenario = "storm-signal"
    ports = {"raven": 9101, "badger": 9102, "otter": 9103}
    config.external_agents = {
        actor: ExternalAgentConfig(
            service_url=f"http://127.0.0.1:{port}",
            llm={
                "base_url": "http://127.0.0.1:9080/v1",
                "decision_model": "text-helper",
            },
        )
        for actor, port in ports.items()
    }
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    seen: list[tuple[str, int]] = []
    actions = {
        "raven": ("release_lens", {"target": "optical-cache"}),
        "badger": ("take", {"target": "mast-weight"}),
        "otter": ("go", {"target": "service-channel"}),
    }

    class ActorExecutor:
        def __init__(self, actor_id: str, port: int):
            self.actor_id = actor_id
            self.port = port

        async def choose_lease(self, lease):
            seen.append((lease.actor_id, self.port))
            action_id, arguments = actions[lease.actor_id]
            return TurnLeaseResult(
                lease_id=lease.lease_id, run_id=lease.run_id, world_id=lease.world_id,
                actor_id=lease.actor_id, status="completed",
                decision=Decision(
                    action_id=action_id, arguments=arguments,
                    justification=f"{lease.actor_id} fixture decision.",
                    expected_outcome="The shared authoritative world advances."),
                model="text-helper", model_calls=1,
            )

    controller.agent_executor = lambda actor_id: ActorExecutor(actor_id, ports[actor_id])
    await controller.start_worker()
    try:
        await controller.command("start", {"turn_mode": "shared_round", "decision_mode": "llm"})
        await controller.command("step")
        assert controller.run["actions"] == 3
        assert seen == [("raven", 9101), ("badger", 9102), ("otter", 9103)]
        decisions = [event for event in controller.events.events if event["kind"] == "decision"]
        assert [event["actor_id"] for event in decisions] == ["raven", "badger", "otter"]
    finally:
        await controller.shutdown()
