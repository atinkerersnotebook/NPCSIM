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
from npc_sim.models import AppConfig, Decision, ProxyConfig
from npc_sim.storage import read_json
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
    return data, config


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
        controller._lock_prerequisite_decision = lambda: None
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
    controller._lock_prerequisite_decision = lambda: None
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
