import json
from pathlib import Path

import pytest
import httpx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from npc_sim.models import (
    AppConfig,
    CognitiveCheckpoint,
    ExternalAgentConfig,
    NpcServiceError,
    StartRequest,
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


@pytest.mark.parametrize("seed", [-1, 4294967295, True, "42"])
def test_invalid_decision_seeds_are_rejected(seed):
    with pytest.raises(ValidationError):
        StartRequest(decision_seed=seed)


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


def test_independent_service_passes_requested_decision_seed():
    fixture = protocol_fixture()
    lease = {**fixture["lease"], "decision_seed": 42}
    app = create_app(actor_id=lease["actor_id"], proxy_config=ExternalAgentConfig().llm)
    seen = []

    async def choose(model, messages, request_id, timeout, *, seed):
        seen.append(seed)
        return Decision.model_validate(fixture["decision"]), {}

    app.state.proxy.choose = choose
    client = TestClient(app)
    response = client.post(f"/leases/{lease['lease_id']}/execute", json=lease)
    assert response.json()["status"] == "completed"
    assert seen == [42]


def test_independent_service_presents_verified_skills_to_npc_model():
    fixture = protocol_fixture()
    skill = {
        "id": "locked-chest", "scenario_id": "two-agent-escape",
        "scenario_hash": "version", "goal_type": "treasures_returned",
        "milestone": "Open a locked chart chest",
        "trigger_actions": ["look", "unlock"],
        "steps": [{
            "action_id": "look", "arguments": {"target": "chart-chest"},
            "expected_outcome": "Reveal the lock.",
        }],
        "source_run_id": "verified-run", "successes": 3, "failures": 0,
        "status": "verified",
    }
    lease = {**fixture["lease"], "available_skills": [skill]}
    app = create_app(actor_id=lease["actor_id"], proxy_config=ExternalAgentConfig().llm)
    seen = []

    async def choose(model, messages, request_id, timeout):
        seen.extend(messages)
        return Decision.model_validate(fixture["decision"]), {}

    app.state.proxy.choose = choose
    response = TestClient(app).post(f"/leases/{lease['lease_id']}/execute", json=lease)

    assert response.json()["status"] == "completed"
    assert "Verified NPC skills" in seen[-1]["content"]
    assert "locked-chest" in seen[-1]["content"]
    assert "world engine" in seen[-1]["content"]


def test_independent_service_reports_empty_timeout_errors():
    lease = protocol_fixture()["lease"]
    app = create_app(actor_id=lease["actor_id"], proxy_config=ExternalAgentConfig().llm)

    async def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("")

    app.state.proxy.choose = timeout
    response = TestClient(app).post(f"/leases/{lease['lease_id']}/execute", json=lease)
    assert response.status_code == 200
    assert response.json()["error"] == {
        "code": "model_unavailable", "message": "ReadTimeout while contacting the NPC model", "retryable": True}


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
    assert json.loads(response.headers["X-NPCSIM-Usage"]) == {"total_tokens": 8}

    cached = client.post("/leases/lease-001/execute", json=raven_lease)
    assert cached.json() == result
    assert json.loads(cached.headers["X-NPCSIM-Usage"]) == {"total_tokens": 8}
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
        "memory": {
            "mode": "investigate",
            "objectives": [{
                "id": "read:cache-note", "kind": "read", "target": "cache-note",
                "status": "completed", "evidence": ["READ"],
            }],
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
    assert status["current"]["mode"] == "investigate"
    assert status["current"]["objectives"][0]["status"] == "completed"
    checkpoint = client.post("/checkpoint/export").json()
    assert checkpoint["memory"]["objectives"][0]["status"] == "completed"
    next_run = {**checkpoint, "run_id": "next-run", "revision": 1,
                "predecessor_revision": 0, "observation_revision": "obs-next",
                "memory": {"mode": "investigate", "objectives": []}}
    loaded = client.post("/checkpoint/load", json=next_run)
    assert loaded.status_code == 200
    assert client.get("/api/status").json()["current"]["mode"] == "investigate"
    assert "decision_completed" in {item["event"] for item in status["activity"]}
    model_request = next(
        item for item in status["activity"] if item["event"] == "model_request_sent")
    assert model_request["messages"] == status["current"]["model_request"]["messages"]
    assert model_request["lease_id"] == status["current"]["model_request"]["lease_id"]
    assert any(message["content"] for message in model_request["messages"])
    assert model_request["model"] == lease["model"]
    page = client.get("/admin")
    assert page.status_code == 200
    assert "raven monitor" in page.text.lower()
    assert "Latest decision" in page.text
    assert "Available actions" in page.text
    assert "Current scene" in page.text
    assert "Scenario objectives" in page.text
    assert "Latest model request" in page.text
    assert "Show model request" in page.text
    assert "openActivityRequests" in page.text
    assert "openRequestMessages" in page.text


def test_service_reports_invalid_output_and_clears_failed_active_lease():
    lease = protocol_fixture()["lease"]
    app = create_app(actor_id=lease["actor_id"], proxy_config=ExternalAgentConfig().llm)
    calls = 0

    async def choose(*_args):
        nonlocal calls
        calls += 1
        raise ValueError("Proxy response must contain text JSON")

    app.state.proxy.choose = choose
    client = TestClient(app)
    response = client.post(f"/leases/{lease['lease_id']}/execute", json=lease)
    assert response.status_code == 200
    assert response.json()["error"]["code"] == "invalid_model_output"
    assert response.json()["error"]["retryable"] is False
    assert client.post(f"/leases/{lease['lease_id']}/execute", json=lease).json() == response.json()
    assert calls == 1
    status = client.get("/api/status").json()
    assert status["active_leases"] == []
    assert status["failed_leases"] == 1
    assert status["activity"][0]["detail"] == "Proxy response must contain text JSON"


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_header,expected", [
    ('{"total_tokens":8}', {"total_tokens": 8}), (None, None), ("not-json", None),
])
@pytest.mark.parametrize("seed", [None, 42])
async def test_external_executor_retries_transient_error_with_the_same_lease(monkeypatch, usage_header, expected, seed):
    lease = TurnLease.model_validate(protocol_fixture()["lease"])
    lease.decision_seed = seed
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(503, json={"detail": "Temporary model interruption"})
        headers = {"X-NPCSIM-Usage": usage_header} if usage_header else {}
        return httpx.Response(200, headers=headers, json={
            "lease_id": lease.lease_id, "run_id": lease.run_id, "world_id": lease.world_id,
            "actor_id": lease.actor_id, "status": "completed", "decision": protocol_fixture()["decision"]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(handler), **kwargs))

    executor = ExternalAgentExecutor(ExternalAgentConfig())
    result = await executor.choose_lease(lease)

    assert result.status == "completed"
    excluded = {"scenario_id", *({"decision_seed"} if seed is None else set())}
    assert calls == [lease.model_dump(mode="json", exclude=excluded)] * 2
    assert executor.usage == expected
    assert [attempt["status"] for attempt in executor.transport_attempts] == ["failed", "completed"]
    assert executor.transport_attempts[0]["http_status"] == 503


@pytest.mark.asyncio
async def test_old_independent_service_rejects_seed_explicitly(monkeypatch):
    lease = TurnLease.model_validate({**protocol_fixture()["lease"], "decision_seed": 42})
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(422)), **kwargs))

    with pytest.raises(ValueError, match="upgrade the service for decision-seed support"):
        await ExternalAgentExecutor(ExternalAgentConfig()).choose_lease(lease)


def test_scenario_scoped_service_refuses_another_scenario_before_inference():
    lease = {**protocol_fixture()["lease"], "scenario_id": "other-scenario"}
    app = create_app(actor_id=lease["actor_id"], proxy_config=ExternalAgentConfig().llm,
                     scenario_id="zork")
    client = TestClient(app)
    response = client.post(f"/leases/{lease['lease_id']}/execute", json=lease)
    assert response.status_code == 200
    assert response.json()["error"]["code"] == "scenario_mismatch"
    assert app.state.checkpoint is None


@pytest.mark.asyncio
@pytest.mark.parametrize("retryable", [False, True])
async def test_seeded_provider_rejection_is_not_reported_as_empty_output(configuration, retryable):
    from npc_sim.controller import Controller
    from test_controller import TestProxy

    data, config = configuration
    config.external_agents = {"npc-001": ExternalAgentConfig(llm={"decision_model": "local-model"})}
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])

    class RejectingExecutor:
        async def choose_lease(self, lease):
            return TurnLeaseResult(
                lease_id=lease.lease_id, run_id=lease.run_id, world_id=lease.world_id,
                actor_id=lease.actor_id, status="failed", error=NpcServiceError(
                    code="model_unavailable", message="Provider rejected seed", retryable=retryable))

    controller.agent_executor = lambda actor_id: RejectingExecutor()
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "escape-room", "decision_mode": "llm",
                                           "decision_seed": 42})
        await controller.command("step")
        assert controller.run["status"] == ("paused" if retryable else "error")
        expected = "NPC model unavailable" if retryable else "NPC model request was rejected"
        assert expected in controller.run["reason"]
        assert "Provider rejected seed" in controller.run["reason"]
        assert controller.run["actions"] == 0
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_single_external_agent_applies_decisions_and_persists_checkpoint_revision(
        configuration, monkeypatch):
    from unittest.mock import AsyncMock
    from npc_sim.controller import Controller
    from test_controller import TestProxy

    data, config = configuration
    config.world.scenario = "escape-room"
    config.external_agents = {
        "npc-001": ExternalAgentConfig(llm={"decision_model": "local-model"})
    }
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    revisions = []
    actions = iter([("open", {"target": "box"}), ("take", {"target": "key"})])
    acknowledge = AsyncMock()
    monkeypatch.setattr(ExternalAgentExecutor, "acknowledge", acknowledge)

    class LocalExecutor:
        usage = {"total_tokens": 8}
        transport_attempts = [{"attempt": 1, "status": "failed", "http_status": 503},
                              {"attempt": 2, "status": "completed", "http_status": 200}]

        async def choose_lease(self, lease):
            revisions.append(lease.cognitive_revision)
            action_id, arguments = next(actions)
            return TurnLeaseResult(
                lease_id=lease.lease_id, run_id=lease.run_id, world_id=lease.world_id,
                actor_id=lease.actor_id, status="completed", model="local-model",
                model_calls=1,
                decision=Decision(
                    action_id=action_id, arguments=arguments,
                    justification="Find and collect the key.",
                    expected_outcome="Make progress toward leaving the room."),
                checkpoint=CognitiveCheckpoint(
                    run_id=lease.run_id, world_id=lease.world_id,
                    actor_id=lease.actor_id, session_id=lease.session_id,
                    revision=lease.cognitive_revision + 1,
                    predecessor_revision=lease.cognitive_revision,
                    observation_revision=lease.observation_revision,
                    memory=lease.memory, goal=lease.goal),
            )

    controller.agent_executor = lambda actor_id: LocalExecutor()
    await controller.start_worker()
    try:
        await controller.command("start", {"decision_mode": "llm"})
        await controller.command("step")
        await controller.command("step")
        assert controller.run["actions"] == 2
        assert controller.run["status"] == "paused"
        assert revisions == [0, 1]
        assert controller.run["cognitive_revision"] == 2
        assert controller.agents == {}
        assert controller.run["model_call_breakdown"]["decision"]["reported_usage"] == {"total_tokens": 16}
        transports = [event["payload"] for event in controller.events.events
                      if event["kind"] == "agent_lease_transport"]
        assert len(transports) == 2 and all(event["retries"] == 1 for event in transports)
        saved = read_json(controller.events.directory / "run.json")
        assert saved["cognitive_revision"] == 2
        assert acknowledge.await_count == 2
        assert not [event for event in controller.events.events
                    if event["kind"] == "validation" and not event["payload"]["valid"]]
    finally:
        await controller.shutdown()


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
