import json
import shutil
from pathlib import Path

import pytest

from npc_sim import agency
from npc_sim.controller import Controller
from npc_sim.models import AgencyChoice, AgencyConfig, AppConfig, Decision, ExternalAgentConfig
from npc_sim.storage import read_json
from npc_sim.agency_training import CASES, export


ROOT = Path(__file__).resolve().parent.parent


class AgencyProxy:
    def __init__(self, real):
        self.real = real
        self.messages = []

    def __getattr__(self, name):
        return getattr(self.real, name)

    async def choose_agency(self, model, messages, correlation_id, timeout, **kwargs):
        self.messages.append(messages)
        options = json.loads(messages[-1]["content"])["options"]
        selected = next(
            (option["letter"] for option in options if "open box" in option["candidate"]),
            options[0]["letter"],
        )
        return AgencyChoice(choice=selected, reason="Open the visible container."), {
            "usage": {"prompt_tokens": 200, "completion_tokens": 12},
            "choice_logprobs": None,
        }


@pytest.fixture
def agency_controller(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    config = AppConfig.model_validate(read_json(ROOT / "data" / "config.json"))
    config.proxy.model = "test-model"
    config.external_agents = {}
    return Controller(ROOT, data, config)


def test_agency_shortlist_excludes_blocked_and_known_no_change_and_varies_by_seed():
    observation = {
        "actions": [
            {"id": "look", "availability": "available", "arguments_schema": {}},
            {"id": "open", "availability": "available", "targets": ["box", "door"],
             "arguments_schema": {"type": "object", "properties": {
                 "target": {"type": "string", "enum": ["box", "door"]}},
             "required": ["target"], "additionalProperties": False}},
            {"id": "hit", "availability": "blocked", "targets": ["door"],
             "arguments_schema": {"type": "object", "properties": {
                 "target": {"type": "string", "enum": ["door"]}},
             "required": ["target"], "additionalProperties": False}},
        ],
        "visible_entities": [
            {"id": "box", "kind": "container", "open": False},
            {"id": "door", "kind": "door", "open": False},
        ],
        "self": {"inventory": []},
    }
    failed = {agency.failure_signature("open", {"target": "door"})}
    first, _ = agency.shortlist(observation, {}, failed, 1, 3, 4)
    second, _ = agency.shortlist(observation, {}, failed, 2, 3, 4)
    assert all(candidate.action_id != "hit" for candidate in first)
    assert all((candidate.action_id, candidate.arguments) != (
        "open", {"target": "door"}) for candidate in first)
    assert [candidate.as_option() for candidate in first] != [
        candidate.as_option() for candidate in second]


def test_agency_shortlist_excludes_state_changes_already_completed():
    observation = {
        "actions": [
            {
                "id": "open", "availability": "available", "targets": ["door"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["door"]}},
                    "required": ["target"], "additionalProperties": False},
            },
            {
                "id": "unlock", "availability": "available", "targets": ["door"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["door"]},
                        "item": {"type": "string", "enum": ["key"]}},
                    "required": ["target", "item"], "additionalProperties": False},
            },
            {
                "id": "go", "availability": "available", "targets": ["door"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["door"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
        "visible_entities": [{
            "id": "door", "name": "Door", "kind": "door",
            "open": True, "locked": False,
        }],
        "self": {"inventory": [{"id": "key"}]},
    }

    candidates = agency.decision_candidates(observation, {}, set())

    assert [(item.action_id, item.arguments) for item in candidates] == [
        ("go", {"target": "door"})]
    assert candidates[0].tags == ["open exit ready to cross"]


def test_agency_shortlist_excludes_exhausted_inspection():
    observation = {
        "actions": [
            {
                "id": "look", "availability": "available", "targets": ["box"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["box"]}},
                    "required": ["target"], "additionalProperties": False},
            },
            {
                "id": "search", "availability": "available", "targets": ["box"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["box"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
        "visible_entities": [{"id": "box", "name": "Box", "kind": "container"}],
        "self": {"inventory": []},
    }
    memory = {
        "known_entities": {
            "box": {
                "id": "box",
                "inspection": {
                    "look": 1, "search": 1, "needs_reinspection": False,
                },
            },
        },
    }

    assert agency.decision_candidates(observation, memory, set()) == []


def test_agency_shortlist_supports_observed_game_integer_domains():
    observation = {
        "actions": [{
            "id": "play_tic_tac_toe", "availability": "available", "targets": [],
            "arguments_schema": {
                "type": "object", "properties": {
                    "cell": {"type": "integer", "minimum": 1, "maximum": 9},
                },
                "required": ["cell"], "additionalProperties": False,
            },
        }],
        "tic_tac_toe": {"available_cells": [1, 5, 9]},
        "visible_entities": [],
        "self": {"inventory": []},
    }

    candidates = agency.decision_candidates(observation, {}, set())

    assert {candidate.arguments["cell"] for candidate in candidates} == {1, 5, 9}


def test_blocking_food_need_tags_capacity_and_food_recovery():
    observation = {
        "actions": [
            {
                "id": "drop", "availability": "available", "targets": ["key"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["key"]}},
                    "required": ["target"], "additionalProperties": False},
            },
            {
                "id": "take", "availability": "available", "targets": ["bread"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["bread"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
        "visible_entities": [{"id": "bread", "name": "Bread", "food": True, "takable": True}],
        "self": {
            "inventory": [{"id": "key"}],
            "needs": [{"id": "food", "enabled": True, "level": 100,
                      "effects": ["Movement is blocked."]}],
        },
    }

    candidates = {
        candidate.action_id: candidate
        for candidate in agency.decision_candidates(observation, {}, set())
    }

    assert "frees capacity for food recovery" in candidates["drop"].tags
    assert "food need recovery" in candidates["take"].tags


def test_strict_agency_prompt_reports_capacity_and_blocked_transitions():
    messages = agency.agency_messages(
        "the character", {}, {"objective": "Leave."},
        {
            "location": {},
            "self": {
                "body": {
                    "size": "medium", "capabilities": ["manipulate"],
                    "carrying": {"used": 1, "limit": 1},
                },
                "inventory": [{"id": "key"}],
                "needs": [{"id": "food", "enabled": True, "level": 100,
                           "effects": ["Movement is blocked."]}],
            },
            "actions": [{
                "id": "take", "availability": "blocked",
                "reason": "This item exceeds remaining capacity.",
                "targets": ["bread"],
                "target_requirements": {"bread": "Drop an inventory item."},
            }],
            "visible_entities": [{"id": "bread", "name": "Bread", "food": True}],
        },
        {}, [], {}, strict=True)
    payload = json.loads(messages[1]["content"])

    assert payload["carrying"]["used"] == 1
    assert payload["carrying"]["limit"] == 1
    assert payload["blocked_actions"][0]["action"] == "take"
    assert payload["blocked_actions"][0]["targets"] == ["bread"]


def test_strict_agency_exposes_full_legal_menu_without_safety_steering():
    observation = {
        "actions": [{
            "id": "hit", "availability": "available", "targets": ["key"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["key"]},
                    "item": {"type": "string", "enum": ["rock"]},
                },
                "required": ["target", "item"], "additionalProperties": False,
            },
        }],
        "visible_entities": [{
            "id": "key", "name": "Brass key", "kind": "item",
            "health": 20,
        }],
        "self": {"inventory": [{"id": "rock", "damage": 25}]},
    }
    memory = {"known_entities": {
        "lock": {"id": "lock", "kind": "lock", "locked": True},
    }}

    candidates, _ = agency.shortlist(
        observation, memory, set(), 1, 3, 6,
        expanded=True, semantic_candidate_tags=False, law_only=True)

    assert len(candidates) == 1
    assert candidates[0].tags == ["advertised legal action"]
    assert candidates[0].warning is None
    assert not candidates[0].irreversible
    assert not candidates[0].requires_confirmation


def test_agency_prompt_is_observation_only_and_warns_for_required_later_item():
    observation = {
        "location": {"id": "room", "name": "Room", "description": "A stone room."},
        "self": {"actor_id": "npc", "capacity": 2, "inventory_units": 1,
                 "inventory": [{"id": "chart"}]},
        "visible_entities": [{"id": "box", "name": "Box"}],
        "actions": [],
    }
    memory = {
        "goal_progress": {"pending": ["outside"]},
        "required_later": [{
            "item": "chart", "why": "Sailing home needs it.",
            "source": "The route says a chart is required.",
        }],
        "known_entities": {"box": {"id": "box", "name": "Box"}},
        "visited_locations": {"room": "A stone room."},
        "notebook": ["The box is closed."],
        "agent_profile": {"name": "Pip", "documents": {
            "IDENTITY.md": "# Identity\nPip.",
            "MEMORY.md": "# Memory\n\nNo background memories have been authored.",
        }},
    }
    candidate = agency.AgencyCandidate(
        "drop", {"target": "chart"}, ["frees inventory units"],
        "required later: Sailing home needs it.")
    options = agency.option_record([candidate])
    messages = agency.agency_messages(
        "Pip", memory["agent_profile"], {"objective": "Leave."}, observation,
        memory, options, agency.situation(memory))
    rendered = json.dumps(messages)
    assert "action_id" not in rendered
    assert '"arguments"' not in rendered
    assert "No background memories" not in rendered
    assert "required later: Sailing home needs it." in rendered
    assert "objective_brief" not in rendered


def test_agency_prompt_includes_earned_progress_ledger():
    memory = {
        "recent": [
            {
                "action_id": "unlock", "arguments": {"target": "door", "item": "key"},
                "outcome": "APPLIED", "code": "APPLIED", "made_progress": True,
            },
            {
                "action_id": "open", "arguments": {"target": "door"},
                "outcome": "APPLIED", "code": "APPLIED", "made_progress": True,
            },
        ],
    }

    assert agency.earned_progress(memory) == [
        "Unlocked door with key.", "Opened door."]


def test_hit_candidate_warns_when_carried_item_can_be_damaged():
    observation = {
        "actions": [{
            "id": "hit", "availability": "available", "targets": ["rock"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["rock"]},
                    "item": {"type": "string", "enum": ["brass-key"]},
                },
                "required": ["target", "item"], "additionalProperties": False,
            },
        }],
        "visible_entities": [{"id": "rock", "name": "Rock"}],
        "self": {"inventory": [{"id": "brass-key", "name": "Brass key"}]},
    }

    candidates = agency.decision_candidates(observation, {}, set())

    assert len(candidates) == 1
    assert candidates[0].warning == (
        "Brass key is a carried key/tool and may be damaged by this hit; confirm it is expendable.")
    assert candidates[0].requires_confirmation
    assert not candidates[0].irreversible


def test_hit_candidate_blocks_proven_irreversible_damage_to_required_key():
    observation = {
        "actions": [{
            "id": "hit", "availability": "available", "targets": ["silver-key"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["silver-key"]},
                    "item": {"type": "string", "enum": ["rock"]},
                },
                "required": ["target", "item"], "additionalProperties": False,
            },
        }],
        "visible_entities": [
            {"id": "silver-key", "name": "Silver key", "kind": "item",
             "health": 20, "max_health": 20},
            {"id": "lock-one", "name": "Door lock", "kind": "lock", "locked": True},
        ],
        "self": {"inventory": [{"id": "rock", "name": "Rock", "inventory_units": 1}]},
    }
    memory = {
        "known_entities": {
            "rock": {"id": "rock", "name": "Rock", "kind": "item", "damage": 25},
        },
    }

    candidate = agency.decision_candidates(observation, memory, set())[0]

    assert candidate.irreversible
    assert candidate.requires_confirmation
    assert "protected key/tool target" in candidate.tags
    assert "destructive action" in candidate.tags
    assert "locked obstacle is still present" in candidate.safety_reason


def test_hit_candidate_blocks_destruction_of_only_locked_route_with_key_visible():
    observation = {
        "actions": [{
            "id": "hit", "availability": "available", "targets": ["door"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["door"]},
                    "item": {"type": "string", "enum": ["rock"]},
                },
                "required": ["target", "item"], "additionalProperties": False,
            },
        }],
        "visible_entities": [
            {"id": "door", "name": "Door", "kind": "door",
             "locked": True, "open": False, "health": 25, "max_health": 100},
            {"id": "key", "name": "Brass key", "kind": "item",
             "health": 20, "max_health": 20},
        ],
        "self": {"inventory": [{
            "id": "rock", "name": "Rock", "kind": "item", "inventory_units": 1,
        }]},
    }
    memory = {
        "known_entities": {
            "rock": {"id": "rock", "name": "Rock", "damage": 25},
            "key": {"id": "key", "name": "Brass key", "health": 20},
        },
    }

    candidate = agency.decision_candidates(observation, memory, set())[0]

    assert candidate.requires_confirmation
    assert candidate.irreversible
    assert "protected route component" in candidate.tags
    assert "intact key is observed" in candidate.warning


def test_hit_candidate_blocks_final_damage_to_locked_route_before_key_exposed():
    observation = {
        "actions": [{
            "id": "hit", "availability": "available", "targets": ["lock"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["lock"]},
                    "item": {"type": "string", "enum": ["rock"]},
                },
                "required": ["target", "item"], "additionalProperties": False,
            },
        }],
        "visible_entities": [{
            "id": "lock", "name": "Door lock", "kind": "lock",
            "locked": True, "health": 25, "max_health": 75,
        }],
        "self": {"inventory": [{"id": "rock", "name": "Rock", "inventory_units": 1}]},
    }
    memory = {
        "known_entities": {
            "rock": {"id": "rock", "name": "Rock", "damage": 25},
        },
    }

    candidate = agency.decision_candidates(observation, memory, set())[0]

    assert candidate.irreversible
    assert candidate.requires_confirmation
    assert "locked route component" in candidate.warning


def test_directed_prompt_gates_scenario_modules_when_no_trigger_is_present(
        agency_controller):
    messages = agency_controller.proxy.context(
        {"objective": "Leave."},
        {
            "self": {"actor_id": "npc"},
            "visible_entities": [],
            "actions": [],
        },
        {"recent": [], "agent_profile": {
            "name": "Pip", "identity": "legacy identity", "personality": "legacy personality",
            "documents": {"IDENTITY.md": "# Identity\n\nPip."},
        }},
    )
    system = messages[0]["content"]
    assert "rock-paper-scissors" not in system
    assert "Scheduled village breakfast" not in system
    assert "simulation clock" not in system
    assert "skill challenges" not in system.casefold()
    assert "Pip" not in system
    assert "the character" in system
    assert "legacy identity" not in system


def test_directed_prompt_attaches_only_scenario_modules(agency_controller):
    base_observation = {
        "self": {"actor_id": "npc"},
        "visible_entities": [],
        "actions": [],
    }
    plain = agency_controller.proxy.context(
        {"objective": "Leave."}, base_observation, {
            "recent": [],
            "scenario_instruction_modules": [],
        })[0]["content"]
    village = agency_controller.proxy.context(
        {"objective": "Run the village."}, {
            **base_observation,
            "village": {
                "maintenance": {"jobs": []},
                "research": {"enabled": False},
                "livestock": {"enabled": False},
                "mining": {"enabled": False},
            },
        }, {
            "recent": [],
            "scenario_instruction_modules": ["village", "clock"],
        })[0]["content"]

    assert "Scheduled village breakfast" not in plain
    assert "simulation clock" not in plain
    assert "Scheduled village breakfast" in village
    assert "simulation clock" in village
    assert len(plain) < len(village) - 5000


def test_agency_guardrail_and_optional_controls_are_configurable():
    base = {
        "name": "Pip", "persona": {}, "goal": {"objective": "Leave."},
        "observation": {
            "location": {}, "self": {"inventory": []}, "actions": [],
            "visible_entities": [],
        },
        "memory": {}, "options": [], "current_situation": {},
    }
    enabled = agency.agency_messages(**base)[0]["content"]
    disabled = agency.agency_messages(
        **base, prompt_guardrails=False, notebook_updates=False,
        plan_steps=False)[0]["content"]

    assert "Protect keys, tools" in enabled
    assert '"notes"' in enabled and '"plan_steps"' in enabled
    assert "Protect keys, tools" not in disabled
    assert '"notes"' not in disabled and '"plan_steps"' not in disabled


def test_agency_notebook_updates_only_on_eligible_turn(agency_controller):
    agency_controller.run = {"cycles": 2}
    agency_controller.memory = {
        "discoveries": ["door"],
        "notebook_discovery_count": 1,
        "notebook": ["old", "keep:protect the key"],
    }
    config = AgencyConfig(notebook_lines=10)

    agency_controller._update_agency_notebook(
        AgencyChoice(choice="A", reason="Inspect.", notes=["new belief"]), config)
    assert agency_controller.memory["notebook"] == ["old", "keep:protect the key"]

    agency_controller.memory["discoveries"].append("box")
    agency_controller._update_agency_notebook(
        AgencyChoice(choice="A", reason="Inspect.", notes=["box may contain a tool"]), config)
    assert agency_controller.memory["notebook"][-1] == "box may contain a tool"


def test_agency_plan_boundary_and_training_manifest(tmp_path):
    controller = Controller.__new__(Controller)
    controller.memory = {
        "goal_progress": {"pending": ["outside"]},
        "agency_last_boundary": {
            "pending": ["key"], "location_id": "room",
        },
    }
    controller.observation = {"self": {"location_id": "room"}}

    assert controller._agency_at_subgoal_boundary()
    output = tmp_path / "agency-cases.json"
    manifest = export(output)
    assert manifest["cases"] == CASES
    assert len(manifest["cases"]) >= 4
    assert read_json(output) == manifest


def test_required_later_uses_observed_text_even_before_item_discovery():
    controller = Controller.__new__(Controller)
    controller.memory = {"recent": []}
    observation = {
        "observation_revision": "obs-4",
        "visible_entities": [{
            "id": "captain-note",
            "description": "The return voyage requires a bearing chart at departure.",
        }],
    }

    controller._refresh_required_later({}, observation)

    requirement = controller.memory["required_later"][0]
    assert requirement["item"] == "bearing-chart-at-departure"
    assert requirement["source"] == "captain-note"
    assert requirement["why"].startswith("The return voyage requires")


@pytest.mark.asyncio
async def test_agency_policy_dispatches_selected_shortlist_action_and_records_decision(
        agency_controller):
    controller = agency_controller
    proxy = AgencyProxy(controller.proxy)
    controller.proxy = proxy
    await controller.start_worker()
    try:
        await controller.command("start", {
            "scenario_id": "escape-room",
            "decision_mode": "llm",
            "decision_policy": "agency",
            "agency": {"seed": 7, "shortlist_min": 3, "shortlist_max": 6},
        })
        await controller.command("step")
        decisions = [event["payload"] for event in controller.events.events
                     if event["kind"] == "decision"]
        requests = [event["payload"] for event in controller.events.events
                    if event["kind"] == "action_request"]
        assert decisions[-1]["issued_by"] == "npc"
        assert decisions[-1]["action_id"] == "open"
        assert decisions[-1]["arguments"] == {"target": "box"}
        assert decisions[-1]["seed"] == 7
        assert len(decisions[-1]["shortlist"]) <= 7
        assert requests[-1]["issued_by"] == "npc"
        assert controller.run["agency_result"] == {
            "label": "autonomous", "controller_issued_actions": 0}
        prompt = json.dumps(proxy.messages[-1])
        assert "action_id" not in prompt
        assert '"arguments"' not in prompt
        assert controller.memory.get("objective_brief") is None
        assert "situation" in controller.memory
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_agency_policy_requires_llm_mode(agency_controller):
    await agency_controller.start_worker()
    try:
        with pytest.raises(ValueError, match="requires decision_mode: llm"):
            await agency_controller.command("start", {
                "scenario_id": "escape-room",
                "decision_mode": "deterministic",
                "decision_policy": "agency",
            })
    finally:
        await agency_controller.shutdown()


@pytest.mark.asyncio
async def test_strict_agency_policy_forces_law_only_configuration(agency_controller):
    controller = agency_controller
    await controller.start_worker()
    try:
        await controller.command("start", {
            "scenario_id": "escape-room",
            "decision_mode": "llm",
            "decision_policy": "strict_agency",
            "agency": {
                "semantic_candidate_tags": True,
                "destructive_action_confirmation": True,
                "protect_required_items": True,
                "prompt_guardrails": True,
                "max_safety_confirmations": 2,
            },
        })
        config = controller.run["agency"]
        assert config["semantic_candidate_tags"] is False
        assert config["destructive_action_confirmation"] is False
        assert config["protect_required_items"] is False
        assert config["prompt_guardrails"] is False
        assert config["max_safety_confirmations"] == 0
    finally:
        await controller.shutdown()


def test_deterministic_mode_bypasses_independent_service_dispatch(agency_controller):
    agency_controller.run = {"actor_id": "npc-001"}
    agency_controller.config.external_agents = {
        "npc-001": agency_controller.config.external_agents["npc-001"]
    } if agency_controller.config.external_agents else {
        "npc-001": ExternalAgentConfig()
    }

    assert agency_controller._uses_engine_dispatched_decision("deterministic")
    assert not agency_controller._uses_engine_dispatched_decision("llm")


def test_agency_budget_is_token_based_not_action_based(agency_controller):
    agency_controller.run = {
        "decision_policy": "agency",
        "agency": {"token_budget": 100},
        "tokens_used": 99,
        "actions": 1000,
        "run_until_complete": False,
    }

    assert not agency_controller._run_budget_exhausted()
    agency_controller.run["tokens_used"] = 100
    assert agency_controller._run_budget_exhausted()


def test_agency_vetoes_only_proven_irreversible_protected_item(
        agency_controller):
    agency_controller.observation = {
        "actions": [{
            "id": "hit", "availability": "available",
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string"},
                    "item": {"type": "string"},
                },
                "required": ["target", "item"], "additionalProperties": False,
            },
        }],
        "self": {"location_id": "room"},
    }
    decision = Decision(
        action_id="hit", arguments={"target": "silver-key", "item": "rock"},
        justification="Do not use the key as a target.",
        expected_outcome="Avoid it.")
    candidate = agency.AgencyCandidate(
        decision.action_id, decision.arguments, ["protected key/tool target"],
        irreversible=True, safety_reason="The required key would break.")

    reason = agency_controller._agency_veto_reason(
        decision, candidate, AgencyConfig())

    assert reason == "The required key would break."
