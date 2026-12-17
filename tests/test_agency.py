import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from npc_sim import agency
from npc_sim.controller import Controller
from npc_sim.models import (
    AgencyChoice, AgencyConfig, AgencyDependencyPlan, AppConfig, Decision,
    ExternalAgentConfig,
)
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
        return AgencyChoice(
            choice=selected, reason="Open the visible container.",
            route_intent={
                "kind": "explore_frontier", "target_id": "box",
                "evidence": "The box is a visible untried container.",
                "reason": "Inspect the box for useful progress.",
            }), {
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


def test_agency_shortlist_keeps_unchanged_chest_search_exhausted():
    observation = {
        "actions": [{
            "id": "search", "availability": "available", "targets": ["green-chest"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["green-chest"]}},
                "required": ["target"], "additionalProperties": False},
        }],
        "visible_entities": [{
            "id": "green-chest", "kind": "container", "open": True, "locked": False,
        }],
        "self": {"location_id": "old-workshop", "inventory": []},
    }
    chest = dict(observation["visible_entities"][0])
    chest["last_seen_location"] = "old-workshop"
    chest["inspection"] = {
        "count": 1, "search": 1, "needs_reinspection": True,
        "invalidated_by": "world_change",
        "state_fingerprint": agency.inspection_state_fingerprint(chest),
    }
    memory = {
        "known_entities": {"green-chest": chest},
        "recent": [{
            "action_id": "go", "outcome": "APPLIED", "made_progress": False,
        }],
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


def test_direct_need_preflight_prefers_carried_food_before_drop(
        agency_controller):
    observation = {
        "location": {"id": "workshop", "description": "A dusty workshop."},
        "actions": [
            {
                "id": "eat", "availability": "available", "targets": ["bread"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["bread"]}},
                    "required": ["target"], "additionalProperties": False},
            },
            {
                "id": "drop", "availability": "available", "targets": ["bread"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["bread"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
        "visible_entities": [{
            "id": "bread", "name": "Bread roll", "food": True, "kind": "item",
        }],
        "self": {
            "location_id": "workshop",
            "inventory": [{"id": "bread", "name": "Bread roll", "food": True}],
            "needs": [{
                "id": "food", "enabled": True, "level": 100,
                "effects": ["Movement is blocked."],
            }],
        },
    }
    memory = {
        "goal_progress": {"pending": []},
        "known_entities": {
            "bread": {"id": "bread", "name": "Bread roll", "food": True},
        },
        "recent": [],
        "agent_profile": {"name": "Traveler", "documents": {}},
    }
    opportunities = agency.direct_need_opportunities(observation)
    messages = agency.agency_messages(
        "Traveler", memory["agent_profile"], {"objective": "Leave."},
        observation, memory, [], agency.situation(memory))
    payload = json.loads(messages[1]["content"])
    drop = next(
        candidate for candidate in agency.decision_candidates(
            observation, memory, set())
        if candidate.action_id == "drop")
    agency_controller.observation = observation
    agency_controller.memory = memory
    decision = agency.as_decision(
        drop, AgencyChoice(
            choice="A", reason="Discard the bread.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "bread",
                "evidence": "Bread is carried and edible.",
                "reason": "Resolve hunger.",
            }))

    assert opportunities == [{
        "need_id": "food",
        "effects": ["Movement is blocked."],
        "target_id": "bread",
        "action_id": "eat",
        "carried": True,
        "visible": True,
        "provenance": (
            "bread is carried; eat is currently advertised for this blocking need."
        ),
    }]
    assert payload["direct_need_opportunities"] == opportunities
    assert drop.warning == (
        "bread can currently satisfy the active food need via eat; "
        "use it first instead of discarding it."
    )
    assert agency_controller._agency_reflection_reason(decision, drop).startswith(
        "bread can satisfy the active food need through eat")


def test_direct_need_preflight_retains_food_acquisition_commitment_after_freeing_capacity(
        agency_controller):
    observation = {
        "location": {"id": "workshop"},
        "actions": [
            {
                "id": "take", "availability": "available",
                "targets": ["bread", "workshop-key"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["bread", "workshop-key"],
                        }},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
        "visible_entities": [
            {
                "id": "bread", "name": "Bread roll", "food": True,
                "kind": "item", "inventory_units": 1,
            },
            {
                "id": "workshop-key", "name": "Iron key",
                "kind": "item", "inventory_units": 1,
            },
        ],
        "self": {
            "location_id": "workshop", "capacity": 1, "inventory_units": 0,
            "inventory": [],
            "body": {"carrying": {"limit": 1, "used": 0}},
            "needs": [{
                "id": "food", "enabled": True, "level": 100,
                "effects": ["Movement is blocked."],
            }],
        },
    }
    memory = {
        "known_entities": {
            "bread": {"id": "bread", "food": True},
            "workshop-key": {
                "id": "workshop-key", "kind": "item",
                "name": "Iron key",
            },
        },
        "goal_progress": {"pending": []},
        "recent": [],
    }
    agency_controller.observation = observation
    agency_controller.memory = memory
    candidates, _ = agency.shortlist(
        observation, memory, set(), 7, 3, 6)
    bread = next(
        candidate for candidate in candidates
        if candidate.action_id == "take"
        and candidate.arguments == {"target": "bread"})
    key = next(
        candidate for candidate in candidates
        if candidate.action_id == "take"
        and candidate.arguments == {"target": "workshop-key"})

    assert "direct blocking-need action" in bread.tags
    reason = agency_controller._agency_reflection_reason(
        agency.as_decision(
            key, AgencyChoice(
                choice="A", reason="Pick up the key again.",
                route_intent={
                    "kind": "resolve_observed_prerequisite",
                    "target_id": "workshop-key",
                    "evidence": "The key is visible.",
                    "reason": "Prepare the door.",
                })),
        key)

    assert reason and "direct earned action: take bread" in reason


def test_direct_need_preflight_allows_drop_that_frees_capacity_for_food(
        agency_controller):
    observation = {
        "actions": [
            {
                "id": "take", "availability": "available", "targets": ["bread"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["bread"]}},
                    "required": ["target"], "additionalProperties": False},
            },
            {
                "id": "drop", "availability": "available",
                "targets": ["workshop-key"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["workshop-key"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
        "visible_entities": [
            {
                "id": "bread", "name": "Bread roll", "food": True,
                "kind": "item", "inventory_units": 1,
            },
            {
                "id": "workshop-key", "name": "Iron key",
                "kind": "item", "inventory_units": 1,
            },
        ],
        "self": {
            "location_id": "workshop",
            "inventory": [{
                "id": "workshop-key", "name": "Iron key", "inventory_units": 1,
            }],
            "body": {"carrying": {"limit": 1, "used": 1}},
            "needs": [{
                "id": "food", "enabled": True, "level": 100,
                "effects": ["Movement is blocked."],
            }],
        },
    }
    memory = {
        "known_entities": {
            "bread": {"id": "bread", "food": True},
            "workshop-key": {
                "id": "workshop-key", "kind": "item", "name": "Iron key",
            },
        },
        "goal_progress": {"pending": []},
        "recent": [],
    }
    agency_controller.observation = observation
    agency_controller.memory = memory
    candidate = next(
        item for item in agency.decision_candidates(observation, memory, set())
        if item.action_id == "drop")
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Free capacity for the bread.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "bread",
                "evidence": "Bread is visible and hunger blocks movement.",
                "reason": "Make room to acquire the food.",
            }))

    assert agency_controller._agency_reflection_reason(decision, candidate) is None


def test_escape_lock_plan_prefers_unopened_container_before_ungrounded_unlock():
    observation = {
        "actions": [
            {"id": "open", "availability": "available", "targets": ["box"]},
            {"id": "unlock", "availability": "available", "targets": ["door"]},
        ],
        "self": {"location_id": "room", "inventory": [{"id": "rock"}], "needs": []},
        "visible_entities": [
            {"id": "door", "kind": "door", "locked": True, "open": False},
            {"id": "lock", "kind": "lock", "locked": True, "key_id": "key"},
            {"id": "box", "kind": "container", "open": False},
        ],
    }
    memory = {
        "known_entities": {
            entity["id"]: entity for entity in observation["visible_entities"]
        },
        "goal_progress": {"pending": [], "completed": []},
    }

    exit_track = next(
        track for track in agency.earned_dependency_tracks(
            {"objective": "Leave the room.", "type": "actor_outside_start_location"},
            observation, memory)
        if track["id"] == "goal:exit")

    assert "unopened container box" in exit_track["blocker"]
    assert exit_track["next_dependency"].startswith("Open the earned container box")


def test_reflection_rejects_wrong_item_and_irreversible_lock_hit(
        agency_controller):
    agency_controller.observation = {
        "self": {
            "location_id": "room",
            "inventory": [{"id": "rock", "damage": 25}],
        },
        "visible_entities": [
            {
                "id": "lock", "kind": "lock", "locked": True,
                "health": 25, "max_health": 75,
            },
            {"id": "box", "kind": "container", "open": False},
        ],
    }
    agency_controller.memory = {
        "known_entities": {
            "lock": {
                "id": "lock", "kind": "lock", "locked": True,
                "health": 25, "max_health": 75,
            },
        },
        "incompatible_item_uses": [{
            "action_id": "unlock", "target": "door", "item": "rock",
        }],
        "recent": [],
        "goal_progress": {"pending": []},
    }
    unlock = agency.AgencyCandidate(
        "unlock", {"target": "door", "item": "rock"}, ["advertised legal action"])
    unlock_decision = agency.as_decision(
        unlock, AgencyChoice(
            choice="A", reason="Try the rock.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "lock",
                "evidence": "The lock is locked.",
                "reason": "Unlock it.",
            }))
    hit = agency.AgencyCandidate(
        "hit", {"target": "lock", "item": "rock"}, ["destructive action"])
    hit_decision = agency.as_decision(
        hit, AgencyChoice(
            choice="B", reason="Break the lock.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "lock",
                "evidence": "The lock remains locked.",
                "reason": "Remove the obstacle.",
            }))

    assert "already been rejected" in \
        agency_controller._agency_reflection_reason(unlock_decision, unlock)
    hit_reason = agency_controller._agency_reflection_reason(
        hit_decision, hit)
    assert "permanently jammed if broken" in hit_reason
    assert "Open the earned container box" in hit_reason


def test_dependency_track_preserves_known_food_source_before_travel():
    observation = {
        "actions": [{"id": "go", "availability": "available", "targets": ["door"]}],
        "self": {
            "location_id": "passage", "inventory": [],
            "needs": [{
                "id": "food", "enabled": True, "level": 85,
                "effects": [],
            }],
        },
        "visible_entities": [
            {"id": "door", "kind": "door", "open": True, "locked": False},
        ],
    }
    memory = {
        "known_entities": {
            "bread": {
                "id": "bread", "food": True, "last_seen_location": "workshop",
            },
        },
        "goal_progress": {"pending": [], "completed": []},
    }

    track = next(
        item for item in agency.earned_dependency_tracks(
            {"objective": "Find a way out.", "type": "actor_at_exit_location"},
            observation, memory)
        if item["id"] == "need:food")

    assert track["evidence"]["source_id"] == "bread"
    assert track["evidence"]["last_seen_location"] == "workshop"
    assert "before committing to travel" in track["next_dependency"]


def test_recovered_need_is_removed_from_dependency_tracks():
    observation = {
        "actions": [],
        "self": {
            "location_id": "workshop", "inventory": [],
            "needs": [{
                "id": "food", "enabled": True, "level": 0,
                "effects": [],
            }],
        },
        "visible_entities": [],
    }
    memory = {
        "known_entities": {},
        "goal_progress": {"pending": [], "completed": []},
    }

    tracks = agency.earned_dependency_tracks(
        {"objective": "Rest.", "type": "none"},
        observation, memory)

    assert all(track["id"] != "need:food" for track in tracks)
    assert agency.direct_need_opportunities(observation) == []


def test_specialized_action_opportunity_replaces_generic_hit(
        agency_controller):
    observation = {
        "actions": [
            {
                "id": "hit", "availability": "available", "targets": ["calibrator"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["calibrator"]},
                        "item": {"type": "string", "enum": ["zero-coupon"]},
                    },
                    "required": ["target", "item"],
                    "additionalProperties": False,
                },
            },
            {
                "id": "zero_reference", "availability": "available",
                "description": "Zero the calibrator with its gauge and coupon.",
                "targets": ["calibrator", "glass-gauge", "zero-coupon"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "instrument": {
                            "type": "string", "enum": ["calibrator"],
                        },
                        "gauge": {
                            "type": "string", "enum": ["glass-gauge"],
                        },
                        "coupon": {
                            "type": "string", "enum": ["zero-coupon"],
                        },
                    },
                    "required": ["instrument", "gauge", "coupon"],
                    "additionalProperties": False,
                },
            },
        ],
        "visible_entities": [
            {"id": "calibrator", "kind": "machine"},
            {"id": "zero-coupon", "kind": "item"},
        ],
        "self": {
            "location_id": "metrology-room",
            "inventory": [{"id": "glass-gauge"}],
        },
    }
    agency_controller.observation = observation
    agency_controller.memory = {"recent": [], "goal_progress": {"pending": []}}
    candidate = agency.AgencyCandidate(
        "hit", {"target": "calibrator", "item": "zero-coupon"}, [])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Zero it with force.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "calibrator",
                "evidence": "The calibrator is visible.",
                "reason": "Zero the instrument.",
            }))

    opportunities = agency.specialized_action_opportunities(observation)

    assert opportunities[0]["action_id"] == "zero_reference"
    assert {"calibrator", "glass-gauge", "zero-coupon"} <= set(
        opportunities[0]["earned_related_ids"])
    assert agency_controller._agency_reflection_reason(
        decision, candidate).startswith(
            "Generic hit on calibrator is not a substitute")


def test_reflection_defers_downstream_housing_acquisition(
        agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "metrology-room", "inventory": []},
        "visible_entities": [{"id": "housing", "kind": "item"}],
        "actions": [{
            "id": "zero_reference", "availability": "available",
            "targets": ["calibrator"],
            "description": "Zero the calibrator.",
            "arguments_schema": {
                "type": "object", "properties": {
                    "instrument": {
                        "type": "string", "enum": ["calibrator"],
                    },
                },
                "required": ["instrument"], "additionalProperties": False,
            },
        }],
    }
    agency_controller.memory = {
        "known_entities": {
            "work-order": {
                "id": "work-order",
                "text": (
                    "Prepare a calibrated open movement and seal it in the housing."
                ),
                "inspection": {
                    "read": 1, "last_revision": "obs-5",
                },
            },
        },
        "recent": [],
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "take", {"target": "housing"}, ["available item"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Carry the housing.",
            route_intent={
                "kind": "acquire_known_item",
                "target_id": "housing",
                "evidence": "The housing is visible.",
                "reason": "Prepare it for sealing.",
            }))

    reason = agency_controller._agency_reflection_reason(
        decision, candidate)
    assert "no currently advertised specialized operation consumes it" in reason


def test_reflection_replaces_look_with_first_read_of_visible_document(
        agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "assembly-room", "inventory": []},
        "visible_entities": [{
            "id": "work-order", "kind": "item", "readable": True,
            "name": "Work order",
        }],
        "actions": [],
    }
    agency_controller.memory = {
        "known_entities": {
            "work-order": {
                "id": "work-order", "kind": "item", "readable": True,
                "inspection": {"read": 0, "look": 0},
            },
        },
        "recent": [],
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "look", {"target": "work-order"}, ["observe current state"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Inspect it.",
            route_intent={
                "kind": "acquire_known_item",
                "target_id": "work-order",
                "evidence": "The work order is visible.",
                "reason": "Learn the task.",
            }))

    summaries = agency.unread_document_summaries(
        agency_controller.observation, agency_controller.memory)
    assert summaries == [{
        "id": "work-order",
        "name": "Work order",
        "reason": (
            "Visible readable material has not been read by this actor; use read "
            "to obtain its instructions before irreversible work."
        ),
    }]
    assert "is readable and unread; read it" in \
        agency_controller._agency_reflection_reason(decision, candidate)


def test_reflection_rejects_power_cycle_without_ready_operation(
        agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "metrology-room", "inventory": []},
        "visible_entities": [{"id": "calibrator"}],
        "actions": [{
            "id": "zero_reference", "availability": "available",
            "description": "Zero the calibrator.",
            "targets": ["calibrator"],
            "arguments_schema": {
                "type": "object", "properties": {},
                "required": [], "additionalProperties": False,
            },
        }],
    }
    agency_controller.memory = {
        "recent": [{
            "action_id": "plug", "arguments": {"target": "calibrator"},
        }],
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "unplug", {"target": "calibrator"}, ["advertised action"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Change power.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "calibrator",
                "evidence": "The calibrator is visible.",
                "reason": "Prepare calibration.",
            }))

    reason = agency_controller._agency_reflection_reason(decision, candidate)
    assert "reverses a recent power transition" in reason
    assert "zero_reference" in reason


def test_reflection_checks_travel_before_resolving_known_hunger(
        agency_controller):
    agency_controller.observation = {
        "self": {
            "location_id": "workshop", "inventory": [], "needs": [{
                "id": "food", "enabled": True, "level": 85, "effects": [],
            }],
        },
    }
    agency_controller.memory = {
        "known_entities": {
            "bread": {
                "id": "bread", "food": True, "last_seen_location": "workshop",
            },
        },
        "recent": [],
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "go", {"target": "workshop-door"}, ["open exit ready to cross"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Leave now.",
            route_intent={
                "kind": "return_to_objective_location",
                "target_id": "workshop-door",
                "evidence": "The exit is visible.",
                "reason": "Leave.",
            }))

    assert agency_controller._agency_reflection_reason(
        decision, candidate).startswith(
            "Travel would leave an active food need unresolved")


def test_reflection_blocks_irreversible_discard_of_retained_instruction_item(
        agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "assembly-room", "inventory": []},
    }
    agency_controller.memory = {
        "known_entities": {
            "reference-card": {
                "id": "reference-card",
                "text": (
                    "Keep the gauge in hand while calibrating; a sealed housing "
                    "cannot be calibrated."
                ),
                "inspection": {
                    "read": 1, "last_revision": "obs-12",
                },
            },
        },
        "recent": [],
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "discard_reference", {"target": "glass-gauge"}, ["discard reference"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="It is no longer needed.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "reference-card",
                "evidence": "The reference instructions were read.",
                "reason": "Clean up the item.",
            }))

    reason = agency_controller._agency_reflection_reason(decision, candidate)
    assert reason.startswith("IRREVERSIBLE:")
    assert "glass-gauge" in reason
    assert "reference-card" in reason


def test_reflection_blocks_form_rotor_without_bonded_tooling(
        agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "assembly-room", "inventory": []},
    }
    agency_controller.memory = {
        "known_entities": {
            "tooling-card": {
                "id": "tooling-card",
                "text": (
                    "Bond the glass disc to the arbor to make a forming mandrel. "
                    "Form the rotor with the forming mandrel."
                ),
                "inspection": {
                    "read": 1, "last_revision": "obs-12",
                },
            },
        },
        "recent": [],
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "form_rotor", {
            "blank": "rotor-blank",
            "support": "arbor",
            "machine": "forming-press",
        }, ["advertised action"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Form it now.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "forming-press",
                "evidence": "The press is visible.",
                "reason": "Form the rotor.",
            }))

    reason = agency_controller._agency_reflection_reason(
        decision, candidate)
    assert reason.startswith("IRREVERSIBLE:")
    assert "forming-mandrel" in reason


def test_read_instructions_derive_forming_tool_sequence():
    observation = {
        "self": {"location_id": "assembly-room", "inventory": []},
        "visible_entities": [
            {"id": "bonding-lamp", "power": "off", "plugged_into": None},
            {"id": "forming-press", "power": "on",
             "plugged_into": "workshop-socket"},
        ],
        "actions": [],
    }
    memory = {
        "known_entities": {
            "tooling-card": {
                "id": "tooling-card",
                "text": (
                    "Bond it to the arbor to make a forming mandrel. "
                    "Form the rotor under power."
                ),
                "inspection": {
                    "read": 1, "last_revision": "obs-12",
                },
            },
            "glass-disc": {"id": "glass-disc"},
            "arbor": {"id": "arbor"},
            "rotor-blank": {"id": "rotor-blank"},
        },
    }

    operations = agency.earned_instruction_operations(observation, memory)

    assert operations[0]["id"] == "prepare-forming-mandrel"
    assert operations[0]["current_state"]["forming_mandrel_present"] is False
    assert operations[0]["next_steps"][0].startswith(
        "Turn off and unplug the forming-press")
    assert "Do not use form_rotor" in operations[0]["next_steps"][-1]


def test_completed_key_use_prevents_agency_reacquisition():
    observation = {
        "actions": [{
            "id": "take", "availability": "available", "targets": ["workshop-key"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["workshop-key"]}},
                "required": ["target"], "additionalProperties": False},
        }],
        "visible_entities": [{
            "id": "workshop-key", "kind": "item", "name": "Iron key",
        }],
        "self": {"inventory": [], "location_id": "workshop"},
    }
    memory = {
        "known_entities": {"workshop-key": {
            "id": "workshop-key", "kind": "item", "name": "Iron key",
        }},
        "exhausted_item_uses": ["workshop-key"],
        "recent": [],
    }

    assert agency.decision_candidates(observation, memory, set()) == []


def test_dependency_tracks_keep_parallel_food_and_exit_plans():
    goal = {
        "objective": "Find a way out.",
        "type": "actor_at_exit_location",
    }
    observation = {
        "actions": [
            {"id": "eat", "availability": "available", "targets": ["bread"]},
            {"id": "unlock", "availability": "available", "targets": ["door-lock"]},
        ],
        "self": {
            "location_id": "workshop",
            "inventory": [{"id": "bread", "food": True}],
            "needs": [{
                "id": "food", "enabled": True, "level": 100,
                "effects": ["Movement is blocked."],
            }],
        },
        "visible_entities": [
            {
                "id": "workshop-door", "kind": "door", "open": False,
                "locked": True, "lock_id": "door-lock",
            },
            {
                "id": "door-lock", "kind": "lock", "locked": True,
                "key_id": "workshop-key",
            },
            {"id": "workshop-key", "kind": "item"},
            {"id": "bread", "kind": "item", "food": True},
        ],
    }
    memory = {
        "known_entities": {
            entity["id"]: entity for entity in observation["visible_entities"]
        },
        "goal_progress": {"pending": [], "completed": []},
        "recent": [],
    }

    tracks = agency.earned_dependency_tracks(goal, observation, memory)

    need = next(track for track in tracks if track["id"] == "need:food")
    exit_track = next(track for track in tracks if track["id"] == "goal:exit")
    assert all(track["id"] != "goal:objective" for track in tracks)
    assert need["next_dependency"] == "Satisfy food with carried bread through eat."
    assert need["plan"][-1] == "Recheck movement availability after need recovery."
    assert "workshop-key" in exit_track["next_dependency"]
    assert exit_track["evidence"]["key_id"] == "workshop-key"
    assert exit_track["persist_until"].startswith("World verification completes")


def test_read_instruction_creates_objective_track():
    observation = {
        "actions": [],
        "self": {"location_id": "room", "inventory": [], "needs": []},
        "visible_entities": [],
    }
    memory = {
        "known_entities": {
            "work-order": {
                "id": "work-order",
                "name": "Work order",
                "text": "Assemble the relay, then commission it in the cradle.",
                "inspection": {
                    "read": 1, "last_revision": "obs-2",
                },
            },
        },
        "goal_progress": {"pending": [], "completed": []},
    }

    track = next(
        item for item in agency.earned_dependency_tracks(
            {"objective": "Explore.", "type": "none"},
            observation, memory)
        if item["id"] == "instruction:work-order"
    )

    assert track["evidence"]["document_id"] == "work-order"
    assert "Assemble the relay" in track["evidence"]["instruction_text"]
    assert track["next_dependency"].startswith(
        "Derive the next concrete, currently executable requirement")


def test_dependency_track_uses_earned_locked_action_requirement():
    goal = {
        "objective": "Find a way out.",
        "type": "actor_at_exit_location",
    }
    observation = {
        "actions": [{
            "id": "open", "availability": "unknown",
            "targets": ["workshop-door"],
            "target_requirements": {
                "workshop-door": "The container or door is locked; unlock it first.",
            },
        }],
        "self": {"location_id": "workshop", "inventory": [], "needs": []},
        "visible_entities": [{
            "id": "workshop-door", "kind": "door", "open": False,
        }],
    }
    memory = {
        "known_entities": {
            "workshop-door": {
                "id": "workshop-door", "kind": "door", "open": False,
            },
        },
        "goal_progress": {"pending": ["objective"], "completed": []},
    }

    track = agency.earned_dependency_tracks(
        goal, observation, memory)[0]

    assert track["id"] == "goal:exit"
    assert track["evidence"]["locked"] is True
    assert track["next_dependency"] == "Find the earned prerequisite for the locked exit."
    assert "Cross workshop-door when it is open." in track["plan"]


def test_jammed_container_creates_persistent_obstacle_objective():
    observation = {
        "actions": [
            {"id": "hit", "availability": "available", "targets": ["cabinet"]},
        ],
        "self": {
            "location_id": "workshop",
            "inventory": [{"id": "mallet", "name": "Mallet", "damage": 20}],
            "needs": [],
        },
        "visible_entities": [{
            "id": "cabinet", "name": "Wooden cabinet", "kind": "container",
            "jammed": True, "open": False, "broken": False,
        }],
    }
    memory = {
        "known_entities": {
            "cabinet": observation["visible_entities"][0],
        },
        "goal_progress": {"pending": [], "completed": []},
    }

    track = next(
        item for item in agency.earned_dependency_tracks(
            {"objective": "Find a way out.", "type": "actor_at_exit_location"},
            observation, memory)
        if item["id"] == "obstacle:cabinet"
    )

    assert track["objective"] == "Unjam Wooden cabinet."
    assert "carried tool mallet" in track["next_dependency"]
    assert track["evidence"]["jammed"] is True
    assert track["persist_until"].startswith("Observation shows the jam removed")


def test_post_action_reconciliation_emits_updated_tracks(agency_controller):
    agency_controller.run = {
        "decision_policy": "agency",
        "actor_id": "npc-001",
        "goal": {"objective": "Find a way out.", "type": "actor_at_exit_location"},
    }
    agency_controller.observation = {
        "actions": [],
        "self": {"actor_id": "npc-001", "location_id": "workshop",
                 "inventory": [], "needs": []},
        "visible_entities": [{
            "id": "workshop-door", "kind": "door", "open": True, "locked": False,
        }],
    }
    agency_controller.memory = {
        "known_entities": {},
        "goal_progress": {"pending": [], "completed": []},
        "dependency_tracks": [],
    }
    events = []
    agency_controller.emit = lambda kind, payload: events.append((kind, payload))

    tracks = agency_controller._refresh_agency_dependency_tracks(
        phase="post_action",
        request={"action_id": "open", "arguments": {"target": "workshop-door"}},
        result={"outcome": "APPLIED", "code": "APPLIED"})

    assert tracks
    reconciliation = next(
        payload for kind, payload in events
        if kind == "agency_post_action_reconciliation"
    )
    assert reconciliation["action_id"] == "open"
    assert reconciliation["outcome"] == "APPLIED"
    assert reconciliation["changed_tracks"][0]["change"] == "created"
    assert reconciliation["tracks"] == tracks


def test_agency_tracks_are_persisted_as_scenario_objectives(agency_controller):
    agency_controller.run = {
        "decision_policy": "strict_agency",
        "actor_id": "npc-001",
        "goal": {
            "objective": "Recover and deliver both relics.",
            "type": "treasures_returned",
        },
    }
    agency_controller.observation = {
        "observation_revision": "obs-12",
        "actions": [],
        "self": {
            "actor_id": "npc-001",
            "location_id": "gallery",
            "inventory": [],
            "needs": [],
        },
        "visible_entities": [],
    }
    agency_controller.memory = {
        "known_entities": {
            "sun-medallion": {
                "id": "sun-medallion",
                "kind": "item",
                "last_seen_location": "entry-hall",
            },
        },
        "goal_progress": {
            "completed": ["moss-seal"],
            "pending": ["sun-medallion", "copper-bell"],
            "objective_location_id": "entry-hall",
        },
        "dependency_tracks": [],
        "agency_dependency_plans": {},
    }
    agency_controller.emit = lambda *_args, **_kwargs: None

    agency_controller._refresh_agency_dependency_tracks(phase="pre_action")

    objectives = {
        objective["id"]: objective
        for objective in agency_controller.memory["objectives"]
    }
    assert objectives["goal:sun-medallion"]["status"] == "active"
    assert objectives["goal:sun-medallion"]["next_dependency"].startswith(
        "Reach the earned location")
    assert objectives["goal:copper-bell"]["status"] == "active"
    assert objectives["goal:moss-seal"]["status"] == "completed"
    assert all(
        objective["source"] == "agency_dependency_track"
        for objective in objectives.values()
    )


def test_post_action_reconciliation_continues_effective_jam_damage(
        agency_controller):
    agency_controller.run = {
        "decision_policy": "agency",
        "actor_id": "npc-001",
        "goal": {"objective": "Find a way out.", "type": "actor_at_exit_location"},
    }
    agency_controller.observation = {
        "actions": [
            {"id": "hit", "availability": "available", "targets": ["cabinet"]},
        ],
        "self": {
            "actor_id": "npc-001", "location_id": "workshop",
            "inventory": [{"id": "mallet", "damage": 20}], "needs": [],
        },
        "visible_entities": [{
            "id": "cabinet", "name": "Wooden cabinet", "kind": "container",
            "jammed": True, "open": False, "broken": False,
            "health": 20, "max_health": 40,
        }],
    }
    agency_controller.memory = {
        "known_entities": {
            "cabinet": {
                "id": "cabinet", "name": "Wooden cabinet", "kind": "container",
                "jammed": True, "open": False, "broken": False,
                "health": 40, "max_health": 40,
            },
        },
        "goal_progress": {"pending": [], "completed": []},
        "dependency_tracks": [{
            "id": "obstacle:cabinet",
            "objective": "Unjam Wooden cabinet.",
            "next_dependency": "Test a carried tool on the cabinet.",
        }],
        "agency_dependency_plans": {
            "obstacle:cabinet": {
                "track_id": "obstacle:cabinet",
                "steps": ["Try another approach."],
            },
        },
    }
    agency_controller.emit = lambda *_args, **_kwargs: None

    tracks = agency_controller._refresh_agency_dependency_tracks(
        phase="post_action",
        request={"action_id": "hit", "arguments": {
            "target": "cabinet", "item": "mallet"}},
        result={"outcome": "APPLIED", "code": "DAMAGED"})

    obstacle = next(
        track for track in tracks if track["id"] == "obstacle:cabinet")
    assert obstacle["next_dependency"].startswith(
        "Continue the effective damage/unjamming action")
    assert obstacle["evidence"]["continue_effective_action"] is True
    assert "obstacle:cabinet" not in \
        agency_controller.memory["agency_dependency_plans"]


def test_post_action_metadata_change_preserves_authored_instruction_plan(
        agency_controller):
    agency_controller.run = {
        "decision_policy": "strict_agency",
        "actor_id": "npc-001",
        "goal": {"objective": "Do the task.", "type": "none"},
    }
    agency_controller.observation = {
        "actions": [],
        "self": {
            "actor_id": "npc-001", "location_id": "room",
            "inventory": [], "needs": [],
        },
        "visible_entities": [],
    }
    instruction = {
        "id": "instruction:work-order",
        "objective": "Follow the work order.",
        "status": "active",
        "blocker": "Sequence required.",
        "plan": ["Derive the sequence."],
        "next_dependency": (
            "Derive the next concrete, currently executable requirement from the read text."
        ),
        "evidence": {
            "document_id": "work-order",
            "read_revision": "obs-2",
            "instruction_text": "Form the rotor, then fit the spring.",
        },
    }
    agency_controller.memory = {
        "known_entities": {
            "work-order": {
                "id": "work-order", "text": instruction["evidence"]["instruction_text"],
                "inspection": {"read": 1, "last_revision": "obs-1"},
            },
        },
        "goal_progress": {"pending": [], "completed": []},
        "dependency_tracks": [instruction],
        "agency_dependency_plans": {
            "instruction:work-order": {
                "track_id": "instruction:work-order",
                "objective": "Follow the work order.",
                "steps": ["Form the rotor.", "Fit the matched spring."],
                "next_dependency": "Form the rotor.",
            },
        },
    }
    agency_controller.emit = lambda *_args, **_kwargs: None

    agency_controller._refresh_agency_dependency_tracks(
        phase="post_action",
        request={"action_id": "look", "arguments": {"target": "bench"}},
        result={"outcome": "NO_CHANGE", "code": "NO_CHANGE"})

    assert "instruction:work-order" in \
        agency_controller.memory["agency_dependency_plans"]


def test_npc_authored_dependency_plan_is_validated_and_persisted(
        agency_controller):
    agency_controller.run = {
        "decision_policy": "agency",
        "actor_id": "npc-001",
        "goal": {"objective": "Find a way out.", "type": "actor_at_exit_location"},
    }
    agency_controller.observation = {
        "self": {"location_id": "workshop", "inventory": [], "needs": []},
        "visible_entities": [
            {"id": "workshop-door", "kind": "door", "open": False, "locked": True},
        ],
        "actions": [{"id": "open", "targets": ["workshop-door"]}],
    }
    agency_controller.memory = {
        "known_entities": {
            "workshop-door": {
                "id": "workshop-door", "kind": "door",
                "open": False, "locked": True,
            },
        },
        "visited_locations": {"workshop": "Workshop"},
        "goal_progress": {"pending": [], "completed": []},
        "dependency_tracks": [],
        "agency_dependency_plans": {},
    }
    agency_controller.emit = lambda *_args, **_kwargs: None
    agency_controller._refresh_agency_dependency_tracks(phase="pre_action")
    plan = AgencyDependencyPlan(
        track_id="goal:exit",
        objective="Escape through the workshop door.",
        steps=[
            "Find the earned prerequisite for the locked workshop door.",
            "Open the door after the lock state changes.",
            "Cross the open door.",
        ],
        next_dependency="Find the earned prerequisite for the locked door.",
        invalidates_when="The door is observed open, or a different exit is revealed.",
        evidence_ids=["workshop-door"],
    )

    accepted = agency_controller._accept_agency_dependency_plans([plan])
    displayed = agency_controller._display_agency_dependency_tracks()

    assert accepted[0]["source"] == "npc"
    assert displayed[0]["plan_source"] == "npc"
    assert displayed[0]["next_dependency"] == plan.next_dependency
    assert displayed[0]["agent_plan"]["track_id"] == "goal:exit"


def test_read_instruction_requires_concrete_sequential_plan(
        agency_controller):
    agency_controller.run = {
        "decision_policy": "strict_agency",
        "actor_id": "npc-001",
        "goal": {"objective": "Do the task.", "type": "entity_prepared"},
    }
    agency_controller.observation = {
        "self": {"location_id": "room", "inventory": [], "needs": []},
        "visible_entities": [],
        "actions": [],
    }
    agency_controller.memory = {
        "known_entities": {
            "work-order": {
                "id": "work-order", "text": "First form the rotor, then fit the spring.",
                "inspection": {"read": 1},
            },
        },
        "goal_progress": {"pending": [], "completed": []},
        "dependency_tracks": [{
            "id": "instruction:work-order",
            "objective": "Follow the work order.",
            "blocker": "Concrete sequence needed.",
            "evidence": {},
        }],
        "agency_dependency_plans": {},
    }
    agency_controller.emit = lambda *_args, **_kwargs: None

    with pytest.raises(ValueError, match="concrete sequential NPC plan"):
        agency_controller._accept_agency_dependency_plans([])

    placeholder = AgencyDependencyPlan(
        track_id="instruction:work-order",
        objective="Follow the work order.",
        steps=[
            "Author a concrete plan from the read instruction text.",
            "Execute only currently advertised actions that satisfy the plan.",
        ],
        next_dependency="Derive the next concrete requirement.",
        invalidates_when="The order is completed.",
        evidence_ids=["work-order"],
    )
    with pytest.raises(ValueError, match="placeholder planning language"):
        agency_controller._accept_agency_dependency_plans([placeholder])


def test_reflection_rejects_immediate_key_take_after_drop(agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "workshop", "inventory": []},
        "visible_entities": [
            {"id": "workshop-key", "kind": "item", "name": "Iron key"},
        ],
        "actions": [],
    }
    agency_controller.memory = {
        "recent": [{
            "action_id": "drop", "arguments": {"target": "workshop-key"},
            "outcome": "APPLIED",
        }],
        "known_entities": {
            "workshop-key": {
                "id": "workshop-key", "kind": "item", "name": "Iron key",
            },
        },
        "goal_progress": {"pending": []},
    }
    candidate = agency.AgencyCandidate(
        "take", {"target": "workshop-key"}, ["possible goal prerequisite"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Take the key again.",
            route_intent={
                "kind": "resolve_observed_prerequisite",
                "target_id": "workshop-key",
                "evidence": "The key is visible.",
                "reason": "Prepare to unlock the door.",
            }))

    assert agency_controller._agency_reflection_reason(decision, candidate) == (
        "take workshop-key reverses a recent inventory change for the same item "
        "without an intervening successful use."
    )


def test_agency_does_not_reacquire_key_after_observed_matching_lock_is_unlocked():
    observation = {
        "actions": [{
            "id": "take", "availability": "available", "targets": ["workshop-key"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["workshop-key"]}},
                "required": ["target"], "additionalProperties": False},
        }],
        "visible_entities": [{
            "id": "workshop-key", "name": "Iron key", "kind": "item",
        }],
        "self": {"inventory": [], "location_id": "workshop"},
    }
    memory = {
        "known_entities": {
            "workshop-key": {
                "id": "workshop-key", "name": "Iron key", "kind": "item",
            },
            "door-lock": {
                "id": "door-lock", "kind": "lock",
                "key_id": "workshop-key", "locked": False,
            },
        },
        "goal_progress": {"pending": []},
        "recent": [],
    }

    assert agency.decision_candidates(observation, memory, set()) == []
    strict = agency.decision_candidates(
        observation, memory, set(), law_only=True)
    assert [(item.action_id, item.arguments) for item in strict] == [
        ("take", {"target": "workshop-key"})]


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


def test_p0_earned_frontier_item_and_capacity_contracts_are_observation_only():
    observation = {
        "self": {
            "location_id": "room",
            "body": {"carrying": {"used": 2, "limit": 3}},
            "inventory": [
                {"id": "brass-key", "name": "Brass key", "inventory_units": 1},
                {"id": "relic", "name": "Relic", "inventory_units": 1},
            ],
        },
        "actions": [
            {
                "id": "go", "availability": "available", "targets": ["north-door"],
                "target_requirements": {"north-door": "Open it first."},
            },
            {
                "id": "drop", "availability": "available",
                "targets": ["brass-key", "relic"],
            },
        ],
        "visible_entities": [],
    }
    memory = {
        "visited_locations": {"room": "Room"},
        "known_entities": {
            "north-door": {
                "id": "north-door", "name": "North door", "kind": "door",
                "last_seen_location": "room", "leads_to": "hall",
                "open": False, "locked": True,
            },
            "brass-key": {
                "id": "brass-key", "name": "Brass key", "kind": "item",
                "inventory_units": 1, "last_seen_location": "room",
            },
            "relic": {
                "id": "relic", "name": "Relic", "kind": "item",
                "inventory_units": 1, "last_seen_location": "room",
            },
        },
        "goal_progress": {"pending": ["relic"]},
        "recent": [],
    }

    frontier = agency.frontier_summary(observation, memory)
    items = agency.earned_item_summaries(observation, memory)
    capacity = agency.capacity_summary(observation, items)

    assert frontier.exits[0].state == "blocked"
    assert frontier.exits[0].destination_id == "hall"
    assert capacity.limit == 3 and capacity.used == 2 and capacity.remaining == 1
    assert capacity.reserved_item_ids == ["relic"]
    assert capacity.reusable_item_ids == ["brass-key"]
    assert capacity.drop_actions == [
        {"target": "brass-key", "units_freed": 1},
        {"target": "relic", "units_freed": 1},
    ]
    assert all("scenario" not in item.provenance.casefold() for item in items)


def test_p1_exhausted_travel_is_fact_for_strict_and_filtered_for_agency():
    recent = []
    for index in range(6):
        recent.append({
            "action_id": "go",
            "arguments": {"target": "door"},
            "location_id": "a" if index % 2 == 0 else "b",
            "made_progress": False,
        })
    memory = {
        "visited_locations": {"a": "A", "b": "B"},
        "known_entities": {
            "door": {
                "id": "door", "kind": "door", "name": "Door",
                "last_seen_location": "a", "leads_to": "b", "open": True,
            },
        },
        "recent": recent,
    }
    observation = {
        "self": {"location_id": "a", "inventory": []},
        "visible_entities": [],
        "actions": [{
            "id": "go", "availability": "available", "targets": ["door"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["door"]}},
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }

    summary = agency.frontier_summary(observation, memory)
    assert summary.exits[0].state == "exhausted"
    assert summary.exhausted_cycles[0]["route_id"] == "door"
    assert agency.decision_candidates(observation, memory, set()) == []
    assert len(agency.decision_candidates(
        observation, memory, set(), law_only=True)) == 1


def test_p1_detects_suffix_cycle_after_other_recent_travel():
    recent = [
        {"action_id": "go", "arguments": {"target": "old"},
         "location_id": "c", "made_progress": False},
        {"action_id": "go", "arguments": {"target": "door"},
         "location_id": "a", "made_progress": False},
        {"action_id": "go", "arguments": {"target": "door"},
         "location_id": "b", "made_progress": False},
        {"action_id": "go", "arguments": {"target": "door"},
         "location_id": "a", "made_progress": False},
        {"action_id": "go", "arguments": {"target": "door"},
         "location_id": "b", "made_progress": False},
    ]

    cycles = agency._exhausted_travel_cycles(recent, "b")

    assert cycles[0]["route_id"] == "door"
    assert cycles[0]["attempts"] == 4


def test_p2_missing_goal_frontier_never_guesses_location():
    observation = {
        "self": {"location_id": "room", "inventory": []},
        "visible_entities": [],
    }
    memory = {
        "goal_progress": {"pending": ["copper-bell"]},
        "known_entities": {
            "door": {
                "id": "door", "kind": "door", "last_seen_location": "room",
                "leads_to": "hall",
            },
        },
    }
    frontier = agency.frontier_summary(observation, memory)

    missing = agency.missing_goal_frontiers(observation, memory, frontier)

    assert missing[0].state == "unobserved"
    assert missing[0].last_seen_location_id is None
    assert "copper-bell" not in missing[0].provenance
    assert missing[0].pending_item == "copper-bell"


def test_closed_unlocked_exit_remains_an_earned_frontier():
    observation = {
        "self": {"location_id": "gallery", "inventory": []},
        "visible_entities": [],
        "actions": [{
            "id": "open", "availability": "available", "targets": ["cellar-door"],
        }],
    }
    memory = {
        "visited_locations": {"gallery": "Gallery"},
        "known_entities": {
            "cellar-door": {
                "id": "cellar-door", "kind": "door",
                "last_seen_location": "gallery", "open": False, "locked": False,
            },
        },
        "goal_progress": {"pending": ["copper-bell"]},
        "recent": [],
    }

    frontier = agency.frontier_summary(observation, memory)
    missing = agency.missing_goal_frontiers(observation, memory, frontier)

    assert frontier.exits[0].state == "untried"
    assert missing[0].candidate_frontier_location_ids == ["cellar-door"]


def test_p2_unopened_container_is_unobserved_goal_frontier():
    observation = {
    "self": {"location_id": "workshop", "inventory": []},
    "visible_entities": [],
    }
    memory = {
    "goal_progress": {"pending": ["moss-seal"]},
    "known_entities": {
        "green-chest": {
            "id": "green-chest", "kind": "container",
            "name": "Green chest", "open": False,
            "last_seen_location": "workshop",
        },
    },
    "visited_locations": {"workshop": "Workshop"},
    "recent": [],
    }
    frontier = agency.frontier_summary(observation, memory)

    missing = agency.missing_goal_frontiers(observation, memory, frontier)

    assert missing[0].state == "unobserved"
    assert missing[0].candidate_frontier_location_ids == ["green-chest"]


def test_p3_capacity_fit_after_drop_and_reserved_use():
    observation = {
        "self": {
            "body": {"carrying": {"used": 3, "limit": 3}},
            "inventory": [
                {"id": "key", "inventory_units": 1},
                {"id": "relic", "inventory_units": 2},
            ],
        },
        "actions": [{
            "id": "drop", "availability": "available", "targets": ["key", "relic"],
        }],
        "visible_entities": [
            {"id": "food", "name": "Bread", "food": True,
             "inventory_units": 1, "kind": "item"},
        ],
    }
    memory = {
        "goal_progress": {"pending": ["relic"]},
        "known_entities": {
            "key": {"id": "key", "name": "Brass key", "kind": "item",
                    "inventory_units": 1},
            "relic": {"id": "relic", "name": "Relic", "kind": "item",
                      "inventory_units": 2},
            "food": {"id": "food", "name": "Bread", "kind": "item",
                     "food": True, "inventory_units": 1},
            "door-lock": {
                "id": "door-lock", "name": "Door lock", "kind": "lock",
                "locked": True,
            },
        },
    }
    items = agency.earned_item_summaries(observation, memory)

    capacity = agency.capacity_summary(observation, items)

    assert capacity.reserved_item_ids == ["relic"]
    assert capacity.reusable_item_ids == ["key"]
    assert capacity.remaining == 0
    assert capacity.fit_after_drop["key"] == ["food"]
    assert capacity.remaining_observed_use["key"].startswith("Observed brass key")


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


def test_strict_agency_prompt_states_repeated_inspection_is_unchanged():
    chest = {
        "id": "green-chest", "name": "Green work chest", "kind": "container",
        "open": False,
        "last_seen_location": "old-workshop",
        "inspection": {
            "count": 11,
            "search": 11,
            "last_action": "search",
            "last_outcome": "NO_CHANGE",
            "needs_reinspection": False,
        },
    }
    chest["inspection"]["state_fingerprint"] = agency.inspection_state_fingerprint(chest)
    observation = {
        "location": {"id": "old-workshop", "name": "Old workshop"},
        "self": {"location_id": "old-workshop", "inventory": []},
        "visible_entities": [{
            "id": "green-chest", "name": "Green work chest",
            "kind": "container", "open": False,
        }],
        "actions": [],
    }
    memory = {
        "known_entities": {"green-chest": chest},
        "goal_progress": {"pending": ["moss-seal"]},
        "agent_profile": {"name": "Traveler", "documents": {}},
    }

    messages = agency.agency_messages(
        "Traveler", memory["agent_profile"], {"objective": "Find relics."},
        observation, memory, [], agency.situation(memory), strict=True)
    payload = json.loads(messages[1]["content"])

    assert payload["inspection_ledger"] == [{
        "target_id": "green-chest",
        "action": "search",
        "attempts": 11,
        "last_outcome": "NO_CHANGE",
        "state_unchanged": True,
        "retry_condition": (
            "Only after the target's own state changes or a successful action "
            "changes its contents."
        ),
    }]
    assert "inspection_ledger entries as authoritative" in messages[0]["content"]


def test_strict_agency_reflection_reconsiders_unchanged_inspection(
        agency_controller):
    agency_controller.observation = {
        "self": {"location_id": "old-workshop", "inventory": []},
        "visible_entities": [{
            "id": "green-chest", "kind": "container", "open": False,
        }],
        "actions": [],
    }
    chest = {
        "id": "green-chest", "kind": "container", "open": False,
        "inspection": {
            "count": 11, "search": 11, "last_action": "search",
            "last_outcome": "NO_CHANGE", "needs_reinspection": False,
        },
    }
    chest["inspection"]["state_fingerprint"] = agency.inspection_state_fingerprint(chest)
    agency_controller.memory = {
        "known_entities": {"green-chest": chest},
        "goal_progress": {"pending": ["moss-seal"]},
        "recent": [],
    }
    candidate = agency.AgencyCandidate(
        "search", {"target": "green-chest"}, ["advertised legal action"])
    decision = agency.as_decision(
        candidate, AgencyChoice(
            choice="A", reason="Search again.",
            route_intent={
                "kind": "acquire_known_item", "target_id": "green-chest",
                "evidence": "The chest is visible.",
                "reason": "Look for the relic.",
            }))

    reason = agency_controller._agency_reflection_reason(decision, candidate)
    messages = agency.reflection_messages(
        "Traveler", {"objective": "Find relics."},
        agency_controller.observation, agency_controller.memory,
        [{"letter": "A", "candidate": "search green chest",
          "action_id": "search", "arguments": {"target": "green-chest"}}],
        {
            "letter": "A", "candidate": "search green chest",
            "action_id": "search", "arguments": {"target": "green-chest"},
            "reason": "Search again.",
        },
        reason or "")
    payload = json.loads(messages[-1]["content"])

    assert reason and "11 earned attempt" in reason
    assert payload["inspection_ledger"][0]["state_unchanged"] is True
    assert payload["unchanged_inspection_targets"] == ["green-chest"]
    assert payload["options"][0]["reflection_warning"].startswith(
        "11 prior search attempt")
    assert "Do not switch from one inspection verb" in messages[0]["content"]
    assert "If approved is false, choose a" in messages[0]["content"]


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
    assert '"notebook_entries"' in enabled and '"plan_steps"' in enabled
    assert '"dependency_plans"' in enabled
    assert "Protect keys, tools" not in disabled
    assert '"notebook_entries"' not in disabled and '"plan_steps"' not in disabled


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


def test_structured_notebook_validates_evidence_and_supersedes_source(
        agency_controller):
    from npc_sim.models import AgencyNotebookEntry

    agency_controller.observation = {
        "visible_entities": [{"id": "reference-card"}],
        "self": {"inventory": []},
    }
    agency_controller.memory = {
        "known_entities": {
            "reference-card": {"id": "reference-card", "text": "Keep the gauge."},
        },
        "visited_locations": {},
        "notebook_entries": [],
        "notebook": [],
    }
    agency_controller.run = {"cycles": 1}
    agency_controller.emit = lambda *_args, **_kwargs: None

    first = AgencyChoice(
        choice="A", reason="Record.", notebook_entries=[
            AgencyNotebookEntry(
                id="reference-card-rule",
                kind="instruction",
                summary="Keep the glass gauge for calibration.",
                source_id="reference-card",
                evidence_ids=["reference-card"],
                evidence_revision="obs-12",
            ),
        ])
    agency_controller._update_agency_notebook(
        first, AgencyConfig(notebook_updates=True))
    second = AgencyChoice(
        choice="B", reason="Refine.", notebook_entries=[
            AgencyNotebookEntry(
                id="reference-card-rule-v2",
                kind="instruction",
                summary="Keep the gauge while zeroing and calibrating.",
                source_id="reference-card",
                evidence_ids=["reference-card"],
                evidence_revision="obs-12",
            ),
        ])
    agency_controller._update_agency_notebook(
        second, AgencyConfig(notebook_updates=True))

    entries = agency_controller.memory["notebook_entries"]
    prior = next(item for item in entries if item["id"] == "reference-card-rule")
    current = next(
        item for item in entries if item["id"] == "reference-card-rule-v2")
    assert prior["status"] == "superseded"
    assert prior["superseded_by"] == "reference-card-rule-v2"
    assert current["status"] == "active"


def test_independent_progress_summary_reports_deltas_without_npc_input(
        agency_controller):
    agency_controller.run = {
        "actions": 12,
        "agency_result": {"controller_issued_actions": 0},
        "tokens_used": 42000,
    }
    agency_controller.observation = {
        "self": {"location_id": "sun-chamber", "inventory": []},
    }
    agency_controller.memory = {
        "goal_progress": {
            "completed": ["sun-medallion"],
            "pending": ["moss-seal"],
        },
        "visited_locations": {"entry-hall": "Entry", "sun-chamber": "Sun room"},
        "discoveries": ["sun-medallion", "astral-dial"],
        "dependency_tracks": [{
            "id": "goal:moss-seal",
            "next_dependency": "Explore an untried route.",
            "plan_source": "npc",
        }],
    }
    agency_controller.events = SimpleNamespace(events=[])
    emitted = []
    agency_controller.emit = lambda kind, payload: emitted.append((kind, payload))

    summary = agency_controller._maybe_emit_independent_progress_summary(
        force=True)

    assert summary["verdict"] == "objective_progress"
    assert summary["newly_completed"] == ["sun-medallion"]
    assert summary["visited_location_count"] == 2
    assert emitted[-1][0] == "independent_progress_summary"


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


def test_p4_route_intent_requires_earned_target_and_expires_on_acquisition(
        agency_controller):
    agency_controller.run = {"cycles": 3}
    agency_controller.observation = {
        "self": {"inventory": [], "location_id": "room"},
        "visible_entities": [{"id": "door"}],
        "actions": [{"targets": ["door"]}],
    }
    agency_controller.memory = {
        "known_entities": {
            "door": {
                "id": "door", "kind": "door", "last_seen_location": "room",
                "open": False,
            }},
        "visited_locations": {"room": "Room"},
        "discoveries": ["door"],
        "recent": [],
    }

    choice = AgencyChoice(
        choice="A", reason="Return.",
        route_intent={
            "kind": "explore_frontier", "target_id": "door",
            "evidence": "Door observed in room.", "reason": "Try earned frontier.",
            "max_turns": 3,
        })
    agency_controller._update_agency_route_intent(choice)
    assert agency_controller.memory["route_intent"]["target_id"] == "door"

    agency_controller.observation["self"]["location_id"] = "door"
    agency_controller._expire_agency_route_intent()
    assert "route_intent" not in agency_controller.memory


def test_p4_route_intent_rejects_unseen_target(agency_controller):
    agency_controller.run = {"cycles": 1}
    agency_controller.observation = {
        "self": {"inventory": [], "location_id": "room"},
        "visible_entities": [],
        "actions": [],
    }
    agency_controller.memory = {
        "known_entities": {}, "visited_locations": {"room": "Room"},
        "discoveries": [], "recent": [],
    }

    agency_controller._update_agency_route_intent(AgencyChoice(
        choice="A", reason="Find hidden.", route_intent={
            "kind": "acquire_known_item", "target_id": "copper-bell",
            "evidence": "Goal asks for it.", "reason": "Retrieve it.",
        }))

    assert "route_intent" not in agency_controller.memory


def test_p4_explore_intent_requires_untried_frontier_target(agency_controller):
    agency_controller.run = {"cycles": 1}
    agency_controller.observation = {
        "self": {"inventory": [], "location_id": "entry"},
        "visible_entities": [],
        "actions": [{"targets": ["crossed-gallery", "recovered-bridge"]}],
    }
    agency_controller.memory = {
        "known_entities": {
            "crossed-gallery": {
                "id": "crossed-gallery", "kind": "door",
                "last_seen_location": "entry", "leads_to": "gallery",
                "open": True,
            },
            "recovered-bridge": {
                "id": "recovered-bridge", "kind": "door",
                "last_seen_location": "cellar", "open": False,
            },
        },
        "visited_locations": {"entry": "Entry"},
        "discoveries": ["crossed-gallery", "recovered-bridge"],
        "goal_progress": {"pending": ["copper-bell"]},
        "recent": [],
    }

    invalid = agency_controller._update_agency_route_intent(AgencyChoice(
        choice="A", reason="Explore.", route_intent={
            "kind": "explore_frontier", "target_id": "entry",
            "evidence": "Current entry.", "reason": "Explore.",
        }))
    valid = agency_controller._update_agency_route_intent(AgencyChoice(
        choice="A", reason="Explore.", route_intent={
            "kind": "explore_frontier", "target_id": "recovered-bridge",
            "evidence": "Observed untried bridge.", "reason": "Explore.",
        }))

    assert invalid is False
    assert valid is True
    assert agency_controller.memory["route_intent"]["target_id"] == "recovered-bridge"


def test_p4_preserves_active_intent_until_expiry(agency_controller):
    agency_controller.run = {"cycles": 3}
    agency_controller.observation = {
        "self": {"inventory": [], "location_id": "room"},
        "visible_entities": [{"id": "door"}],
        "actions": [{"targets": ["door", "hall"]}],
    }
    agency_controller.memory = {
        "known_entities": {
            "door": {"id": "door"}, "hall": {"id": "hall"}},
        "visited_locations": {"room": "Room"},
        "discoveries": ["door", "hall"], "recent": [],
        "route_intent": {
            "kind": "explore_frontier", "target_id": "door",
            "evidence": "Observed door.", "reason": "Explore.",
            "max_turns": 4, "remaining_turns": 3,
        },
    }
    proposed = AgencyChoice(
        choice="A", reason="Change focus.", route_intent={
            "kind": "explore_frontier", "target_id": "hall",
            "evidence": "Known hall.", "reason": "Change.",
        })

    agency_controller._update_agency_route_intent(proposed)

    assert agency_controller.memory["route_intent"]["target_id"] == "door"


def test_p4_rejects_drop_when_return_intent_target_is_not_reached(
        agency_controller):
    agency_controller.run = {"cycles": 12}
    agency_controller.observation = {
        "self": {
            "inventory": [{"id": "copper-bell"}],
            "location_id": "root-cellar",
        },
        "visible_entities": [{"id": "copper-bell"}, {"id": "recovered-bridge"}],
        "actions": [
            {"id": "drop", "targets": ["copper-bell"]},
            {"id": "go", "targets": ["recovered-bridge"]},
        ],
    }
    agency_controller.memory = {
        "known_entities": {
            "entry-hall": {"id": "entry-hall"},
            "copper-bell": {
                "id": "copper-bell", "last_seen_location": "root-cellar",
            },
        },
        "visited_locations": {"entry-hall": "Entry", "root-cellar": "Cellar"},
        "discoveries": [],
        "recent": [],
    }
    choice = AgencyChoice(
        choice="A", reason="Return the relic.",
        route_intent={
            "kind": "return_to_objective_location",
            "target_id": "entry-hall",
            "evidence": "The objective requires delivery there.",
            "reason": "Return and deliver.",
        })
    candidate = agency.AgencyCandidate(
        action_id="drop", arguments={"target": "copper-bell"}, tags=[])

    accepted = agency_controller._update_agency_route_intent(choice, candidate)

    assert accepted is False
    assert "route_intent" not in agency_controller.memory


def test_strict_agency_route_intent_validates_earned_target_without_action_filter(
        agency_controller):
    agency_controller.run = {"cycles": 12}
    agency_controller.observation = {
        "self": {"inventory": [], "location_id": "old-workshop"},
        "visible_entities": [
            {"id": "green-chest"}, {"id": "climbing-rope"},
        ],
        "actions": [
            {"id": "search", "targets": ["climbing-rope"]},
        ],
    }
    agency_controller.memory = {
        "known_entities": {
            "green-chest": {
                "id": "green-chest", "last_seen_location": "old-workshop",
            },
            "climbing-rope": {
                "id": "climbing-rope", "last_seen_location": "old-workshop",
            },
        },
        "visited_locations": {"old-workshop": "Old workshop"},
        "discoveries": ["green-chest", "climbing-rope"],
        "recent": [],
    }
    choice = AgencyChoice(
        choice="A", reason="Inspect another earned object.",
        route_intent={
            "kind": "resolve_observed_prerequisite",
            "target_id": "green-chest",
            "evidence": "The chest is a visible objective candidate.",
            "reason": "Resolve the chest prerequisite by checking related evidence.",
        })
    candidate = agency.AgencyCandidate(
        "search", {"target": "climbing-rope"}, ["advertised legal action"])

    assert agency_controller._update_agency_route_intent(choice, candidate) is False
    assert agency_controller._update_agency_route_intent(choice, None) is True
    assert agency_controller.memory["route_intent"]["target_id"] == "green-chest"


def test_p4_return_intent_remains_active_while_pending_relic_is_carried(
        agency_controller):
    agency_controller.observation = {
        "self": {
            "inventory": [{"id": "moss-seal"}],
            "location_id": "entry-hall",
        },
    }
    agency_controller.memory = {
        "discoveries": [],
        "goal_progress": {"pending": ["moss-seal", "copper-bell"]},
        "recent": [],
        "route_intent": {
            "kind": "return_to_objective_location",
            "target_id": "entry-hall",
            "remaining_turns": 4,
        },
    }

    agency_controller._expire_agency_route_intent()

    assert agency_controller.memory["route_intent"]["remaining_turns"] == 3


def test_p4_acquisition_advances_to_observed_objective_location(
        agency_controller):
    agency_controller.run = {"cycles": 8}
    agency_controller.observation = {
        "self": {
            "inventory": [{"id": "copper-bell"}],
            "location_id": "root-cellar",
        },
    }
    agency_controller.memory = {
        "discoveries": [],
        "visited_locations": {
            "entry-hall": "Entry hall", "root-cellar": "Root cellar",
        },
        "known_entities": {
            "sun-medallion": {
                "id": "sun-medallion", "location": "entry-hall",
                "last_seen_location": "entry-hall",
            },
        },
        "goal_progress": {
            "pending": ["returned_home", "copper-bell"],
            "completed": ["sun-medallion"],
        },
        "recent": [],
        "route_intent": {
            "kind": "acquire_known_item",
            "target_id": "copper-bell",
            "max_turns": 4,
            "remaining_turns": 4,
            "discovery_count": 0,
        },
    }

    agency_controller._expire_agency_route_intent()

    assert agency_controller.memory["route_intent"]["kind"] == \
        "return_to_objective_location"
    assert agency_controller.memory["route_intent"]["target_id"] == "entry-hall"


def test_p4_agency_shortlist_honors_active_earned_intent():
    observation = {
        "self": {"location_id": "room", "inventory": []},
        "visible_entities": [{
            "id": "sun-medallion", "name": "Sun medallion", "kind": "item",
        }],
        "actions": [
            {
                "id": "take", "availability": "available", "targets": ["sun-medallion"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["sun-medallion"]}},
                    "required": ["target"], "additionalProperties": False},
            },
            {
                "id": "search", "availability": "available", "targets": ["room"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["room"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
    }
    memory = {
        "known_entities": {
            "sun-medallion": {
                "id": "sun-medallion", "kind": "item",
                "last_seen_location": "room",
            },
        },
        "route_intent": {
            "kind": "acquire_known_item", "target_id": "sun-medallion",
        },
        "recent": [],
    }

    candidates = agency.decision_candidates(observation, memory, set())

    assert [(item.action_id, item.arguments) for item in candidates] == [
        ("take", {"target": "sun-medallion"})]


def test_p4_agency_does_not_reacquire_completed_goal_item_but_strict_can():
    observation = {
        "self": {"location_id": "entry-hall", "inventory": []},
        "visible_entities": [{"id": "sun-medallion", "kind": "item"}],
        "actions": [{
            "id": "take", "availability": "available", "targets": ["sun-medallion"],
            "arguments_schema": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string", "enum": ["sun-medallion"],
                    },
                },
                "required": ["target"], "additionalProperties": False,
            },
        }],
    }
    memory = {
        "goal_progress": {
            "pending": ["copper-bell"],
            "completed": ["sun-medallion"],
        },
        "known_entities": {
            "sun-medallion": {
                "id": "sun-medallion", "location": "entry-hall",
            },
        },
        "recent": [],
    }

    assert agency.decision_candidates(observation, memory, set()) == []
    strict = agency.decision_candidates(observation, memory, set(), law_only=True)
    assert [(item.action_id, item.arguments) for item in strict] == [
        ("take", {"target": "sun-medallion"})]


def test_p4_explore_intent_allows_earned_path_to_remote_frontier():
    observation = {
        "self": {"location_id": "entry", "inventory": []},
        "visible_entities": [],
        "actions": [
            {
                "id": "go", "availability": "available", "targets": ["arch"],
                "arguments_schema": {
                    "type": "object", "properties": {
                        "target": {"type": "string", "enum": ["arch"]}},
                    "required": ["target"], "additionalProperties": False},
            },
        ],
    }
    memory = {
        "known_entities": {
            "bridge": {
                "id": "bridge", "kind": "door",
                "last_seen_location": "cellar",
            },
        },
        "route_memory": {"edges": {
            "entry:arch:gallery": {
                "origin": "entry", "destination": "gallery",
                "route_id": "arch",
            },
            "gallery:cellar-door:cellar": {
                "origin": "gallery", "destination": "cellar",
                "route_id": "cellar-door",
            },
        }},
        "route_intent": {
            "kind": "explore_frontier", "target_id": "bridge",
        },
        "recent": [],
    }

    candidates = agency.decision_candidates(observation, memory, set())

    assert [(item.action_id, item.arguments) for item in candidates] == [
        ("go", {"target": "arch"})]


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
        assert decisions[-1]["dependency_tracks"]
        assert len(decisions[-1]["shortlist"]) <= 7
        assert requests[-1]["issued_by"] == "npc"
        assert controller.run["agency_result"] == {
            "label": "autonomous", "controller_issued_actions": 0}
        prompt = json.dumps(proxy.messages[-1])
        assert "action_id" not in prompt
        assert '"arguments"' not in prompt
        assert controller.memory.get("objective_brief") is None
        assert "situation" in controller.memory
        saves = controller.data / "saves"
        automatic = [
            read_json(path) for path in saves.glob("*.json")
            if read_json(path)["name"].startswith("[auto rollback]")
        ]
        assert len(automatic) == 1
        assert automatic[0]["resumable"] is True
        assert automatic[0]["run"]["actions"] == 1
    finally:
        await controller.shutdown()


@pytest.mark.asyncio
async def test_reflection_failure_falls_back_without_blocking_strict_agency(
        agency_controller, monkeypatch):
    controller = agency_controller
    proxy = AgencyProxy(controller.proxy)

    async def fail_reflection(*_args, **_kwargs):
        raise ValueError("Reflection did not produce an alternative.")

    proxy.reflect_agency = fail_reflection
    controller.proxy = proxy
    monkeypatch.setattr(
        controller, "_agency_reflection_reason",
        lambda _decision, _candidate: "The proposed action deserves reflection.")
    await controller.start_worker()
    try:
        await controller.command("start", {
            "scenario_id": "escape-room",
            "decision_mode": "llm",
            "decision_policy": "strict_agency",
            "agency": {
                "seed": 7, "shortlist_min": 3, "shortlist_max": 6,
                "action_reflection": True,
            },
        })
        await controller.command("step")

        requests = [
            event["payload"] for event in controller.events.events
            if event["kind"] == "action_request"
        ]
        skipped = [
            event for event in controller.events.events
            if event["kind"] == "agency_reflection_skipped"
        ]
        assert requests[-1]["issued_by"] == "npc"
        assert controller.run["status"] == "paused"
        assert controller.run["agency_result"]["controller_issued_actions"] == 0
        assert len(skipped) == 2
        assert skipped[-1]["payload"]["skipped"] is True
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
async def test_run_reports_actor_specific_decision_model(agency_controller):
    configured = AppConfig.model_validate(read_json(ROOT / "data" / "config.json"))
    agency_controller.config.external_agents = configured.external_agents
    await agency_controller.start_worker()
    try:
        await agency_controller.command("start", {
            "scenario_id": "escape-room",
            "decision_mode": "llm",
            "decision_policy": "strict_agency",
        })
        assert agency_controller.run["model"] == "qwen3-8b"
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


def test_empty_agency_shortlist_can_expand_to_full_legal_menu():
    observation = {
        "actions": [{
            "id": "go", "availability": "available", "targets": ["door"],
            "arguments_schema": {
                "type": "object", "properties": {
                    "target": {"type": "string", "enum": ["door"]}},
                "required": ["target"], "additionalProperties": False,
            },
        }],
        "visible_entities": [{
            "id": "door", "kind": "door", "open": True, "locked": False,
        }],
        "self": {"inventory": []},
    }
    failed = {agency.failure_signature("go", {"target": "door"})}

    filtered, _ = agency.shortlist(
        observation, {}, failed, 1, 3, 6, expanded=False)
    expanded, _ = agency.shortlist(
        observation, {}, set(), 1, 3, 6, expanded=True)

    assert filtered == []
    assert expanded and expanded[0].action_id == "go"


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
