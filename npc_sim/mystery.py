from typing import TYPE_CHECKING, Any

from npc_sim.models import MysteryAccusation, MysteryState

if TYPE_CHECKING:
    from npc_sim.world import World


VERBS = {"accuse"}


def initial_state(world: "World") -> MysteryState:
    return MysteryState()


def candidate_text(world: "World") -> dict[str, list[str]]:
    config = world.scenario.mystery
    if config is None:
        return {}
    return {
        "killers": config.suspects,
        "victims": config.victims,
        "rooms": config.rooms,
        "weapons": config.weapons,
    }


def actions(world: "World") -> list[dict[str, Any]]:
    config = world.scenario.mystery
    if config is None or world.actor_id != config.detective_id:
        return []
    local = world.actor.location_id == config.accusation_location
    required = [eid for eid in config.required_evidence if eid not in world.actor.read_entities]
    reason = None
    if not local:
        reason = f"You must make the accusation in {config.accusation_location}."
    elif required:
        reason = "Read all required evidence before accusing: " + ", ".join(required) + "."
    properties = {
        "killer": {"type": "string", "enum": config.suspects},
        "victim": {"type": "string", "enum": config.victims},
        "room": {"type": "string", "enum": config.rooms},
        "weapon": {"type": "string", "enum": config.weapons},
    }
    return [{
        "id": "accuse",
        "description": "State a complete murder accusation: killer, victim, room and weapon.",
        "arguments_schema": {
            "type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False,
        },
        "targets": [], "availability": "blocked" if reason else "available", "reason": reason,
    }]


def apply(world: "World", args: dict[str, str]) -> tuple[str, str, str, None]:
    config = world.scenario.mystery
    if config is None or world.state.mystery is None:
        raise ValueError("Mystery state is unavailable")
    if world.actor_id != config.detective_id:
        return ("REJECTED", "DETECTIVE_REQUIRED",
                "Only the assigned detective can make the final accusation.", None)
    if world.actor.location_id != config.accusation_location:
        return ("REJECTED", "ACCUSATION_LOCATION_REQUIRED",
                f"The accusation must be made in {config.accusation_location}.", None)
    missing = [eid for eid in config.required_evidence if eid not in world.actor.read_entities]
    if missing:
        return ("REJECTED", "EVIDENCE_REQUIRED",
                "Read all required evidence before accusing: " + ", ".join(missing) + ".", None)
    correct = all(getattr(config.solution, key) == value for key, value in args.items())
    accusation = MysteryAccusation(actor_id=world.actor_id, **args, correct=correct)
    world.state.mystery.accusations.append(accusation)
    if correct:
        text = (f"The accusation is correct: {args['killer']} killed {args['victim']} "
                f"in {args['room']} with {args['weapon']}.")
        return "APPLIED", "MYSTERY_SOLVED", text, None
    return "APPLIED", "ACCUSATION_RECORDED", (
        "The accusation is recorded, but at least one part is inconsistent with the evidence. "
        "Continue investigating; the case remains open."), None


def evaluate_goal(world: "World") -> dict[str, Any]:
    config = world.scenario.mystery
    if config is None or world.state.mystery is None:
        raise ValueError("Missing mystery configuration")
    correct = [entry.model_dump() for entry in world.state.mystery.accusations if entry.correct]
    evidence = {
        "detective": config.detective_id,
        "accusation_location": config.accusation_location,
        "read_evidence": [eid for eid in config.required_evidence
                          if eid in world.state.actors[config.detective_id].read_entities]
        if config.detective_id in world.state.actors else [],
        "required_evidence": config.required_evidence,
        "accusations": [entry.model_dump() for entry in world.state.mystery.accusations],
    }
    if correct:
        return {
            "status": "achieved", "reason": "The detective made a complete, evidence-supported accusation.",
            "evidence": evidence, "observation_revision": world.revision(),
        }
    return {
        "status": "active", "reason": "The case remains unsolved.",
        "evidence": evidence, "observation_revision": world.revision(),
    }
