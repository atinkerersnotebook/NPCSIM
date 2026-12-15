"""Reconstruct adventure turns from recorded controller events."""

import argparse
import hashlib
import json
import ntpath
from collections import Counter
from pathlib import Path
from typing import Any


TRACE_VERSION = "adventure-trace/1.0"


def _action(value: dict[str, Any], action_key: str = "action_id",
            arguments_key: str = "arguments") -> dict[str, Any] | None:
    if not value.get(action_key):
        return None
    return {"action_id": value[action_key], "arguments": value.get(arguments_key) or {}}


def analyze(report: dict[str, Any], source_sha256: str | None = None) -> dict[str, Any]:
    events = report.get("events")
    if not isinstance(events, list):
        raise ValueError("The report must contain an events list.")
    turns: dict[tuple[Any, ...], dict[str, Any]] = {}
    seen_entities: dict[tuple[Any, ...], set[str]] = {}
    seen_locations: dict[tuple[Any, ...], set[str]] = {}
    seen_ids: set[str] = set()
    duplicates = []
    counts: Counter[str] = Counter()
    for event in events:
        event_id = event.get("id")
        if event_id and event_id in seen_ids:
            duplicates.append(event_id)
            continue
        if event_id:
            seen_ids.add(event_id)
        kind = event.get("kind")
        counts[kind] += 1
        if kind not in {"observation", "objective_planning_brief", "decision", "agent_lease",
                        "loop_recovery", "action_request", "action_result", "verification",
                        "deterministic_plan_step", "dependency_plan_step"}:
            continue
        key = (event.get("run_id") or report.get("run_id"), event.get("actor_id"),
               event.get("session_id"), event.get("cycle"), event.get("round_action_index"))
        turn = turns.setdefault(key, {
            "run_id": key[0], "actor_id": key[1], "session_id": key[2],
            "cycle": key[3], "round_action_index": key[4],
            "observation_revision": None, "brief": None, "decisions": [],
            "leases": [], "replacements": [], "requests": [], "results": [],
            "verifications": [], "plan_steps": [], "observed_discoveries": None,
            "observed_state_changes": None,
        })
        payload = event.get("payload") or {}
        if kind == "observation":
            turn["observation_revision"] = payload.get("observation_revision")
            turn["_observation"] = payload
            actor_key = key[:3]
            seen_entities.setdefault(actor_key, set()).update(
                item["id"] for item in payload.get("visible_entities", []) if item.get("id"))
            location = (payload.get("self") or {}).get("location_id")
            if location:
                seen_locations.setdefault(actor_key, set()).add(location)
        elif kind == "objective_planning_brief":
            turn["brief"] = _action(payload)
        elif kind == "decision":
            turn["decisions"].append({
                "event_id": event_id, "lease_id": payload.get("lease_id"),
                "action": _action(payload), "model": payload.get("model"),
            })
        elif kind == "agent_lease":
            turn["leases"].append(payload.get("lease_id"))
        elif kind == "loop_recovery":
            turn["replacements"].append({
                "event_id": event_id,
                "from": _action(payload, "rejected_action_id", "rejected_arguments"),
                "to": _action(payload, "replacement_action_id", "replacement_arguments"),
                "reason": payload.get("reason"),
            })
        elif kind == "action_request":
            turn["requests"].append({
                "event_id": event_id, "request_id": payload.get("request_id"),
                "observation_revision": payload.get("expected_observation_revision"),
                "action": _action(payload),
            })
        elif kind == "action_result":
            before = turn.get("_observation")
            after = payload.get("observation")
            if isinstance(before, dict) and isinstance(after, dict):
                actor_key = key[:3]
                known = seen_entities.setdefault(actor_key, set())
                seen = {item["id"] for item in after.get("visible_entities", []) if item.get("id")}
                discoveries = sorted(seen - known)
                known.update(seen)
                location = (after.get("self") or {}).get("location_id")
                locations = seen_locations.setdefault(actor_key, set())
                new_location = bool(location and location not in locations)
                if location:
                    locations.add(location)
                previous = {item["id"]: item for item in before.get("visible_entities", [])
                            if item.get("id")}
                changed = sorted(item["id"] for item in after.get("visible_entities", [])
                                 if item.get("id") in previous and any(
                                     item.get(field) != previous[item["id"]].get(field)
                                     for field in ("open", "locked", "status", "text", "required_work")))
                inventory_changed = ((before.get("self") or {}).get("inventory")
                                     != (after.get("self") or {}).get("inventory"))
                turn["observed_discoveries"] = discoveries
                turn["observed_state_changes"] = {
                    "new_location": new_location, "changed_entities": changed,
                    "inventory_changed": inventory_changed}
            turn["results"].append({
                "event_id": event_id, "request_id": payload.get("request_id"),
                "outcome": payload.get("outcome"), "code": payload.get("code"),
                "observation_revision": (payload.get("observation") or {}).get("observation_revision"),
            })
        elif kind == "verification":
            turn["verifications"].append({
                "event_id": event_id, "status": payload.get("status"),
                "checks": (payload.get("evidence") or {}).get("checks"),
            })
        elif kind in {"deterministic_plan_step", "dependency_plan_step"}:
            turn["plan_steps"].append({
                "event_id": event_id, "source": payload.get("source"),
                "action": _action(payload if kind == "dependency_plan_step" else payload.get("step") or {}),
            })
            if kind == "dependency_plan_step":
                turn["plan_steps"][-1]["source"] = "dependency_planner"

    output = []
    for turn in turns.values():
        if not (turn["requests"] or turn["decisions"] or turn["results"]):
            continue
        requests = turn["requests"]
        results_by_id: dict[str, list[dict[str, Any]]] = {}
        for result in turn["results"]:
            if result["request_id"]:
                results_by_id.setdefault(result["request_id"], []).append(result)
        issues = []
        if not requests:
            issues.append("missing_action_request")
        if len(requests) > 1:
            issues.append("multiple_action_requests_in_turn")
        for request in requests:
            matched = results_by_id.get(request["request_id"], []) if request["request_id"] else []
            if len(matched) != 1:
                issues.append("missing_action_result" if not matched else "duplicate_action_result")
            request["result"] = matched[0] if len(matched) == 1 else None
        request_ids = {request["request_id"] for request in requests if request["request_id"]}
        if any(result["request_id"] not in request_ids for result in turn["results"]):
            issues.append("unmatched_action_result")
        turn["issues"] = sorted(set(issues))
        turn["model_choice_overridden"] = (
            turn["decisions"][0]["action"] != requests[0]["action"]
            if len(turn["decisions"]) == 1 and len(requests) == 1
            and turn["decisions"][0]["action"] is not None and requests[0]["action"] is not None
            else None)
        evidence = turn["observed_state_changes"]
        turn["observed_progress"] = (
            True if evidence and (turn["observed_discoveries"] or evidence["new_location"]
                                  or evidence["changed_entities"] or evidence["inventory_changed"])
            else None)
        checks = [item["checks"] for item in turn["verifications"] if isinstance(item["checks"], dict)]
        turn["objective_changes"] = ({key: {"before": checks[0].get(key), "after": checks[-1].get(key)}
                                      for key in checks[0].keys() | checks[-1].keys()
                                      if checks[0].get(key) != checks[-1].get(key)}
                                     if len(checks) >= 2 else None)
        turn.pop("_observation", None)
        output.append(turn)

    requests = [request for turn in output for request in turn["requests"]]
    matched_results = [request["result"] for request in requests if request["result"] is not None]
    comparable = [turn for turn in output if turn["brief"] and len(turn["decisions"]) == 1]
    run = report.get("run") or {}
    def adapter_summary(items):
        return [{"file": ntpath.basename(item["path"]), "scale": item.get("scale")}
                for item in items if isinstance(item, dict) and isinstance(item.get("path"), str)]

    return {
        "schema_version": TRACE_VERSION,
        "run_id": report.get("run_id") or run.get("id"),
        "provenance": {
            "source_sha256": source_sha256,
            "controller_sha256": report.get("controller_sha256"),
            "scenario_id": run.get("scenario_id"), "created_at": run.get("created_at"),
            "requested_model": run.get("model"), "model_identities": run.get("model_identities"),
            "decision_mode": run.get("decision_mode"), "turn_mode": run.get("turn_mode"),
            "budgets": (run.get("config") or {}).get("budgets"),
            "npc_adapters": adapter_summary(report.get("npc_adapters") or []),
            "dm_adapters": adapter_summary(report.get("dm_adapters") or []),
            "seed": run.get("seed"),
        },
        "summary": {
            "decision_events": counts["decision"], "recovery_events": counts["loop_recovery"],
            "action_requests": len(requests), "matched_action_results": len(matched_results),
            "outcomes": dict(Counter(result["outcome"] for result in matched_results)),
            "overridden_turns": sum(bool(turn["replacements"]) for turn in output),
            "final_choice_overrides": sum(turn["model_choice_overridden"] is True for turn in output),
            "final_choice_unknown": sum(turn["model_choice_overridden"] is None for turn in output),
            "brief_comparable_turns": len(comparable),
            "brief_agreement_turns": sum(turn["brief"] == turn["decisions"][0]["action"]
                                         for turn in comparable),
            "turns_with_observed_progress_evidence": sum(turn["observed_progress"] is True for turn in output),
            "discovered_entity_observations": sum(len(turn["observed_discoveries"] or []) for turn in output),
            "incomplete_turns": sum(bool(turn["issues"]) for turn in output),
            "duplicate_event_ids": duplicates,
            "status": run.get("status"),
            "verification_status": (run.get("verification") or {}).get("status"),
            "reported_legacy_model_calls": run.get("model_calls"),
            "reported_dm_review_calls": (run.get("dungeon_master") or {}).get("model_calls"),
            "completed_adjudication_descriptions": counts["adjudication_context"],
            "adjudication_description_errors": counts["adjudication_context_error"],
            "dm_review_requests": counts["dungeon_master_request"],
            "provider_call_count": None,
        },
        "turns": output,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    source = args.report.read_bytes()
    result = analyze(json.loads(source), hashlib.sha256(source).hexdigest())
    text = json.dumps(result, indent=2, ensure_ascii=True) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
