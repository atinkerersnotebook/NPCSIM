import json
from pathlib import Path
from uuid import uuid4

import pytest

from npc_sim.models import Scenario, WorldState
from npc_sim.storage import read_json
from npc_sim.world import World


ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def world(tmp_path):
    scenario = Scenario.model_validate(read_json(ROOT / "data" / "scenarios" / "halls-of-odin.json"))
    result = World(scenario, tmp_path / "world-state.json", "odin-world", "wren", "wren-session")
    for actor in scenario.agents:
        if actor.id != "wren":
            result.bind(actor.id, f"{actor.id}-session")
    return result


def act(world, action, **arguments):
    return world.act(uuid4().hex, world.revision(), action, arguments)


def test_scenario_loads_all_realms_cast_and_unique_relics(world):
    assert len(world.scenario.entities) > 70
    assert len(world.scenario.agents) == 15
    assert len(world.scenario.relic_quest.stages) == 6
    assert all(world.state.entities[stage.relic_id].location == stage.container_id
               for stage in world.scenario.relic_quest.stages)
    assert set(world.state.relic_quest.stages) == {"available", "locked"}


def test_unseen_and_out_of_order_relics_are_not_takeable(world):
    before = world.state.entities["relic_ofnir"].location
    assert act(world, "take", target="relic_ofnir")["code"] == "INVALID_ARGUMENTS"
    assert world.state.entities["relic_ofnir"].location == before

    world.actor.location_id = "forge"
    world.state.entities["forge_relic_rack"].open = True
    result = act(world, "take", target="relic_skornir")
    assert result["code"] == "PERMISSION_REQUIRED"
    assert world.state.entities["relic_skornir"].location == "forge_relic_rack"


def test_complete_primary_route_then_final_hearing(world):
    for index, stage in enumerate(world.scenario.relic_quest.stages):
        primary = stage.routes[0].requires[0]
        challenge = next(value for value in world.scenario.skill_challenges if value.id == primary)
        world.state.skill_uses[primary] = world.scenario.relic_quest.actor_id
        world.actor.location_id = world.state.entities[stage.relic_id].location
        world.state.entities[stage.relic_id].location = world.actor.location_id
        world.state.revision += 1
        assert act(world, "take", target=stage.relic_id)["outcome"] == "APPLIED"
        world.actor.location_id = "relic_vault"
        world.state.revision += 1
        deposited = act(world, "relic_deposit", stand=stage.vault_stand_id)
        assert deposited["outcome"] == "APPLIED"
        assert world.state.relic_quest.rank == index + 1
        assert world.state.entities[stage.relic_id].location == stage.vault_stand_id
        assert sum(1 for entity in world.state.entities.values()
                   if entity.location == stage.vault_stand_id) == 1

    assert world.evaluate_goal("relic_quest_completed")["status"] == "active"
    world.actor.location_id = "odins_chamber"
    odin = world.state.actors["odin"]
    odin.location_id = "odins_chamber"
    world.state.revision += 1
    assert act(world, "relic_recognize")["outcome"] == "APPLIED"
    assert world.evaluate_goal("relic_quest_completed")["status"] == "achieved"
    assert act(world, "relic_recognize")["code"] == "ACTION_UNAVAILABLE"


def test_custody_loss_and_reload_preserve_single_physical_relic(world):
    stage = world.scenario.relic_quest.stages[0]
    route = stage.routes[0].requires[0]
    world.state.skill_uses[route] = "wren"
    world.actor.location_id = "ruined_shrine"
    world.state.entities["shrine_chest"].open = True
    world.state.revision += 1
    act(world, "take", target=stage.relic_id)
    assert world.state.relic_quest.stages[0] == "recovered"
    act(world, "drop", target=stage.relic_id)
    assert world.state.relic_quest.stages[0] == "in_progress"
    assert world.state.entities[stage.relic_id].location == "ruined_shrine"

    path = world.path
    loaded = World(world.scenario, path, world.state.world_id, "wren", "wren-session")
    assert loaded.state.relic_quest.stages[0] == "in_progress"
    assert loaded.state.entities[stage.relic_id].location == "ruined_shrine"
    assert len([loaded.state.entities[stage.relic_id]]) == 1


def test_observer_never_exposes_other_actor_inventory(world):
    odin = world.state.actors["odin"]
    odin.location_id = "guest_quarters"
    odin.inventory.append("ordinary_ring")
    visible = next(actor for actor in world.observe()["visible_actors"] if actor["actor_id"] == "odin")
    assert visible["inventory"] == []
    assert "ordinary_ring" not in json.dumps(world.observe())
