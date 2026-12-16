import copy
import json
import math
import random
import re
from dataclasses import dataclass
from typing import Any

from jsonschema import ValidationError, validate

from npc_sim.models import AgencyChoice, Decision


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
                    ]
                    if locked_obstacles:
                        tags.extend(("key for locked obstacle", "possible goal prerequisite"))
            warning = None
            requires_confirmation = irreversible = False
            safety_reason = None
            if not law_only:
                warning = _candidate_warning(
                    descriptor["id"], arguments, memory, list(inventory.values()))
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
    preferred = [candidate for candidate in candidates if "persona preference" in candidate.tags]
    if preferred:
        selected.append(preferred[randomizer.randrange(len(preferred))])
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
        optional.append('"notes":["short belief"]')
    if plan_steps:
        optional.append('"plan_steps":[...]')
    response_contract = 'Return only {"choice":"A","reason":"one sentence"}'
    if optional:
        response_contract += " and optional " + " or ".join(optional)
    response_contract += "."
    strict_rule = (
        "The controller does not rank, recommend, veto for safety, or substitute an action in "
        "this mode. Choose for yourself from the legally advertised options; the world is the "
        "authority on what happens. Recent attempts are supplied only as earned memory so you can "
        "recognize repeated unchanged results; they are not filtered for you."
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
    nav = (memory.get("navigation") or {})
    known_places = {
        "unexplored_exits": [
            {"id": entity_id, **{key: item[key] for key in ("name", "leads_to") if key in item}}
            for entity_id, item in (memory.get("known_entities") or {}).items()
            if isinstance(item, dict) and item.get("kind") == "door"
            and item.get("leads_to") not in (memory.get("visited_locations") or {})
        ],
        "visited": list((memory.get("visited_locations") or {}).keys())[-10:],
        "navigation": nav,
    }
    user = {
        "goal": goal.get("objective"),
        "still_needed": current_situation.get("pending", []),
        "needed_later": current_situation.get("required_later", []),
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
        "known_places": known_places,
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
        if inspection.get(action_id, 0) > 0 and not inspection.get(
                "needs_reinspection", False):
            return True
    return False


def _candidate_warning(
        action_id: str, arguments: dict[str, Any], memory: dict[str, Any],
        current_inventory: list[Any] | None = None) -> str | None:
    target = arguments.get("target")
    required = memory.get("required_later") or []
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
