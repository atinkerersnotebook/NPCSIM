from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from npc_sim.world import World


VERBS = {"relic_deposit", "relic_recognize"}


def initial_state(world: "World") -> dict[str, Any]:
    stages = len(world.scenario.relic_quest.stages)
    return {
        "active_stage": 0,
        "stages": ["available", *("locked" for _ in range(stages - 1))],
        "rank": 0,
        "recognized": False,
        "milestones": [],
    }


def stage_index(world: "World") -> int | None:
    state = world.state.relic_quest
    if state is None:
        return None
    index = state.active_stage
    if index >= len(state.stages) or state.stages[index] == "deposited":
        return None
    return index


def route_completed(world: "World", index: int) -> bool:
    return any(all(required in world.state.skill_uses for required in route.requires)
               for route in world.scenario.relic_quest.stages[index].routes)


def permission_reason(world: "World", item_id: str) -> str | None:
    quest = world.scenario.relic_quest
    if quest is None:
        return None
    stage = next((index for index, value in enumerate(quest.stages)
                  if value.relic_id == item_id), None)
    if stage is None:
        return None
    state = world.state.relic_quest
    if state is None or state.stages[stage] == "deposited":
        return "Deposited relics are protected from removal."
    if world.actor_id != quest.actor_id:
        return "Only Wren may take lawful custody of a quest relic."
    if stage != state.active_stage:
        return "This relic has not been activated by the preceding deposit."
    if not route_completed(world, stage):
        return "The relic has not been released through a valid recovery agreement."
    return None


def observation(world: "World") -> dict[str, Any]:
    quest = world.scenario.relic_quest
    state = world.state.relic_quest
    if quest is None or state is None:
        return {}
    public_stages = []
    for index, (stage, status) in enumerate(zip(quest.stages, state.stages), start=1):
        public_stages.append({
            "number": index,
            "id": stage.id,
            "relic_id": stage.relic_id,
            "status": status,
            "active": index - 1 == state.active_stage,
        })
    return {"relic_quest": {
        "actor_id": quest.actor_id,
        "rank": state.rank,
        "recognized": state.recognized,
        "stages": public_stages,
        "milestones": state.milestones.copy(),
    }}


def actions(world: "World") -> list[dict[str, Any]]:
    quest, state = world.scenario.relic_quest, world.state.relic_quest
    if quest is None or state is None or world.actor_id != quest.actor_id:
        return []
    result = []
    index = stage_index(world)
    if index is not None:
        stage = quest.stages[index]
        reason = None
        if stage.relic_id not in world.actor.inventory:
            reason = "Carry the active relic before depositing it."
        elif world.actor.location_id != "relic_vault":
            reason = "Deposit the relic physically at the relic vault."
        elif not route_completed(world, index):
            reason = "The relic's identity and lawful release are not established."
        result.append({
            "id": "relic_deposit",
            "description": f"Deposit the active relic {stage.relic_id} on its protected vault stand.",
            "arguments_schema": {
                "type": "object",
                "properties": {"stand": {"type": "string", "enum": [stage.vault_stand_id]}},
                "required": ["stand"], "additionalProperties": False,
            },
            "targets": [stage.vault_stand_id],
            "availability": "blocked" if reason else "available",
            "reason": reason,
        })
    if state.active_stage == len(quest.stages) and not state.recognized:
        witness_here = any(actor.actor_id == quest.recognition_witness
                           and actor.location_id == world.actor.location_id
                           for actor in world.state.actors.values())
        at_court = world.actor.location_id == quest.recognition_location
        reason = "Odin must witness the final hearing in his court." if not (at_court and witness_here) else None
        result.append({
            "id": "relic_recognize",
            "description": "Present the completed six-entry court ledger for Odin's final recognition.",
            "arguments_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            "targets": [], "availability": "blocked" if reason else "available", "reason": reason,
        })
    return result


def record_recovery(world: "World", item_id: str) -> None:
    state, quest = world.state.relic_quest, world.scenario.relic_quest
    if state is None or quest is None:
        return
    index = stage_index(world)
    if index is not None and quest.stages[index].relic_id == item_id:
        state.stages[index] = "recovered"
        state.milestones.append({"event": "recovered", "stage": index + 1, "relic_id": item_id,
                                 "actor_id": world.actor_id, "revision": world.state.revision + 1})


def record_route_progress(world: "World", challenge_id: str) -> None:
    state, quest = world.state.relic_quest, world.scenario.relic_quest
    if state is None or quest is None:
        return
    index = stage_index(world)
    if index is not None and any(challenge_id in route.requires
                                 for route in quest.stages[index].routes):
        if state.stages[index] == "available":
            state.stages[index] = "in_progress"


def record_loss(world: "World", item_id: str) -> None:
    state, quest = world.state.relic_quest, world.scenario.relic_quest
    if state is None or quest is None:
        return
    for index, stage in enumerate(quest.stages):
        if stage.relic_id == item_id and state.stages[index] == "recovered":
            state.stages[index] = "in_progress"
            state.milestones.append({"event": "custody_lost", "stage": index + 1,
                                     "relic_id": item_id, "revision": world.state.revision + 1})
            return


def apply(world: "World", action: str, args: dict[str, Any]) -> tuple[str, str, str, None]:
    quest, state = world.scenario.relic_quest, world.state.relic_quest
    if quest is None or state is None or world.actor_id != quest.actor_id:
        return "REJECTED", "NOT_AUTHORIZED", "Only Wren can advance the relic quest.", None
    if action == "relic_deposit":
        index = stage_index(world)
        if index is None:
            return "REJECTED", "NO_ACTIVE_STAGE", "There is no active relic to deposit.", None
        stage = quest.stages[index]
        if args["stand"] != stage.vault_stand_id:
            return "REJECTED", "WRONG_STAND", "The active relic has its own protected stand.", None
        if stage.relic_id not in world.actor.inventory or world.actor.location_id != "relic_vault":
            return "REJECTED", "CUSTODY_OR_LOCATION_REQUIRED", "Carry the relic to the relic vault.", None
        if not route_completed(world, index):
            return "REJECTED", "LAWFUL_CUSTODY_REQUIRED", "A valid release route has not been completed.", None
        world.actor.inventory.remove(stage.relic_id)
        world.state.entities[stage.relic_id].location = stage.vault_stand_id
        state.stages[index] = "deposited"
        state.rank = index + 1
        state.active_stage += 1
        if state.active_stage < len(state.stages):
            state.stages[state.active_stage] = "available"
        state.milestones.append({"event": "deposited", "stage": index + 1,
                                 "relic_id": stage.relic_id, "revision": world.state.revision + 1})
        return "APPLIED", "RELIC_DEPOSITED", f"The {stage.relic_id} is secured and rank {state.rank} is recorded.", None
    if action == "relic_recognize":
        witness_here = any(actor.actor_id == quest.recognition_witness
                           and actor.location_id == world.actor.location_id
                           for actor in world.state.actors.values())
        if (state.active_stage != len(quest.stages) or state.recognized
                or world.actor.location_id != quest.recognition_location or not witness_here):
            return "REJECTED", "FINAL_HEARING_REQUIRED", "Complete all deposits and present them to Odin at court.", None
        state.recognized = True
        state.milestones.append({"event": "recognized", "rank": state.rank,
                                 "actor_id": world.actor_id, "revision": world.state.revision + 1})
        return "APPLIED", "COURT_RECOGNITION", "Odin recognizes Wren as a member of the court.", None
    raise ValueError("Unknown relic quest action")


def evaluate_goal(world: "World") -> dict[str, Any]:
    state = world.state.relic_quest
    achieved = bool(state and state.recognized and state.rank == len(world.scenario.relic_quest.stages))
    return {
        "status": "achieved" if achieved else "active",
        "reason": "Final court recognition is still required." if state and state.rank == len(world.scenario.relic_quest.stages) else "",
        "evidence": observation(world).get("relic_quest", {}),
        "observation_revision": world.revision(),
    }
