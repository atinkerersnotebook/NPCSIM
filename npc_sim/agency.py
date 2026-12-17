import copy
import json
import math
import random
import re
from dataclasses import dataclass
from typing import Any

from jsonschema import ValidationError, validate

from npc_sim.models import (
    AgencyChoice, CapacitySummary, Decision, EarnedItemSummary,
    FrontierExit, FrontierSummary, MissingGoalFrontier,
)


LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


@dataclass(frozen=True)
class AgencyCandidate:
    action_id: str
    arguments: dict[str, Any]
    tags: list[str]
    warning: str | None = None
    requires_confirmation: bool = False
    irreversible: bool = False
    safety_reason: str | None = None

    def as_option(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "arguments": self.arguments,
            "tags": self.tags,
            **({"warning": self.warning} if self.warning else {}),
        }


def decision_candidates(
        observation: dict[str, Any],
        memory: dict[str, Any],
        failed_signatures: set[str],
        *, semantic_candidate_tags: bool = True,
        law_only: bool = False) -> list[AgencyCandidate]:
    visible = {entity.get("id"): entity for entity in observation.get("visible_entities", [])}
    inventory = {item.get("id"): item for item in observation.get("self", {}).get("inventory", [])}
    blocking_needs = [
        need for need in observation.get("self", {}).get("needs", [])
        if need.get("enabled") and need.get("effects")
    ]
    known_entities = memory.get("known_entities") or {}
    progress = memory.get("goal_progress") or {}
    pending = set(progress.get("pending") or [])
    completed = set(progress.get("completed") or [])
    need_opportunities = direct_need_opportunities(observation)
    need_opportunities_by_target = {
        item["target_id"]: item for item in need_opportunities
    }
    preferences = persona_preferences(memory.get("agent_profile"))
    candidates: list[AgencyCandidate] = []
    for descriptor in observation.get("actions", []):
        if descriptor.get("availability") == "blocked":
            continue
        for arguments in _argument_variants(descriptor):
            try:
                validate(arguments, descriptor["arguments_schema"])
            except (KeyError, ValidationError):
                continue
            target = arguments.get("target")
            if not law_only and descriptor["id"] == "take" and target in completed:
                continue
            if (descriptor.get("target_requirements") or {}).get(target):
                continue
            if descriptor["id"] == "play_tic_tac_toe":
                available_cells = (observation.get("tic_tac_toe") or {}).get(
                    "available_cells") or []
                if arguments.get("cell") not in available_cells:
                    continue
            if not law_only and _candidate_is_futile(
                    descriptor["id"], arguments, visible, inventory, known_entities):
                continue
            if not law_only and _candidate_has_exhausted_key_use(
                    descriptor["id"], arguments, known_entities, memory):
                continue
            if not law_only and _candidate_exhausted_travel(
                    descriptor["id"], arguments, memory):
                continue
            if not law_only and not _candidate_matches_route_intent(
                    descriptor["id"], arguments, observation, memory):
                continue
            signature = _signature(descriptor["id"], arguments)
            if signature in failed_signatures:
                continue
            target_known = {
                **(known_entities.get(target) or {}),
                **(visible.get(target) or {}),
                **(inventory.get(target) or {}),
            }
            tags = _candidate_tags(
                descriptor["id"], target, target_known, pending, memory, arguments,
                blocking_needs, observation.get("visible_entities") or [])
            opportunity = need_opportunities_by_target.get(target)
            if (
                opportunity is not None
                and descriptor["id"] == opportunity["action_id"]
            ):
                tags.append("direct blocking-need action")
            unresolved_key_use = (
                descriptor["id"] == "drop"
                and any(
                    isinstance(entity, dict)
                    and entity.get("key_id") == target
                    and entity.get("locked") is True
                    for entity in known_entities.values()
                )
            )
            if unresolved_key_use:
                tags.append("carried key still has an observed locked use")
            if preferences:
                joined = " ".join((descriptor.get("description", ""), *tags)).casefold()
                if any(term and (term in joined or term.rstrip("s") in joined)
                       for term in preferences):
                    tags.append("persona preference")
            target_text = str((target_known or {}).get("name") or target or "").casefold()
            used_item = {
                **((memory.get("known_entities") or {}).get(arguments.get("item")) or {}),
                **(inventory.get(arguments.get("item")) or {}),
            }
            item_text = str((used_item or {}).get("name") or arguments.get("item") or "").casefold()
            if semantic_candidate_tags:
                if descriptor["id"] == "hit":
                    tags.append("destructive action")
                    if any(value in target_text for value in ("key", "tool")):
                        tags.extend(("protected key/tool target", "possible goal prerequisite"))
                    if (target_known or {}).get("kind") == "lock" or (
                            (target_known or {}).get("kind") == "door"
                            and (target_known or {}).get("locked")):
                        tags.extend(("protected route component", "do not destroy while locked"))
                    if any(value in item_text for value in ("key", "tool")):
                        tags.append("key/tool used destructively")
                if descriptor["id"] == "take" and "key" in target_text:
                    locked_obstacles = [
                        entity for entity in known_entities.values()
                        if isinstance(entity, dict) and (
                            entity.get("kind") == "lock" or entity.get("locked") is True)
                        and entity.get("key_id") == target
                    ]
                    if locked_obstacles:
                        tags.extend(("key for locked obstacle", "possible goal prerequisite"))
            warning = None
            requires_confirmation = irreversible = False
            safety_reason = None
            if not law_only:
                warning = _candidate_warning(
                    descriptor["id"], arguments, memory, list(inventory.values()))
                if (
                    opportunity is not None
                    and descriptor["id"] in {"drop", "give", "place"}
                ):
                    warning = (
                        f"{target} can currently satisfy the active "
                        f"{opportunity['need_id']} need via {opportunity['action_id']}; "
                        "use it first instead of discarding it."
                    )
                if unresolved_key_use:
                    warning = (
                        f"{target} is still matched to an observed locked obstacle; "
                        "avoid dropping and immediately retaking it unless capacity must be "
                        "freed for an active need."
                    )
                safety_warning, requires_confirmation, irreversible, safety_reason = _safety_semantics(
                    descriptor["id"], arguments, visible, inventory, memory)
                warning = safety_warning or warning
            if law_only:
                tags = ["advertised legal action"]
            candidate = AgencyCandidate(
                descriptor["id"], arguments, list(dict.fromkeys(tags)), warning,
                requires_confirmation, irreversible, safety_reason)
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def shortlist(
        observation: dict[str, Any],
        memory: dict[str, Any],
        failed_signatures: set[str],
        seed: int,
        minimum: int,
        maximum: int,
        *, expanded: bool = False,
        semantic_candidate_tags: bool = True,
        law_only: bool = False) -> tuple[list[AgencyCandidate], list[AgencyCandidate]]:
    candidates = decision_candidates(
        observation, memory, failed_signatures,
        semantic_candidate_tags=semantic_candidate_tags,
        law_only=law_only)
    randomizer = random.Random(seed)
    if expanded:
        randomizer.shuffle(candidates)
        return candidates[:len(LETTERS) - 1], candidates
    by_tag: dict[str, list[AgencyCandidate]] = {}
    for candidate in candidates:
        for tag in candidate.tags:
            by_tag.setdefault(tag, []).append(candidate)
    selected: list[AgencyCandidate] = []
    direct_need = [
        candidate for candidate in candidates
        if "direct blocking-need action" in candidate.tags
    ]
    if direct_need:
        selected.append(direct_need[randomizer.randrange(len(direct_need))])
    preferred = [candidate for candidate in candidates if "persona preference" in candidate.tags]
    if preferred:
        preferred_choice = preferred[randomizer.randrange(len(preferred))]
        if preferred_choice not in selected:
            selected.append(preferred_choice)
    tags = list(by_tag)
    randomizer.shuffle(tags)
    for tag in tags:
        if len(selected) >= maximum:
            break
        eligible = by_tag[tag]
        choice = eligible[randomizer.randrange(len(eligible))]
        if choice not in selected:
            selected.append(choice)
    remaining = [candidate for candidate in candidates if candidate not in selected]
    randomizer.shuffle(remaining)
    needed = max(0, minimum - len(selected))
    selected.extend(remaining[:needed])
    remaining = remaining[needed:]
    selected.extend(remaining[:max(0, maximum - len(selected))])
    randomizer.shuffle(selected)
    return selected[:maximum], candidates


def option_record(
        candidates: list[AgencyCandidate], *,
        include_other: bool = True) -> list[dict[str, Any]]:
    options = [
        {
            "letter": LETTERS[index],
            **candidate.as_option(),
            "candidate": _candidate_label(candidate),
        }
        for index, candidate in enumerate(candidates)
    ]
    if include_other and len(options) < len(LETTERS):
        options.append({
            "letter": LETTERS[len(options)], "action_id": "other", "arguments": {},
            "tags": ["see every available action"], "candidate": "Other: see every available action",
        })
    return options


def situation(memory: dict[str, Any], *, blocked: dict[str, Any] | None = None) -> dict[str, Any]:
    progress = memory.get("goal_progress") or {}
    value: dict[str, Any] = {
        "pending": list(progress.get("pending") or []),
        "required_later": copy.deepcopy(memory.get("required_later") or []),
    }
    if blocked:
        value["blocked_last_turn"] = blocked
    return value


def earned_progress(memory: dict[str, Any]) -> list[str]:
    ledger: list[str] = []
    for entry in memory.get("recent") or []:
        if entry.get("outcome") != "APPLIED" or not entry.get("made_progress", False):
            continue
        action_id = str(entry.get("action_id") or "")
        arguments = entry.get("arguments") or {}
        target = str(arguments.get("target") or "")
        item = str(arguments.get("item") or "")
        if action_id == "open" and target:
            text = f"Opened {target}."
        elif action_id == "close" and target:
            text = f"Closed {target}."
        elif action_id == "unlock" and target:
            text = f"Unlocked {target}{f' with {item}' if item else ''}."
        elif action_id == "take" and target:
            text = f"Acquired {target} and carried it."
        elif action_id == "drop" and target:
            text = f"Put down {target}."
        elif action_id == "go" and entry.get("location_id"):
            text = f"Crossed {target or 'an exit'} and reached {entry.get('location_id')}."
        elif str(entry.get("code") or "").casefold() in {
                "broken", "prepared", "completed", "installed", "delivered"}:
            text = f"{entry['code'].replace('_', ' ').title()}: {entry.get('explanation', '')}"
        else:
            continue
        if text not in ledger:
            ledger.append(text)
    return ledger[-8:]


def direct_need_opportunities(
        observation: dict[str, Any]) -> list[dict[str, Any]]:
    self_state = observation.get("self") or {}
    needs = [
        need for need in self_state.get("needs") or []
        if (
            isinstance(need, dict)
            and need.get("enabled")
            and (
                float(need.get("level") or 0) > 0
                or bool(need.get("effects"))
            )
        )
    ]
    if not needs:
        return []
    inventory = {
        item.get("id"): item for item in self_state.get("inventory") or []
        if isinstance(item, dict) and item.get("id")
    }
    visible = {
        entity.get("id"): entity for entity in observation.get("visible_entities") or []
        if isinstance(entity, dict) and entity.get("id")
    }
    actions = {
        action.get("id"): action for action in observation.get("actions") or []
        if isinstance(action, dict)
        and action.get("availability") != "blocked"
        and action.get("id")
    }
    opportunities: list[dict[str, Any]] = []
    for need in needs:
        need_id = str(need.get("id") or "")
        for target_id, item in {**visible, **inventory}.items():
            action_id = None
            if need_id == "food" and item.get("food"):
                if target_id in inventory and "eat" in actions:
                    action_id = "eat"
                elif target_id in visible and "take" in actions:
                    action_id = "take"
            elif need_id and item.get(f"satisfies_{need_id}"):
                recovery = next(
                    name for name in ("recover", "rest", "use")
                    if name in actions
                ) if any(name in actions for name in ("recover", "rest", "use")) else None
                action_id = recovery
            if action_id is None:
                continue
            descriptor = actions[action_id]
            targets = descriptor.get("targets") or []
            properties = (
                (descriptor.get("arguments_schema") or {}).get("properties") or {})
            enum = (
                (properties.get("target") or {}).get("enum") or []
                if isinstance(properties.get("target"), dict) else []
            )
            if targets and target_id not in targets:
                continue
            if enum and target_id not in enum:
                continue
            opportunities.append({
                "need_id": need_id,
                "effects": list(need.get("effects") or []),
                "target_id": target_id,
                "action_id": action_id,
                "carried": target_id in inventory,
                "visible": target_id in visible,
                "provenance": (
                    f"{target_id} is "
                    f"{'carried' if target_id in inventory else 'visible'}; "
                    f"{action_id} is currently advertised for this blocking need."
                ),
            })
    return opportunities[-10:]


def earned_dependency_tracks(
        goal: dict[str, Any],
        observation: dict[str, Any],
        memory: dict[str, Any]) -> list[dict[str, Any]]:
    tracks: list[dict[str, Any]] = []
    known = memory.get("known_entities") or {}
    visible = {
        entity.get("id"): entity
        for entity in observation.get("visible_entities") or []
        if isinstance(entity, dict) and entity.get("id")
    }
    entities = {**known, **visible}
    actions = {
        action.get("id") for action in observation.get("actions") or []
        if isinstance(action, dict) and action.get("availability") != "blocked"
    }
    inventory = {
        item.get("id") for item in (observation.get("self") or {}).get("inventory") or []
        if isinstance(item, dict) and item.get("id")
    }
    progress = memory.get("goal_progress") or {}
    completed = set(progress.get("completed") or [])
    current_location = (observation.get("self") or {}).get("location_id")
    objective_location = progress.get("objective_location_id")

    for entity_id, entity in known.items():
        if not isinstance(entity, dict):
            continue
        text = entity.get("text")
        inspection = entity.get("inspection") or {}
        if (
            not isinstance(text, str)
            or not text.strip()
            or int(inspection.get("read") or 0) <= 0
        ):
            continue
        tracks.append({
            "id": f"instruction:{entity_id}",
            "objective": (
                f"Derive and follow the instructions from "
                f"{entity.get('name') or entity_id}."
            ),
            "status": "active",
            "blocker": (
                "The document has been read; its requirements now need an earned "
                "ordered plan."
            ),
            "plan": [
                "Author a concrete plan from the read instruction text.",
                "Execute only currently advertised actions that satisfy the plan.",
                "Reconcile the plan after each authoritative result.",
            ],
            "next_dependency": (
                "Derive the next concrete, currently executable requirement from "
                "the read text."
            ),
            "persist_until": (
                "The NPC records completion from world verification or new earned "
                "evidence explicitly supersedes this instruction plan."
            ),
            "evidence": {
                "document_id": entity_id,
                "read_revision": inspection.get("last_revision"),
                "instruction_text": text,
            },
        })

    for entity_id, entity in entities.items():
        if (
            not isinstance(entity, dict)
            or entity.get("jammed") is not True
            or entity.get("open") is True
            or entity.get("broken") is True
            or entity.get("status") == "broken"
        ):
            continue
        target_actions = [
            action for action in observation.get("actions") or []
            if isinstance(action, dict)
            and entity_id in (action.get("targets") or [])
        ]
        hit_available = next((
            action for action in target_actions if action.get("id") == "hit"
        ), None)
        carried_tools = [
            item.get("id")
            for item in (observation.get("self") or {}).get("inventory") or []
            if isinstance(item, dict)
            and item.get("id")
            and int(item.get("damage") or 0) > 0
        ]
        if hit_available and carried_tools:
            next_dependency = (
                f"Resolve the jam on {entity_id} with earned carried tool "
                f"{carried_tools[0]} and recheck its state."
            )
        else:
            next_dependency = (
                f"Find an earned action or carried tool capable of resolving "
                f"the jam on {entity_id}."
            )
        tracks.append({
            "id": f"obstacle:{entity_id}",
            "objective": f"Unjam {entity.get('name') or entity_id}.",
            "status": "active",
            "blocker": (
                f"{entity_id} is observed jammed and cannot be opened normally."
            ),
            "plan": [
                next_dependency,
                f"Recheck {entity_id} after each successful state-changing action.",
                f"Open or inspect {entity_id} once the jam is removed.",
            ],
            "next_dependency": next_dependency,
            "persist_until": (
                "Observation shows the jam removed, the container open/broken, or "
                "the jammed state disproven."
            ),
            "evidence": {
                "entity_id": entity_id,
                "jammed": True,
                "open": entity.get("open"),
                "available_actions": sorted({
                    action.get("id") for action in target_actions if action.get("id")
                }),
                "carried_tools": carried_tools,
            },
        })

    for need in (observation.get("self") or {}).get("needs") or []:
        if (
            not isinstance(need, dict)
            or not need.get("enabled")
            or (
                float(need.get("level") or 0) <= 0
                and not need.get("effects")
            )
        ):
            continue
        need_id = str(need.get("id") or "")
        opportunities = [
            item for item in direct_need_opportunities(observation)
            if item.get("need_id") == need_id
        ]
        immediate = next((item for item in opportunities if item.get("carried")), None)
        reachable = next((item for item in opportunities if not item.get("carried")), None)
        if immediate:
            blocker = (
                f"{immediate['target_id']} is carried and the "
                f"{immediate['action_id']} action is advertised."
            )
            next_dependency = (
                f"Satisfy {need_id} with carried {immediate['target_id']} through "
                f"{immediate['action_id']}."
            )
            plan = [
                f"Recognize blocking {need_id} need.",
                next_dependency,
                "Recheck movement availability after need recovery.",
            ]
        elif reachable:
            blocker = (
                f"{reachable['target_id']} is visible and can satisfy {need_id} after "
                f"{reachable['action_id']}."
            )
            next_dependency = (
                f"Acquire {reachable['target_id']} so it can satisfy {need_id}."
            )
            plan = [
                f"Recognize blocking {need_id} need.",
                next_dependency,
                f"Use {reachable['target_id']} to satisfy {need_id}.",
                "Recheck movement availability after need recovery.",
            ]
        else:
            known_source = next((
                {
                    "id": entity_id,
                    **entity,
                }
                for entity_id, entity in known.items()
                if (
                    need_id == "food" and entity.get("food") is True
                )
            ), None)
            if known_source:
                source_location = (
                    known_source.get("last_seen_location")
                    or known_source.get("location")
                )
                blocker = (
                    f"The {need_id} need is active; {known_source['id']} was last "
                    f"observed at {source_location or 'an earned location'}."
                )
                next_dependency = (
                    f"Reach the earned {need_id} source {known_source['id']} and "
                    "satisfy the need before committing to travel."
                )
                plan = [
                    f"Keep the active {need_id} need in the plan.",
                    next_dependency,
                    "Recheck movement availability after need recovery.",
                ]
                tracks.append({
                    "id": f"need:{need_id}",
                    "objective": f"Satisfy the active {need_id} need.",
                    "status": "active",
                    "blocker": blocker,
                    "plan": plan,
                    "next_dependency": next_dependency,
                    "persist_until": (
                        "The need is disabled/recovered, or the last observed source is "
                        "disproven by world observation."
                    ),
                    "evidence": {
                        "need_id": need_id,
                        "effects": list(need.get("effects") or []),
                        "source_id": known_source["id"],
                        "last_seen_location": source_location,
                        "opportunities": opportunities,
                    },
                })
                continue
            blocker = (
                f"The {need_id} need is active, but no currently advertised satisfying "
                "item/action is visible or carried."
            )
            next_dependency = (
                f"Find an earned source or action for the active {need_id} need."
            )
            plan = [
                f"Recognize blocking {need_id} need.",
                next_dependency,
                "Revalidate the track after each discovery.",
            ]
        tracks.append({
            "id": f"need:{need_id}",
            "objective": f"Satisfy the active {need_id} need.",
            "status": "active",
            "blocker": blocker,
            "plan": plan,
            "next_dependency": next_dependency,
            "persist_until": (
                "The need is no longer enabled/effective, or the current satisfying "
                "item/action is disproven by world observation."
            ),
            "evidence": {
                "need_id": need_id,
                "effects": list(need.get("effects") or []),
                "opportunities": opportunities,
            },
        })

    pending = [
        item for item in (progress.get("pending") or [])
        if isinstance(item, str) and item not in completed
    ]
    pending_items = [item for item in pending if item != "returned_home"]
    exit_goal = goal.get("type") in {
        "actor_at_exit_location", "actor_outside_start_location",
        "all_actors_at_exit_location",
    }
    if exit_goal:
        pending_items = []
    if pending_items:
        for item_id in pending_items:
            entity = entities.get(item_id) or {}
            carried = item_id in inventory
            location = entity.get("last_seen_location") or entity.get("location")
            if carried:
                blocker = f"{item_id} is carried but not yet delivered."
                if (
                    objective_location == current_location
                    and "drop" in actions
                ):
                    next_dependency = (
                        f"Deliver {item_id} now at the current objective location "
                        f"with the advertised drop action."
                    )
                    plan = [f"Keep {item_id} carried.", next_dependency]
                else:
                    next_dependency = (
                        f"Reach the earned objective destination "
                        f"{objective_location or 'and deliver it'}."
                    )
                    plan = [f"Keep {item_id} carried.", next_dependency,
                            f"Deliver {item_id} there."]
            elif location:
                blocker = f"{item_id} was last observed at {location}."
                next_dependency = f"Reach the earned location {location} and acquire it."
                plan = [next_dependency, f"Deliver {item_id} at the objective location."]
            else:
                blocker = f"{item_id} has no earned location yet."
                next_dependency = "Explore the earned untried frontier without guessing a location."
                plan = [next_dependency, f"Acquire and deliver {item_id}."]
            tracks.append({
                "id": f"goal:{item_id}",
                "objective": f"Complete {item_id}.",
                "status": "active",
                "blocker": blocker,
                "plan": plan,
                "next_dependency": next_dependency,
                "persist_until": (
                    "World verification completes this condition or observation disproves "
                    "the current earned location."
                ),
                "evidence": {
                    "pending_item": item_id,
                    "carried": carried,
                    "last_seen_location": location,
                    "objective_location_id": objective_location,
                    "at_objective_location": objective_location == current_location,
                },
            })
    else:
        if exit_goal:
            doors = [
                entity for entity in entities.values()
                if isinstance(entity, dict)
                and entity.get("kind") == "door"
            ]
            for index, door in enumerate(doors):
                requirements = [
                    str((action.get("target_requirements") or {}).get(door.get("id")) or "")
                    for action in observation.get("actions") or []
                    if isinstance(action, dict)
                ]
                if any("locked" in requirement.casefold() for requirement in requirements):
                    doors[index] = {**door, "locked": True}
            visible_doors = [
                entity for entity in doors
                if entity.get("id") in visible
            ]
            candidates = visible_doors or doors
            locked = next((
                entity for entity in candidates if entity.get("locked") is True
            ), None)
            closed = next((
                entity for entity in candidates
                if entity.get("locked") is not True and entity.get("open") is not True
            ), None)
            open_exit = next((
                entity for entity in candidates
                if entity.get("open") is True and entity.get("locked") is not True
            ), None)
            if locked:
                lock_entity = entities.get(locked.get("lock_id")) or locked
                lock_key_id = lock_entity.get("key_id") or locked.get("key_id")
                matching_key = next((
                    entity_id for entity_id, entity in entities.items()
                    if entity_id
                    and (entity.get("kind") == "item")
                    and entity_id == lock_key_id
                ), None)
                if matching_key and matching_key in inventory:
                    blocker = (
                        f"{locked['id']} is locked and its matching key "
                        f"{matching_key} is carried."
                    )
                    next_dependency = (
                        f"Resolve the lock with carried {matching_key}."
                    )
                elif matching_key:
                    blocker = (
                        f"{locked['id']} is locked and matching key "
                        f"{matching_key} is observed."
                    )
                    next_dependency = (
                        f"Acquire observed {matching_key} to resolve the lock."
                    )
                else:
                    unopened_containers = [
                        entity for entity in visible.values()
                        if isinstance(entity, dict)
                        and entity.get("kind") == "container"
                        and entity.get("open") is not True
                    ]
                    if unopened_containers:
                        candidate = unopened_containers[0].get("id")
                        blocker = (
                            f"{locked['id']} is locked; the matching key is not visible. "
                            f"An unopened container {candidate} remains available."
                        )
                        next_dependency = (
                            f"Open the earned container {candidate} and inspect its "
                            "newly exposed contents for the lock prerequisite."
                        )
                    else:
                        blocker = f"{locked['id']} is locked; no matching key is earned yet."
                        next_dependency = "Find the earned prerequisite for the locked exit."
                plan = [
                    next_dependency,
                    f"Open {locked['id']} after the lock state changes.",
                    f"Cross {locked['id']} when it is open.",
                ]
                evidence = locked
            elif closed:
                blocker = f"{closed['id']} is closed but not locked."
                next_dependency = f"Open {closed['id']} using the advertised action."
                plan = [next_dependency, f"Cross {closed['id']} when it is open."]
                evidence = closed
            elif open_exit:
                blocker = f"{open_exit['id']} is open and ready to cross."
                next_dependency = f"Use the open route {open_exit['id']}."
                plan = [next_dependency]
                evidence = open_exit
            else:
                blocker = "No exit-route state is currently earned."
                next_dependency = "Explore the earned untried frontier."
                plan = [next_dependency]
                evidence = {}
            tracks.append({
                "id": "goal:exit",
                "objective": str(goal.get("objective") or "Reach the exit."),
                "status": "active",
                "blocker": blocker,
                "plan": plan,
                "next_dependency": next_dependency,
                "persist_until": (
                    "World verification completes the exit goal or observation changes "
                    "the route's earned lock/open state."
                ),
                "evidence": {
                    "door": evidence.get("id"),
                    "locked": evidence.get("locked"),
                    "open": evidence.get("open"),
                    "key_id": (
                        entities.get(evidence.get("lock_id"), {}).get("key_id")
                        or evidence.get("key_id")
                    ),
                    "available_actions": sorted(actions),
                },
            })
    return tracks


def frontier_summary(
        observation: dict[str, Any], memory: dict[str, Any]) -> FrontierSummary:
    current = (observation.get("self") or {}).get("location_id")
    visited = list((memory.get("visited_locations") or {}).keys())
    visited_set = set(visited)
    recent = memory.get("recent") or []
    route_memory = (memory.get("route_memory") or {}).get("edges") or {}
    route_counts: dict[str, int] = {}
    for edge in route_memory.values():
        route_id = edge.get("route_id")
        if isinstance(route_id, str):
            route_counts[route_id] = route_counts.get(route_id, 0) + 1
    go_actions = {
        action.get("id"): action for action in observation.get("actions") or []
        if action.get("id") == "go"
    }.get("go")
    requirements = (go_actions or {}).get("target_requirements") or {}
    exits = []
    for entity_id, entity in (memory.get("known_entities") or {}).items():
        if not isinstance(entity, dict) or entity.get("kind") != "door":
            continue
        destination = entity.get("leads_to")
        attempts = [
            entry for entry in recent
            if entry.get("action_id") == "go"
            and (entry.get("arguments") or {}).get("target") == entity_id
        ]
        no_change = sum(not entry.get("made_progress", False) for entry in attempts)
        blocked_reason = requirements.get(entity_id)
        if blocked_reason:
            state = "blocked"
        elif entity.get("locked") is True:
            state = "blocked"
        elif no_change >= 3:
            state = "exhausted"
        elif destination in visited_set or attempts:
            state = "traversed"
        else:
            state = "untried"
        exits.append(FrontierExit(
            id=entity_id,
            location_id=entity.get("last_seen_location"),
            destination_id=destination,
            state=state,
            open=entity.get("open"),
            locked=entity.get("locked"),
            blocked_reason=blocked_reason,
            traversal_count=len(attempts),
            no_change_count=no_change,
            provenance=(
                f"Observed at {entity.get('last_seen_location') or 'an earned location'}; "
                f"{len(attempts)} recent attempts."
            ),
        ))
    exhaustion = _exhausted_travel_cycles(recent, current)
    exhausted_signatures = {
        entry["route_id"] for entry in exhaustion
        if isinstance(entry.get("route_id"), str)
    }
    for exit_item in exits:
        if exit_item.id in exhausted_signatures:
            exit_item.state = "exhausted"
            exit_item.no_change_count = max(
                exit_item.no_change_count,
                next(entry["attempts"] for entry in exhaustion
                     if entry.get("route_id") == exit_item.id))
    return FrontierSummary(
        current_location_id=current,
        visited_location_ids=visited[-40:],
        exits=sorted(exits, key=lambda item: item.id)[-16:],
        exhausted_cycles=exhaustion[-2:],
        new_frontier_locations=[
            entity_id for entity_id in visited
            if entity_id != current and entity_id not in {
                entry.get("location_id") for entry in recent
                if isinstance(entry, dict)
            }
        ][-8:],
    )


def _exhausted_travel_cycles(
        recent: list[dict[str, Any]],
        current_location: str | None) -> list[dict[str, Any]]:
    movement = [
        entry for entry in recent
        if entry.get("action_id") == "go"
    ][-12:]
    cycles: list[dict[str, Any]] = []
    for width in (2, 3, 4, 5, 6):
        minimum_repeats = width * 2
        if len(movement) < minimum_repeats:
            continue
        locations = [
            entry.get("location_id") for entry in movement
            if entry.get("location_id")
        ]
        if len(locations) < minimum_repeats:
            continue
        pattern = locations[-width:]
        repetitions = 0
        for end in range(len(locations), 0, -width):
            if locations[max(0, end - width):end] != pattern:
                break
            repetitions += 1
        if repetitions >= 2:
            route_entries = movement[-width * min(repetitions, 3):]
            route_ids = sorted({
                str((entry.get("arguments") or {}).get("target"))
                for entry in route_entries
                if (entry.get("arguments") or {}).get("target")
            })
            for route_id in route_ids:
                cycles.append({
                    "route_id": route_id,
                    "locations": pattern,
                    "current_location_id": current_location,
                    "attempts": sum(
                        (entry.get("arguments") or {}).get("target") == route_id
                        for entry in route_entries),
                    "changed_state": any(
                        entry.get("made_progress") for entry in route_entries),
                    "retry_after": (
                        "new discovery, newly opened route, changed capacity, "
                        "new key/tool, or changed observation"
                    ),
                })
            break
    return cycles


def missing_goal_frontiers(
        observation: dict[str, Any], memory: dict[str, Any],
        frontier: FrontierSummary) -> list[MissingGoalFrontier]:
    pending = list((memory.get("goal_progress") or {}).get("pending") or [])
    inventory = {
        item.get("id") for item in (observation.get("self") or {}).get("inventory") or []
        if item.get("id")
    }
    known = memory.get("known_entities") or {}
    visited = set(frontier.visited_location_ids)
    exits = frontier.exits
    candidate_locations = [
        exit_item.destination_id or exit_item.id
        for exit_item in exits
        if exit_item.state == "untried"
    ]
    candidate_locations += [
        entity_id for entity_id, entity in known.items()
        if isinstance(entity, dict)
        and entity.get("kind") == "container"
        and entity.get("open") is not True
        and entity_id not in candidate_locations
    ]
    summaries = []
    for item_id in pending:
        if item_id == "returned_home":
            summaries.append(MissingGoalFrontier(
                pending_item=item_id,
                state="last_seen",
                last_seen_location_id=(
                    memory.get("previous_location_id")
                    if item_id in visited else None
                ),
                candidate_frontier_location_ids=[],
                provenance="Required by current world goal verification.",
            ))
            continue
        if item_id in inventory:
            state = "carried"
            location = None
            blocked = None
        elif item_id in known:
            entity = known[item_id] or {}
            location = entity.get("last_seen_location") or entity.get("location")
            requirements = [
                reason for exit_item in exits
                for reason in [exit_item.blocked_reason]
                if reason and exit_item.destination_id == location
            ]
            state = "unreachable" if requirements else "last_seen"
            blocked = requirements[0] if requirements else None
        else:
            state = "unobserved"
            location = None
            blocked = None
        summaries.append(MissingGoalFrontier(
            pending_item=item_id,
            state=state,
            last_seen_location_id=location,
            blocked_reason=blocked,
            candidate_frontier_location_ids=(
                    candidate_locations[:6] if state == "unobserved" else []),
            provenance=(
                "Carried in current observation." if state == "carried"
                else f"Remembered from observation at {location}." if location
                else "Listed as pending, but no earned entity location exists."
            ),
        ))
    return summaries


def earned_item_summaries(
        observation: dict[str, Any],
        memory: dict[str, Any]) -> list[EarnedItemSummary]:
    inventory = observation.get("self", {}).get("inventory") or []
    carried = {item.get("id"): item for item in inventory if item.get("id")}
    known = memory.get("known_entities") or {}
    pending = set((memory.get("goal_progress") or {}).get("pending") or [])
    visible_items = {
        entity.get("id"): entity
        for entity in observation.get("visible_entities") or []
        if isinstance(entity, dict) and entity.get("id")
    }
    relevant = [
        *carried,
        *(entity_id for entity_id in pending if entity_id in known),
        *(entity_id for entity_id in visible_items if (
            visible_items[entity_id].get("kind") != "door"
            and (
                visible_items[entity_id].get("kind") != "container"
                or entity_id in carried
            ))),
    ]
    summaries = []
    for entity_id in dict.fromkeys(relevant):
        item = {
            **(known.get(entity_id) or {}),
            **(visible_items.get(entity_id) or {}),
            **(carried.get(entity_id) or {}),
        }
        if not isinstance(item, dict) or item.get("kind") == "door":
            continue
        name = str(item.get("name") or entity_id)
        text = f"Observed {name}."
        if entity_id in pending:
            classification = "pending_objective"
            use = "Required by the current world verification."
        elif item.get("food"):
            classification = "blocking_need_item"
            use = "Observed as food."
        elif any(term in name.casefold() for term in ("key", "tool")) and any(
                lock.get("locked") is True
                and (
                    str((lock.get("id") or "")).casefold() in name.casefold()
                    or "key" in name.casefold()
                )
                for lock in known.values()
                if isinstance(lock, dict)
                and lock.get("kind") in {"lock", "door"}):
            classification = "observed_key_or_tool"
            use = f"Observed {name.lower()} may operate an advertised lock or task."
        else:
            classification = "unknown"
            use = None
        summaries.append(EarnedItemSummary(
            id=entity_id,
            name=name,
            location_id=item.get("location") or item.get("last_seen_location"),
            carried=entity_id in carried,
            inventory_units=int(item.get("inventory_units") or 1),
            classification=classification,
            remaining_observed_use=use,
            provenance=text,
        ))
    ordered = sorted(summaries, key=lambda item: (
        0 if item.classification == "pending_objective"
        else 1 if item.classification == "blocking_need_item"
        else 2 if item.classification == "observed_key_or_tool"
        else 3,
        item.id,
    ))
    return ordered[:10]


def capacity_summary(
        observation: dict[str, Any],
        items: list[EarnedItemSummary]) -> CapacitySummary:
    self_state = observation.get("self") or {}
    body = self_state.get("body") or {}
    carrying = body.get("carrying") or {}
    limit = carrying.get("limit", self_state.get("capacity"))
    used = carrying.get("used")
    if not isinstance(used, int):
        used = sum(
            int(item.get("inventory_units") or 1)
            for item in self_state.get("inventory") or []
        )
    remaining = max(0, int(limit) - used) if isinstance(limit, int) else None
    by_id = {item.id: item for item in items}
    carried_ids = [
        item.get("id") for item in self_state.get("inventory") or []
        if isinstance(item.get("id"), str)
    ]
    reserved = [
        item_id for item_id in carried_ids
        if by_id.get(item_id) and by_id[item_id].classification in {
            "pending_objective", "blocking_need_item"}
    ]
    reusable = [
        item_id for item_id in carried_ids
        if by_id.get(item_id) and by_id[item_id].classification == "observed_key_or_tool"
    ]
    unclassified = [
        item_id for item_id in carried_ids
        if item_id not in set(reserved + reusable)
    ]
    drop_actions = []
    descriptor = next((
        action for action in observation.get("actions") or []
        if action.get("id") == "drop"
    ), None)
    if descriptor is not None:
        for target in descriptor.get("targets") or []:
            if target in carried_ids:
                drop_actions.append({
                    "target": target,
                    "units_freed": by_id.get(target).inventory_units if by_id.get(target) else 1,
                })
    fit_after_drop = {}
    for drop in drop_actions:
        item_id = str(drop["target"])
        freed = int(drop["units_freed"])
        fit_after_drop[item_id] = sorted({
            item_id_candidate.id for item_id_candidate in items
            if not item_id_candidate.carried
            and (remaining is None
                 or remaining + freed >= item_id_candidate.inventory_units)
        })
    remaining_use = {
        item.id: item.remaining_observed_use
        for item in items
        if item.carried and item.remaining_observed_use
    }
    return CapacitySummary(
        limit=int(limit) if isinstance(limit, int) else None,
        used=used,
        remaining=remaining,
        reserved_item_ids=reserved,
        reusable_item_ids=reusable,
        unclassified_item_ids=unclassified,
        drop_actions=drop_actions,
        fit_after_drop=fit_after_drop,
        remaining_observed_use=remaining_use,
    )


def _candidate_exhausted_travel(
        action_id: str, arguments: dict[str, Any],
        memory: dict[str, Any]) -> bool:
    if action_id != "go":
        return False
    target = arguments.get("target")
    recent = memory.get("recent") or []
    current = (memory.get("last_observation") or {}).get(
        "self", {}).get("location_id")
    return any(
        cycle.get("route_id") == target
        for cycle in _exhausted_travel_cycles(recent, current)
    )


def _candidate_matches_route_intent(
        action_id: str, arguments: dict[str, Any],
        observation: dict[str, Any],
        memory: dict[str, Any],
        intent: dict[str, Any] | None = None) -> bool:
    intent = intent if intent is not None else memory.get("route_intent")
    if not isinstance(intent, dict):
        return True
    target_id = intent.get("target_id")
    kind = intent.get("kind")
    current = (observation.get("self") or {}).get("location_id")
    known = memory.get("known_entities") or {}
    visible = {
        entity.get("id") for entity in observation.get("visible_entities") or []
        if entity.get("id")
    }
    inventory = {
        item.get("id") for item in observation.get("self", {}).get("inventory") or []
        if item.get("id")
    }
    direct_target = arguments.get("target") == target_id
    if kind == "acquire_known_item":
        if target_id in visible:
            if direct_target and action_id in {"take", "open", "read", "search"}:
                return True
            drop = next((
                action for action in observation.get("actions") or []
                if action.get("id") == "drop"
            ), None)
            if drop is not None and action_id == "drop":
                return True
            return False
        destination = (known.get(target_id) or {}).get(
            "last_seen_location") or (known.get(target_id) or {}).get("location")
        return action_id == "go" and arguments.get("target") in _next_earned_route_targets(
            memory, current, destination)
    if kind == "return_to_objective_location":
        if current == target_id:
            return action_id in {"drop", "deliver", "place", "give"}
        return action_id == "go" and arguments.get("target") in _next_earned_route_targets(
            memory, current, target_id)
    if kind == "explore_frontier":
        if (
            action_id == "go" and arguments.get("target") == target_id
            or direct_target and action_id in {"open", "unlock", "look", "search"}
        ):
            return True
        destination = (known.get(target_id) or {}).get(
            "last_seen_location") or (known.get(target_id) or {}).get("location")
        return action_id == "go" and arguments.get("target") in _next_earned_route_targets(
            memory, current, destination)
    if kind == "resolve_observed_prerequisite":
        destination = (known.get(target_id) or {}).get(
            "last_seen_location") or (known.get(target_id) or {}).get("location")
        if target_id in visible or target_id in inventory:
            return direct_target or arguments.get("item") == target_id
        return action_id == "go" and arguments.get("target") in _next_earned_route_targets(
            memory, current, destination)
    return True


def _next_earned_route_targets(
        memory: dict[str, Any],
        origin: str | None,
        destination: str | None) -> set[str]:
    if not origin or not destination or origin == destination:
        return set()
    graph: dict[str, list[tuple[str, str]]] = {}
    for edge in ((memory.get("route_memory") or {}).get("edges") or {}).values():
        start = edge.get("origin")
        finish = edge.get("destination")
        route = edge.get("route_id") or edge.get("arguments", {}).get("target")
        if isinstance(start, str) and isinstance(finish, str) and isinstance(route, str):
            graph.setdefault(start, []).append((finish, route))
            graph.setdefault(finish, []).append((start, route))
    queue = [(origin, [])]
    seen = {origin}
    while queue:
        location, routes = queue.pop(0)
        if location == destination:
            return {routes[0]} if routes else set()
        for next_location, route in graph.get(location, []):
            if next_location in seen:
                continue
            seen.add(next_location)
            queue.append((next_location, routes + [route]))
    return set()


def agency_messages(
        name: str,
        persona: dict[str, Any],
        goal: dict[str, Any],
        observation: dict[str, Any],
        memory: dict[str, Any],
        options: list[dict[str, Any]],
        current_situation: dict[str, Any],
        *, prompt_guardrails: bool = True,
        notebook_updates: bool = True,
        plan_steps: bool = True,
        route_intents: bool = True,
        strict: bool = False) -> list[dict[str, str]]:
    documents = persona.get("documents") if isinstance(persona, dict) else None
    if isinstance(documents, dict):
        persona_text = _authored_persona(documents)
        persona_preferences_text = persona_preferences(persona)
        persona_section = persona_text
        if persona_preferences_text:
            persona_section += "\nPreferences: " + "; ".join(persona_preferences_text)
    else:
        persona_section = json.dumps(persona, ensure_ascii=True, separators=(",", ":"))
    guardrails = (
        "Protect keys, tools, goal items, vehicles, containers and route prerequisites. Do not "
        "damage, discard or use them as weapons when observed locks, routes, recipes, vehicles "
        "or delivery goals may need them. "
        if prompt_guardrails else "")
    optional = []
    if notebook_updates:
        optional.append(
            '"notebook_entries":[{"id":"stable note id",'
            '"kind":"instruction|plan|relationship|failure|inventory|reservation|observation",'
            '"summary":"concise earned fact","source_id":"earned source",'
            '"evidence_ids":["earned ids"],"evidence_revision":"obs revision",'
            '"confidence":"confirmed|inferred"}]'
        )
    if plan_steps:
        optional.append('"plan_steps":[...]')
    if route_intents:
        response_contract = (
            'Return {"choice":"A","reason":"one sentence","route_intent":'
            '{"kind":"acquire_known_item|return_to_objective_location|'
            'explore_frontier|resolve_observed_prerequisite","target_id":"earned ID",'
            '"evidence":"earned fact","reason":"short","max_turns":4}}')
    else:
        response_contract = 'Return only {"choice":"A","reason":"one sentence"}'
    if optional:
        response_contract += (" with optional " if route_intents else " and optional ") \
            + " or ".join(optional)
    response_contract += (
        ' Include "dependency_plans" only when a plan changed, with at most two '
        'tracks and four short steps per track. Omit it when the prior authored '
        'plan remains valid. A newly read instruction track requires a concrete '
        'ordered plan derived from the document text in this response; do not copy '
        'placeholder steps such as "author a concrete plan".'
    )
    strict_rule = (
        "The controller does not rank, recommend, veto for safety, or substitute an action in "
        "this mode. Choose for yourself from the legally advertised options; the world is the "
        "authority on what happens. Recent attempts are supplied only as earned memory so you can "
        "recognize repeated unchanged results; they are not filtered for you. Treat "
        "inspection_ledger entries as authoritative: repeated inspection of an unchanged target "
        "has already yielded no new facts and requires a genuine target-state change before retry."
        if strict else
        "Treat visible state and earned progress as facts. Do not repeat a state change "
        "already completed. If an exit is open, choose go rather than open when you are ready "
        "to leave.")
    system = (
        f"You are {name}, exploring a world you do not know yet. The world is fixed and follows its "
        "rules exactly. You choose what to do next.\n\n"
        "Use only what you have seen, your own body and inventory, and the options offered. Never "
        "invent objects or outcomes. Choose exactly one option. Prefer options that move a pending "
        "goal forward or reach something you have not tried yet. Do not repeat an action that changed "
        f"nothing. {strict_rule} "
        "Before dropping or using an item destructively, check Needed later and warnings. "
        "When an enabled body need blocks movement, satisfy that need before continuing the route. "
        "If direct_need_opportunities identifies a carried or reachable item with an advertised "
        "satisfying action, use that opportunity before discarding the item, acquiring a duplicate, "
        "or pursuing unrelated work. "
        "Use earned_read_records as authoritative instructions; they replace generic "
        "prepared/delivered labels with concrete earned requirements. "
        "Use specialized_action_opportunities as exact operation contracts: when a "
        "read instruction calls for bond/form/strip/fit/zero/calibrate/seal/commission, "
        "choose the matching advertised specialized action and do not substitute hit, "
        "search or look as if it performed that operation. "
        "earned_instruction_operations is the ordered reversible prerequisite chain "
        "derived from the read records; complete it before an irreversible operation. "
        "Keep each active dependency_track as an earned plan until world evidence completes or "
        "disproves it. The controller supplies the blocker and evidence; derive the plan, "
        "steps and next dependency yourself. Do not copy a controller-selected action. "
        "Do not risk an irreplaceable carried item unless the benefit is clear. Carrying goal items "
        "is not completion; put them down where the goal says. "
        f"{guardrails}\n\n"
        f"{persona_section}\n\n"
        f"{response_contract}"
    )
    location = observation.get("location") or {}
    carrying = observation.get("self") or {}
    body = carrying.get("body") or {}
    body_carrying = body.get("carrying") or {}
    inventory = carrying.get("inventory") or []
    visible_entities = [
        {
            key: entity[key]
            for key in (
                "id", "name", "kind", "description", "status", "open", "locked",
                "takable", "readable", "location_id", "leads_to", "traversal_capabilities",
                "max_body_size",
            )
            if key in entity
        }
        for entity in observation.get("visible_entities") or []
        if isinstance(entity, dict)
    ]
    recent = (memory.get("recent") or [])[-1:]
    last = ""
    if recent:
        entry = recent[-1]
        last = f"{entry.get('action_id')}: {entry.get('outcome')}, {entry.get('explanation', '')}"
    notes = memory.get("notebook") or []
    structured_notes = [
        note for note in (memory.get("notebook_entries") or [])
        if isinstance(note, dict) and note.get("status") == "active"
    ][-10:]
    items = earned_item_summaries(observation, memory)
    frontier = frontier_summary(observation, memory)
    missing_frontiers = missing_goal_frontiers(observation, memory, frontier)
    user = {
        "goal": goal.get("objective"),
        "still_needed": current_situation.get("pending", []),
        "needed_later": current_situation.get("required_later", []),
        "direct_need_opportunities": direct_need_opportunities(observation),
        "dependency_tracks": earned_dependency_tracks(goal, observation, memory),
        "authored_dependency_plans": list(
            (memory.get("agency_dependency_plans") or {}).values()),
        "earned_read_records": earned_read_records(memory),
        "earned_instruction_operations":
            earned_instruction_operations(observation, memory),
        "unread_documents": unread_document_summaries(observation, memory),
        "specialized_action_opportunities":
            specialized_action_opportunities(observation),
        **({"active_route_intent": memory["route_intent"]}
           if isinstance(memory.get("route_intent"), dict) else {}),
        "frontier": frontier.model_dump(mode="json"),
        "missing_goal_frontier": [
            item.model_dump(mode="json") for item in missing_frontiers
        ],
        "earned_items": [
            item.model_dump(mode="json") for item in items
        ],
        "capacity_state": capacity_summary(
            observation, items).model_dump(mode="json"),
        **({"blocked_last_turn": current_situation["blocked_last_turn"]}
           if "blocked_last_turn" in current_situation else {}),
        "location": {
            "id": location.get("id"),
            "name": location.get("name"),
            "description": location.get("description"),
        },
        "visible": visible_entities,
        "carrying": {
            "used": body_carrying.get("used", carrying.get("inventory_units")),
            "limit": body_carrying.get("limit", carrying.get("capacity")),
            "body_size": body.get("size", carrying.get("size")),
            "capabilities": body.get("capabilities", carrying.get("capabilities") or []),
            "items": [
                {
                    key: item[key]
                    for key in ("id", "name", "inventory_units", "description")
                    if key in item
                }
                for item in inventory if isinstance(item, dict)
            ],
        },
        "last_result": last,
        "inspection_ledger": inspection_ledger(observation, memory),
        "recent_attempts": [
            {
                "action": entry.get("action_id"),
                "arguments": entry.get("arguments") or {},
                "outcome": entry.get("outcome"),
                "code": entry.get("code"),
                "explanation": entry.get("explanation"),
                "changed_state": bool(entry.get("made_progress")),
            }
            for entry in (memory.get("recent") or [])[-8:]
            if isinstance(entry, dict)
        ],
        "incompatible_item_uses": copy.deepcopy(
            memory.get("incompatible_item_uses") or []),
        "blocking_needs": [
            {"id": need.get("id"), "level": need.get("level"), "effects": need.get("effects")}
            for need in carrying.get("needs", []) if need.get("enabled") and need.get("effects")
        ],
        "blocked_actions": [
            {
                "action": action.get("id"),
                "reason": action.get("reason"),
                "targets": action.get("targets") or [],
                "target_requirements": action.get("target_requirements") or {},
            }
            for action in observation.get("actions") or []
            if action.get("availability") == "blocked" or any(
                (action.get("target_requirements") or {}).values())
        ],
        "earned_progress": earned_progress(memory),
        "your_notes": list(notes)[-10:],
        "structured_notebook": structured_notes,
        "options": [
            {key: option[key] for key in ("letter", "candidate", "tags", "warning")
             if key in option}
            for option in options
        ],
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user, ensure_ascii=True, separators=(",", ":"))},
    ]


def persona_preferences(persona: Any) -> list[str]:
    if not isinstance(persona, dict):
        return []
    values = []
    documents = persona.get("documents") or {}
    if isinstance(documents, dict):
        for content in documents.values():
            if isinstance(content, str):
                values.extend(
                    match.group(1).strip().lower()
                    for match in re.finditer(r"(?im)^\\s*(?:[-*]\\s*)?prefers?\\s*[:\\-]\\s*(.+)$", content)
                )
    return list(dict.fromkeys(values))[:4]


def reflection_messages(
        name: str,
        goal: dict[str, Any],
        observation: dict[str, Any],
        memory: dict[str, Any],
        options: list[dict[str, Any]],
        proposed: dict[str, Any],
        trigger_reason: str,
        *,
        route_intents: bool = True) -> list[dict[str, str]]:
    response = (
        '{"approved":true,"choice":"A","reason":"why the proposal should proceed"}'
        if not route_intents else
        '{"approved":true,"choice":"A","reason":"why the proposal should proceed",'
        '"route_intent":{"kind":"acquire_known_item|return_to_objective_location|'
        'explore_frontier|resolve_observed_prerequisite","target_id":"earned ID",'
        '"evidence":"earned fact","reason":"short","max_turns":4}}'
    )
    response = response[:-1] + (
        ',"dependency_plans":[{"track_id":"active track id",'
        '"objective":"your concise objective","steps":["earned step"],'
        '"next_dependency":"earned current blocker",'
        '"invalidates_when":"world evidence that disproves the plan",'
        '"evidence_ids":["earned ids"]}]}'
    )
    ledger = inspection_ledger(observation, memory)
    unchanged_targets = sorted({
        str(entry["target_id"]) for entry in ledger
        if entry.get("state_unchanged")
    })
    reflected_options = []
    for option in options:
        target_id = option.get("arguments", {}).get("target")
        warning = None
        if (
            option.get("action_id") in {"look", "read", "search"}
            and target_id in unchanged_targets
        ):
            matching = [
                entry for entry in ledger
                if entry.get("target_id") == target_id
                and entry.get("action") == option.get("action_id")
            ]
            if matching:
                entry = matching[-1]
                warning = (
                    f"{entry['attempts']} prior {entry['action']} attempt(s); "
                    f"last outcome {entry.get('last_outcome')}; target unchanged."
                )
        reflected_options.append({
            **option,
            **({"reflection_warning": warning} if warning else {}),
        })
    payload = {
        "goal": goal.get("objective"),
        "pending": list((memory.get("goal_progress") or {}).get("pending") or []),
        "location_id": (observation.get("self") or {}).get("location_id"),
        "proposed_action": proposed,
        "reflection_trigger": trigger_reason,
        "inspection_ledger": ledger,
        "unchanged_inspection_targets": unchanged_targets,
        "recent_attempts": [
            {
                "action": entry.get("action_id"),
                "arguments": entry.get("arguments") or {},
                "outcome": entry.get("outcome"),
                "changed_state": bool(entry.get("made_progress")),
            }
            for entry in (memory.get("recent") or [])[-12:]
            if isinstance(entry, dict)
        ],
        "incompatible_item_uses": copy.deepcopy(
            memory.get("incompatible_item_uses") or []),
        "active_route_intent": (
            memory.get("route_intent")
            if isinstance(memory.get("route_intent"), dict) else None
        ),
        "frontier": frontier_summary(observation, memory).model_dump(mode="json"),
        "direct_need_opportunities": direct_need_opportunities(observation),
        "dependency_tracks": earned_dependency_tracks(goal, observation, memory),
        "authored_dependency_plans": list(
            (memory.get("agency_dependency_plans") or {}).values()),
        "earned_read_records": earned_read_records(memory),
        "earned_instruction_operations":
            earned_instruction_operations(observation, memory),
        "unread_documents": unread_document_summaries(observation, memory),
        "specialized_action_opportunities":
            specialized_action_opportunities(observation),
        "options": reflected_options,
    }
    return [
        {
            "role": "system",
            "content": (
                f"You are {name}, reviewing one of your own proposed actions before it is executed. "
                "The controller has not filtered the advertised options. Use only the earned facts "
                "below. Reject a repeated inspection when its target is unchanged and its last "
                "outcome was NO_CHANGE, reject an exhausted travel action, and avoid dropping a "
                "pending objective item away from its destination. Treat incompatible_item_uses "
                "as confirmed negative evidence: do not reuse that item for that target. If a "
                "locked exit has an unopened earned container, prefer opening it before destructive "
                "damage. Do not switch from one "
                "inspection verb to another on an unchanged target: choose a different target or "
                "a genuinely state-changing action. If the proposal still has a reflection_warning, "
                "approved must be false. "
                "If a direct_need_opportunity matches the proposed target, reject dropping or "
                "leaving that item when its satisfying action is advertised. If approved is false, "
                "choose a different advertised letter. Prefer a proposal that advances the "
                "next_dependency of an active dependency_track, unless the action creates a "
                "necessary prerequisite such as capacity for a blocking need. "
                "If approved is true, keep the proposed letter; "
                "never approve an unchanged inspection or exhausted route. "
                f"Return only {response}."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
        },
    ]


def sampled_choice(
        choice: AgencyChoice,
        letters: list[str],
        token_logprobs: list[dict[str, Any]] | None,
        temperature: float,
        seed: int) -> tuple[str, dict[str, float]]:
    probabilities = _letter_probabilities(token_logprobs, letters)
    if not probabilities:
        probabilities = {letter: (1.0 if letter == choice.choice else 0.0) for letter in letters}
    if temperature == 0:
        sampled = max(letters, key=lambda letter: probabilities.get(letter, 0.0))
        return sampled, probabilities
    weights = {
        letter: math.pow(max(probabilities.get(letter, 0.0), 1e-12), 1.0 / max(temperature, 1e-12))
        for letter in letters
    }
    total = sum(weights.values())
    normalized = {letter: value / total for letter, value in weights.items()}
    draw = random.Random(seed).random()
    cumulative = 0.0
    for letter in letters:
        cumulative += normalized[letter]
        if draw <= cumulative:
            return letter, normalized
    return letters[-1], normalized


def as_decision(candidate: AgencyCandidate, choice: AgencyChoice) -> Decision:
    return Decision(
        action_id=candidate.action_id,
        arguments=copy.deepcopy(candidate.arguments),
        justification=choice.reason,
        expected_outcome="Execute the selected advertised option and observe the authoritative result.",
        subgoal="",
        plan=[],
    )


def failure_signature(action_id: str, arguments: dict[str, Any]) -> str:
    return _signature(action_id, arguments)


def _signature(action_id: str, arguments: dict[str, Any]) -> str:
    return action_id + ":" + json.dumps(arguments, sort_keys=True, separators=(",", ":"))


def _candidate_label(candidate: AgencyCandidate) -> str:
    parts = [candidate.action_id.replace("_", " ")]
    for key in ("target", "recipient", "item"):
        value = candidate.arguments.get(key)
        if value is not None:
            parts.append(str(value).replace("-", " "))
    extra = [
        f"{key}: {value}" for key, value in candidate.arguments.items()
        if key not in {"target", "recipient", "item"}
    ]
    if extra:
        parts.append("(" + ", ".join(extra) + ")")
    return " ".join(parts)


def _argument_variants(descriptor: dict[str, Any]) -> list[dict[str, Any]]:
    schema = descriptor.get("arguments_schema") or {}
    properties = schema.get("properties") or {}
    targets = descriptor.get("targets") or []
    if "target" in properties and targets:
        domains = {
            key: (targets if key == "target"
                  else _argument_domain(value))
            for key, value in properties.items()
        }
    else:
        domains = {
            key: _argument_domain(value)
            for key, value in properties.items()
        }
    variants: list[dict[str, Any]] = []

    def build(index: int, keys: list[str], values: dict[str, Any]) -> None:
        if index == len(keys):
            arguments = {key: item for key, item in values.items() if item is not None}
            try:
                validate(arguments, schema)
            except ValidationError:
                return
            variants.append(arguments)
            return
        key = keys[index]
        for item in domains[key][:20]:
            build(index + 1, keys, {**values, key: item})

    build(0, list(domains), {})
    if not domains:
        variants.append({})
    return variants[:60]


def _argument_domain(value: Any) -> list[Any]:
    if not isinstance(value, dict):
        return [None]
    if value.get("enum"):
        return list(value["enum"])
    if value.get("type") == "integer":
        minimum = value.get("minimum")
        maximum = value.get("maximum")
        if isinstance(minimum, int) and isinstance(maximum, int) and maximum >= minimum:
            return list(range(minimum, min(maximum, minimum + 19) + 1))
    return [None]


def _candidate_tags(
        action_id: str,
        target: Any,
        entity: Any,
        pending: set[str],
        memory: dict[str, Any],
        arguments: dict[str, Any],
        blocking_needs: list[dict[str, Any]] | None = None,
        visible_entities: list[dict[str, Any]] | None = None) -> list[str]:
    tags = {
        "go": ["unexplored exit"],
        "open": ["unopened container"],
        "read": ["item with a stated use"],
        "search": ["untried local interaction"],
        "take": ["pending goal item here"] if target in pending else ["available item"],
        "drop": ["frees inventory units"],
        "look": ["observe current state"],
        "wait": ["wait for a known condition"],
        "say": ["communicate an observation"],
    }.get(action_id, ["advertised action"])
    if isinstance(entity, dict) and entity.get("kind") == "door":
        tags = ["goal location"] if entity.get("id") in pending else ["unexplored exit"]
    recent = (memory.get("recent") or [])[-1:]
    if recent and target and target in str(recent[-1].get("explanation", "")):
        tags.append("named in last result")
    if action_id == "drop":
        tags.append("frees 1 unit")
    blocking = {str(need.get("id") or "") for need in (blocking_needs or [])}
    if action_id in {"eat", "recover", "rest", "nap"} and blocking:
        tags.append("recover blocking need")
    if action_id == "take" and isinstance(entity, dict) and entity.get("food") \
            and "food" in blocking:
        tags.append("food need recovery")
    if action_id == "drop" and "food" in blocking and any(
            item.get("food") and item.get("takable")
            for item in (visible_entities or []) if isinstance(item, dict)):
        tags.append("frees capacity for food recovery")
    if action_id == "go" and isinstance(entity, dict):
        if entity.get("open") is True and entity.get("locked") is not True:
            tags = ["open exit ready to cross"]
        elif entity.get("locked") is True:
            tags = ["locked exit"]
    return list(dict.fromkeys(tags))


def _candidate_is_futile(
        action_id: str,
        arguments: dict[str, Any],
        visible: dict[str, Any],
        inventory: dict[str, Any],
        known_entities: dict[str, Any]) -> bool:
    target_id = arguments.get("target")
    item_id = arguments.get("item")
    target = visible.get(target_id) or inventory.get(target_id) or {}
    item = inventory.get(item_id) or visible.get(item_id) or {}
    remembered = known_entities.get(target_id) or {}
    target = {**remembered, **target}
    if action_id == "open":
        return bool(
            target.get("open") is True
            or target.get("broken") is True
            or (target.get("health") == 0 and target.get("kind") == "container"))
    if action_id == "unlock":
        return target.get("locked") is False
    if action_id == "close":
        return target.get("open") is False
    if action_id == "take":
        return target_id in inventory or target.get("broken") is True and target_id not in visible
    if action_id == "drop":
        return target_id not in inventory
    if action_id == "hit":
        return (
            target_id == item_id
            or target.get("broken") is True
            or item.get("broken") is True
            or target.get("health") == 0
            or item.get("health") == 0
        )
    if action_id in {"look", "read", "search"} and isinstance(
            remembered.get("inspection"), dict):
        inspection = remembered["inspection"]
        if inspection.get(action_id, 0) > 0:
            fingerprint = inspection.get("state_fingerprint")
            if (
                fingerprint
                and fingerprint == inspection_state_fingerprint(remembered)
                and (
                    not inspection.get("needs_reinspection", False)
                    or inspection.get("invalidated_by") == "world_change"
                )
            ):
                return True
            if not fingerprint and not inspection.get("needs_reinspection", False):
                return True
    return False


def _candidate_has_exhausted_key_use(
        action_id: str,
        arguments: dict[str, Any],
        known_entities: dict[str, Any],
        memory: dict[str, Any] | None = None) -> bool:
    if action_id != "take":
        return False
    target_id = arguments.get("target")
    if target_id in set((memory or {}).get("exhausted_item_uses") or []):
        return True
    matched_locks = [
        entity for entity in known_entities.values()
        if isinstance(entity, dict) and entity.get("key_id") == target_id
    ]
    return bool(matched_locks) and not any(
        entity.get("locked") is True for entity in matched_locks)


def inspection_state_fingerprint(entity: dict[str, Any]) -> str:
    state = {
        key: value for key, value in entity.items()
        if key not in {"inspection", "last_seen_location"}
    }
    return json.dumps(state, sort_keys=True, separators=(",", ":"))


def inspection_ledger(
        observation: dict[str, Any],
        memory: dict[str, Any]) -> list[dict[str, Any]]:
    visible = {
        entity.get("id"): entity for entity in observation.get("visible_entities") or []
        if isinstance(entity, dict) and entity.get("id")
    }
    ledger: list[dict[str, Any]] = []
    for entity_id, remembered in (memory.get("known_entities") or {}).items():
        if entity_id not in visible or not isinstance(remembered, dict):
            continue
        inspection = remembered.get("inspection")
        if not isinstance(inspection, dict):
            continue
        current = {**remembered, **visible[entity_id]}
        current_fingerprint = inspection_state_fingerprint(current)
        state_fingerprint = inspection.get("state_fingerprint")
        unchanged = (
            bool(state_fingerprint)
            and state_fingerprint == current_fingerprint
            and (
                not inspection.get("needs_reinspection", False)
                or inspection.get("invalidated_by") == "world_change"
            )
        )
        actions = [
            action for action in ("look", "read", "search")
            if int(inspection.get(action) or 0) > 0
        ]
        if not actions:
            continue
        for action in actions:
            last_outcome = (
                inspection.get("last_outcome")
                if inspection.get("last_action") == action else None
            )
            ledger.append({
                "target_id": entity_id,
                "action": action,
                "attempts": int(inspection.get(action) or 0),
                "last_outcome": last_outcome,
                "state_unchanged": unchanged,
                "retry_condition": (
                    "Only after the target's own state changes or a successful action "
                    "changes its contents."
                    if unchanged else "The target changed; one fresh inspection is reasonable."
                ),
            })
    return ledger[-12:]


def earned_read_records(memory: dict[str, Any]) -> list[dict[str, str]]:
    records = []
    for entity_id, entity in (memory.get("known_entities") or {}).items():
        if not isinstance(entity, dict):
            continue
        text = entity.get("text")
        inspection = entity.get("inspection") or {}
        if not isinstance(text, str) or not text.strip():
            continue
        if int(inspection.get("read") or 0) <= 0:
            continue
        records.append({
            "id": entity_id,
            "name": str(entity.get("name") or entity_id),
            "text": text.strip(),
            "last_read_revision": str(inspection.get("last_revision") or ""),
        })
    return records[-6:]


def unread_document_summaries(
        observation: dict[str, Any],
        memory: dict[str, Any]) -> list[dict[str, str]]:
    summaries = []
    known = memory.get("known_entities") or {}
    for entity in observation.get("visible_entities") or []:
        remembered = known.get(entity.get("id")) or {}
        if not (
            entity.get("readable")
            and int((remembered.get("inspection") or {}).get("read") or 0) == 0
        ):
            continue
        summaries.append({
            "id": str(entity.get("id")),
            "name": str(entity.get("name") or entity.get("id")),
            "reason": (
                "Visible readable material has not been read by this actor; use read "
                "to obtain its instructions before irreversible work."
            ),
        })
    return summaries[-8:]


def specialized_action_opportunities(
        observation: dict[str, Any]) -> list[dict[str, Any]]:
    generic = {
        "look", "read", "search", "open", "close", "unlock", "take", "drop",
        "go", "hit", "say", "give", "wait", "rest", "eat",
    }
    visible = {
        entity.get("id") for entity in observation.get("visible_entities") or []
        if entity.get("id")
    }
    inventory = {
        item.get("id") for item in (observation.get("self") or {}).get("inventory") or []
        if item.get("id")
    }
    opportunities = []
    for action in observation.get("actions") or []:
        action_id = action.get("id")
        if action_id in generic or action.get("availability") == "blocked":
            continue
        properties = (
            (action.get("arguments_schema") or {}).get("properties") or {})
        argument_domains = {}
        for name, schema in properties.items():
            values = schema.get("enum") if isinstance(schema, dict) else None
            if isinstance(values, list):
                argument_domains[name] = values
        domains = set().union(*[
            set(values) for values in argument_domains.values()
        ]) if argument_domains else set()
        earned_overlap = sorted(domains & (visible | inventory))
        opportunities.append({
            "action_id": action_id,
            "description": action.get("description"),
            "required_arguments": list(
                (action.get("arguments_schema") or {}).get("required") or []),
            "known_argument_domains": argument_domains,
            "earned_related_ids": earned_overlap,
            "currently_advertised": True,
            "rule": (
                "Use this exact advertised specialized action for the matching "
                "preparation operation; generic hit/open/search does not substitute "
                "for assembly, calibration, sealing, or commissioning."
            ),
        })
    return opportunities[-20:]


def earned_instruction_operations(
        observation: dict[str, Any],
        memory: dict[str, Any]) -> list[dict[str, Any]]:
    records = earned_read_records(memory)
    text = " ".join(record.get("text", "") for record in records).casefold()
    if not text:
        return []
    known = memory.get("known_entities") or {}
    visible = {
        entity.get("id"): entity
        for entity in observation.get("visible_entities") or []
        if entity.get("id")
    }
    entities = {**known, **visible}
    known_ids = set(entities)
    known_ids.update(
        item.get("id")
        for item in (observation.get("self") or {}).get("inventory") or []
        if item.get("id")
    )
    operations = []
    if (
        "bond it to the arbor" in text
        and "forming-mandrel" not in known_ids
    ):
        lamp = entities.get("bonding-lamp") or {}
        press = entities.get("forming-press") or {}
        operations.append({
            "id": "prepare-forming-mandrel",
            "status": "active",
            "earned_from": [
                record["id"] for record in records
                if "bond it to the arbor" in record.get("text", "").casefold()
            ],
            "requirement": (
                "The rotor-forming sequence requires a bonded glass-tipped "
                "forming-mandrel. The bare arbor is not the correct support."
            ),
            "next_steps": [
                (
                    "Turn off and unplug the forming-press before changing the "
                    "shared workshop socket."
                    if press.get("power") == "on"
                    or press.get("plugged_into")
                    else "Leave the forming-press offline until tooling is ready."
                ),
                "Plug and power the bonding-lamp.",
                "Use the advertised bonding operation with glass-disc and arbor.",
                "Do not use form_rotor with the bare arbor.",
            ],
            "current_state": {
                "forming_mandrel_present": False,
                "press_power": press.get("power"),
                "press_plugged_into": press.get("plugged_into"),
                "lamp_power": lamp.get("power"),
                "lamp_plugged_into": lamp.get("plugged_into"),
                "glass_disc_present": "glass-disc" in known_ids,
                "arbor_present": "arbor" in known_ids,
            },
        })
    elif (
        "form the rotor under power" in text
        and "forming-mandrel" in known_ids
        and "tooled-rotor" not in known_ids
    ):
        operations.append({
            "id": "form-rotor-with-mandrel",
            "status": "active",
            "earned_from": [
                record["id"] for record in records
                if "form the rotor under power" in record.get("text", "").casefold()
            ],
            "requirement": (
                "With forming-mandrel available, use the exact form_rotor action "
                "with rotor-blank, forming-mandrel and powered forming-press."
            ),
            "next_steps": [
                "Make the forming-press powered and correctly connected.",
                "Use form_rotor with the forming-mandrel as support.",
                "Then strip the sacrificial tooling before fitting a spring.",
            ],
            "current_state": {
                "forming_mandrel_present": True,
                "rotor_blank_present": "rotor-blank" in known_ids,
            },
        })
    return operations


def _candidate_warning(
        action_id: str, arguments: dict[str, Any], memory: dict[str, Any],
        current_inventory: list[Any] | None = None) -> str | None:
    target = arguments.get("target")
    required = memory.get("required_later") or []
    pending = set((memory.get("goal_progress") or {}).get("pending") or [])
    if action_id == "drop" and target in pending:
        return (
            f"{target} is still a pending goal item; drop it only at the required "
            "objective location."
        )
    if target:
        for entry in required:
            if isinstance(entry, dict) and entry.get("item") == target:
                return f"required later: {entry.get('why', 'a later route needs this item')}"
    if action_id == "hit":
        item = arguments.get("item")
        inventory = {entry.get("id"): entry for entry in (
            current_inventory or []) if isinstance(entry, dict)}
        known = memory.get("known_entities") or {}
        observed = inventory.get(item) or known.get(item) or {}
        if item is not None and (
                item in inventory or item in known or isinstance(observed, dict)):
            label = observed.get("name") or str(item).replace("-", " ")
            return f"{label} may be damaged or broken by this hit; confirm it is expendable."
    return None


def _safety_semantics(
        action_id: str,
        arguments: dict[str, Any],
        visible: dict[str, Any],
        inventory: dict[str, Any],
        memory: dict[str, Any]) -> tuple[str | None, bool, bool, str | None]:
    warning, confirmation, irreversible, reason = None, False, False, None
    if action_id != "hit":
        return warning, confirmation, irreversible, reason
    known = memory.get("known_entities") or {}
    target_id, item_id = arguments.get("target"), arguments.get("item")
    target = {**(known.get(target_id) or {}), **(visible.get(target_id) or {})}
    item = {**(known.get(item_id) or {}), **(inventory.get(item_id) or {})}
    locked_items = [
        entity for entity in [*visible.values(), *known.values()]
        if isinstance(entity, dict)
        and (entity.get("kind") == "lock" or entity.get("locked") is True)
        and entity.get("locked") is not False
    ]
    target_name = str(target.get("name") or target_id or "").casefold()
    item_name = str(item.get("name") or item_id or "").casefold()
    target_protected = any(token in target_name for token in ("key", "tool"))
    item_protected = any(token in item_name for token in ("key", "tool"))
    key_available = any(
        "key" in str(
            ((entity or {}).get("name") or (entity or {}).get("id") or "")
        ).casefold()
        and (entity or {}).get("broken") is not True
        and (entity or {}).get("health") != 0
        for entity in [*visible.values(), *known.values()]
        if isinstance(entity, dict)
    )
    route_protected = (
        target.get("kind") == "lock"
        or (target.get("kind") == "door" and target.get("locked") is True))
    if target_protected or route_protected:
        confirmation = True
        if target_protected:
            warning = (
                f"{target.get('name') or target_id} is a key/tool and may be damaged or broken; "
                "confirm it is not needed."
            )
        else:
            warning = (
                f"{target.get('name') or target_id} is a locked route component; breaking it can "
                "permanently remove the route."
            )
            if key_available:
                warning += " An intact key is observed; take/use it instead."
        reason = warning
        damage = item.get("damage")
        health = target.get("health")
        if ((locked_items and target_protected) or route_protected) \
                and isinstance(damage, (int, float)) and damage > 0 \
                and isinstance(health, (int, float)) and health > 0 and damage >= health:
            irreversible = True
            reason = (
                f"{item.get('name') or item_id} can deal {damage} damage to "
                f"{target.get('name') or target_id}, which has {health} health. "
                "A locked obstacle is still present, so this destructive hit is blocked."
            )
    elif item_protected:
        confirmation = True
        warning = (
            f"{item.get('name') or item_id} is a carried key/tool and may be damaged by this hit; "
            "confirm it is expendable."
        )
        reason = warning
    return warning, confirmation, irreversible, reason


def _authored_persona(documents: dict[str, str]) -> str:
    omitted_defaults = (
        "No background memories have been authored",
        "No relationships have been authored",
    )
    return "\n\n".join(
        f"{name}\n{content}".strip()
        for name, content in documents.items()
        if name != "README.md"
        and (name not in {"MEMORY.md", "people/INDEX.md"}
             or not any(marker in content for marker in omitted_defaults))
        and isinstance(content, str) and content.strip()
    )


def _letter_probabilities(
        token_logprobs: list[dict[str, Any]] | None,
        letters: list[str]) -> dict[str, float]:
    if not isinstance(token_logprobs, list):
        return {}
    for entry in token_logprobs:
        token = str(entry.get("token", ""))
        if not any(letter in token for letter in letters):
            continue
        raw: dict[str, float] = {}
        alternatives = entry.get("top_logprobs") or []
        for alternative in alternatives:
            content = str(alternative.get("token", ""))
            match = re.search(r"[A-Z]", content)
            if match and match.group(0) in letters and isinstance(alternative.get("logprob"), (int, float)):
                raw[match.group(0)] = math.exp(float(alternative["logprob"]))
        current = re.search(r"[A-Z]", token)
        if current and current.group(0) in letters and isinstance(entry.get("logprob"), (int, float)):
            raw[current.group(0)] = math.exp(float(entry["logprob"]))
        if raw:
            total = sum(raw.values())
            return {letter: raw.get(letter, 0.0) / total for letter in letters}
    return {}
