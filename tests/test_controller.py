import asyncio
import copy
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from npc_sim.controller import Controller
from npc_sim.models import AppConfig, Decision, DependencyPlan, DependencyStep, ExternalAgentConfig, ProxyConfig, Scenario, StallPlannerConfig
from npc_sim.storage import read_json, write_json
from npc_sim.assessment import Finding, StoryReview
from npc_sim.dungeon_master import DungeonMasterReview


ROOT = Path(__file__).resolve().parent.parent
SOLUTION = [
    ("look", {"target": "door"}),
    ("open", {"target": "box"}),
    ("take", {"target": "key"}),
    ("unlock", {"target": "door", "item": "key"}),
    ("open", {"target": "door"}),
    ("go", {"target": "door"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario_id", ["millhaven-generations", "millhaven-complete"])
async def test_generation_handoff_from_saved_midnight_is_explicit_and_reversible(configuration, scenario_id):
    data, config = configuration
    config.world.scenario = scenario_id
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": scenario_id})
        first = controller.status()["world"]
        assert first["village"]["legacy"]["handoff"] is None
        await controller.command("save_episode", {
            "run_id": controller.run["id"], "name": "Generation one checkpoint"})
        from npc_sim import episode_saves
        source = episode_saves.read_save(data, next((data / "saves").glob("*.json")).stem)
        source.world.village.minute = 1440
        source.world.village.legacy.last_day = 1
        from npc_sim.models import Entity
        from npc_sim.village_research_models import ResearchProject, ResearchProposal
        key = "discovery-inherited"
        proposal = ResearchProposal(title="Seasoned timber braces", description="Prepare real logs for durable braces.",
                                    skill="forestry", kind="material", inputs={"logs": 1}, duration=60)
        source.world.village.research.projects[key] = ResearchProject(
            owner="rowan", location="woods", proposal=proposal, product=key,
            required_minutes=240, required_successes=3, worked_minutes=240,
            attempts=4, successes=3, discovered_at=700)
        source.world.entities[key] = Entity(name=proposal.title, kind="discovery", location="woods",
                                            description=proposal.description,
                                            readable_text="Verified material: one log makes one brace.")
        from npc_sim.models import VillageDiaryEntry
        source.world.village.legacy.diaries["rowan"] = [VillageDiaryEntry(
            author="Rowan", written_at=1320,
            text="I learned to check the woodlot before promising logs to neighbours.",
            origin_world_id=source.world.world_id)]
        source.id = "a" * 32
        source.name = "Generation one midnight"
        episode_saves.write_save(data, source)
        save_id = source.id
        await controller.command("start", {"scenario_id": scenario_id,
                                           "generation_save_id": save_id})
        next_world = controller.status()["world"]
        assert next_world["village"]["legacy"]["lineage"]["rowan"] == ["Rowan"]
        assert next_world["village"]["legacy"]["handoff"]["save_id"] == save_id
        assert next_world["village"]["research"]["projects"][key]["proposal"]["title"] == proposal.title
        assert next_world["entities"][key]["readable_text"] == source.world.entities[key].readable_text
        assert controller.agents["rowan"]["observation"]["village"]["legacy"]["history_pending"] is True
        assert controller.agents["rowan"]["observation"]["village"]["legacy"]["diary"] == []
        assert controller.run["agent_profiles"]["rowan"]["name"] == "Rina Woodward"
        await controller.command("start", {"scenario_id": scenario_id})
        assert controller.status()["world"]["village"]["legacy"]["handoff"] is None
        assert not controller.status()["world"]["village"]["research"]["projects"]
        assert controller.agents["rowan"]["observation"]["village"]["legacy"]["diary"] == []
    finally:
        await controller.shutdown()


def assessment_response(messages):
    payload = json.loads(messages[1]["content"])
    passed = payload["final_verification"]["result"]["status"] == "achieved"
    return StoryReview(verdict="pass" if passed else "fail", findings=[
        Finding(reason="The objective is verified." if passed else "The attempt ended without fulfilling the objective.",
                evidence_ids=[payload["final_verification"]["event_id"]])])


class TestProxy:
    __test__ = False

    def __init__(self, real_proxy, actions):
        self.real_proxy = real_proxy
        self.actions = iter(actions)
        self.contexts = []
        self.completion_contexts = []
        self.dungeon_master_contexts = []

    def context(self, goal, observation, memory, repair=None, memory_tier="long"):
        messages = self.real_proxy.context(goal, observation, memory, repair, memory_tier)
        self.contexts.append(json.loads(messages[1]["content"]))
        return messages

    async def choose(self, model, messages, correlation_id, timeout):
        action, arguments = next(self.actions)
        return Decision(action_id=action, arguments=arguments,
                        justification="Test fixture decision.", expected_outcome="Test fixture effect."), {}

    def completion_context(self, payload):
        messages = self.real_proxy.completion_context(payload)
        self.completion_contexts.append(payload)
        return messages

    async def assess(self, model, messages, correlation_id, timeout):
        return assessment_response(messages), {}

    def dungeon_master_context(self, payload, repair=None):
        self.dungeon_master_contexts.append(payload)
        return self.real_proxy.dungeon_master_context(payload, repair)

    async def review_progress(self, model, messages, correlation_id, timeout):
        payload = json.loads(messages[1]["content"])
        return DungeonMasterReview(verdict="continue", findings=[
            Finding(reason="Continue based on the observed action.",
                    evidence_ids=[payload["evidence"][-1]["id"]])]), {}


@pytest.fixture
def configuration(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    config = AppConfig.model_validate(read_json(ROOT / "data" / "config.json"))
    config.proxy.model = "test-model"
    config.budgets.max_seconds = 60
    config.external_agents = {}
    return data, config


def stalled_dependency_history():
    return [{
        "action_id": "search", "arguments": {"target": "sail-loft"},
        "outcome": "NO_CHANGE", "code": "NOT_FOUND", "location_id": "sail-loft",
        "explanation": "No new concealed features.", "made_progress": False,
    } for _ in range(3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("collect_explicitly,capacity,continue_after_progress", [
    (False, None, True), (True, None, True), (False, 1, True), (False, None, False)])
async def test_stall_planner_executes_revalidated_recipe_and_survives_save(
        configuration, monkeypatch, collect_explicitly, capacity, continue_after_progress):
    data, config = configuration
    if capacity is not None:
        path = data / "scenarios" / "saltglass-passage.json"
        scenario = read_json(path)
        scenario["body"]["capacity"] = capacity
        write_json(path, scenario)
    config.stall_planner = StallPlannerConfig(
        llm=ProxyConfig(reasoning_model="planner-9b"), continue_after_progress=continue_after_progress)
    from npc_sim.proxy import Proxy
    plan = DependencyPlan(milestone="Make the mallet required by the signal float.", steps=[
        DependencyStep(action_id="open", arguments={"target": "supply-locker"}, expected_outcome="Supplies exposed."),
        DependencyStep(action_id="read", arguments={"target": "shipwright-notebook"}, expected_outcome="Recipe learned."),
        DependencyStep(action_id="take", arguments={"target": "marlinspike"}, expected_outcome="Spike carried."),
        DependencyStep(action_id="lash", arguments={
            "target": "hardwood-billet", "binding": "sail-cord", "item": "marlinspike"},
            expected_outcome="A rigging mallet is made."),
        DependencyStep(action_id="go", arguments={"target": "floor-hatch"},
                       expected_outcome="Leave with the tool without checking its location."),
    ])
    planning = AsyncMock(return_value=(plan, {}))
    monkeypatch.setattr(Proxy, "dependency_plan", planning)
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        assert not any(action["id"] == "take" for action in controller.observation["actions"])
        controller.memory["recent"] = stalled_dependency_history()
        controller.replan_count = 1
        await controller.command("step")
        assert controller.replan_count == 0
        saved = await controller.command("save_episode", {"run_id": controller.run["id"], "name": "Planner checkpoint"})
        await controller.command("load_episode", {
            "current_run_id": controller.run["id"], "save_id": saved["save"]["id"]})
        assert controller.memory["dependency_planner"]["calls"] == 1
        assert len(controller.memory["dependency_planner"]["steps"]) == 4
        for _ in range(3):
            await controller.command("step")
        assert controller.run["actions"] == 4
        assert planning.await_count == 1
        assert controller.proxy.contexts == []
        results = [event["payload"] for event in controller.events.events
                   if event["kind"] == "dependency_step_result"]
        assert len(results) == 4
        assert all(result["status"] == "advanced" and result["state_changed"] for result in results)
        assert results[-1]["code"] == "PREPARED"
        assert controller.memory["dependency_planner"]["follow_up"] is continue_after_progress
        changes = controller.memory["dependency_planner"]["verified_changes"]
        prepared = next(item for item in changes if item["code"] == "PREPARED")
        assert prepared["appeared"] == ["rigging-mallet"]
        assert set(prepared["disappeared"]) == {"hardwood-billet", "sail-cord"}
        assert controller.memory["known_entities"]["hardwood-billet"]["absent_after_preparation"]["action_id"] == "lash"
        interrupted = [e["payload"] for e in controller.events.events if e["kind"] == "dependency_plan_interrupted"]
        assert len(interrupted[-1]["remaining_steps"]) == 1
        assert controller.run["verification"]["status"] == "active"
        assert controller.run["model_call_breakdown"]["dependency_planning"]["completed"] == 1
        saved = await controller.command("save_episode", {
            "run_id": controller.run["id"], "name": "Prepared tool checkpoint"})
        await controller.command("load_episode", {
            "current_run_id": controller.run["id"], "save_id": saved["save"]["id"]})
        assert controller.memory["dependency_planner"]["verified_changes"][-1] == prepared
        assert controller.memory["known_entities"]["sail-cord"]["absent_after_preparation"]["action_id"] == "lash"
        if not continue_after_progress:
            controller.memory["dependency_planner"]["follow_up"] = True
            controller.proxy = TestProxy(controller.proxy.real_proxy, [("take", {"target": "rigging-mallet"})])
            await controller.command("step")
            assert planning.await_count == 1
            assert len(controller.proxy.contexts) == 1
            assert "rigging-mallet" in {item["id"] for item in controller.observation["self"]["inventory"]}
            return
        planning.return_value = (DependencyPlan(milestone="Collect the new tool", steps=[
            *([DependencyStep(action_id="take", arguments={"target": "rigging-mallet"},
                             expected_outcome="The new mallet is carried.")] if collect_explicitly else []),
            DependencyStep(action_id="open", arguments={"target": "floor-hatch"}, expected_outcome="Hatch open."),
            DependencyStep(action_id="go", arguments={"target": "floor-hatch"}, expected_outcome="Reach the cellar."),
            DependencyStep(action_id="hit", arguments={"target": "signal-float", "item": "rigging-mallet"},
                           expected_outcome="Float broken open."),
        ]), {})
        for _ in range(8):
            await controller.command("step")
            requests = [event["payload"] for event in controller.events.events if event["kind"] == "action_request"]
            if requests[-1]["action_id"] == "hit":
                break
        assert planning.await_count == 2
        context = json.loads(planning.await_args.args[1][-1]["content"])
        assert context["memory"]["dependency_planner"]["verified_changes"][-1] == prepared
        assert "rigging-mallet" in {item["id"] for item in controller.observation["self"]["inventory"]}
        results = [event["payload"] for event in controller.events.events
                   if event["kind"] == "dependency_step_result"]
        assert results[-1]["outcome"] == "APPLIED"
        assert results[-1]["status"] == "advanced"
        assert controller.observation["self"]["location_id"] == "tide-cellar"
        if not collect_explicitly:
            repairs = [event["payload"] for event in controller.events.events
                       if event["kind"] == "dependency_prerequisite"]
            assert any(item["action_id"] == "take" and item["arguments"]["target"] == "rigging-mallet"
                       for item in repairs)
        if capacity is not None:
            assert controller.memory["known_entities"]["marlinspike"]["location"] == "sail-loft"
            assert all(item["id"] != "marlinspike" for item in controller.observation["self"]["inventory"])
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("continue_after_progress", [True, False])
async def test_stall_planner_repairs_future_step_without_routine_backtracking(
        configuration, monkeypatch, continue_after_progress):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(
        llm=ProxyConfig(model="planner-9b"), continue_after_progress=continue_after_progress)
    from npc_sim.proxy import Proxy
    planning = AsyncMock(side_effect=[
        (DependencyPlan(milestone="Expose supplies", steps=[
            DependencyStep(action_id="open", arguments={"target": "supply-locker"}, expected_outcome="Open."),
            DependencyStep(action_id="take", arguments={"target": "invented-tool"}, expected_outcome="Carried."),
        ]), {}),
        (DependencyPlan(milestone="Collect the actual tool", steps=[
            DependencyStep(action_id="take", arguments={"target": "marlinspike"}, expected_outcome="Carried."),
        ]), {}),
    ])
    monkeypatch.setattr(Proxy, "dependency_plan", planning)
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        controller.memory["recent"] = stalled_dependency_history()
        await controller.command("step")
        await controller.command("step")
        assert planning.await_count == 2
        assert controller.proxy.contexts == []
        assert "marlinspike" in {item["id"] for item in controller.observation["self"]["inventory"]}
        repair_context = json.loads(planning.await_args.args[1][-1]["content"])
        assert repair_context["memory"]["dependency_planner"]["last_failure"]["step"]["arguments"] == {
            "target": "invented-tool"}
        assert controller.memory["dependency_planner"]["follow_up"] is continue_after_progress
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_stall_only_planner_hands_off_success_then_replans_after_new_stall(configuration, monkeypatch):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(
        llm=ProxyConfig(model="planner-9b"), continue_after_progress=False)
    from npc_sim.proxy import Proxy
    planning = AsyncMock(side_effect=[
        (DependencyPlan(milestone="Expose supplies", steps=[
            DependencyStep(action_id="open", arguments={"target": "supply-locker"}, expected_outcome="Open."),
        ]), {}),
        (DependencyPlan(milestone="Leave the loft", steps=[
            DependencyStep(action_id="go", arguments={"target": "floor-hatch"}, expected_outcome="Downstairs."),
        ]), {}),
    ])
    monkeypatch.setattr(Proxy, "dependency_plan", planning)
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("read", {"target": "shipwright-notebook"}), ("take", {"target": "marlinspike"}),
        ("open", {"target": "floor-hatch"})])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        controller.memory["recent"] = stalled_dependency_history()
        await controller.command("step")
        assert not controller.memory["dependency_planner"]["follow_up"]
        for _ in range(3):
            await controller.command("step")
        assert planning.await_count == 1
        assert len(controller.proxy.contexts) == 3
        controller.memory["recent"] = stalled_dependency_history()
        decision = await controller._dependency_decision()
        assert planning.await_count == 2
        assert decision.action_id == "go"
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("continue_after_progress", [True, False])
async def test_stall_planner_invalidates_no_change_instead_of_executing_tail(
        configuration, monkeypatch, continue_after_progress):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(
        llm=ProxyConfig(model="planner-9b"), continue_after_progress=continue_after_progress)
    from npc_sim.proxy import Proxy
    monkeypatch.setattr(Proxy, "dependency_plan", AsyncMock(return_value=(DependencyPlan(
        milestone="Expose supplies", steps=[
            DependencyStep(action_id="open", arguments={"target": "floor-hatch"}, expected_outcome="Open."),
            DependencyStep(action_id="open", arguments={"target": "floor-hatch"}, expected_outcome="Open again."),
            DependencyStep(action_id="take", arguments={"target": "marlinspike"}, expected_outcome="Carried."),
        ]), {})))
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [("open", {"target": "supply-locker"})])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        await controller.command("step")
        controller.memory["recent"] = stalled_dependency_history()
        await controller.command("step")
        await controller.command("step")
        assert controller.run["actions"] == 3
        assert controller.memory["dependency_planner"]["steps"] == []
        result = [e["payload"] for e in controller.events.events if e["kind"] == "dependency_step_result"][-1]
        assert result["status"] == "invalidated"
        assert result["outcome"] == "NO_CHANGE"
        assert not result["state_changed"]
        assert controller.memory["dependency_planner"]["follow_up"]
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_stall_planner_revalidates_future_target_before_dispatch(configuration, monkeypatch):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(llm=ProxyConfig(model="planner-9b"))
    from npc_sim.proxy import Proxy
    monkeypatch.setattr(Proxy, "dependency_plan", AsyncMock(return_value=(DependencyPlan(
        milestone="Expose supplies", steps=[
            DependencyStep(action_id="open", arguments={"target": "floor-hatch"}, expected_outcome="Open."),
            DependencyStep(action_id="take", arguments={"target": "invented-tool"}, expected_outcome="Carried."),
        ]), {})))
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("open", {"target": "supply-locker"}), ("read", {"target": "shipwright-notebook"})])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        await controller.command("step")
        controller.memory["recent"] = stalled_dependency_history()
        await controller.command("step")
        await controller.command("step")
        assert any(e["kind"] == "dependency_plan_invalidated" for e in controller.events.events)
        assert not any(e["kind"] == "action_request" and e["payload"]["arguments"].get("target") == "invented-tool"
                       for e in controller.events.events)
        assert len(controller.proxy.contexts) == 1
        assert Proxy.dependency_plan.await_count == 2
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_stall_planner_scope_and_rejected_plan_call_budget(configuration, monkeypatch):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(
        llm=ProxyConfig(model="planner-9b"), scenario_ids=["saltglass-passage"], max_calls=1)
    from npc_sim.proxy import Proxy
    planning = AsyncMock(return_value=(DependencyPlan(milestone="Invalid", steps=[
        DependencyStep(action_id="invented-action", arguments={}, expected_outcome="Impossible."),
    ]), {}))
    monkeypatch.setattr(Proxy, "dependency_plan", planning)
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        assert await controller._dependency_decision() is None
        planning.assert_not_awaited()
        controller.memory["recent"] = stalled_dependency_history()
        controller.run["config"]["stall_planner"]["scenario_ids"] = ["moonwake-treasures"]
        assert await controller._dependency_decision() is None
        planning.assert_not_awaited()
        controller.run["config"]["stall_planner"]["scenario_ids"] = ["saltglass-passage"]
        assert await controller._dependency_decision() is None
        controller.run["actions"] += 10
        assert await controller._dependency_decision() is None
        planning.assert_awaited_once()
        assert any(e["kind"] == "dependency_plan_rejected" for e in controller.events.events)
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_stall_planner_transport_failure_is_visible_and_never_dispatches(configuration, monkeypatch):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(llm=ProxyConfig(model="planner-9b"))
    from npc_sim.proxy import Proxy
    from npc_sim.controller import LLMUnavailable
    monkeypatch.setattr(Proxy, "dependency_plan", AsyncMock(side_effect=httpx.ConnectError(
        "Planner unavailable", request=httpx.Request("POST", "http://127.0.0.1:9212/v1/chat/completions"))))
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        controller.memory["recent"] = stalled_dependency_history()
        with pytest.raises(LLMUnavailable):
            await controller._dependency_decision()
        assert controller.run["actions"] == 0
        assert controller.run["model_call_breakdown"]["dependency_planning"]["failed"] == 1
        assert not any(e["kind"] == "action_request" for e in controller.events.events)
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_verified_skill_runs_before_reasoning_planner(configuration, monkeypatch):
    data, config = configuration
    config.stall_planner = StallPlannerConfig(llm=ProxyConfig(reasoning_model="planner-9b"))
    from npc_sim import skill_memory
    from npc_sim.proxy import Proxy
    skill = skill_memory.LearnedSkill(
        id="open-chart", scenario_id="saltglass-passage", scenario_hash="version",
        goal_type="entity_prepared", milestone="Expose the supply locker",
        trigger_actions=["open"], source_run_id="a" * 32,
        steps=[DependencyStep(
            action_id="open", arguments={"target": "supply-locker"},
            expected_outcome="Supplies exposed.",
        )],
    )
    monkeypatch.setattr(skill_memory, "matching", lambda *args, **kwargs: [skill])
    planning = AsyncMock()
    monkeypatch.setattr(Proxy, "dependency_plan", planning)
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        controller.memory["recent"] = stalled_dependency_history()

        decision = await controller._dependency_decision()

        assert decision is not None
        assert decision.action_id == "open"
        assert controller.memory["dependency_planner"]["active_skill_id"] == skill.id
        planning.assert_not_awaited()
        assert any(event["kind"] == "learned_skill_applied" for event in controller.events.events)
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_external_npc_receives_verified_skill_instead_of_controller_dispatch(configuration, monkeypatch):
    data, config = configuration
    config.external_agents = {"npc-001": ExternalAgentConfig()}
    config.stall_planner = StallPlannerConfig(llm=ProxyConfig(reasoning_model="planner-9b"))
    from npc_sim import skill_memory
    skill = skill_memory.LearnedSkill(
        id="open-supply", scenario_id="saltglass-passage", scenario_hash="version",
        goal_type="entity_prepared", milestone="Expose the supply locker",
        trigger_actions=["open"], source_run_id="a" * 32,
        steps=[DependencyStep(
            action_id="open", arguments={"target": "supply-locker"},
            expected_outcome="Supplies exposed.",
        )],
    )
    monkeypatch.setattr(skill_memory, "matching", lambda *args, **kwargs: [skill])
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        controller.memory["recent"] = stalled_dependency_history()

        decision = await controller._dependency_decision()

        assert decision is None
        assert any(event["kind"] == "learned_skill_offered_to_agent"
                   for event in controller.events.events)
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_completed_reasoning_plan_is_promoted_to_skill_memory(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        step = DependencyStep(
            action_id="open", arguments={"target": "supply-locker"},
            expected_outcome="Supplies exposed.",
        )
        controller.memory["dependency_planner"] = {
            "milestone": "Expose the supplies",
            "steps": [step.model_dump(mode="json")],
            "skill_steps": [step.model_dump(mode="json")],
            "skill_trigger_actions": ["look", "open", "search"],
        }

        controller._dependency_result(
            {"request_id": "verified", "action_id": "open",
             "arguments": {"target": "supply-locker"}},
            {"request_id": "verified", "outcome": "APPLIED", "code": "APPLIED",
             "explanation": "The supply locker opens."},
            "different-before-fingerprint",
        )

        memory = json.loads(
            (data / "skill-memory" / "saltglass-passage.json").read_text(encoding="utf-8"))
        assert len(memory["skills"]) == 1
        assert memory["skills"][0]["status"] == "verified"
        assert memory["skills"][0]["steps"][0]["action_id"] == "open"
        assert any(event["kind"] == "learned_skill_verified"
                   for event in controller.events.events)
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_decision_seed_is_recorded_and_survives_episode_save(configuration):
    data, config = configuration
    config.proxy = ProxyConfig(model="test-model")
    controller = Controller(ROOT, data, config)

    class SeededProxy(TestProxy):
        async def choose(self, model, messages, correlation_id, timeout, *, seed):
            assert seed == 42
            return await super().choose(model, messages, correlation_id, timeout)

    controller.proxy = SeededProxy(controller.proxy, [
        ("read", {"target": "visitor-ledger"}), ("look", {"target": "hall-arch"})])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "zork", "decision_mode": "llm", "decision_seed": 42})
        await controller.command("step")
        decisions = [event for event in controller.events.events if event["kind"] == "decision"]
        assert decisions[-1]["payload"]["decision_seed"] == 42
        assert read_json(controller.events.directory / "run.json")["decision_seed"] == 42
        saved = await controller.command("save_episode", {"run_id": controller.run["id"], "name": "seed test"})
        await controller.command("load_episode", {
            "current_run_id": controller.run["id"], "save_id": saved["save"]["id"]})
        assert controller.run["decision_seed"] == 42
        await controller.command("step")
        assert controller.run["actions"] == 2
    finally:
        await controller.shutdown(preserve_paused=True)


def test_deterministic_village_candidate_bypasses_model_and_preserves_strict_schema(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "a" * 32, "actions": 0, "actor_id": "villager", "session_id": "session"}
    controller.observation = {
        "observation_revision": "obs-1",
        "village": {"minute": 500, "day_policy": {"typed_execution": True},
                    "fallback": {"context_revision": "known-state", "eligible_candidates": [{
                        "task_id": "return:workplace", "action_id": "go",
                        "arguments": {"target": "door"}, "reason": "Use the known route."}]}},
        "actions": [{"id": "go", "availability": "available", "arguments_schema": {
            "type": "object", "properties": {"target": {"type": "string", "enum": ["door"]}},
            "required": ["target"], "additionalProperties": False}}],
    }
    controller.events = None

    decision = controller._skill_prerequisite_decision(supplies_only=True)

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "door"}
    assert controller.memory["active_typed_step"]["action_id"] == "go"


def test_objective_priority_recovers_blocking_need_before_exit_work(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("j" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "forgotten-workshop.json"))

    controller.run = {
        "id": "j" * 32, "actor_id": "npc-001", "session_id": "session", "cycles": 1,
        "exit_location": "garden", "goal": {"type": "actor_at_exit_location", "revealed": True},
    }
    controller.observation = {
        "self": {"actor_id": "npc-001", "location_id": "workshop", "inventory": [],
                 "needs": [{"id": "food", "enabled": True, "level": 90,
                            "effects": ["Movement is blocked until this need is recovered."]}]},
        "visible_entities": [
            {"id": "lunch-tin", "kind": "container", "open": False},
            {"id": "mallet", "kind": "item", "open": None},
            {"id": "workshop-door", "kind": "door", "open": False},
        ],
        "actions": [{"id": "open", "availability": "unknown", "targets": [
            "lunch-tin", "workshop-door"], "arguments_schema": {
                "type": "object", "properties": {"target": {"type": "string", "enum": [
                    "lunch-tin", "workshop-door"]}}, "required": ["target"],
                "additionalProperties": False}},
                    {"id": "go", "availability": "blocked", "targets": ["workshop-door"],
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["workshop-door"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory
        events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    decision = controller._objective_priority_decision()

    assert decision.action_id == "open"
    assert decision.arguments == {"target": "lunch-tin"}
    brief = controller._objective_planning_brief()
    assert brief["mode"] == "objective_step"
    assert brief["action_id"] == "open"


def test_objective_priority_uses_food_already_carried(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("k" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "forgotten-workshop.json"))
    controller.run = {"id": "k" * 32, "actor_id": "npc-001", "session_id": "session", "cycles": 1,
                      "goal": {"type": "actor_at_exit_location", "revealed": True}}
    controller.observation = {
        "self": {"actor_id": "npc-001", "location_id": "workshop",
                 "inventory": [{"id": "bread", "inventory_units": 1}],
                 "needs": [{"id": "food", "enabled": True,
                            "effects": ["Movement is blocked until this need is recovered."]}]},
        "visible_entities": [{"id": "bread", "kind": "item", "food": True}],
        "actions": [{"id": "eat", "availability": "available", "targets": ["bread"],
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["bread"]}}, "required": ["target"],
                         "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory
        events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    decision = controller._objective_priority_decision()

    assert decision.action_id == "eat"
    assert decision.arguments == {"target": "bread"}


def test_deterministic_decision_breaks_repeated_speech_at_open_final_exit(configuration):
    data, config = configuration
    config.world.scenario = "decision-gauntlet"
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("a" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "decision-gauntlet.json"))
    controller.run = {
        "id": "a" * 32, "actions": 10, "actor_id": "benchmark-badger",
        "session_id": "session", "cycles": 0,
        "goal": {"type": "all_actors_at_exit_location"},
        "exit_location": "shelter",
    }
    controller.memory["recent"] = [
        {"action_id": "say", "arguments": {"message": "Please verify the relay."}},
        {"action_id": "say", "arguments": {"message": "The relay still needs verification."}},
    ]
    controller.observation = {
        "self": {"actor_id": "benchmark-badger", "location_id": "relay-yard"},
        "actions": [{"id": "go", "availability": "available", "targets": ["relay-gate"],
                     "arguments_schema": {
                         "type": "object", "properties": {"target": {
                             "type": "string", "enum": ["relay-gate"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    decision = controller._skill_prerequisite_decision(supplies_only=True)

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "relay-gate"}
    assert controller.memory["active_typed_step"]["step_id"] == "exit-after-speech:relay-gate"


def test_deterministic_skill_recovery_takes_exposed_prism_after_lock_is_completed(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("f" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "sealed-vault.json"))
    controller.run = {
        "id": "f" * 32, "actions": 5, "actor_id": "mage", "session_id": "session", "cycles": 6,
        "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {"cooperative_work": {
            "pick_gallery_lock": "thief", "dispel_ward": None,
            "disarm_trap": None, "activate_runes": None,
        }}},
    }
    controller.observation = {
        "self": {"actor_id": "mage", "location_id": "entrance", "inventory": [],
                 "body": {"capabilities": ["move", "manipulate", "arcane_magic"]}},
        "visible_entities": [{"id": "prism"}, {"id": "trap-kit"}],
        "skill_challenges": [{"id": "pick_gallery_lock", "completed_by": "thief"}],
        "visible_actors": [],
        "actions": [{"id": "take", "availability": "available", "targets": ["prism", "trap-kit"],
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["prism", "trap-kit"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    decision = controller._skill_prerequisite_decision()

    assert decision.action_id == "take"
    assert decision.arguments == {"target": "prism"}
    assert controller.memory["active_typed_step"]["step_id"] == "skill-prerequisite-take:dispel_ward:prism"


def test_deterministic_skill_recovery_returns_for_prism_before_door_loop(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("g" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "sealed-vault.json"))
    controller.run = {
        "id": "g" * 32, "actions": 14, "actor_id": "mage", "session_id": "session", "cycles": 15,
        "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {
            "cooperative_work": {"pick_gallery_lock": "thief", "dispel_ward": None,
                                 "disarm_trap": None, "activate_runes": None},
            "recoverable_requirements": [{"challenge_id": "dispel_ward", "missing_items": [{
                "item_id": "prism", "location_id": "entrance", "reachable_by": ["mage"]}]}],
        }},
    }
    controller.observation = {
        "self": {"actor_id": "mage", "location_id": "gallery", "inventory": [],
                 "body": {"capabilities": ["move", "manipulate", "arcane_magic"]}},
        "visible_entities": [{"id": "gallery-door"}, {"id": "ward-door"}, {"id": "ward-pedestal"}],
        "skill_challenges": [{"id": "dispel_ward", "completed_by": None}],
        "visible_actors": [{"actor_id": "thief", "capabilities": ["lockpicking", "trap_disarming"]}],
        "actions": [{"id": "go", "availability": "available", "targets": ["gallery-door", "ward-door"],
                     "target_requirements": {"gallery-door": None, "ward-door": "unfinished"},
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["gallery-door", "ward-door"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    decision = controller._skill_prerequisite_decision()

    assert decision.action_id == "go"
    assert decision.arguments == {"target": "gallery-door"}


def test_deterministic_planner_prioritizes_known_lock_prerequisite_over_voyage_exploration(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {
        "id": "t" * 32, "actions": 70, "actor_id": "npc-001",
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.observation = {"self": {"location_id": "reed-meadow", "inventory": []}}
    lock = Decision(
        action_id="go", arguments={"target": "meadow-path"},
        justification="Retrieve the remembered iron key.",
        expected_outcome="Reach the key.",
    )
    voyage = Decision(
        action_id="go", arguments={"target": "hut-door"},
        justification="Explore another route.",
        expected_outcome="Return to the hut.",
    )
    controller._investigation_decision = lambda: None
    controller._blocking_need_decision = lambda: None
    controller._repeat_speech_exit_decision = lambda: None
    controller._treasure_return_decision = lambda: None
    controller._lock_prerequisite_decision = lambda **kwargs: lock
    controller._voyage_objective_decision = lambda **kwargs: voyage
    controller._nonprogress_travel_decision = lambda: None
    controller._objective_priority_decision = lambda **kwargs: None

    decision = controller._deterministic_decision()

    assert decision is lock


def test_objective_brief_routes_thief_toward_vault_trap(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("h" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "sealed-vault.json"))
    controller.run = {
        "id": "h" * 32, "actor_id": "thief", "session_id": "session", "cycles": 10,
        "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {"cooperative_work": {
            "pick_gallery_lock": "thief", "dispel_ward": "mage",
            "disarm_trap": None, "activate_runes": None,
        }}},
    }
    controller.observation = {
        "self": {"actor_id": "thief", "location_id": "entrance", "inventory": [
            {"id": "lockpicks"}, {"id": "trap-kit"}],
                 "body": {"capabilities": ["move", "manipulate", "lockpicking", "trap_disarming"]}},
        "visible_entities": [{"id": "gallery-door"}], "visible_actors": [],
        "skill_challenges": [{"id": "pick_gallery_lock", "completed_by": "thief"}],
        "actions": [{"id": "go", "availability": "available", "targets": ["gallery-door"],
                     "target_requirements": {"gallery-door": None},
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["gallery-door"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    brief = controller._objective_planning_brief()

    assert brief["action_id"] == "go"
    assert brief["arguments"] == {"target": "gallery-door"}
    assert "disarm_trap" in brief["focus"]


def test_objective_brief_routes_toward_exit_after_all_cooperative_work(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("i" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "sealed-vault.json"))
    controller.run = {
        "id": "i" * 32, "actor_id": "mage", "session_id": "session", "cycles": 24,
        "exit_location": "courtyard", "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {"cooperative_work": {
            "pick_gallery_lock": "thief", "dispel_ward": "mage",
            "disarm_trap": "thief", "activate_runes": "mage",
        }}},
    }
    controller.observation = {
        "self": {"actor_id": "mage", "location_id": "gallery", "inventory": [{"id": "prism"}],
                 "body": {"capabilities": ["move", "manipulate", "arcane_magic"]}},
        "visible_entities": [{"id": "gallery-door"}, {"id": "ward-door"}], "visible_actors": [],
        "skill_challenges": [],
        "actions": [{"id": "go", "availability": "available", "targets": ["gallery-door", "ward-door"],
                     "target_requirements": {"gallery-door": None, "ward-door": None},
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["gallery-door", "ward-door"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()

    brief = controller._objective_planning_brief()

    assert brief["mode"] == "exit_route"
    assert brief["action_id"] == "go"
    assert brief["arguments"] == {"target": "ward-door"}

    decision = controller._deterministic_decision()

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "ward-door"}


@pytest.mark.parametrize("location,inventory,actions,expected", [
    ("entry-hall", ["sun-medallion", "moss-seal"], ["drop"], ("drop", {"moss-seal", "sun-medallion"})),
    ("crossed-gallery", ["sun-medallion", "moss-seal"], ["go"], ("go", "hall-arch")),
])
def test_treasure_policy_returns_carried_relics(configuration, location, inventory, actions, expected):
    data, config = configuration
    config.world.scenario = "zork"
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("b" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "zork.json"))
    controller.run = {
        "id": "b" * 32, "actions": 10, "actor_id": "npc", "session_id": "session",
        "cycles": 0, "goal": {"type": "treasures_returned"},
    }
    controller.observation = {
        "self": {"actor_id": "npc", "location_id": location,
                 "inventory": [{"id": item, "inventory_units": 1} for item in inventory]},
        "visible_entities": [{"id": "hall-arch", "kind": "door", "open": True,
                              "leads_to": "entry-hall"}],
        "actions": [{"id": "drop", "availability": "available", "targets": inventory,
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": inventory}},
                         "required": ["target"], "additionalProperties": False}},
                    {"id": "go", "availability": "available", "targets": ["hall-arch"],
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["hall-arch"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()
    decision = controller._deterministic_decision()
    if isinstance(expected[1], set):
        assert decision.action_id == expected[0]
        assert decision.arguments["target"] in expected[1]
    else:
        assert (decision.action_id, decision.arguments["target"]) == expected


def test_treasure_policy_drops_nonobjective_item_before_repeat_search(configuration):
    data, config = configuration
    config.world.scenario = "zork"
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("c" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "zork.json"))
    controller.run = {
        "id": "c" * 32, "actions": 10, "actor_id": "npc", "session_id": "session",
        "cycles": 0, "goal": {"type": "treasures_returned"},
    }
    controller.observation = {
        "self": {"actor_id": "npc", "location_id": "root-cellar", "inventory": [
            {"id": "tarnished-lantern", "inventory_units": 1},
            {"id": "sun-medallion", "inventory_units": 1},
        ]},
        "visible_entities": [
            {"id": "moss-seal", "takable": True, "location": "root-cellar", "inventory_units": 1}],
        "actions": [
            {"id": "take", "availability": "blocked", "targets": [], "arguments_schema": {
                "type": "object", "properties": {"target": {"type": "string", "enum": ["moss-seal"]}},
                "required": ["target"], "additionalProperties": False}},
            {"id": "drop", "availability": "available", "targets": ["tarnished-lantern", "sun-medallion"],
             "arguments_schema": {"type": "object", "properties": {"target": {
                 "type": "string", "enum": ["tarnished-lantern", "sun-medallion"]}},
                 "required": ["target"], "additionalProperties": False}},
        ],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()
    decision = controller._deterministic_decision()
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "tarnished-lantern"}


def test_repeated_no_change_inspection_forces_available_travel(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {
        "id": "d" * 32, "actions": 10, "actor_id": "npc", "session_id": "session",
        "cycles": 0, "goal": {"type": "actor_at_exit_location"},
    }
    controller.memory["recent"] = [
        {"action_id": "look", "arguments": {}, "outcome": "NO_CHANGE", "location_id": "flood-wing"},
        {"action_id": "search", "arguments": {"target": "flood-wing"},
         "outcome": "NO_CHANGE", "location_id": "flood-wing"},
    ]
    controller.observation = {
        "self": {"actor_id": "npc", "location_id": "flood-wing", "visited_locations": ["flood-wing"],
                 "body": {"capabilities": ["swim"]}},
        "visible_entities": [
            {"id": "inspection-channel", "destination": "submerged-control-room", "kind": "door",
             "traversal_capabilities": ["swim"]},
            {"id": "flood-path", "destination": "relay-yard", "kind": "door"}],
        "actions": [{"id": "go", "availability": "available",
                     "targets": ["flood-path", "inspection-channel"],
                     "arguments_schema": {"type": "object", "properties": {"target": {
                         "type": "string", "enum": ["flood-path", "inspection-channel"]}},
                         "required": ["target"], "additionalProperties": False}}],
    }
    controller.events = None

    decision = controller._deterministic_decision()

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments["target"] == "inspection-channel"
    assert controller._repeats_confirmed_no_change(Decision(
        action_id="search", arguments={"target": "flood-wing"},
        justification="test", expected_outcome="test"))


def test_loop_recovery_replaces_repeated_action_nonfatally(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {
        "id": "e" * 32, "actions": 10, "actor_id": "npc", "session_id": "session",
        "cycles": 0, "goal": {"type": "actor_at_exit_location"},
    }
    controller.memory["recent"] = [
        {"action_id": "look", "arguments": {"target": "power-frame"},
         "outcome": "NO_CHANGE", "location_id": "relay-yard"},
    ]
    controller.observation = {
        "self": {"actor_id": "npc", "location_id": "relay-yard", "visited_locations": ["relay-yard"],
                 "body": {"capabilities": []}},
        "visible_entities": [{"id": "archive-path", "destination": "evidence-hub", "kind": "door"}],
        "actions": [
            {"id": "look", "availability": "available", "targets": ["power-frame"],
             "arguments_schema": {"type": "object", "properties": {"target": {
                 "type": "string", "enum": ["power-frame"]}},
                 "additionalProperties": False}},
            {"id": "go", "availability": "available", "targets": ["archive-path"],
             "target_requirements": {"archive-path": None},
             "arguments_schema": {"type": "object", "properties": {"target": {
                 "type": "string", "enum": ["archive-path"]}},
                 "required": ["target"], "additionalProperties": False}},
        ],
    }

    rejected = Decision(action_id="look", arguments={"target": "power-frame"},
                        justification="test", expected_outcome="test")
    replacement = controller._loop_recovery_decision(rejected)

    assert replacement is not None
    assert replacement.action_id == "go"
    assert replacement.arguments == {"target": "archive-path"}


def test_loop_recovery_uses_an_alternative_enum_argument(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("t" * 32)
    run_directory.mkdir(parents=True)
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "tic-tac-toe.json"))
    controller.run = {
        "id": "t" * 32, "actions": 6, "actor_id": "atlas", "session_id": "session",
        "cycles": 3, "goal": {"type": "tic_tac_toe_completed"},
    }
    controller.memory["recent"] = [
        {"action_id": "place_mark", "arguments": {"cell": 1},
         "outcome": "NO_CHANGE", "location_id": "table"},
    ]
    controller.observation = {
        "self": {"actor_id": "atlas", "location_id": "table", "body": {"capabilities": []}},
        "actions": [{
            "id": "place_mark", "availability": "available",
            "arguments_schema": {
                "type": "object", "properties": {
                    "cell": {"type": "integer", "minimum": 1, "maximum": 9}},
                "required": ["cell"], "additionalProperties": False,
            },
        }],
        "tic_tac_toe": {"available_cells": [1, 3, 4]},
    }

    class EventStub:
        events = []
        directory = run_directory

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()
    rejected = Decision(action_id="place_mark", arguments={"cell": 1},
                        justification="test", expected_outcome="test")

    replacement = controller._loop_recovery_decision(rejected)

    assert replacement is not None
    assert replacement.action_id == "place_mark"
    assert replacement.arguments == {"cell": 3}
    authoritative = controller._authoritative_game_decision(Decision(
        action_id="play_tic_tac_toe", arguments={"cell": 1},
        justification="test", expected_outcome="test",
    ))
    assert authoritative is None
    controller.observation["actions"][0]["id"] = "play_tic_tac_toe"
    authoritative = controller._authoritative_game_decision(Decision(
        action_id="play_tic_tac_toe", arguments={"cell": 2},
        justification="test", expected_outcome="test",
    ))
    assert authoritative is not None
    assert authoritative.arguments == {"cell": 1}


def test_complete_supply_order_normalizes_planning_verb(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.observation = {"actions": [
        {"id": "village_plan_supplies"}, {"id": "village_propose_order"}
    ]}
    malformed = Decision(
        action_id="village_plan_supplies",
        arguments={"supplier": "elsie", "product": "bread", "quantity": 6,
                   "deadline": 1100, "required_fresh_until": 1100},
        justification="Place the complete bread order.", expected_outcome="Supplier receives a request.")

    normalized, changed = controller._normalize_decision(malformed)

    assert changed is True
    assert normalized.action_id == "village_propose_order"
    assert normalized.arguments == malformed.arguments


@pytest.fixture
def study_recovery(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("f" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(ROOT / "data" / "scenarios" / "zork.json"))
    controller.run = {
        "id": "f" * 32, "actions": 10, "actor_id": "npc", "session_id": "session",
        "cycles": 0, "goal": {"type": "treasures_returned"},
    }
    controller.memory["recent"] = [{
        "action_id": "look", "arguments": {"target": "lens-drawer"},
        "outcome": "NO_CHANGE", "location_id": "quiet-study",
    }]
    controller.memory["visited_locations"] = {"entry-hall": "", "quiet-study": "", "crossed-gallery": ""}
    controller.memory["known_entities"] = {
        "hall-arch": {"kind": "door", "open": True, "last_seen_location": "crossed-gallery",
                      "leads_to": "entry-hall"}}

    def descriptor(action_id, targets):
        return {
            "id": action_id, "availability": "available", "targets": targets,
            "arguments_schema": {"type": "object", "properties": {
                "target": {"type": "string", "enum": targets}},
                "required": ["target"], "additionalProperties": False},
        }

    controller.observation = {
        "self": {"actor_id": "npc", "location_id": "quiet-study", "inventory": [],
                 "body": {"capabilities": ["mechanism_work"]}},
        "visible_entities": [
            {"id": "study-door", "kind": "door", "leads_to": "crossed-gallery", "open": True},
            {"id": "lens-drawer", "kind": "container", "open": False},
            {"id": "ancient-bookcase", "kind": "item"},
        ],
        "actions": [
            descriptor("open", ["study-door", "lens-drawer"]),
            descriptor("search", ["quiet-study", "ancient-bookcase"]),
            descriptor("go", ["study-door"]),
        ],
    }

    class EventStub:
        directory = run_directory

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    controller.events = EventStub()
    return controller


def test_verified_goal_progress_refreshes_reversible_conditions(study_recovery):
    controller = study_recovery
    checks = {"returned_home": False, "sun-medallion": True, "moss-seal": False}
    controller.run["verification"] = {
        "status": "active", "observation_revision": "obs-1",
        "evidence": {"actor_id": "npc", "checks": checks, "private_world_detail": "secret"},
    }

    controller._refresh_goal_progress()

    progress = controller.memory["goal_progress"]
    assert progress["completed"] == ["sun-medallion"]
    assert progress["pending"] == ["returned_home", "moss-seal"]
    assert "secret" not in json.dumps(progress)

    checks["sun-medallion"] = False
    checks["returned_home"] = True
    controller.run["verification"]["observation_revision"] = "obs-2"
    controller._refresh_goal_progress()

    progress = controller.memory["goal_progress"]
    assert progress["completed"] == ["returned_home"]
    assert progress["pending"] == ["sun-medallion", "moss-seal"]
    assert progress["observation_revision"] == "obs-2"


@pytest.mark.parametrize("private_scope", ["hidden", "routine", "other_actor", "missing_actor"])
def test_verified_goal_progress_does_not_disclose_private_objectives(study_recovery, private_scope):
    controller = study_recovery
    controller.memory["goal_progress"] = {"completed": ["stale"]}
    controller.run["verification"] = {
        "status": "active", "observation_revision": "obs-1",
        "evidence": {"actor_id": "npc", "checks": {"secret-objective": True}},
    }
    if private_scope == "hidden":
        controller.run["goal"]["revealed"] = False
    elif private_scope == "routine":
        controller.memory["mode"] = "routine"
    elif private_scope == "other_actor":
        controller.run["verification"]["evidence"]["actor_id"] = "other"
    else:
        controller.run["verification"]["evidence"] = {
            "agents": {"other": {"status": "achieved", "evidence": {"secret": True}}},
        }

    controller._refresh_goal_progress()

    assert "goal_progress" not in controller.memory


def test_verified_goal_progress_scopes_shared_exit_to_own_actor(study_recovery):
    controller = study_recovery
    controller.run["verification"] = {
        "status": "active", "observation_revision": "obs-1",
        "evidence": {
            "agents": {
                "npc": {"status": "achieved", "evidence": {"actor_id": "npc", "location_id": "exit"}},
                "other": {"status": "active", "evidence": {"secret_assignment": "private"}},
            },
            "recoverable_requirements": ["hidden-route"],
        },
    }

    controller._refresh_goal_progress()

    progress = controller.memory["goal_progress"]
    assert progress["scope"] == "actor"
    assert progress["goal_status"] == "active"
    assert progress["completed"] == ["objective"]
    assert progress["pending"] == []
    assert "private" not in json.dumps(progress)
    assert "hidden-route" not in json.dumps(progress)


@pytest.mark.parametrize("checks", [None, [], {"count": 1, "details": {"private": True}}])
def test_verified_goal_progress_without_boolean_checks_uses_status_only(study_recovery, checks):
    controller = study_recovery
    controller.run["verification"] = {
        "status": "active", "observation_revision": "obs-1",
        "evidence": {"checks": checks},
    }

    controller._refresh_goal_progress()

    assert controller.memory["goal_progress"]["completed"] == []
    assert controller.memory["goal_progress"]["pending"] == ["objective"]


def test_completed_challenges_persist_from_own_observations_after_leaving(study_recovery):
    controller = study_recovery
    controller.events.events = [
        {"kind": "observation", "payload": {
            "self": {"actor_id": "npc"},
            "skill_challenges": [{"id": "align_astral_dial", "completed_by": "npc"}],
        }},
        {"kind": "observation", "payload": {
            "self": {"actor_id": "other"},
            "skill_challenges": [{"id": "private-challenge", "completed_by": "other"}],
        }},
    ]
    observation = copy.deepcopy(controller.observation)
    observation["location"] = {"description": "A workshop."}
    observation["skill_challenges"] = [{"id": "new-challenge", "completed_by": None}]

    controller.remember(observation)
    controller.remember({**observation, "skill_challenges": []})
    controller.run["verification"] = {
        "status": "active", "observation_revision": "obs-2", "evidence": {},
    }
    controller._refresh_goal_progress()

    assert controller.memory["completed_challenges"] == ["align_astral_dial"]
    assert controller.memory["goal_progress"]["completed_challenges"] == ["align_astral_dial"]


@pytest.mark.parametrize("drawer_open,expected", [
    (False, ("open", "lens-drawer")),
    (True, ("search", "ancient-bookcase")),
])
def test_loop_recovery_tries_local_prerequisites_before_backtracking(study_recovery, drawer_open, expected):
    controller = study_recovery
    controller.observation["visible_entities"][1]["open"] = drawer_open
    rejected = Decision(action_id="look", arguments={"target": "lens-drawer"},
                        justification="Inspect the drawer.", expected_outcome="Observe the drawer.")

    replacement = controller._loop_recovery_decision(rejected)

    assert (replacement.action_id, replacement.arguments["target"]) == expected


def test_travel_cycle_uses_observed_local_prerequisite_instead_of_more_travel(study_recovery):
    controller = study_recovery
    controller.memory["recent"] = [
        {"action_id": "go", "arguments": {"target": "study-door"}, "location_id": location,
         "made_progress": False}
        for location in ("quiet-study", "crossed-gallery", "quiet-study", "crossed-gallery")
    ]
    controller.memory["objective_brief"] = {
        "action_id": "open", "arguments": {"target": "lens-drawer"}, "focus": "Open the visible drawer."}
    decision = Decision(action_id="go", arguments={"target": "study-door"},
                        justification="Return again.", expected_outcome="Travel.")

    assert controller._repeats_travel_cycle(decision)
    replacement = controller._loop_recovery_decision(decision)
    assert replacement.action_id == "open"
    assert replacement.arguments == {"target": "lens-drawer"}
    controller.memory["recent"][-1]["made_progress"] = True
    assert not controller._repeats_travel_cycle(decision)


def test_exhausted_interaction_survives_recent_window_but_not_changed_state(study_recovery):
    controller = study_recovery
    decision = Decision(action_id="search", arguments={"target": "ancient-bookcase"},
                        justification="Search.", expected_outcome="Learn.")
    controller.memory["interaction_outcomes"] = [{
        "action_id": decision.action_id, "arguments": decision.arguments,
        "location_id": "quiet-study", "fingerprint": controller._interaction_fingerprint(),
    }]
    controller.memory["recent"] = []

    assert controller._repeats_confirmed_no_change(decision)
    controller.observation["visible_entities"][1]["open"] = True
    assert not controller._repeats_confirmed_no_change(decision)


@pytest.mark.asyncio
@pytest.mark.parametrize("travel_cycle", [False, True])
async def test_priority_recovery_is_not_overridden_by_a_second_routing_rule(configuration, travel_cycle):
    data, config = configuration
    config.external_agents = {}
    config.proxy = ProxyConfig(model="test-model")
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("read", {"target": "visitor-ledger"}), ("go", {"target": "hall-arch"}),
        ("look", {}),
    ])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "zork", "decision_mode": "llm"})
        for _ in range(2):
            await controller.command("step")
        controller._treasure_return_decision = lambda: Decision(
            action_id="go", arguments={"target": "hall-arch"},
            justification="Return carried treasure.", expected_outcome="Reach the entry.")
        controller._skill_prerequisite_decision = lambda **_kwargs: Decision(
            action_id="go", arguments={"target": "study-door"},
            justification="Another unfinished challenge.", expected_outcome="Reach the study.")
        if travel_cycle:
            controller.memory["recent"] = [
                {"action_id": "go", "arguments": {"target": "hall-arch"}, "made_progress": False,
                 "location_id": location}
                for location in ("entry-hall", "crossed-gallery", "entry-hall", "crossed-gallery")]

        await controller.command("step")

        dispatched = [event for event in controller.events.events if event["kind"] == "action_request"]
        assert dispatched[-1]["payload"]["arguments"] == {"target": "hall-arch"}
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_navigation_replan_prioritizes_carried_skill_supply_over_exploration(configuration):
    data, config = configuration
    config.external_agents = {}
    config.proxy = ProxyConfig(model="test-model")
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("read", {"target": "visitor-ledger"}), ("go", {"target": "hall-arch"}),
        ("look", {}),
    ])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "zork", "decision_mode": "llm"})
        for _ in range(2):
            await controller.command("step")
        controller.memory["navigation_stagnation"] = {"actions": 0, "replans": 1}
        controller._lock_prerequisite_decision = lambda **_kwargs: None
        controller._skill_prerequisite_decision = lambda supplies_only=False: None if supplies_only else Decision(
            action_id="go", arguments={"target": "study-door"},
            justification="Bring the carried supply to the observed work site.",
            expected_outcome="Reach the unfinished challenge.")
        controller._unexplored_route_decision = lambda: Decision(
            action_id="go", arguments={"target": "hall-arch"},
            justification="Explore another route.", expected_outcome="Explore.")

        await controller.command("step")

        dispatched = [event for event in controller.events.events if event["kind"] == "action_request"]
        assert dispatched[-1]["payload"]["action_id"] == "go"
        assert dispatched[-1]["payload"]["arguments"] == {"target": "study-door"}
        assert controller.memory["recent"][-1]["outcome"] == "APPLIED"
    finally:
        await controller.shutdown(preserve_paused=True)


def test_planning_brief_exposes_untried_local_prerequisites(study_recovery):
    brief = study_recovery._objective_planning_brief()

    assert brief["action_id"] == "open"
    assert brief["arguments"] == {"target": "lens-drawer"}


def test_planning_brief_returns_a_carried_treasure_before_more_exploration(study_recovery):
    study_recovery.observation["self"]["inventory"] = [{"id": "sun-medallion"}]

    brief = study_recovery._objective_planning_brief()

    assert brief["action_id"] == "go"
    assert brief["arguments"] == {"target": "study-door"}


def test_treasure_brief_searches_local_prerequisite_before_old_frontier(study_recovery):
    controller = study_recovery
    controller.run["goal"]["revealed"] = True
    controller.observation["visible_entities"][1]["open"] = True
    controller.memory["known_entities"]["workshop-door"] = {
        "kind": "door", "open": True, "last_seen_location": "crossed-gallery", "leads_to": "workshop"}

    assert controller._unexplored_route_decision().arguments == {"target": "study-door"}
    brief = controller._objective_planning_brief()
    assert brief["action_id"] == "search"
    assert brief["arguments"] == {"target": "ancient-bookcase"}


def test_treasure_brief_leaves_delivery_site_for_observed_frontier(study_recovery):
    controller = study_recovery
    controller.run["goal"]["revealed"] = True
    controller.memory["goal_progress"] = {"completed": ["sun-medallion"], "pending": ["moss-seal"]}
    controller.observation["self"]["location_id"] = "entry-hall"
    controller.observation["visible_entities"] = [
        {"id": "hall-arch", "kind": "door", "leads_to": "crossed-gallery", "open": True},
        {"id": "sun-medallion", "kind": "item", "takable": True},
        {"id": "visitor-ledger", "kind": "item"},
    ]
    controller.observation["actions"] = [
        {"id": "search", "availability": "available", "targets": ["visitor-ledger"],
         "arguments_schema": {"type": "object", "properties": {
             "target": {"type": "string", "enum": ["visitor-ledger"]}}, "required": ["target"]}},
        {"id": "go", "availability": "available", "targets": ["hall-arch"],
         "arguments_schema": {"type": "object", "properties": {
             "target": {"type": "string", "enum": ["hall-arch"]}}, "required": ["target"]}},
    ]
    controller.memory["known_entities"]["workshop-door"] = {
        "kind": "door", "open": True, "last_seen_location": "crossed-gallery", "leads_to": "workshop"}
    assert controller._objective_planning_brief()["arguments"] == {"target": "hall-arch"}

    controller.memory["known_entities"].pop("workshop-door")
    assert controller._objective_planning_brief()["arguments"] == {"target": "visitor-ledger"}
    controller.run["goal"]["revealed"] = False
    controller.memory["known_entities"]["workshop-door"] = {
        "kind": "door", "open": True, "last_seen_location": "crossed-gallery", "leads_to": "workshop"}
    assert controller._objective_planning_brief()["arguments"] == {"target": "visitor-ledger"}


@pytest.mark.parametrize("blocked,revision,expected", [
    (False, "obs-2", "go"), (True, "obs-2", "open"),
    (False, "obs-1", "open"), (False, None, "open"),
])
def test_loop_recovery_uses_only_current_traversable_brief(study_recovery, blocked, revision, expected):
    controller = study_recovery
    controller.observation["observation_revision"] = "obs-2"
    controller.memory["objective_brief"] = {
        "action_id": "go", "arguments": {"target": "study-door"},
        "observation_revision": revision}
    if blocked:
        controller.observation["actions"][-1]["target_requirements"] = {"study-door": "Locked."}
    rejected = Decision(action_id="look", arguments={"target": "study-door"},
                        justification="Inspect.", expected_outcome="Observe.")
    decision = controller._loop_recovery_decision(rejected)
    assert decision.action_id == expected


@pytest.mark.parametrize("blocked,visited,stale,expected", [
    (False, False, False, True), (True, False, False, False),
    (False, True, False, False), (False, False, True, False),
])
def test_new_frontier_respects_advertised_requirements_and_knowledge(
        study_recovery, blocked, visited, stale, expected):
    controller = study_recovery
    controller.observation["observation_revision"] = "obs-2"
    controller.memory["new_frontier"] = {
        "observation_revision": "obs-1" if stale else "obs-2", "targets": ["study-door"]}
    if visited:
        controller.memory["visited_locations"]["crossed-gallery"] = ""
    else:
        controller.memory["visited_locations"].pop("crossed-gallery")
    if blocked:
        controller.observation["actions"][-1]["target_requirements"] = {"study-door": "Blocked."}
    previous_step = controller.memory.get("active_typed_step")
    previous_events = len(controller.events.events)
    target = controller._new_frontier_target()
    assert bool(target) is expected
    assert controller.memory.get("active_typed_step") == previous_step
    assert len(controller.events.events) == previous_events
    decision = controller._new_frontier_decision()
    assert bool(decision) is expected
    if decision:
        assert decision.arguments == {"target": "study-door"}


def test_bridge_work_records_new_frontier_from_real_world_result(study_recovery, tmp_path):
    from npc_sim.contracts import observation
    from npc_sim.models import Scenario
    from npc_sim.world import World
    controller = study_recovery
    controller.config.external_agents = {}
    scenario = Scenario.model_validate(read_json(ROOT / "data" / "scenarios" / "zork.json"))
    world = World(scenario, tmp_path / "world.json", "world", "npc", "session")
    world.actor.location_id = "iron-stair"
    world.actor.inventory = ["climbing-rope"]
    world.state.entities["climbing-rope"].location = "npc"
    world.state.entities["cellar-door"].open = True
    world.state.entities["cellar-door"].locked = False
    world.state.entities["cellar-lock"].locked = False
    controller.observation = observation(world.observe())
    controller.remember(controller.observation)
    controller.events.events.append({"id": "test:1"})
    controller.emit = lambda *_args, **_kwargs: None
    request = {"request_id": "work", "action_id": "rig_winched_bridge",
               "arguments": {"target": "bridge-winch"}}
    result = world.act("work", world.revision(), request["action_id"], request["arguments"])
    assert result["outcome"] == "APPLIED"

    controller._accept_action_result(request, result, None, True)

    decision = controller._new_frontier_decision()
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "recovered-bridge"}
    assert controller._objective_planning_brief()["arguments"] == {"target": "recovered-bridge"}


def test_item_inspection_is_preserved_in_npc_memory(study_recovery):
    controller = study_recovery
    target = controller.observation["visible_entities"][0]["id"]
    controller.events.events.append({"id": "test:inspection"})
    controller.emit = lambda *_args, **_kwargs: None
    result_observation = copy.deepcopy(controller.observation)
    result_observation["observation_revision"] = "obs-inspected"
    result_observation["location"] = {"description": "A quiet study."}
    request = {
        "request_id": "inspect",
        "action_id": "look",
        "arguments": {"target": target},
    }
    result = {
        "observation": result_observation,
        "outcome": "APPLIED",
        "code": "APPLIED",
        "explanation": "You inspect the item.",
    }

    controller._accept_action_result(request, result, None, True)

    inspection = controller.memory["known_entities"][target]["inspection"]
    assert inspection["count"] == 1
    assert inspection["look"] == 1
    assert inspection["last_action"] == "look"
    assert inspection["last_revision"] == "obs-inspected"
    controller.remember(result_observation)
    assert controller.memory["known_entities"][target]["inspection"] == inspection
    repeated = Decision(
        action_id="look", arguments={"target": target},
        justification="Inspect the current state.",
        expected_outcome="Learn whether the item changed.",
    )
    assert controller._inspection_is_redundant(repeated)

    changed_observation = copy.deepcopy(result_observation)
    changed_observation["observation_revision"] = "obs-world-change"
    changed_observation["visible_entities"][0]["status"] = "changed-elsewhere"
    controller.remember(changed_observation)
    assert not controller._inspection_is_redundant(repeated)

    controller.observation = changed_observation
    controller._accept_action_result(request, {
        "observation": changed_observation,
        "outcome": "APPLIED",
        "code": "APPLIED",
        "explanation": "You re-inspect the changed item.",
    }, None, True)
    assert controller._inspection_is_redundant(repeated)

    controller._accept_action_result({
        "request_id": "unlock",
        "action_id": "unlock",
        "arguments": {"target": target},
    }, {
        "observation": result_observation,
        "outcome": "APPLIED",
        "code": "APPLIED",
        "explanation": "You change the item.",
    }, None, True)
    assert not controller._inspection_is_redundant(repeated)
    assert controller.memory["known_entities"][target]["inspection"]["needs_reinspection"]


def test_treasure_policy_does_not_pick_up_an_already_delivered_relic(study_recovery):
    controller = study_recovery
    controller.observation["self"]["location_id"] = "entry-hall"
    controller.observation["visible_entities"].append(
        {"id": "sun-medallion", "location": "entry-hall", "takable": True})
    controller.observation["actions"].append({
        "id": "take", "availability": "available", "targets": ["sun-medallion"],
        "arguments_schema": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["sun-medallion"]}}, "required": ["target"]},
    })

    assert controller._treasure_return_decision() is None


@pytest.mark.asyncio
async def test_defeat_is_deferred_for_an_untried_local_prerequisite(configuration):
    data, config = configuration
    config.external_agents = {}
    config.proxy = ProxyConfig(model="test-model")
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("read", {"target": "visitor-ledger"}),
        ("go", {"target": "hall-arch"}),
        ("go", {"target": "study-door"}),
    ])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "zork", "decision_mode": "llm"})
        for _ in range(3):
            await controller.command("step")
        contexts = controller.proxy.contexts
        assert "goal_progress" not in contexts[0]["memory"]
        assert contexts[1]["memory"]["goal_progress"]["completed"] == ["returned_home"]
        assert "returned_home" in contexts[2]["memory"]["goal_progress"]["pending"]
        evidence_id = next(event["id"] for event in reversed(controller.events.events)
                           if event["kind"] == "verification")
        controller.proxy.review_progress = AsyncMock(return_value=(
            DungeonMasterReview(verdict="defeat", findings=[
                Finding(reason="No progress.", evidence_ids=[evidence_id])]), {}))
        controller.run["dungeon_master"]["last_review_action"] = 0

        await controller.review_team_progress()

        assert controller.run["status"] == "paused"
        deferred = next(event["payload"] for event in reversed(controller.events.events)
                        if event["kind"] == "dungeon_master_defeat_deferred")
        assert deferred["next_step"] == {"action_id": "open", "arguments": {"target": "lens-drawer"}}
        assert any(event["kind"] == "dungeon_master_review" and event["payload"]["verdict"] == "defeat"
                   for event in controller.events.events)
    finally:
        await controller.shutdown(preserve_paused=True)


def test_loop_recovery_does_not_repeat_exhausted_or_locked_local_actions(study_recovery):
    controller = study_recovery
    controller.observation["visible_entities"][1]["locked"] = True
    for target in ("ancient-bookcase", "quiet-study"):
        controller.memory["recent"].append({
            "action_id": "search", "arguments": {"target": target},
            "outcome": "NO_CHANGE", "location_id": "quiet-study",
        })
    controller.observation["actions"][-1]["availability"] = "blocked"
    rejected = Decision(action_id="look", arguments={"target": "lens-drawer"},
                        justification="Inspect the drawer.", expected_outcome="Observe the drawer.")

    assert controller._loop_recovery_decision(rejected) is None


def test_nonprogress_travel_uses_actor_memory_and_recent_destinations(study_recovery):
    controller = study_recovery
    go = controller.observation["actions"][-1]
    go["targets"] = ["study-door", "workshop-door"]
    go["arguments_schema"]["properties"]["target"]["enum"] = go["targets"]
    controller.observation["visible_entities"].append(
        {"id": "workshop-door", "kind": "door", "leads_to": "old-workshop"})
    controller.memory["visited_locations"]["old-workshop"] = ""
    controller.memory["recent"].append({
        "action_id": "go", "arguments": {"target": "study-door"},
        "outcome": "APPLIED", "location_id": "crossed-gallery",
    })

    replacement = controller._nonprogress_travel_decision(force=True)

    assert replacement.arguments == {"target": "workshop-door"}


@pytest.mark.parametrize("visited,blocked,expected", [
    (False, False, "study-door"),
    (True, False, None),
    (False, True, None),
])
def test_exploration_routes_use_only_remembered_paths_to_unvisited_rooms(
        study_recovery, visited, blocked, expected):
    controller = study_recovery
    controller.memory["known_entities"] = {
        "study-door": {"kind": "door", "last_seen_location": "crossed-gallery", "leads_to": "quiet-study"},
        "workshop-door": {"kind": "door", "last_seen_location": "crossed-gallery", "leads_to": "old-workshop"},
    }
    if visited:
        controller.memory["visited_locations"]["old-workshop"] = ""
    if blocked:
        controller.observation["actions"][-1]["target_requirements"] = {"study-door": "Blocked."}

    replacement = controller._unexplored_route_decision()

    assert (replacement.arguments["target"] if replacement else None) == expected


def test_exploration_returns_to_an_observed_door_with_an_undisclosed_destination(study_recovery):
    controller = study_recovery
    controller.memory["known_entities"] = {
        "study-door": {"kind": "door", "last_seen_location": "crossed-gallery", "leads_to": "quiet-study"},
        "workshop-door": {"kind": "door", "last_seen_location": "crossed-gallery", "open": True},
    }

    replacement = controller._unexplored_route_decision()

    assert replacement.arguments == {"target": "study-door"}
    assert "old-workshop" not in json.dumps(controller.memory["known_entities"])


def test_exploration_does_not_route_through_a_remotely_locked_door(study_recovery):
    controller = study_recovery
    controller.memory["known_entities"].update({
        "blocked-passage": {"kind": "door", "last_seen_location": "crossed-gallery",
                            "leads_to": "unvisited-room", "locked": True, "open": False}})

    assert controller._unexplored_route_decision() is None


@pytest.mark.parametrize("supplies_only", [False, True])
def test_skill_prerequisite_does_not_route_away_from_a_blocked_local_path(study_recovery, supplies_only):
    controller = study_recovery
    controller.observation["self"]["inventory"] = [{"id": "glass-lens"}]

    assert controller._skill_prerequisite_decision(supplies_only=supplies_only) is None


def test_skill_prerequisite_still_routes_toward_the_challenge(study_recovery):
    controller = study_recovery
    controller.observation["self"]["location_id"] = "crossed-gallery"
    controller.observation["self"]["inventory"] = [{"id": "glass-lens"}]
    controller.observation["visible_entities"][0]["leads_to"] = "quiet-study"
    controller.memory["known_entities"]["bookcase-stair"] = {
        "kind": "door", "open": True, "last_seen_location": "quiet-study", "leads_to": "sun-chamber"}

    assert controller._skill_prerequisite_decision(supplies_only=True) is None
    replacement = controller._skill_prerequisite_decision()

    assert replacement.action_id == "go"
    assert replacement.arguments == {"target": "study-door"}


@pytest.mark.parametrize("container_location", [None, "sun-reliquary"])
def test_treasure_policy_takes_advertised_exposed_container_contents(study_recovery, container_location):
    controller = study_recovery
    controller.observation["self"]["location_id"] = "sun-chamber"
    treasure = {"id": "sun-medallion", "takable": True, "kind": "item"}
    if container_location is not None:
        treasure["location"] = container_location
    controller.observation["visible_entities"] = [treasure]
    controller.observation["actions"] = [{
        "id": "take", "availability": "available", "targets": ["sun-medallion"],
        "arguments_schema": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["sun-medallion"]}}, "required": ["target"]}}]

    replacement = controller._treasure_return_decision()

    assert replacement.action_id == "take"
    assert replacement.arguments == {"target": "sun-medallion"}
    controller.run["goal"]["revealed"] = False
    assert controller._treasure_return_decision() is None
    controller.run["goal"]["revealed"] = True
    controller.observation["actions"][0]["targets"] = []
    assert controller._treasure_return_decision() is None


def test_observed_route_avoids_a_remotely_locked_shortcut(study_recovery):
    controller = study_recovery
    controller.memory["known_entities"].update({
        "short": {"kind": "door", "open": True, "leads_to": "iron-stair",
                  "last_seen_location": "crossed-gallery", "locked": True}})

    assert controller._observed_route_decision("iron-stair", "Reach work.", "test") is None
    controller.memory["known_entities"]["short"]["locked"] = False
    replacement = controller._observed_route_decision("iron-stair", "Reach work.", "test")
    assert replacement.arguments == {"target": "study-door"}


def test_lock_prerequisite_fetches_only_a_personally_observed_key(study_recovery):
    controller = study_recovery
    controller.memory["known_entities"]["cellar-door"] = {
        "kind": "door", "open": False, "locked": True, "last_seen_location": "crossed-gallery"}
    controller.observation["visible_entities"] = controller.observation["visible_entities"][:1]
    assert controller._lock_prerequisite_decision() is None
    controller.memory["known_entities"]["brass-key"] = {
        "kind": "item", "name": "Brass house key", "last_seen_location": "entry-hall", "takable": True}

    replacement = controller._lock_prerequisite_decision()

    assert replacement.action_id == "go"
    assert replacement.arguments == {"target": "study-door"}


def test_locked_container_is_inspected_to_expose_its_lock_before_leaving(study_recovery, tmp_path):
    from npc_sim.contracts import observation
    from npc_sim.models import Scenario
    from npc_sim.world import World
    controller = study_recovery
    scenario = Scenario.model_validate(read_json(ROOT / "data" / "scenarios" / "zork.json"))
    world = World(scenario, tmp_path / "world.json", "world", "npc", "session")
    world.actor.location_id = "old-workshop"
    world.actor.inventory = ["brass-key"]
    world.state.entities["brass-key"].location = "npc"
    rejected = world.act("try-open", world.revision(), "open", {"target": "green-chest"})
    assert rejected["code"] == "LOCKED"
    controller.observation = observation(rejected["observation"])
    controller.remember(controller.observation)

    for index, expected in enumerate(("look", "unlock", "open")):
        decision = controller._lock_prerequisite_decision()
        assert decision.action_id == expected
        result = world.act(f"resolve-{index}", world.revision(), decision.action_id, decision.arguments)
        assert result["outcome"] == "APPLIED"
        controller.observation = observation(result["observation"])
        controller.remember(controller.observation)

    treasure = controller._treasure_return_decision()
    assert treasure.action_id == "take"
    assert treasure.arguments == {"target": "moss-seal"}


def test_navigation_loop_detects_three_rooms_with_intervening_inspection(study_recovery):
    controller = study_recovery
    controller.memory["recent"] = [
        {"action_id": "go", "location_id": room, "made_progress": False}
        for room in ("study", "hall", "workshop", "hall")]
    controller.memory["recent"].insert(2, {"action_id": "look", "made_progress": False})
    decision = Decision(action_id="go", arguments={"target": "door"},
                        justification="Travel.", expected_outcome="Travel.")

    assert controller._repeats_travel_cycle(decision)
    controller.memory["recent"][-1]["made_progress"] = True
    assert not controller._repeats_travel_cycle(decision)


@pytest.mark.parametrize("made_progress,leads_to,should_replan", [
    (False, "lagoon", True), (True, "lagoon", False), (False, "elsewhere", False),
    (False, None, False)])
def test_dependency_plan_rejects_only_observed_unproductive_immediate_reversal(
        study_recovery, made_progress, leads_to, should_replan):
    controller = study_recovery
    controller.observation["self"]["location_id"] = "pools"
    controller.observation["visible_entities"] = [
        {"id": "ledge", "kind": "door", "open": True, "leads_to": leads_to}]
    controller.observation["actions"] = [{
        "id": "go", "availability": "available", "targets": ["ledge"],
        "arguments_schema": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["ledge"]}}, "required": ["target"]}}]
    controller.memory["recent"] = [
        {"action_id": "go", "location_id": "lagoon", "made_progress": False},
        {"action_id": "go", "arguments": {"target": "ledge"}, "outcome": "APPLIED",
         "location_id": "pools", "made_progress": made_progress}]
    controller.memory["dependency_planner"] = {
        "milestone": "Reach the next location",
        "steps": [DependencyStep(action_id="go", arguments={"target": "ledge"},
                                 expected_outcome="Travel.").model_dump(mode="json")]}

    if should_replan:
        with pytest.raises(ValueError, match="immediately reverses"):
            controller._dependency_step_decision()
    else:
        assert controller._dependency_step_decision().arguments == {"target": "ledge"}


def test_navigation_stagnation_bounds_replans_and_resets_after_real_progress(study_recovery):
    controller = study_recovery
    controller.run["config"] = controller.config.model_dump(mode="json")
    controller.run["config"]["budgets"]["repetition_window"] = 4
    controller.memory["recent"] = [{"action_id": "go", "made_progress": False}]
    for _ in range(7):
        assert not controller._navigation_stagnation()
    assert controller._navigation_stagnation()
    controller.memory["recent"][-1]["made_progress"] = True
    assert not controller._navigation_stagnation()
    assert "navigation_stagnation" not in controller.memory


def test_dependency_retrieval_crosses_long_known_route_without_waiving_unrelated_stagnation(study_recovery):
    controller = study_recovery
    controller.run["config"] = controller.config.model_dump(mode="json")
    controller.run["config"]["budgets"]["repetition_window"] = 4
    controller.run["actions"] = 0
    controller.memory["known_entities"] = {
        f"exit-{index}": {"kind": "door", "open": True, "last_seen_location": f"room-{index}",
                         "leads_to": f"room-{index - 1}"}
        for index in range(1, 13)
    }
    controller.memory["known_entities"]["observed-tool"] = {
        "kind": "item", "takable": True, "last_seen_location": "room-0"}
    controller.memory["dependency_planner"] = {
        "milestone": "Retrieve the personally observed tool.",
        "steps": [DependencyStep(action_id="hit", arguments={"target": "cache", "item": "observed-tool"},
                                 expected_outcome="Open the cache.").model_dump(mode="json")],
    }
    controller.observation["self"]["inventory"] = []
    for index in range(12, 0, -1):
        exit_id = f"exit-{index}"
        controller.observation["self"]["location_id"] = f"room-{index}"
        controller.observation["visible_entities"] = [{
            "id": exit_id, **controller.memory["known_entities"][exit_id]}]
        controller.observation["actions"] = [{
            "id": "go", "availability": "available", "targets": [exit_id],
            "arguments_schema": {"type": "object", "properties": {
                "target": {"type": "string", "enum": [exit_id]}}, "required": ["target"]}}]
        decision = controller._dependency_step_decision()
        assert decision.arguments == {"target": exit_id}
        controller.run["actions"] += 1
        controller.observation["self"]["location_id"] = f"room-{index - 1}"
        controller.memory["recent"] = [{
            "action_id": "go", "arguments": decision.arguments, "outcome": "APPLIED", "made_progress": False}]
        assert not controller._navigation_stagnation()
    controller.run["actions"] += 1
    for _ in range(7):
        assert not controller._navigation_stagnation()
    assert controller._navigation_stagnation()


@pytest.mark.parametrize("observed_item", [True, False])
def test_planned_observed_item_retrieval_preserves_only_verified_route_movement(study_recovery, observed_item):
    controller = study_recovery
    controller.run["actions"] = 0
    controller.observation["self"]["location_id"] = "room-1"
    controller.observation["self"]["inventory"] = []
    controller.observation["visible_entities"] = [
        {"id": "exit-1", "kind": "door", "open": True, "leads_to": "room-0"}]
    controller.observation["actions"] = [{
        "id": "go", "availability": "available", "targets": ["exit-1"],
        "arguments_schema": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["exit-1"]}}, "required": ["target"]}}]
    controller.memory["known_entities"] = {
        "exit-1": {"kind": "door", "open": True, "last_seen_location": "room-1", "leads_to": "room-0"}}
    if observed_item:
        controller.memory["known_entities"]["tool"] = {
            "kind": "item", "takable": True, "last_seen_location": "room-0"}
    controller.memory["recent"] = []
    controller.memory["dependency_planner"] = {
        "milestone": "Collect a tool",
        "steps": [
            DependencyStep(action_id="go", arguments={"target": "exit-1"}, expected_outcome="Reach the tool.")
            .model_dump(mode="json"),
            DependencyStep(action_id="take", arguments={"target": "tool"}, expected_outcome="Carry the tool.")
            .model_dump(mode="json")]}
    decision = controller._dependency_step_decision()
    controller.run["actions"] += 1
    controller.observation["self"]["location_id"] = "room-0"
    controller.memory["recent"] = [{
        "action_id": "go", "arguments": decision.arguments, "outcome": "APPLIED", "made_progress": False}]
    controller.memory["navigation_stagnation"] = {"actions": 3, "replans": 1}
    controller.run["config"] = controller.config.model_dump(mode="json")
    controller.run["config"]["budgets"]["repetition_window"] = 4
    assert controller._navigation_stagnation() is not observed_item


def test_local_recovery_does_not_search_passages_or_carried_keys(study_recovery):
    controller = study_recovery
    controller.observation["self"]["inventory"] = [{"id": "brass-key"}]
    controller.observation["visible_entities"] = [
        {"id": "door", "kind": "door"}, {"id": "lock", "kind": "lock"},
        {"id": "brass-key", "kind": "item"}]
    search = controller.observation["actions"][1]
    search["targets"] = ["door", "lock", "brass-key"]
    search["arguments_schema"]["properties"]["target"]["enum"] = search["targets"]
    controller.observation["actions"] = [search]

    assert controller._local_exploration_decision() is None


def test_external_npc_does_not_dispatch_engine_deterministic_decisions(configuration):
    data, config = configuration
    config.external_agents = {"npc-001": ExternalAgentConfig()}
    controller = Controller(ROOT, data, config)
    controller.run = {"actor_id": "npc-001"}

    assert controller._uses_engine_dispatched_decision("hybrid") is False
    config.external_agents = {}
    assert controller._uses_engine_dispatched_decision("hybrid") is True
    assert controller._uses_engine_dispatched_decision("llm") is False


def test_external_npc_does_not_receive_engine_override_after_model_choice(configuration):
    data, config = configuration
    config.external_agents = {"npc-001": ExternalAgentConfig()}
    controller = Controller(ROOT, data, config)
    controller.run = {"actor_id": "npc-001"}
    controller.observation = {
        "actions": [
            {"id": "take", "availability": "available"},
            {"id": "go", "availability": "available"},
        ],
    }

    assert controller._uses_engine_dispatched_decision("hybrid") is False


def test_remembered_route_memory_returns_next_observed_edge(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "route-run", "actor_id": "npc-001"}
    controller.memory["route_memory"] = {"edges": {
        "survey-field:observatory-entry:old-observatory": {
            "origin": "survey-field", "destination": "old-observatory",
            "action_id": "go", "arguments": {"target": "observatory-entry"},
            "route_id": "observatory-entry",
        },
        "survey-field:survey-path:salt-orchard": {
            "origin": "survey-field", "destination": "salt-orchard",
            "action_id": "go", "arguments": {"target": "survey-path"},
            "route_id": "survey-path",
        },
        "salt-orchard:orchard-path:far-shore": {
            "origin": "salt-orchard", "destination": "far-shore",
            "action_id": "go", "arguments": {"target": "orchard-path"},
            "route_id": "orchard-path",
        },
        "far-shore:gangway:cutter-deck": {
            "origin": "far-shore", "destination": "cutter-deck",
            "action_id": "go", "arguments": {"target": "gangway"},
            "route_id": "gangway",
        },
    }}
    controller.memory["known_entities"] = {}
    controller.observation = {
        "self": {"location_id": "survey-field"},
        "actions": [{
            "id": "go", "availability": "available", "targets": ["survey-path"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["survey-path"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._remembered_route_decision(
        "cutter-deck", "Follow the remembered return route.")

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "survey-path"}

    controller.observation["self"]["location_id"] = "old-observatory"
    controller.observation["actions"][0]["targets"] = ["observatory-entry"]
    controller.observation["actions"][0]["arguments_schema"]["properties"]["target"]["enum"] = [
        "observatory-entry"
    ]
    reversed_decision = controller._remembered_route_decision(
        "cutter-deck", "Follow the remembered return route.")
    assert reversed_decision is not None
    assert reversed_decision.arguments == {"target": "observatory-entry"}


def test_external_npc_guidance_does_not_emit_deterministic_execution(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    emitted = []
    controller.emit = lambda kind, payload: emitted.append((kind, payload))
    controller._planning_guidance_only = True
    descriptor = {
        "arguments_schema": {
            "type": "object", "properties": {
                "target": {"type": "string", "enum": ["door"]},
            },
            "required": ["target"], "additionalProperties": False,
        },
    }

    decision = controller._validated_deterministic_action(
        descriptor, "go", {"target": "door"},
        "Suggested next step for the NPC model.", "guidance-only",
    )

    assert decision is not None
    assert "active_typed_step" not in controller.memory
    assert not any(kind == "deterministic_plan_step" for kind, _ in emitted)


def test_local_recovery_skips_verified_delivered_treasure_but_can_search_other_items(study_recovery):
    controller = study_recovery
    controller.memory["goal_progress"] = {"completed": ["sun-medallion"]}
    controller.observation["visible_entities"] = [
        {"id": "sun-medallion", "kind": "item"}, {"id": "lantern", "kind": "item"}]
    search = controller.observation["actions"][1]
    search["targets"] = ["sun-medallion", "lantern"]
    search["arguments_schema"]["properties"]["target"]["enum"] = search["targets"]
    controller.observation["actions"] = [search]

    assert controller._local_exploration_decision().arguments == {"target": "lantern"}
    controller.memory["goal_progress"]["completed"] = []
    assert controller._local_exploration_decision().arguments == {"target": "sun-medallion"}


def test_carried_relic_does_not_trigger_unnecessary_capacity_drop(study_recovery):
    controller = study_recovery
    controller.observation["self"]["inventory"] = [
        {"id": "sun-medallion"}, {"id": "tarnished-lantern"}]
    controller.observation["visible_entities"].append(
        {"id": "sun-medallion", "kind": "item", "takable": True})
    controller.observation["actions"].append({
        "id": "drop", "availability": "available", "targets": ["tarnished-lantern"],
        "arguments_schema": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["tarnished-lantern"]}}, "required": ["target"]}})

    replacement = controller._treasure_return_decision()

    assert replacement.action_id == "go"
    assert replacement.arguments == {"target": "study-door"}


@pytest.mark.asyncio
async def test_recent_actions_record_novelty_instead_of_successful_travel_as_progress(configuration):
    data, config = configuration
    config.external_agents = {}
    config.proxy = ProxyConfig(model="test-model")
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("read", {"target": "visitor-ledger"}), ("go", {"target": "hall-arch"}),
        ("go", {"target": "hall-arch"}), ("go", {"target": "hall-arch"})])
    controller._lock_prerequisite_decision = lambda **_kwargs: None
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "zork", "decision_mode": "llm"})
        for _ in range(4):
            await controller.command("step")
        recent = controller.memory["recent"]
        assert [item["made_progress"] for item in recent] == [True, True, False, False]
        assert all(item["fingerprint"] for item in recent)
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_model_call_telemetry_separates_success_and_failure_without_provider_guess(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "run"}
    emitted = []
    controller.emit = lambda kind, payload: emitted.append((kind, payload))

    async def succeed():
        return "value", {"usage": {"total_tokens": 10}}

    async def fail():
        raise ValueError("Invalid response")

    async def failed_lease():
        from npc_sim.models import NpcServiceError, TurnLeaseResult
        return TurnLeaseResult(lease_id="lease", run_id="run", world_id="world", actor_id="actor",
                               status="failed", error=NpcServiceError(
                                   code="model_unavailable", message="Not available"))

    async def failed_lease_with_metadata():
        return await failed_lease(), {"usage": None}

    assert await controller._instrument_model_request(succeed(), "decision", "one") == (
        "value", {"usage": {"total_tokens": 10}})
    with pytest.raises(ValueError, match="Invalid response"):
        await controller._instrument_model_request(fail(), "dm_review", "two")
    await controller._instrument_model_request(failed_lease_with_metadata(), "decision", "three")
    assert controller.run["model_call_breakdown"]["decision"]["completed"] == 1
    assert controller.run["model_call_breakdown"]["decision"]["reported_usage"] == {"total_tokens": 10}
    assert controller.run["model_call_breakdown"]["decision"]["usage_reported_requests"] == 1
    assert controller.run["model_call_breakdown"]["dm_review"]["failed"] == 1
    assert controller.run["model_call_breakdown"]["decision"]["failed"] == 1
    finished = [payload for kind, payload in emitted if kind == "model_call_finished"]
    assert finished[0]["usage"]["total_tokens"] == 10
    assert finished[1]["status"] == "failed"
    assert finished[2]["error_code"] == "model_unavailable"
    assert all(item["provider_calls"] is None for item in finished)


@pytest.mark.asyncio
async def test_local_model_identity_reports_alias_and_redacted_loaded_files(configuration, monkeypatch):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "run"}
    emitted = []
    controller.emit = lambda kind, payload: emitted.append((kind, payload))
    from npc_sim.models import ExternalAgentConfig, LocalInferenceConfig
    agent = ExternalAgentConfig(
        llm=ProxyConfig(base_url="http://127.0.0.1:9201/v1"),
        local_inference=LocalInferenceConfig(enabled=True))

    scales = [1.0]

    async def respond(request):
        body = {
            "/props": {"model_alias": "alias", "model_path": r"C:\private\Qwen3-Q4.gguf"},
            "/v1/models": {"data": [{"id": "alias", "meta": {"ftype": "Q4"}}]},
            "/lora-adapters": [{"path": r"C:\private\adapter.gguf", "scale": scales[0]}],
        }[request.url.path]
        return httpx.Response(200, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr("npc_sim.controller.httpx.AsyncClient",
                        lambda **_kwargs: real_client(transport=httpx.MockTransport(respond)))
    await controller._capture_local_model_identity("npc:one", agent)
    identity = controller.run["model_identities"]["npc:one"]
    assert identity["alias"] == "alias"
    assert identity["model_file"] == "Qwen3-Q4.gguf"
    assert identity["quantization"] == "Q4"
    assert identity["adapters"] == [{"file": "adapter.gguf", "scale": 1.0}]
    assert "private" not in json.dumps(emitted)
    await controller._capture_local_model_identity("npc:one", agent)
    assert len(emitted) == 1
    scales[0] = 0.5
    await controller._capture_local_model_identity("npc:one", agent)
    assert controller.run["model_identities"]["npc:one"]["adapters"][0]["scale"] == 0.5
    assert len(emitted) == 2


def test_skill_prerequisite_does_not_repeat_a_remembered_completed_challenge(study_recovery):
    controller = study_recovery
    controller.observation["self"]["location_id"] = "crossed-gallery"
    controller.observation["self"]["inventory"] = [{"id": "glass-lens"}]
    controller.memory["completed_challenges"] = ["align_astral_dial"]

    assert controller._skill_prerequisite_decision(supplies_only=True) is None


def test_deterministic_executor_rejects_unknown_schema_without_dispatch(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "a" * 32, "actions": 0, "actor_id": "villager", "session_id": "session"}
    controller.observation = {
        "village": {"day_policy": {"typed_execution": True}, "minute": 500,
                    "fallback": {"eligible_candidates": [{
                        "task_id": "invalid", "action_id": "go", "arguments": {"target": "unknown"}}]}},
        "actions": [{"id": "go", "availability": "available", "arguments_schema": {
            "type": "object", "properties": {"target": {"type": "string", "enum": ["door"]}},
            "required": ["target"], "additionalProperties": False}}],
    }
    controller.events = None

    assert controller._deterministic_decision() is None
    assert "active_typed_step" not in controller.memory


def test_deterministic_plan_drops_stale_meal_when_breakfast_is_disabled(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "a" * 32, "actions": 0, "actor_id": "villager", "session_id": "session"}
    step = {"step_id": "stale-breakfast", "intent": "other", "action_id": "village_eat",
            "arguments": {}, "status": "pending", "attempts": 0, "prerequisites": [],
            "interrupt_on": [], "earliest_at": None, "latest_at": None, "blocker": None}
    controller.memory["typed_plan"] = [step]
    controller.observation = {
        "village": {"minute": 590, "day_policy": {"typed_execution": True, "breakfast": False,
                                                   "meal_window": 90},
                    "personal": {"life": {"meals": {"0:breakfast": {
                        "kind": "breakfast", "status": "pending", "due": 450}}}},
                    "fallback": {"eligible_candidates": []}},
        "actions": [{"id": "village_eat", "availability": "available",
                     "arguments_schema": {"type": "object", "properties": {},
                                          "additionalProperties": False}}],
    }
    controller.events = None

    assert controller._deterministic_decision() is None
    assert controller.memory["typed_plan"] == []


def test_action_memory_aggregates_repeated_results_with_provenance(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"id": "a" * 32, "actions": 0, "actor_id": "villager", "session_id": "session",
                     "cycles": 0, "goal": {"revealed": True}}
    controller.observation = {"self": {"actor_id": "villager", "location_id": "forge"},
                              "location": {"id": "forge", "description": "Forge"},
                              "visible_entities": []}
    controller.events = type("Events", (), {"events": [{"id": "e1"}], "append": lambda self, value: value})()
    controller.emit = lambda *args, **kwargs: None

    result = {"outcome": "APPLIED", "code": "LOCAL_TOOLS_CHECKED", "explanation": "Inspected.",
              "observation": {"self": {"actor_id": "villager", "location_id": "forge"},
                              "location": {"id": "forge", "description": "Forge"},
                              "visible_entities": [], "village": {"minute": 100}}}
    controller._accept_action_result({"request_id": "r1", "action_id": "village_observe", "arguments": {}},
                                     result, None, True)
    controller.events.events = [{"id": "e2"}]
    controller._accept_action_result({"request_id": "r2", "action_id": "village_observe", "arguments": {}},
                                     result, None, True)

    assert controller.memory["event_summaries"] == [{
        "action_id": "village_observe", "outcome": "APPLIED", "code": "LOCAL_TOOLS_CHECKED",
        "minute": 100, "first_minute": 100, "count": 2, "source_events": ["e1", "e2"],
    }]


@pytest.mark.asyncio
async def test_unhandled_automatic_cycle_reports_error_without_stopping_worker(configuration, monkeypatch):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "escape-room"})
        monkeypatch.setattr(controller, "cycle", AsyncMock(side_effect=RuntimeError("cycle failed")))
        monkeypatch.setattr(controller, "assess_completion", AsyncMock())
        await controller.command("run")
        for _ in range(100):
            if controller.run["status"] == "error":
                break
            await asyncio.sleep(0.01)
        assert controller.run["status"] == "error"
        assert controller.run["reason"] == "cycle failed"
        assert not controller.worker.done()
        assert read_json(controller.events.directory / "run.json")["status"] == "error"
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_three_separated_agents_take_ordered_actions_in_shared_rounds(configuration):
    data, config = configuration
    config.world.scenario = "storm-signal"
    actions = [
        ("release_lens", {"target": "optical-cache"}),
        ("take", {"target": "mast-weight"}),
        ("go", {"target": "service-channel"}),
        ("take", {"target": "signal-lens"}),
        ("go", {"target": "quarry-track"}),
        ("release_coil", {"target": "cable-chest"}),
        ("go", {"target": "rookery-path"}),
        ("brace_mast", {"target": "mast-footing"}),
        ("take", {"target": "wire-coil"}),
    ]
    controller = Controller(ROOT, data, config)
    fake = TestProxy(controller.proxy, actions)
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start", {"turn_mode": "shared_round"})
        session = controller.world.session
        actors = controller.status()["world"]["actors"]
        assert {key: actor["location_id"] for key, actor in actors.items()} == {
            "raven": "rookery", "badger": "quarry", "otter": "river-landing"}
        assert len({agent["session_id"] for agent in controller.run["agents"].values()}) == 3
        for index in range(3):
            await controller.command("step")
            assert controller.world.session is session
            assert controller.run["actor_id"] == "otter"
            assert controller.run["status"] == "paused"
            assert controller.run["cycles"] == index + 1
            assert controller.run["actions"] == (index + 1) * 3
        assert controller.run["actions"] == len(actions)
        assert [context["observation"]["self"]["actor_id"] for context in fake.contexts] == [
            "raven", "badger", "otter"] * 3
        assert len({id(agent["memory"]) for agent in controller.run["agents"].values()}) == 3
        action_events = [event for event in controller.events.events if event["kind"] == "action_request"]
        assert [event["round"] for event in action_events] == [1, 1, 1, 2, 2, 2, 3, 3, 3]
        assert [event["round_action_index"] for event in action_events] == [1, 2, 3] * 3
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_reset_defaults_team_turns_to_shared_round(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start", {
            "scenario_id": "storm-signal", "turn_mode": "round_robin",
        })
        assert controller.run["turn_mode"] == "round_robin"

        await controller.command("reset")

        assert controller.run["turn_mode"] == "shared_round"
    finally:
        await controller.shutdown()


def test_mystery_memory_prioritizes_unread_local_evidence(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("d" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "ravenhall-mystery.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.emit = lambda *args, **kwargs: None
    controller.run = {
        "id": "d" * 32, "actor_id": "detective", "goal": {
            "type": "mystery_solved", "revealed": True},
    }
    controller.observation = {
        "observation_revision": "obs-1", "session_id": "detective-session",
        "self": {"actor_id": "detective", "location_id": "library",
                 "body": {"capabilities": ["move", "manipulate"]}, "inventory": []},
        "location": {"id": "library", "description": "Tall shelves and a reading chair."},
        "visible_entities": [
            {"id": "broken-watch", "name": "Broken pocket watch", "kind": "item",
             "location": "library", "readable": True},
            {"id": "library-dining", "name": "Dining arch", "kind": "door", "open": True},
        ],
        "visible_actors": [],
        "actions": [
            {"id": "read", "availability": "available", "targets": ["broken-watch"],
             "arguments_schema": {"type": "object", "properties": {"target": {
                 "type": "string", "enum": ["broken-watch"]}}, "required": ["target"],
                 "additionalProperties": False}},
            {"id": "look", "availability": "available", "targets": ["broken-watch"],
             "arguments_schema": {"type": "object", "properties": {"target": {
                 "type": "string", "enum": ["broken-watch"]}}, "additionalProperties": False}},
        ],
    }

    controller.remember(controller.observation)
    decision = controller._investigation_decision()

    assert controller.memory["mode"] == "investigate"
    assert decision is not None
    assert decision.action_id == "read"
    assert decision.arguments == {"target": "broken-watch"}
    assert not any(item["id"] == "inspect-door:library-dining"
                   for item in controller.memory["objectives"])
    assert {"read-evidence:broken-watch", "read-evidence:muddy-ledger",
            "read-evidence:hearth-ash", "read-evidence:victim-note"} <= {
                item["id"] for item in controller.memory["objectives"]}
    assert any(item["id"] == "investigate-room:library" and item["status"] == "pending"
               for item in controller.memory["objectives"])


def test_completed_mystery_evidence_is_not_requeued(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("e" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "ravenhall-mystery.json"))
    controller.events = SimpleNamespace(directory=run_directory, events=[])
    controller.run = {
        "id": "e" * 32, "actor_id": "detective", "goal": {
            "type": "mystery_solved", "revealed": True},
    }
    controller.memory["objectives"] = [{
        "id": "read-evidence:broken-watch", "kind": "read", "target": "broken-watch",
        "location": "library", "status": "completed", "priority": 10,
        "prerequisites": [], "evidence": [], "created_revision": "obs-1",
        "revision": "obs-2",
    }]
    observation = {
        "observation_revision": "obs-3", "session_id": "detective-session",
        "self": {"actor_id": "detective", "location_id": "library"},
        "location": {"id": "library", "description": "Tall shelves and a reading chair."},
        "visible_entities": [{"id": "broken-watch", "kind": "item", "location": "library",
                              "readable": True, "text": "The watch stopped at 9:17."}],
        "visible_actors": [], "actions": [],
    }

    controller.remember(observation)

    objective = next(item for item in controller.memory["objectives"]
                     if item["id"] == "read-evidence:broken-watch")
    assert objective["status"] == "completed"
    assert objective["revision"] == "obs-3"


def test_llm_investigation_action_completes_matching_pending_objective(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config.model_copy(update={"external_agents": {}}))
    run_directory = data / "runs" / ("f" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "ravenhall-mystery.json"))
    controller.events = SimpleNamespace(directory=run_directory,
                                        events=[{"id": "event-1"}])
    controller.emit = lambda *args, **kwargs: None
    controller.run = {
        "id": "f" * 32, "actor_id": "detective", "session_id": "session",
        "goal": {"type": "mystery_solved", "revealed": True},
    }
    controller.memory["mode"] = "investigate"
    controller.memory["objectives"] = [{
        "id": "inspect-door:hall-library", "kind": "inspect_exit",
        "target": "hall-library", "location": "grand-hall", "status": "pending",
        "priority": 30, "prerequisites": [], "evidence": [],
        "created_revision": "obs-1", "revision": None,
    }]
    result = {
        "outcome": "APPLIED", "code": "INSPECTED",
        "explanation": "An open arch links the Grand Hall and Library.",
        "observation": {
            "observation_revision": "obs-2",
            "self": {"actor_id": "detective", "location_id": "grand-hall"},
            "location": {"id": "grand-hall", "description": "The grand hall."},
            "visible_entities": [{
                "id": "hall-library", "kind": "door", "location": "grand-hall",
            }],
            "visible_actors": [], "actions": [],
        },
    }

    controller._accept_action_result(
        {"request_id": "request-1", "action_id": "look",
         "arguments": {"target": "hall-library"}}, result, None, True)

    objective = next(item for item in controller.memory["objectives"]
                     if item["id"] == "inspect-door:hall-library")
    assert objective["status"] == "completed"
    assert objective["revision"] == "obs-2"


def test_investigation_route_resumes_active_room_before_pending_room(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config.model_copy(update={"external_agents": {}}))
    run_directory = data / "runs" / ("1" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "ravenhall-mystery.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.emit = lambda *args, **kwargs: None
    controller.run = {
        "id": "1" * 32, "actor_id": "detective",
        "goal": {"type": "mystery_solved", "revealed": True},
    }
    controller.memory["mode"] = "investigate"
    controller.memory["objectives"] = [
        {"id": "investigate-room:study", "kind": "investigate_location",
         "target": "study", "location": "study", "status": "active",
         "priority": 40, "prerequisites": [], "evidence": []},
        {"id": "investigate-room:conservatory", "kind": "investigate_location",
         "target": "conservatory", "location": "conservatory", "status": "pending",
         "priority": 40, "prerequisites": [], "evidence": []},
    ]
    controller.observation = {
        "self": {"actor_id": "detective", "location_id": "grand-hall",
                 "body": {"capabilities": ["move", "manipulate"]}},
        "visible_entities": [], "visible_actors": [],
        "actions": [{
            "id": "go", "availability": "available",
            "targets": ["hall-study", "hall-conservatory"],
            "arguments_schema": {"type": "object", "properties": {"target": {
                "type": "string", "enum": ["hall-study", "hall-conservatory"]}},
                "required": ["target"], "additionalProperties": False},
        }],
    }

    decision = controller._investigation_decision()

    assert decision is not None
    assert decision.arguments == {"target": "hall-study"}


def test_mystery_suspect_follows_personal_routine(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("2" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "ravenhall-mystery.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.emit = lambda *args, **kwargs: None
    controller.run = {
        "id": "2" * 32, "actor_id": "violet-vane",
        "goal": {"type": "mystery_solved", "revealed": True},
    }
    observation = {
        "observation_revision": "obs-1", "session_id": "violet-session",
        "role": "Violet Vane continues a visible routine and answers direct questions.",
        "self": {"actor_id": "violet-vane", "location_id": "conservatory"},
        "location": {"id": "conservatory", "description": "Damp flowers."},
        "visible_entities": [], "visible_actors": [],
        "actions": [{
            "id": "go", "availability": "available",
            "targets": ["conservatory-kitchen", "hall-conservatory"],
            "arguments_schema": {"type": "object", "properties": {"target": {
                "type": "string", "enum": ["conservatory-kitchen", "hall-conservatory"]}},
                "required": ["target"], "additionalProperties": False},
        }],
    }

    controller.remember(observation)
    controller.observation = observation
    decision = controller._investigation_decision()

    assert controller.memory["mode"] == "routine"
    assert controller.memory["objectives"] == []
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "conservatory-kitchen"}
    actor_goal = controller._decision_goal_for_actor()
    assert actor_goal["type"] == "personal_routine"
    assert "Violet Vane" in actor_goal["objective"]


def test_team_progress_sees_detective_investigation_step_while_other_actor_is_active(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"goal": {"type": "mystery_solved"}, "actor_id": "brass-bell"}
    controller.agents = {
        "detective": {
            "memory": {"mode": "investigate", "objectives": [{
                "id": "read:watch", "kind": "read", "target": "broken-watch",
                "location": "library", "status": "pending",
            }]},
            "observation": {
                "self": {"actor_id": "detective", "location_id": "library"},
                "visible_actors": [],
                "actions": [{"id": "read", "availability": "available",
                             "targets": ["broken-watch"]}],
            },
        },
        "brass-bell": {"memory": {"mode": "routine", "objectives": []},
                       "observation": {}},
    }

    assert controller._investigation_step_available() is True


def test_mystery_objective_brief_requires_accusation_after_all_evidence(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {
        "goal": {"type": "mystery_solved"},
        "verification": {"evidence": {
            "required_evidence": ["watch", "ledger"],
            "read_evidence": ["watch", "ledger"],
        }},
    }
    controller.observation = {
        "actions": [{"id": "accuse", "availability": "available"}],
    }

    brief = controller._objective_planning_brief()

    assert brief["mode"] == "final_accusation"
    assert brief["action_id"] == "accuse"


def test_repeated_failed_mystery_accusation_is_rejected_but_changed_theory_is_allowed(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.run = {"goal": {"type": "mystery_solved"}}
    arguments = {"killer": "brass-bell", "victim": "dr-hale",
                 "room": "study", "weapon": "silver-letter-opener"}
    controller.memory["accusation_attempts"] = [{"arguments": arguments}]
    repeated = Decision(action_id="accuse", arguments=arguments,
                        justification="Same theory.", expected_outcome="Solve.")
    changed = Decision(action_id="accuse", arguments={**arguments, "room": "library"},
                       justification="The watch places the event in the library.",
                       expected_outcome="Solve.")

    assert controller._repeated_failed_mystery_accusation(repeated) is True
    assert controller._repeated_failed_mystery_accusation(changed) is False

    controller.memory.pop("accusation_attempts")
    controller.run["verification"] = {"evidence": {
        "accusations": [{**arguments, "correct": False}],
    }}
    assert controller._repeated_failed_mystery_accusation(repeated) is True


def test_skill_prerequisite_advances_after_completed_challenge(configuration, tmp_path):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.emit = lambda *args, **kwargs: None
    controller.events = SimpleNamespace(directory=Path(data) / "runs" / "fixture")
    scenario_dir = controller.events.directory
    scenario_dir.mkdir(parents=True)
    from npc_sim.storage import write_json
    scenario = read_json(ROOT / "data" / "scenarios" / "storm-signal.json")
    write_json(scenario_dir / "scenario.json", scenario)
    controller.run = {
        "id": "a" * 32, "actor_id": "otter", "actions": 0,
        "session_id": "fixture-session",
        "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {"cooperative_work": {"release_coil": "otter"}}},
    }
    controller.observation = {
        "observation_revision": "fixture-observation", "session_id": "fixture-session",
        "self": {
            "actor_id": "otter", "location_id": "submerged-chamber", "inventory": [],
            "body": {"capabilities": ["move", "swim", "water_engineering"]},
        },
        "visible_entities": [{"id": "wire-coil", "description": "Exposed coil"}],
        "visible_actors": [], "skill_challenges": [],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["wire-coil"],
            "arguments_schema": {
                "type": "object", "properties": {"target": {"type": "string", "enum": ["wire-coil"]}},
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._skill_prerequisite_decision(supplies_only=True)

    assert decision is not None
    assert decision.action_id == "take"
    assert decision.arguments == {"target": "wire-coil"}
    assert controller.memory["active_typed_step"]["intent"] == "acquire"


def test_moonwake_planner_takes_visible_voyage_supply(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("m" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "m" * 32, "actor_id": "npc-001", "actions": 0,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "harbor-home", "inventory": [],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "provision-parcel", "kind": "item", "takable": True},
            {"id": "home-stairs", "kind": "door", "open": True},
        ],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["provision-parcel"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["provision-parcel"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "take"
    assert decision.arguments == {"target": "provision-parcel"}


def test_moonwake_planner_executes_ready_advertised_recipe(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("n" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "n" * 32, "actor_id": "npc-001", "actions": 5,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "storage-loft",
            "inventory": [{"id": "lantern-wick"}, {"id": "spark-strips"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "lantern-wick", "kind": "item", "takable": True},
            {"id": "spark-strips", "kind": "item", "takable": True},
        ],
        "actions": [{
            "id": "light_lantern", "availability": "available",
            "targets": ["lantern-wick", "spark-strips"],
            "arguments_schema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["lantern-wick"]},
                    "ignition": {"type": "string", "enum": ["spark-strips"]},
                },
                "required": ["target", "ignition"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "light_lantern"
    assert decision.arguments == {"target": "lantern-wick", "ignition": "spark-strips"}


def test_moonwake_planner_drops_journal_after_first_beach_arrival(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("o" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "o" * 32, "actor_id": "npc-001", "actions": 8,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "crescent-beach",
            "inventory": [{"id": "resonant-journal"}, {"id": "provision-parcel"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "resonant-journal", "kind": "item", "takable": True},
        ],
        "actions": [
            {
                "id": "teleport", "availability": "available", "targets": [],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "word": {"type": "string", "enum": ["MOONWAKE"]},
                    },
                    "required": ["word"], "additionalProperties": False,
                },
            },
            {
                "id": "drop", "availability": "available",
                "targets": ["resonant-journal", "provision-parcel"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["resonant-journal", "provision-parcel"],
                        },
                    },
                    "required": ["target"], "additionalProperties": False,
                },
            },
        ],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "resonant-journal"}


def test_moonwake_planner_reclaims_journal_for_pending_home_work(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("s" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "s" * 32, "actor_id": "npc-001", "actions": 30,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = ["recruit"]
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "crescent-beach",
            "inventory": [{"id": "claw-mallet"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "resonant-journal", "kind": "item", "takable": True},
        ],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["resonant-journal"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["resonant-journal"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "take"
    assert decision.arguments == {"target": "resonant-journal"}


def test_moonwake_planner_reclaims_journal_for_home_locked_key(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("u" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "u" * 32, "actor_id": "npc-001", "actions": 70,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = [
        "light_lantern", "pull_nails", "collect_fish", "feed_crabs", "recruit",
    ]
    controller.memory["known_entities"] = {
        "chart-lock": {
            "id": "chart-lock", "kind": "lock", "locked": True,
            "last_seen_location": "navigator-hut",
        },
        "iron-key": {
            "id": "iron-key", "kind": "item", "takable": True,
            "location": "harbor-home", "last_seen_location": "harbor-home",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "crescent-beach", "inventory": [],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "resonant-journal", "kind": "item", "takable": True},
        ],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["resonant-journal"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["resonant-journal"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "take"
    assert decision.arguments == {"target": "resonant-journal"}


def test_moonwake_planner_does_not_route_home_for_unproduced_key(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("w" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "w" * 32, "actor_id": "npc-001", "actions": 16,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = ["light_lantern"]
    controller.memory["known_entities"] = {
        "sea-door": {
            "id": "sea-door", "kind": "door", "open": False, "locked": True,
            "last_seen_location": "stone-hall",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "crescent-beach",
            "inventory": [{"id": "storm-lantern"}, {"id": "provision-parcel"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "meadow-path", "kind": "door", "open": True, "leads_to": "reed-meadow"},
        ],
        "actions": [{
            "id": "go", "availability": "available", "targets": ["meadow-path"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["meadow-path"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "meadow-path"}


def test_moonwake_planner_drops_resolved_key_for_seed_lure(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("v" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "v" * 32, "actor_id": "npc-001", "actions": 108,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = [
        "light_lantern", "pull_nails", "collect_fish", "feed_crabs", "recruit",
    ]
    controller.memory["known_entities"] = {
        "chart-lock": {
            "id": "chart-lock", "kind": "lock", "locked": False,
            "last_seen_location": "navigator-hut",
        },
        "sea-door": {
            "id": "sea-door", "kind": "door", "locked": False,
            "last_seen_location": "stone-hall",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "navigator-hut",
            "inventory": [{"id": "iron-key"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "seed-lure", "kind": "item", "takable": True},
        ],
        "actions": [
            {
                "id": "take", "availability": "blocked",
                "targets": ["seed-lure"], "reason": "No remaining capacity.",
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["seed-lure"]},
                    },
                    "required": ["target"], "additionalProperties": False,
                },
            },
            {
                "id": "drop", "availability": "available", "targets": ["iron-key"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["iron-key"]},
                    },
                    "required": ["target"], "additionalProperties": False,
                },
            },
        ],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "iron-key"}


def test_moonwake_planner_retrieves_chart_for_return_voyage(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("r" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "r" * 32, "actor_id": "npc-001", "actions": 160,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = ["build_cutter", "sail_out"]
    controller.memory["last_sail_destination"] = "far-shore"
    controller.memory["known_entities"] = {
        "bearing-chart": {
            "id": "bearing-chart", "kind": "item", "takable": True,
            "last_seen_location": "old-observatory",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "old-observatory",
            "inventory": [{"id": "star-atlas"}, {"id": "moon-coins"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [{"id": "bearing-chart", "kind": "item", "takable": True}],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["bearing-chart"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["bearing-chart"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "take"
    assert decision.arguments == {"target": "bearing-chart"}

    controller.observation["self"]["inventory"] = [
        {"id": item} for item in (
            "claw-mallet", "cork-belt", "launch-key", "spade",
            "kite-bird", "star-atlas", "moon-coins",
        )
    ]
    controller.observation["actions"] = [
        {
            "id": "take", "availability": "blocked", "targets": ["bearing-chart"],
            "reason": "No remaining capacity.",
        },
        {
            "id": "drop", "availability": "available", "targets": [
                "claw-mallet", "cork-belt", "launch-key", "spade",
                "kite-bird", "star-atlas", "moon-coins",
            ],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": [
                        "claw-mallet", "cork-belt", "launch-key", "spade",
                        "kite-bird", "star-atlas", "moon-coins",
                    ]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        },
    ]
    decision = controller._voyage_objective_decision()
    assert decision is not None
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "spade"}


def test_moonwake_planner_stages_sailcloth_for_empty_jar(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("x" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "x" * 32, "actor_id": "npc-001", "actions": 50,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = ["light_lantern", "pull_nails"]
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "island-workshop",
            "inventory": [{"id": "sailcloth"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "empty-jar", "kind": "item", "takable": True},
        ],
        "actions": [
            {
                "id": "take", "availability": "blocked", "targets": ["empty-jar"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["empty-jar"]},
                    },
                    "required": ["target"], "additionalProperties": False,
                },
            },
            {
                "id": "drop", "availability": "available", "targets": ["sailcloth"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["sailcloth"]},
                    },
                    "required": ["target"], "additionalProperties": False,
                },
            },
        ],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "sailcloth"}
    assert controller.memory["staged_voyage_supplies"]["sailcloth"] == "island-workshop"

    controller.observation["self"]["inventory"] = []
    controller.observation["actions"] = [{
        "id": "take", "availability": "available", "targets": ["sailcloth"],
        "arguments_schema": {
            "type": "object", "properties": {
                "target": {"type": "string", "enum": ["sailcloth"]},
            },
            "required": ["target"], "additionalProperties": False,
        },
    }]
    controller.observation["visible_entities"] = [
        {"id": "sailcloth", "kind": "item", "takable": True},
    ]

    assert controller._voyage_objective_decision() is None


def test_moonwake_planner_stages_spade_until_fish_route_resolved(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("y" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "y" * 32, "actor_id": "npc-001", "actions": 50,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = ["light_lantern", "pull_nails"]
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "sail-chamber",
            "inventory": [{"id": "spade"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [],
        "actions": [{
            "id": "drop", "availability": "available", "targets": ["spade"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["spade"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "spade"}
    assert controller.memory["staged_voyage_supplies"]["spade"] == "sail-chamber"


def test_moonwake_planner_follows_unvisited_observed_frontier(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("p" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "p" * 32, "actor_id": "npc-001", "actions": 9,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["visited_locations"] = ["crescent-beach"]
    controller.memory["known_entities"] = {
        "meadow-path": {
            "id": "meadow-path", "kind": "door", "open": True,
            "last_seen_location": "crescent-beach", "leads_to": "reed-meadow",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "crescent-beach", "inventory": [],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [{
            "id": "meadow-path", "kind": "door", "open": True,
            "leads_to": "reed-meadow",
        }],
        "actions": [{
            "id": "go", "availability": "available", "targets": ["meadow-path"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["meadow-path"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "meadow-path"}


def test_moonwake_planner_returns_for_known_recruitment_supply(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("q" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "q" * 32, "actor_id": "npc-001", "actions": 12,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["visited_locations"] = [
        "harbor-home", "chart-study", "roof-terrace", "crescent-beach",
        "reed-meadow", "navigator-hut",
    ]
    controller.memory["known_entities"] = {
        "provision-parcel": {
            "id": "provision-parcel", "kind": "item", "takable": True,
            "last_seen_location": "harbor-home",
        },
        "hut-door": {
            "id": "hut-door", "kind": "door", "open": True,
            "last_seen_location": "navigator-hut", "leads_to": "reed-meadow",
        },
        "meadow-path": {
            "id": "meadow-path", "kind": "door", "open": True,
            "last_seen_location": "reed-meadow", "leads_to": "crescent-beach",
        },
        "home-mosaic": {
            "id": "home-mosaic", "kind": "door", "open": True,
            "last_seen_location": "crescent-beach", "leads_to": "roof-terrace",
        },
        "roof-door": {
            "id": "roof-door", "kind": "door", "open": True,
            "last_seen_location": "roof-terrace", "leads_to": "chart-study",
        },
        "home-stairs": {
            "id": "home-stairs", "kind": "door", "open": True,
            "last_seen_location": "chart-study", "leads_to": "harbor-home",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "navigator-hut", "inventory": [],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "hut-door", "kind": "door", "open": True, "leads_to": "reed-meadow"},
        ],
        "actions": [
            {
                "id": "recruit", "availability": "blocked",
                "targets": ["navigator"],
                "reason": "Carry the supplies requested by the navigator.",
            },
            {
                "id": "go", "availability": "available", "targets": ["hut-door"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["hut-door"]},
                    },
                    "required": ["target"], "additionalProperties": False,
                },
            },
        ],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "go"
    assert decision.arguments == {"target": "hut-door"}


def test_moonwake_planner_frees_capacity_for_anchor_spade(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("z" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "z" * 32, "actor_id": "npc-001", "actions": 155,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = [
        "light_lantern", "pull_nails", "collect_fish", "feed_crabs", "recruit",
    ]
    controller.memory["known_entities"] = {
        "spade": {
            "id": "spade", "kind": "item", "takable": True,
            "last_seen_location": "sail-chamber",
        },
    }
    inventory = [
        "storm-lantern", "claw-mallet", "cork-belt", "iron-key",
        "kite-bird", "bearing-chart", "seed-lure",
    ]
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "reed-meadow",
            "inventory": [{"id": item, "inventory_units": 1} for item in inventory],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [],
        "actions": [{
            "id": "drop", "availability": "available", "targets": inventory,
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": inventory},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "drop"
    assert decision.arguments == {"target": "iron-key"}


def test_moonwake_planner_reads_chart_before_pacing_and_digging(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("c" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "c" * 32, "actor_id": "npc-001", "actions": 136,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = ["build_cutter", "sail_out", "fly_bird"]
    controller.memory["known_entities"] = {
        "bearing-chart": {
            "id": "bearing-chart", "readable": True, "location": "npc-001",
            "last_seen_location": "survey-field",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "survey-field",
            "inventory": [{"id": "bearing-chart"}, {"id": "spade"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [{"id": "bearing-ground"}],
        "actions": [
            {"id": "read", "availability": "available", "targets": ["bearing-chart"],
             "arguments_schema": {"type": "object", "properties": {
                 "target": {"type": "string", "enum": ["bearing-chart"]}},
                 "required": ["target"], "additionalProperties": False}},
            {"id": "pace", "availability": "available", "targets": ["bearing-ground"],
             "arguments_schema": {"type": "object", "properties": {
                 "target": {"type": "string", "enum": ["bearing-ground"]},
                 "count": {"type": "integer"}}, "required": ["target", "count"],
                 "additionalProperties": False}},
            {"id": "dig", "availability": "available", "targets": ["bearing-ground", "spade"],
             "arguments_schema": {"type": "object", "properties": {
                 "target": {"type": "string", "enum": ["bearing-ground"]},
                 "item": {"type": "string", "enum": ["spade"]}},
                 "required": ["target", "item"], "additionalProperties": False}},
        ],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "read"
    assert decision.arguments == {"target": "bearing-chart"}

    controller.memory["known_entities"]["bearing-chart"]["text"] = (
        "Measure exactly 24 paces, then dig.")
    decision = controller._voyage_objective_decision()
    assert decision is not None
    assert decision.action_id == "pace"
    assert decision.arguments == {"target": "bearing-ground", "count": 24}

    controller.memory["paced_dig_sites"] = {
        "bearing-ground": {"count": 24, "observation_revision": "obs-paced"},
    }
    decision = controller._voyage_objective_decision()
    assert decision is not None
    assert decision.action_id == "dig"
    assert decision.arguments == {"target": "bearing-ground", "item": "spade"}


def test_moonwake_planner_takes_spade_when_at_staged_location(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("a" * 30 + "ba")
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "a" * 30 + "ba", "actor_id": "npc-001", "actions": 80,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["completed_voyage_actions"] = [
        "light_lantern", "pull_nails", "collect_fish", "feed_crabs", "recruit",
    ]
    controller.memory["known_entities"] = {
        "spade": {
            "id": "spade", "kind": "item", "takable": True,
            "last_seen_location": "island-workshop",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "island-workshop",
            "inventory": [], "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [{"id": "spade", "kind": "item", "takable": True}],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["spade"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["spade"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._voyage_objective_decision()

    assert decision is not None
    assert decision.action_id == "take"
    assert decision.arguments == {"target": "spade"}


def test_moonwake_spade_route_avoids_narrow_fissure(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("a" * 31 + "b")
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    scenario = Scenario.model_validate(read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.observation = {
        "self": {"location_id": "lookout-hill"},
        "actions": [{
            "id": "go", "availability": "available",
            "targets": ["hill-path", "narrow-fissure"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["hill-path", "narrow-fissure"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    decision = controller._scenario_route_decision(
        scenario, "sail-chamber", "Retrieve the spade.", "bulk-route",
        carried_units=2,
    )

    assert decision is not None
    assert decision.arguments == {"target": "hill-path"}


def test_moonwake_planner_leaves_bulk_supply_until_wide_route_opens(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("r" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "moonwake-treasures.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "r" * 32, "actor_id": "npc-001", "actions": 18,
        "goal": {"type": "treasures_returned", "revealed": True},
    }
    controller.memory["known_entities"] = {
        "sea-door": {
            "id": "sea-door", "kind": "door", "open": False, "locked": True,
            "last_seen_location": "sail-chamber",
        },
    }
    controller.observation = {
        "self": {
            "actor_id": "npc-001", "location_id": "sail-chamber",
            "inventory": [{"id": "provision-parcel"}, {"id": "storm-lantern"}],
            "body": {"capabilities": ["move", "manipulate"]},
        },
        "visible_entities": [
            {"id": "precut-planks", "kind": "item", "takable": True},
        ],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["precut-planks"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["precut-planks"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    assert controller._voyage_objective_decision() is None


def test_deterministic_skill_planner_collects_supply_for_capable_teammate(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("d" * 32)
    run_directory.mkdir(parents=True)
    controller.emit = lambda *args, **kwargs: None
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "divided-temple.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "d" * 32, "actor_id": "sprite", "actions": 3,
        "session_id": "fixture-session",
        "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {"cooperative_work": {
            "ignite_brazier": "sprite",
        }}},
    }
    controller.observation = {
        "observation_revision": "fixture-observation",
        "self": {
            "actor_id": "sprite", "location_id": "fire-balcony", "inventory": [],
            "body": {"capabilities": ["move", "manipulate", "fly", "heatproof", "fire_magic"]},
        },
        "visible_entities": [{"id": "frost-seal", "kind": "item"}],
        "visible_actors": [],
        "skill_challenges": [{"id": "ignite_brazier", "completed_by": "sprite"}],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["frost-seal"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["frost-seal"]},
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    brief = controller._objective_planning_brief()

    assert brief is not None
    assert brief["mode"] == "objective_step"
    assert brief["action_id"] == "take"
    assert brief["arguments"] == {"target": "frost-seal"}
    assert controller.memory["active_typed_step"]["step_id"] == \
        "skill-handoff-take:cool_arch:frost-seal"


def test_supply_only_routing_does_not_send_unskilled_actor_toward_other_challenge(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    run_directory = data / "runs" / ("c" * 32)
    run_directory.mkdir(parents=True)
    from npc_sim.storage import write_json
    write_json(run_directory / "scenario.json", read_json(
        ROOT / "data" / "scenarios" / "storm-signal.json"))
    controller.events = SimpleNamespace(directory=run_directory)
    controller.run = {
        "id": "c" * 32,
        "actor_id": "raven",
        "goal": {"type": "all_actors_at_exit_location", "revealed": True},
        "verification": {"evidence": {"cooperative_work": {
            "release_lens": "raven", "release_coil": "otter", "brace_mast": "badger",
        }}},
    }
    controller.observation = {
        "self": {"actor_id": "raven", "location_id": "signal-yard", "inventory": [],
                 "body": {"capabilities": ["move", "fly", "light_work"]}},
        "visible_entities": [{"id": "lens-cradle"}],
        "visible_actors": [],
        "skill_challenges": [{"id": "release_lens", "completed_by": "raven"},
                             {"id": "release_coil", "completed_by": "otter"},
                             {"id": "brace_mast", "completed_by": "badger"}],
        "actions": [{
            "id": "go", "availability": "available",
            "targets": ["rookery-path", "landing-path"],
            "arguments_schema": {"type": "object", "properties": {"target": {
                "type": "string", "enum": ["rookery-path", "landing-path"]}},
                "required": ["target"], "additionalProperties": False},
        }],
    }

    assert controller._skill_prerequisite_decision(supplies_only=True) is None


@pytest.mark.asyncio
async def test_two_agents_cooperate_over_one_real_mcp_world(configuration):
    data, config = configuration
    config.world.scenario = "two-agent-escape"
    actions = [
        ("open", {"target": "supply-box"}),
        ("say", {"message": "Please bring me the passage key."}),
        ("take", {"target": "passage-key"}),
        ("look", {"target": "passage"}),
        ("give", {"target": "passage-key", "recipient": "locksmith"}),
        ("unlock", {"target": "passage", "item": "passage-key"}),
        ("open", {"target": "passage"}),
        ("go", {"target": "passage"}),
        ("go", {"target": "passage"}),
        ("open", {"target": "cabinet"}),
        ("take", {"target": "courtyard-key"}),
        ("drop", {"target": "passage-key"}),
        ("give", {"target": "courtyard-key", "recipient": "locksmith"}),
        ("unlock", {"target": "gate", "item": "courtyard-key"}),
        ("open", {"target": "gate"}),
        ("go", {"target": "gate"}),
        ("look", {"target": "gate"}),
        ("go", {"target": "gate"}),
    ]
    controller = Controller(ROOT, data, config)
    fake = TestProxy(controller.proxy, actions)
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "escape-room"})
        session = controller.world.session
        assert set(controller.status()["world"]["actors"]) == {"scout", "locksmith"}
        for index in range(len(actions)):
            await controller.command("step")
            assert controller.world.session is session
            assert controller.run["actor_id"] == ("scout" if index % 2 == 0 or index == 17 else "locksmith")
            if index < len(actions) - 1:
                assert controller.run["status"] == "paused"
        steps = [(event["payload"].get("action_id"), event["payload"].get("arguments"))
                 for event in controller.events.events if event["kind"] == "action_request"]
        assert controller.run["status"] == "succeeded", steps
        assert controller.run["successful"] is True
        assert controller.run["actions"] == len(actions)
        agents = controller.run["agents"]
        assert agents["scout"]["memory"] is not agents["locksmith"]["memory"]
        assert agents["scout"]["memory"]["recent"] != agents["locksmith"]["memory"]["recent"]
        assert agents["scout"]["session_id"] != agents["locksmith"]["session_id"]
        assert fake.contexts[0]["observation"]["role"].startswith("Scout:")
        assert fake.contexts[1]["observation"]["role"].startswith("Locksmith:")
        assert fake.contexts[2]["observation"]["messages"][0]["actor_id"] == "locksmith"
        assert "courtyard-key" not in json.dumps(fake.contexts[0])
        assert controller.run["verification"]["evidence"]["agents"]["scout"]["status"] == "achieved"
        review_story = fake.completion_contexts[-1]["story"]
        assert any("Scout" in paragraph["text"] for paragraph in review_story)
        assert any("Locksmith" in paragraph["text"] for paragraph in review_story)
        sequence = {event["id"]: event["sequence"] for event in controller.events.events}
        assert [sequence[paragraph["id"]] for paragraph in review_story] == sorted(
            sequence[paragraph["id"]] for paragraph in review_story)
        saved = read_json(controller.events.directory / "run.json")
        assert set(saved["agents"]) == {"scout", "locksmith"}
        assert saved["agents"]["scout"]["memory"]["recent"] == agents["scout"]["memory"]["recent"]
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_two_agent_reset_is_clean(configuration):
    data, config = configuration
    config.world.scenario = "two-agent-escape"
    controller = Controller(ROOT, data, config)
    fake = TestProxy(controller.proxy, [("say", {"message": "I will inspect the room."})])
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        assert controller.run["next_agent_index"] == 0
        await controller.command("step")
        assert controller.run["actor_id"] == "scout"
        old_world = controller.run["world_id"]
        await controller.command("reset")
        assert controller.run["world_id"] != old_world
        assert controller.run["actions"] == 0
        assert all(not agent["memory"]["recent"] for agent in controller.agents.values())
        assert all(not agent["observation"]["messages"] for agent in controller.agents.values())
        assert controller.run["next_agent_index"] == 0
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_asymmetric_river_team_through_real_mcp_and_controller(configuration):
    data, config = configuration
    config.world.scenario = "river-crossing"
    actions = [
        ("say", {"message": "Please rig the rope and pass it to me."}),
        ("take", {"target": "rope"}),
        ("look", {"target": "river"}),
        ("prepare_rope", {"target": "bench"}),
        ("look", {"target": "river"}),
        ("give", {"target": "rope", "recipient": "otter"}),
        ("go", {"target": "river"}),
        ("take", {"target": "toolbox"}),
        ("anchor_rope", {"target": "mooring"}),
        ("repair_ferry", {"target": "winch"}),
        ("go", {"target": "shelter-path"}),
        ("go", {"target": "ferry"}),
        ("go", {"target": "shelter-path"}),
    ]
    controller = Controller(ROOT, data, config)
    proxy = TestProxy(controller.proxy, actions)
    controller.proxy = proxy
    await controller.start_worker()
    try:
        await controller.command("start")
        for _ in actions:
            await controller.command("step")
        steps = [(event["payload"].get("action_id"), event["payload"].get("arguments"))
                 for event in controller.events.events if event["kind"] == "action_request"]
        assert controller.run["status"] == "succeeded", steps
        assert controller.run["successful"] is True
        assert controller.status()["world"]["skill_uses"] == {
            "prepare_rope": "fox", "anchor_rope": "otter", "repair_ferry": "fox"}
        otter = proxy.contexts[0]["observation"]
        fox = proxy.contexts[1]["observation"]
        assert "swim" in otter["self"]["body"]["capabilities"]
        assert "repair" not in otter["self"]["body"]["capabilities"]
        assert "repair" in fox["self"]["body"]["capabilities"]
        assert "swim" not in fox["self"]["body"]["capabilities"]
        assert otter["self"]["body"]["carrying"]["limit"] == 1
        assert fox["self"]["body"]["carrying"]["limit"] == 2
        assert "mooring" not in {entity["id"] for entity in fox["visible_entities"]}
        assert proxy.completion_contexts[-1]["final_verification"]["result"]["evidence"]["cooperative_work"] == {
            "prepare_rope": "fox", "anchor_rope": "otter", "repair_ferry": "fox"}
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_controller_real_mcp_with_fake_decision_model(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    fake = TestProxy(controller.proxy, SOLUTION)
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        for _ in SOLUTION:
            await controller.command("step")
        steps = [(event["payload"].get("action_id"), event["payload"].get("arguments"))
                 for event in controller.events.events if event["kind"] == "action_request"]
        assert controller.run["status"] == "succeeded", steps
        assert controller.run["actions"] == 6
        assert "key" not in json.dumps(fake.contexts[0]["observation"]["visible_entities"])
        assert "key_id" not in json.dumps(fake.contexts)
        assert "requests" not in json.dumps(fake.contexts)
        assert controller.run["verification"]["status"] == "achieved"
        assert (controller.events.directory / "summary.json").exists()
        for path in data.rglob("*.json"):
            read_json(path)
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_invalid_decision_repair_never_dispatches(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [("invented", {}), ("invented", {})])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
        assert controller.run["status"] == "error"
        assert controller.run["model_calls"] == 2
        assert controller.run["actions"] == 0
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_empty_decisions_pause_at_action_boundary(configuration):
    from npc_sim.proxy import EmptyModelResponse

    data, config = configuration
    controller = Controller(ROOT, data, config)

    class EmptyProxy(TestProxy):
        async def choose(self, *args, **kwargs):
            raise EmptyModelResponse("Model returned an empty decision")

    controller.proxy = EmptyProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
        assert controller.run["status"] == "paused"
        assert controller.run["actions"] == 0
        assert controller.run["model_calls"] == 2
        assert "empty model decisions" in controller.run["reason"]
        assert read_json(controller.events.directory / "run.json")["status"] == "paused"
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_nonprogress_stalls_and_pause_reset(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [("look", {})] * 6)
    await controller.start_worker()
    try:
        await controller.command("start")
        for _ in range(6):
            await controller.command("step")
        assert controller.run["status"] == "stalled"
        old_directory = controller.events.directory
        await controller.command("reset")
        assert controller.run["status"] == "ready"
        assert controller.run["actions"] == 0
        assert old_directory.exists()
        assert controller.observation["self"]["inventory"] == []
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    httpx.ConnectError("connection refused"),
    httpx.ReadTimeout("model timed out"),
    *[httpx.HTTPStatusError("proxy unavailable",
                           request=httpx.Request("POST", "http://localhost/chat/completions"),
                           response=httpx.Response(code))
      for code in (408, 429, 500, 502, 503, 504)],
])
async def test_proxy_failure_pauses_without_finishing_or_retrying_immediately(configuration, failure):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    class OfflineProxy(TestProxy):
        async def choose(self, *args, **kwargs):
            raise failure
    controller.proxy = OfflineProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("run")
        for _ in range(500):
            if controller.run["status"] == "paused" and not controller.in_flight:
                break
            await asyncio.sleep(0.01)
        assert controller.run["status"] == "paused"
        assert not controller.in_flight
        assert not controller.worker.done()
        await asyncio.wait_for(controller.command("pause"), timeout=2)
        assert controller.run["actions"] == 0
        assert controller.run["model_calls"] == 1
        assert "waiting to reconnect" in controller.run["reason"]
        assert controller.run["goal"]["status"] != "failed"
        assert controller.started_clock is None
        assert not any(event["kind"] in {"finished", "assessment_started", "error"}
                       for event in controller.events.events)
        saved = read_json(controller.events.directory / "run.json")
        assert saved["status"] == "paused"
        await asyncio.sleep(0.1)
        assert controller.run["model_calls"] == 1
        assert controller.run["elapsed_seconds"] == saved["elapsed_seconds"]
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_running_episode_reconnects_without_replaying_actions(configuration):
    data, config = configuration
    config.world.scenario = "storm-signal"
    controller = Controller(ROOT, data, config)
    recovered = asyncio.Event()

    class IntermittentProxy(TestProxy):
        attempts = 0
        probes = 0

        async def choose(self, *args, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise httpx.ConnectError("connection refused")
            recovered.set()
            return await super().choose(*args, **kwargs)

        async def models(self):
            self.probes += 1
            if self.probes == 1:
                raise httpx.ConnectError("connection refused")
            return ["test-model"]

    fake = IntermittentProxy(controller.proxy, [("release_lens", {"target": "optical-cache"})])
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        world, run_id = controller.world, controller.run["id"]
        await controller.command("run")
        for _ in range(500):
            if controller.run["status"] == "paused":
                break
            await asyncio.sleep(0.01)
        assert controller._llm_retry_at is not None
        controller._llm_retry_delay = 0.02
        await asyncio.wait_for(recovered.wait(), 10)
        await controller.command("pause")
        assert controller.world is world
        assert controller.run["id"] == run_id
        assert controller.run["actions"] == 1
        assert fake.probes == 2
        assert fake.attempts == 2
        assert controller.run["reason"] == ""
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_manual_pause_cancels_llm_reconnection(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)

    class OfflineProxy(TestProxy):
        probes = 0

        async def choose(self, *args, **kwargs):
            raise httpx.ConnectError("connection refused")

        async def models(self):
            self.probes += 1
            raise httpx.ConnectError("connection refused")

    fake = OfflineProxy(controller.proxy, [])
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("run")
        for _ in range(500):
            if controller.run["status"] == "paused":
                break
            await asyncio.sleep(0.01)
        assert controller._llm_retry_at is not None
        await controller.command("pause")
        assert controller._llm_retry_at is None
        await asyncio.sleep(0.1)
        assert fake.probes == 0
        assert controller.run["status"] == "paused"
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_proxy_recovery_resumes_same_world_and_actor(configuration):
    data, config = configuration
    config.world.scenario = "storm-signal"
    controller = Controller(ROOT, data, config)
    recovered = asyncio.Event()

    class RecoveringProxy(TestProxy):
        offline = True

        async def choose(self, *args, **kwargs):
            if self.offline:
                self.offline = False
                raise httpx.ConnectError("connection refused")
            recovered.set()
            return await super().choose(*args, **kwargs)

    fake = RecoveringProxy(controller.proxy, [("release_lens", {"target": "optical-cache"})])
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        world, run_id = controller.world, controller.run["id"]
        await controller.command("step")
        assert controller.run["next_agent_index"] == 0
        assert controller.run["status"] == "paused"
        await controller.command("resume")
        await asyncio.wait_for(recovered.wait(), 5)
        await controller.command("pause")
        assert controller.world is world
        assert controller.run["id"] == run_id
        assert controller.run["actions"] == 1
        assert controller.run["actor_id"] == "raven"
        assert controller.run["reason"] == ""
        assert [context["observation"]["self"]["actor_id"] for context in fake.contexts] == ["raven", "raven"]
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_model_discovery_outage_pauses_and_can_be_retried(configuration):
    data, config = configuration
    config.proxy.model = ""
    controller = Controller(ROOT, data, config)

    class DiscoveryProxy(TestProxy):
        offline = True

        async def models(self):
            if self.offline:
                self.offline = False
                raise httpx.ConnectError("connection refused")
            return ["test-model"]

    controller.proxy = DiscoveryProxy(controller.proxy, [SOLUTION[0]])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
        assert controller.run["status"] == "paused"
        assert controller.run["model_calls"] == 0
        assert controller.run["actions"] == 0
        assert "Adventure paused" in controller.run["reason"]
        await controller.command("step")
        assert controller.run["model"] == "test-model"
        assert controller.run["actions"] == 1
        assert controller.run["reason"] == ""
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_supervisor_outage_retries_review_before_next_action(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)

    class SupervisorProxy(TestProxy):
        offline = True
        operations = []

        async def choose(self, *args, **kwargs):
            self.operations.append("decision")
            return await super().choose(*args, **kwargs)

        async def review_progress(self, *args, **kwargs):
            self.operations.append("review")
            if self.offline:
                raise httpx.ConnectError("connection refused")
            return await super().review_progress(*args, **kwargs)

    fake = SupervisorProxy(controller.proxy, SOLUTION[:2])
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
        assert controller.run["actions"] == 1
        assert controller.run["pending_dungeon_master_review"]
        assert "Adventure paused" in controller.run["reason"]
        await controller.command("step")
        assert controller.run["actions"] == 1
        fake.offline = False
        await controller.command("step")
        assert controller.run["actions"] == 2
        assert "pending_dungeon_master_review" not in controller.run
        assert fake.operations == ["decision", "review", "review", "review", "decision", "review"]
        assert len([event for event in controller.events.events if event["kind"] == "action_request"]) == 2
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_proxy_outage_freezes_continuous_simulation_clock(configuration):
    data, config = configuration
    config.world.scenario = "bread-bakery"
    controller = Controller(ROOT, data, config)

    class OfflineProxy(TestProxy):
        async def choose(self, *args, **kwargs):
            raise httpx.ConnectError("connection refused")

    controller.proxy = OfflineProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("clock", {"mode": "continuous", "rate": 120})
        await controller.command("step")
        clock = controller.status()["world"]["clock"]
        assert controller.run["status"] == "paused"
        assert not clock["running"]
        await asyncio.sleep(0.1)
        observed = await controller.world.operation("observe", {})
        assert observed["clock"]["seconds"] == clock["seconds"]
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_nonretryable_proxy_error_still_terminates(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)

    class UnauthorizedProxy(TestProxy):
        async def choose(self, *args, **kwargs):
            raise httpx.HTTPStatusError("unauthorized",
                                       request=httpx.Request("POST", "http://localhost/chat/completions"),
                                       response=httpx.Response(401))

    controller.proxy = UnauthorizedProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
        assert controller.run["status"] == "error"
        assert controller.run["actions"] == 0
        assert "HTTP 401" in controller.run["reason"]
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_preserving_paused_shutdown_does_not_request_completion_review(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    fake = TestProxy(controller.proxy, [SOLUTION[0]])
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
    finally:
        await controller.shutdown(preserve_paused=True)
    assert controller.run["status"] == "paused"
    assert read_json(controller.events.directory / "run.json")["status"] == "paused"
    assert fake.completion_contexts == []
    assert not any(event["kind"] == "finished" for event in controller.events.events)


@pytest.mark.asyncio
async def test_world_connection_failure_is_not_treated_as_llm_outage(configuration, monkeypatch):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start")

        async def offline_world(*args, **kwargs):
            raise httpx.ConnectError("world transport unavailable")

        monkeypatch.setattr(controller.world, "operation", offline_world)
        await controller.command("step")
        assert controller.run["status"] == "error"
        assert controller.run["model_calls"] == 0
        assert not any(event["kind"] == "control" and event["payload"].get("source") == "llm_unavailable"
                       for event in controller.events.events)
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_preparation_quest_crosses_newly_opened_exit_before_junk_searches(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("open", {"target": "floor-hatch"}), ("look", {"target": "floor-hatch"})])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "saltglass-passage", "decision_mode": "llm"})
        await controller.command("step")
        await controller.command("step")
        requests = [event["payload"] for event in controller.events.events if event["kind"] == "action_request"]
        assert [(request["action_id"], request["arguments"]) for request in requests] == [
            ("open", {"target": "floor-hatch"}), ("go", {"target": "floor-hatch"})]
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_blocking_nap_overrides_search_and_preserves_escape(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [
        ("search", {"target": "cell"}), ("go", {"target": "archway"})])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "sleepy-room", "decision_mode": "llm"})
        await controller.command("step")
        request = next(event["payload"] for event in controller.events.events
                       if event["kind"] == "action_request")
        assert (request["action_id"], request["arguments"]) == ("nap", {"duration": 1})
        await controller.command("step")
        assert controller.run["status"] == "succeeded"
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario_id,prefix,action,arguments", [
    ("saltglass-passage", [
        ("open", {"target": "floor-hatch"}), ("go", {"target": "floor-hatch"})],
     None, {"target": "far-quay", "location": "far-quay"}),
    ("moonwake-treasures", [
        ("read", {"target": "home-notice"}), ("go", {"target": "home-stairs"}),
        ("open", {"target": "roof-door"}), ("go", {"target": "roof-door"})],
     "go", {"target": "home-stairs"}),
])
async def test_failed_model_repair_uses_current_validated_brief(configuration, scenario_id, prefix, action, arguments):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, prefix)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": scenario_id, "decision_mode": "llm"})
        for _ in prefix:
            await controller.command("step")
        action = action or controller.run["goal"]["id"]
        controller.proxy.actions = iter([(action, arguments), (action, arguments)])
        await controller.command("step")
        assert controller.run["status"] == "paused"
        assert controller.run["actions"] == len(prefix) + 1
        recoveries = [event["payload"] for event in controller.events.events
                      if event["kind"] == "loop_recovery"]
        assert any("Model repair failed" in event.get("reason", "") for event in recoveries)
        requests = [event["payload"] for event in controller.events.events if event["kind"] == "action_request"]
        assert len(requests) == len(prefix) + 1
        assert requests[-1]["action_id"] != action or requests[-1]["arguments"] != arguments
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_observed_second_lock_fetches_key_without_room_oscillation(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    prefix = [
        ("take", {"target": "rock"}),
        ("hit", {"target": "box", "item": "rock"}),
        ("hit", {"target": "box", "item": "rock"}),
        ("drop", {"target": "rock"}),
        ("take", {"target": "silver-key"}),
        ("unlock", {"target": "door-one", "item": "silver-key"}),
        ("open", {"target": "door-one"}),
        ("go", {"target": "door-one"}),
        ("go", {"target": "door-one"}),
    ]
    controller.proxy = TestProxy(controller.proxy, prefix)
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "two-locked-rooms", "decision_mode": "llm"})
        for index, _ in enumerate(prefix):
            await controller.command("step")
            if index == 6:
                step = controller._objective_priority_decision()
                assert (step.action_id, step.arguments) == ("go", {"target": "door-one"})
        assert controller.run["status"] == "paused"
        requests = [event["payload"] for event in controller.events.events if event["kind"] == "action_request"]
        assert (requests[-1]["action_id"], requests[-1]["arguments"]) == ("look", {"target": "door-two"})
        for expected_action, expected_arguments in [
                ("go", {"target": "door-one"}),
                ("drop", {"target": "silver-key"}),
                ("take", {"target": "brass-key"})]:
            step = controller._objective_priority_decision()
            assert (step.action_id, step.arguments) == (expected_action, expected_arguments)
            controller.proxy.actions = iter([(expected_action, expected_arguments)])
            await controller.command("step")
        assert "brass-key" in {item["id"] for item in controller.observation["self"]["inventory"]}
        controller.proxy.actions = iter([
            ("go", {"target": "door-one"}),
            ("unlock", {"target": "door-two", "item": "brass-key"}),
            ("open", {"target": "door-two"}),
            ("go", {"target": "door-two"}),
        ])
        for _ in range(4):
            await controller.command("step")
        assert controller.run["status"] == "succeeded"
    finally:
        await controller.shutdown(preserve_paused=True)


@pytest.mark.asyncio
async def test_dm_cannot_declare_no_actions_when_blocking_nap_is_available(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "sleepy-room", "decision_mode": "llm"})
        controller.run["actions"] = 1
        evidence_id = next(event["id"] for event in reversed(controller.events.events)
                           if event["kind"] == "observation")
        controller.proxy.review_progress = AsyncMock(return_value=(
            DungeonMasterReview(verdict="defeat", findings=[
                Finding(reason="No actions remain.", evidence_ids=[evidence_id])]), {}))
        await controller.review_team_progress()
        assert controller.run["status"] == "ready"
        deferred = next(event["payload"] for event in controller.events.events
                        if event["kind"] == "dungeon_master_defeat_deferred")
        assert deferred["next_step"] == {"action_id": "nap", "arguments": {"duration": 1}}
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_new_world_without_planner_changes(configuration):
    data, config = configuration
    config.world.scenario = "sleepy-room"
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [("nap", {"duration": 2}), ("go", {"target": "archway"})])
    await controller.start_worker()
    try:
        await controller.command("start")
        await controller.command("step")
        await controller.command("step")
        steps = [(event["payload"].get("action_id"), event["payload"].get("arguments"))
                 for event in controller.events.events if event["kind"] == "action_request"]
        assert controller.run["status"] == "succeeded", steps
        assert controller.observation["self"]["location_id"] == "courtyard"
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_success_on_exact_action_budget_boundary(configuration):
    data, config = configuration
    config.budgets.max_actions = len(SOLUTION)
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, SOLUTION)
    await controller.start_worker()
    try:
        await controller.command("start")
        for _ in SOLUTION:
            await controller.command("step")
        steps = [(event["payload"].get("action_id"), event["payload"].get("arguments"))
                 for event in controller.events.events if event["kind"] == "action_request"]
        assert controller.run["status"] == "succeeded", steps
        assert controller.run["actions"] == config.budgets.max_actions
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_control_rejection_does_not_terminate_and_toggles_persist(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, SOLUTION)
    await controller.start_worker()
    try:
        await controller.command("start")
        with pytest.raises(ValueError, match="Unknown actor"):
            await controller.command("need", {"actor_id": "unknown", "need": "sleep", "enabled": True})
        assert controller.run["status"] == "ready"
        await controller.command("need", {"actor_id": "npc-001", "need": "sleep", "enabled": True})
        assert controller.observation["self"]["needs"][1]["enabled"]
        assert read_json(controller.world.state_path)["actors"]["npc-001"]["needs"]["sleep"]["enabled"]
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_priority_policy_avoids_destroying_a_locked_exit(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "escape-room"})
        for _ in range(config.budgets.max_actions):
            await controller.command("step")
            if controller.run["status"] in {
                "succeeded", "blocked", "stalled", "budget_exceeded", "cancelled", "error",
            }:
                break
        steps = [(event["payload"].get("action_id"), event["payload"].get("arguments"))
                 for event in controller.events.events if event["kind"] == "action_request"]
        assert controller.run["status"] == "succeeded", steps
        saved = read_json(controller.world.state_path)
        assert saved["entities"]["lock"]["health"] == 75
        assert saved["entities"]["box"]["open"] is True
        assert saved["entities"]["box"]["health"] == 50
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_open_box_quick_win_solution_through_real_mcp(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    controller.proxy = TestProxy(controller.proxy, [])
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "escape-room"})
        for _ in range(config.budgets.max_actions):
            await controller.command("step")
            if controller.run["status"] in {
                "succeeded", "blocked", "stalled", "budget_exceeded", "cancelled", "error",
            }:
                break
        assert controller.run["status"] == "succeeded"
        assert controller.run["actions"] < 9
        assert controller.proxy.contexts == []
        assert read_json(controller.world.state_path)["entities"]["box"]["open"] is True
        saved = read_json(controller.world.state_path)
        assert "box-splinters" not in saved["entities"]
        assert saved["entities"]["rock"]["health"] == 100
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_invalid_replacement_preserves_existing_episode(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    await controller.start_worker()
    try:
        await controller.command("start")
        run_id = controller.run["id"]
        with pytest.raises(ValueError):
            await controller.command("reset", {"objective": "Unsupported goal"})
        assert controller.run["id"] == run_id
        assert controller.run["status"] == "ready"
        assert controller.world.session is not None
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_two_room_solution_remembers_observed_keys_after_backtracking(configuration):
    data, config = configuration
    controller = Controller(ROOT, data, config)
    actions = [
        ("look", {"target": "door-one"}),
        ("open", {"target": "box"}),
        ("take", {"target": "rock"}),
        ("hit", {"target": "box", "item": "rock"}),
        ("hit", {"target": "box", "item": "rock"}),
        ("drop", {"target": "rock"}),
        ("take", {"target": "silver-key"}),
        ("unlock", {"target": "lock-one", "item": "silver-key"}),
        ("open", {"target": "door-one"}),
        ("go", {"target": "door-one"}),
        ("look", {"target": "door-two"}),
        ("go", {"target": "door-one"}),
        ("drop", {"target": "silver-key"}),
        ("take", {"target": "brass-key"}),
        ("go", {"target": "door-one"}),
        ("unlock", {"target": "lock-two", "item": "brass-key"}),
        ("open", {"target": "door-two"}),
        ("go", {"target": "door-two"}),
    ]
    fake = TestProxy(controller.proxy, actions)
    controller.proxy = fake
    await controller.start_worker()
    try:
        await controller.command("start", {"scenario_id": "two-locked-rooms"})
        assert "brass-key" not in controller.memory["known_entities"]
        seen = {entity["id"] for entity in controller.observation["visible_entities"]}
        visited = {controller.observation["self"]["location_id"]}
        assert set(controller.memory["discoveries"]) == seen
        for index, _ in enumerate(actions):
            await controller.command("step")
            seen.update(entity["id"] for entity in controller.observation["visible_entities"])
            visited.add(controller.observation["self"]["location_id"])
            assert set(controller.memory["known_entities"]) == set(controller.memory["discoveries"]) == seen
            assert set(controller.memory["visited_locations"]) == visited
            if index == 0:
                initial_context = json.dumps(fake.contexts[0])
                assert not any(spoiler in initial_context for spoiler in (
                    "two-locked-rooms", "room-two", "door-two", "both rooms", "First door"
                ))
                assert "no memory of how you got here" in initial_context
            if index == 9:
                assert controller.run["status"] == "paused"
                assert controller.run["verification"]["status"] == "active"
                assert controller.observation["self"]["location_id"] == "room-two"
                assert controller.memory["known_entities"]["brass-key"]["last_seen_location"] == "room-one"
                assert controller.memory["known_entities"]["brass-key"]["location"] == "box"
                assert controller.memory["known_entities"]["box"]["name"] == "Broken box"
        assert controller.run["status"] == "succeeded"
        assert controller.run["actions"] == len(actions)
        assert controller.run["verification"]["status"] == "achieved"
        assert controller.run["config"]["world"]["scenario"] == "two-locked-rooms"
        assert config.world.scenario == "escape-room"
        assert "key_id" not in json.dumps(fake.contexts)
    finally:
        await controller.shutdown()
