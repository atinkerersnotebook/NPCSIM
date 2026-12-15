import json

import httpx
import pytest
from jsonschema import Draft7Validator, ValidationError as SchemaValidationError
from pydantic import ValidationError

from npc_sim.models import ProxyConfig
from npc_sim.prompt_context import authoritative_world_state_summary, public_proxy_messages
from npc_sim.proxy import EmptyModelResponse, Proxy


def test_proxy_defaults_to_current_memory_without_historical_tiers():
    proxy = Proxy(ProxyConfig())
    messages = proxy.context({"objective": "Continue"}, {"self": {"actor_id": "thief"}}, {
        "recent": [{"action_id": "look"}, {"action_id": "take"}, {"action_id": "say"}],
        "known_entities": {"prism": {"location": "entrance"}},
        "enduring_facts": ["The gallery lock was closed."],
    })
    payload = json.loads(messages[1]["content"])
    assert payload["memory"]["memory_scope"] == "current"
    assert [item["action_id"] for item in payload["memory"]["recent"]] == ["take", "say"]
    assert "known_entities" not in payload["memory"]
    assert "enduring_facts" not in payload["memory"]
    assert proxy.context_diagnostics["memory_tier"] is None


@pytest.mark.asyncio
async def test_dependency_planner_uses_private_observed_memory_and_bounded_structured_response(monkeypatch):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        assert body["model"] == "planner-9b"
        assert body["max_tokens"] == 2048
        assert request.extensions["timeout"]["read"] == 10
        assert body["response_format"]["json_schema"]["name"] == "npcsim_dependency_plan"
        schema = body["response_format"]["json_schema"]["schema"]
        validator = Draft7Validator(schema)
        validator.check_schema(schema)
        future = {"action_id": "newly_unlocked_action", "arguments": {"target": "future-output"},
                  "expected_outcome": "Use the output after discovery."}
        valid = {"milestone": "Make the tool", "steps": [{
            "action_id": "lash", "arguments": {"target": "billet"}, "expected_outcome": "Tool made."}]}
        validator.validate(valid)
        validator.validate({**valid, "steps": [*valid["steps"], future]})
        with pytest.raises(SchemaValidationError):
            validator.validate({**valid, "steps": [future]})
        with pytest.raises(SchemaValidationError):
            validator.validate({**valid, "steps": [{
                **valid["steps"][0], "arguments": {"target": "unseen-billet"}}]})
        validator.validate({**valid, "steps": [{
            "action_id": "go", "arguments": {"target": "open-door"}, "expected_outcome": "Cross the door."}]})
        with pytest.raises(SchemaValidationError):
            validator.validate({**valid, "steps": [{
                "action_id": "go", "arguments": {"target": "closed-door"}, "expected_outcome": "Cross the door."}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "milestone": "Make the tool", "steps": [{
                "action_id": "lash", "arguments": {"target": "billet"},
                "expected_outcome": "The mallet becomes visible.",
            }],
        })}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig(reasoning_model="planner-9b", timeout_seconds=300), max_tokens=2048)
    memory = {"known_entities": {"notebook": {"text": "Lash wood with cord."}},
              "objective_brief": {"action_id": "search"},
              "scenario_details": {"public": "A workshop.", "private": "Private test marker."},
              "unrelated_private_state": {"other_actor": "secret"}}
    actions = [{"id": "lash", "availability": "available", "arguments_schema": {
        "type": "object", "properties": {"target": {"type": "string", "enum": ["billet"]}},
        "required": ["target"], "additionalProperties": False}},
        {"id": "go", "availability": "available", "target_requirements": {"closed-door": "Open it first."},
         "arguments_schema": {"type": "object", "properties": {
             "target": {"type": "string", "enum": ["open-door", "closed-door"]}},
             "required": ["target"], "additionalProperties": False}}]
    messages = proxy.dependency_context({"type": "secret", "revealed": False}, {
        "self": {"actor_id": "npc-001"}, "actions": actions,
    }, memory)
    payload = json.loads(messages[1]["content"])
    assert payload["memory"]["known_entities"]["notebook"]["text"] == "Lash wood with cord."
    assert "objective_brief" not in payload["memory"]
    assert "unrelated_private_state" not in payload["memory"]
    assert "type" not in payload["goal"]
    assert payload["memory"]["scenario_details"]["private"] == "Private test marker."
    assert "Private test marker." not in json.dumps(public_proxy_messages(messages))
    plan, _ = await proxy.dependency_plan("planner-9b", messages, "plan-1", 10, actions=actions)
    assert plan.steps[0].action_id == "lash"
    assert len(seen) == 1


def test_world_state_summary_omits_decision_schemas_and_large_village_metadata():
    observation = {
        "observation_revision": "obs-1",
        "self": {"actor_id": "smith"},
        "location": {"id": "forge", "name": "Forge"},
        "narrative": "The forge is open for work.",
        "actions": [{"id": "village_work", "arguments_schema": {"large": "x" * 30000}}],
        "visible_entities": [{
            "id": "anvil", "name": "Anvil", "kind": "fixture",
            "description": "d" * 1000, "private_debug": "omit",
        }],
        "village": {
            "minute": 540, "stocks": {"iron": 3}, "policy": "p" * 30000,
            "social": {"relationships": "s" * 30000}, "maintenance": {"status": "due"},
        },
    }

    messages = Proxy(ProxyConfig()).world_state_context(observation=observation)
    payload = json.loads(messages[1]["content"])["observation"]

    assert "actions" not in payload
    assert "policy" not in payload["village"]
    assert "social" not in payload["village"]
    assert payload["village"]["maintenance"] == {"status": "due"}
    assert payload["visible_entities"][0]["name"] == "Anvil"
    assert "private_debug" not in payload["visible_entities"][0]
    assert len(payload["visible_entities"][0]["description"]) <= 312
    assert len(messages[1]["content"]) < 5000
    assert observation["actions"][0]["arguments_schema"]["large"] == "x" * 30000


def test_world_state_summary_uses_authoritative_global_snapshot_when_supplied():
    messages = Proxy(ProxyConfig()).world_state_context(
        observation={"self": {"actor_id": "elsie", "location_id": "tavern"}},
        world_state={
            "world_id": "world-1", "scenario_id": "millhaven", "revision": 7,
            "entities": {"mill-drive": {"name": "Mill drive", "health": 100,
                                         "description": "A working drive."}},
            "actors": {"mara": {"location_id": "watermill", "inventory": []},
                       "elsie": {"location_id": "tavern", "inventory": []}},
            "village": {"minute": 545, "breakdown": False, "stocks": {"watermill": {"flour": 24}}},
        })
    payload = json.loads(messages[1]["content"])

    assert "observation" not in payload
    assert payload["world"]["village"]["minute"] == 545
    assert payload["world"]["entities"]["mill-drive"]["health"] == 100
    assert payload["world"]["actors"]["mara"]["location_id"] == "watermill"


def test_authoritative_world_state_summary_is_npc_agnostic():
    summary = authoritative_world_state_summary({
        "entities": {"forge": {"name": "Forge"}, "tavern": {"name": "Tavern"}},
        "actors": {"torvin": {"location_id": "forge"}, "elsie": {"location_id": "tavern"}},
        "village": {"minute": 545, "breakdown": False, "repaired": False, "tasks": {"t1": {}}},
    })

    assert summary.startswith("Day 1 09:05: 2 actors.")
    assert "Forge: torvin" in summary
    assert "Tavern: elsie" in summary
    assert "mill operational" in summary
    assert "1 active task(s)" in summary


@pytest.mark.asyncio
async def test_openai_proxy_contract_and_no_auth(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "local-model"}]})
        body = json.loads(request.content)
        assert body["model"] == "local-model"
        assert body["stream"] is False
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["name"] == "npcsim_decision"
        assert body["response_format"]["json_schema"]["strict"] is True
        decision_schema = body["response_format"]["json_schema"]["schema"]
        assert decision_schema["properties"]["plan"]["items"] == {"type": "string"}
        return httpx.Response(200, json={
            "model": "local-model", "usage": {"total_tokens": 10},
            "choices": [{"message": {"content": json.dumps({
                "action_id": "look", "arguments": {}, "justification": "Observe my surroundings.",
                "expected_outcome": "Discover relevant objects.", "subgoal": "Explore", "plan": []})}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig())
    assert await proxy.models() == ["local-model"]
    messages = proxy.context({"objective": "Leave the room."}, {"visible_entities": []}, {"recent": []})
    decision, metadata = await proxy.choose("local-model", messages, "run:cycle", 10)
    assert decision.action_id == "look"
    assert metadata["usage"]["total_tokens"] == 10
    assert metadata["compression"]["effective_mode"] == "normal"
    assert all(request.url.host == "127.0.0.1" and request.url.port == 9901 for request in seen)
    assert all("authorization" not in request.headers for request in seen)
    assert seen[-1].headers["x-request-id"] == "run:cycle"


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_seed", [True, False])
async def test_decision_seed_is_sent_only_to_a_supported_local_server(monkeypatch, supports_seed):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/props":
            return httpx.Response(200, json={
                "build_info": "llama.cpp", "default_generation_settings": {"params": {"seed": 4294967295}}
            } if supports_seed else {})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "action_id": "look", "arguments": {}, "justification": "Observe.",
            "expected_outcome": "Learn."})}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig())
    if supports_seed:
        await proxy.choose("local-model", [{"role": "user", "content": "{}"}], "seeded", 10, seed=42)
        assert json.loads(seen[-1].content)["seed"] == 42
        assert json.loads(seen[-1].content)["max_tokens"] == 512
    else:
        with pytest.raises(ValueError, match="seed support"):
            await proxy.choose("local-model", [{"role": "user", "content": "{}"}], "seeded", 10, seed=42)
        assert [request.url.path for request in seen] == ["/props"]


@pytest.mark.asyncio
async def test_models_normalizes_windows_url_separator(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "local-model"}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig(base_url=r"http://127.0.0.1:9901\v1"))

    assert await proxy.models() == ["local-model"]
    assert seen == ["http://127.0.0.1:9901/v1/models"]


@pytest.mark.asyncio
async def test_action_context_is_structured_text_generation(monkeypatch):
    seen = []
    original = httpx.AsyncClient

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={
            "model": "story-model",
            "usage": {"total_tokens": 8},
            "choices": [{"message": {"content": '{"description":"The verified result leaves a clear next lead."}'}}],
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig(model="story-model", action_context_mode="both"))
    messages = proxy.action_context_context(
        actor="otter", action={"action_id": "look", "arguments": {}},
        result={"request_id": "r1", "outcome": "APPLIED", "code": "OBSERVED",
                "explanation": "A key is visible.", "observation": {}},
        memory={"recent": []})
    context, metadata = await proxy.action_context("story-model", messages, "context", 5)
    assert context.description == "The verified result leaves a clear next lead."
    assert metadata["model"] == "story-model"
    assert seen[0]["response_format"]["json_schema"]["name"] == "npcsim_action_context"


@pytest.mark.asyncio
async def test_adjudication_context_preserves_authoritative_ruling(monkeypatch):
    seen = []
    original = httpx.AsyncClient

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "story-model",
            "choices": [{"message": {"content": '{"description":"The world **rejected** the action because the `tool` was absent."}'}}],
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig(model="story-model"))
    ruling = {"name": "Supervisor", "scope": "action", "verdict": "rejected",
              "reason": "The tool is not present.", "source": "world"}
    messages = proxy.adjudication_context_context(ruling=ruling)
    context, _ = await proxy.adjudication_context("story-model", messages, "ruling", 5)
    assert context.description == "The world rejected the action because the tool was absent."
    assert seen[0]["response_format"]["json_schema"]["name"] == "npcsim_adjudication_context"


@pytest.mark.asyncio
async def test_compressed_proxy_request_reports_prompt_savings(monkeypatch):
    original = httpx.AsyncClient
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "local-model", "usage": {
                "prompt_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 40},
            },
            "choices": [{"message": {"content": json.dumps({
                "action_id": "look", "arguments": {}, "justification": "Observe.",
                "expected_outcome": "Learn more.", "subgoal": "Explore", "plan": []})}}]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig(message_format="fact-shorthand", message_deduplicate=True))
    messages = proxy.context({"objective": "Collect debt"}, {"visible_entities": []}, {"facts": [{
        "type": "debt", "debtor": "Arin", "creditor": "Mara", "amount": 3,
        "currency": "silver", "source": "M-12",
    }]})
    _, metadata = await proxy.choose("local-model", messages, "run:compressed", 5)
    assert seen[0]["messages"][1]["content"].startswith('{"compression"')
    assert metadata["compression"]["effective_mode"] == "fact-shorthand"
    assert metadata["compression"]["options"] == {
        "deduplicate": True, "relevant_memory": False,
        "aggregate_events": False, "perception_delta": False,
    }
    assert metadata["compression"]["facts_encoded"] == 1
    assert metadata["compression"]["cache_read_tokens"] == 40
    assert metadata["compression"]["uncached_prompt_tokens"] == 80
    assert metadata["compression"]["cache_hit_ratio"] == pytest.approx(1 / 3)
    assert metadata["compression"]["cache_status"] == "reported"


@pytest.mark.asyncio
async def test_malformed_model_output_is_not_a_decision(monkeypatch):
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, json={"choices": [{"message": {"content": '{"action_id": "invented"}'}}]}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(**kwargs, transport=transport))
    with pytest.raises(ValidationError):
        await Proxy(ProxyConfig()).choose("local-model", [], "request", 5)


@pytest.mark.asyncio
async def test_completion_review_uses_the_same_local_proxy_and_structured_reasons(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.host == "127.0.0.1" and request.url.port == 9901
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["x-request-id"] == "run:assessment"
        body = json.loads(request.content)
        assert body["model"] == "local-model" and body["stream"] is False
        assert "untrusted data" in body["messages"][0]["content"]
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["name"] == "npcsim_story_review"
        assert "literal label" in body["messages"][0]["content"]
        assert "final_verification.event_id" in body["messages"][0]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "verdict": "fail", "findings": [{"reason": "The sandwich remains on the worktop.",
                                          "evidence_ids": ["run:1"]}]})}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig())
    messages = proxy.completion_context({
        "objective": "Serve the sandwich on the plate.",
        "story": [{"id": "run:1", "text": "The sandwich remains on the worktop."}],
        "final_verification": {"result": {"status": "active"}, "event_id": "run:2"},
    })
    review, _ = await proxy.assess("local-model", messages, "run:assessment", 5)
    assert review.verdict == "fail"
    assert review.findings[0].evidence_ids == ["run:1"]
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_dungeon_master_review_constrains_citations_to_supplied_ids(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"]["name"] == "npcsim_dungeon_master_review"
        schema = body["response_format"]["json_schema"]["schema"]
        assert schema["$defs"]["Finding"]["properties"]["evidence_ids"]["items"]["enum"] == ["run:1", "run:2"]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "verdict": "continue", "findings": [{"reason": "Work remains possible.", "evidence_ids": ["run:1"]}]})}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler)))
    proxy = Proxy(ProxyConfig())
    messages = proxy.dungeon_master_context({
        "config": {}, "goal": {"objective": "Continue"}, "team": {},
        "evidence": [{"id": "run:1", "kind": "verification", "payload": {"status": "active"}},
                     {"id": "run:2", "kind": "action_result", "payload": {"outcome": "APPLIED"}}],
    })
    review, _ = await proxy.review_progress("local-model", messages, "run:dm", 5)
    assert review.findings[0].evidence_ids == ["run:1"]
    assert len(seen) == 1


def test_long_completion_story_keeps_start_recent_events_and_valid_evidence_ids():
    proxy = Proxy(ProxyConfig())
    story = [{"id": f"event:{index}", "text": "A confirmed result. " * 20}
             for index in range(5103)]
    payload = {"objective": "Complete the village day.", "story": story,
               "final_verification": {"event_id": "verification:1", "result": {"status": "active"}}}
    messages = proxy.completion_context(payload)
    supplied = json.loads(messages[1]["content"])
    assert len(messages[1]["content"]) < 50000
    assert supplied["story"][0]["id"] == "event:0"
    assert supplied["story"][-1]["id"] == "event:5102"
    assert len(supplied["story"]) == 80
    assert supplied["final_verification"] == payload["final_verification"]
    assert len(payload["story"]) == 5103


def test_many_short_completion_events_limit_story_and_citations_together():
    proxy = Proxy(ProxyConfig())
    story = [{"id": f"event:{index}", "text": "A verified step."} for index in range(177)]
    messages = proxy.completion_context({
        "objective": "Complete the objective.", "story": story,
        "final_verification": {"event_id": "verification:1", "result": {"status": "achieved"}}})
    supplied = json.loads(messages[-1]["content"])
    ids = proxy.message_diagnostics[id(messages)]["completion_evidence_ids"]

    assert len(supplied["story"]) == 80
    assert ids == [item["id"] for item in supplied["story"]] + ["verification:1"]
    assert ids[0] == "event:0" and ids[-2] == "event:176"
    assert len(story) == 177


@pytest.mark.asyncio
async def test_empty_completion_review_is_reported_explicitly(monkeypatch):
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, json={"choices": [{"message": {"content": ""}}]}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(**kwargs, transport=transport))
    with pytest.raises(EmptyModelResponse, match="empty completion review"):
        await Proxy(ProxyConfig()).assess("local-model", [], "request", 5)


def test_missing_token_environment_is_explicit(monkeypatch):
    monkeypatch.delenv("NPCSIM_TEST_TOKEN", raising=False)
    with pytest.raises(ValueError, match="Missing token environment"):
        Proxy(ProxyConfig(token_environment="NPCSIM_TEST_TOKEN")).headers()
