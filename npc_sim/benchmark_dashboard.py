import json
import re
from pathlib import Path
from typing import Any

from npc_sim.storage import read_json


_STANDARD_ROW = re.compile(
    r"^\|\s*(?:(?:\*\*(?P<gate>[A-Z]+)\*\*)|\s*)\s*\|\s*(?P<number>\d+)\s*"
    r"\|\s*`(?P<scenario>[^`]+)`\s*\|\s*`(?P<grade>[^`]+)`\s*"
    r"\|\s*(?P<dependencies>.*?)\s*\|$"
)


def read_standard(root: Path) -> list[dict[str, Any]]:
    scenarios: list[dict[str, Any]] = []
    gate = ""
    for line in (root / "ENGINE-TEST-STANDARD.md").read_text(encoding="utf-8").splitlines():
        match = _STANDARD_ROW.match(line)
        if not match:
            continue
        gate = match.group("gate") or gate
        dependencies = match.group("dependencies").strip()
        scenarios.append({
            "number": int(match.group("number")),
            "scenario_id": match.group("scenario"),
            "grade": match.group("grade"),
            "gate": gate,
            "builds_on": [] if dependencies == "none" else [
                int(value) for value in re.findall(r"\d+", dependencies)
            ],
        })
    if len(scenarios) != 18:
        raise ValueError(f"Expected 18 canonical engine scenarios, found {len(scenarios)}")
    return scenarios


def scenario_description(data: Path, scenario_id: str) -> str:
    path = data / "scenarios" / f"{scenario_id}.json"
    if not path.exists():
        return ""
    scenario = read_json(path)
    description = scenario.get("public_details") or scenario.get("objective") or ""
    description = " ".join(str(description).split())
    if len(description) > 180:
        description = description[:177].rsplit(" ", 1)[0] + "..."
    return description


def scenario_stats(data: Path, scenario_id: str) -> dict[str, int]:
    path = data / "scenarios" / f"{scenario_id}.json"
    if not path.exists():
        return {
            "npcs": 0, "playable": 0, "locations": 0, "items": 0,
            "doors": 0, "containers": 0, "recipes": 0, "entities": 0,
        }
    scenario = read_json(path)
    entities = scenario.get("entities") or {}
    agents = {
        agent.get("id") for agent in scenario.get("agents") or []
        if isinstance(agent, dict) and isinstance(agent.get("id"), str)
    }
    playable = len(agents) if agents else 1
    village = scenario.get("village") or {}
    residents = set((village.get("residents") or {}).keys())
    characters = {
        entity_id for entity_id, entity in entities.items()
        if isinstance(entity, dict) and entity.get("kind") == "character"
    }
    non_playable = (residents | characters) - agents
    return {
        "npcs": playable + len(non_playable),
        "playable": playable,
        "locations": sum(entity.get("kind") == "location" for entity in entities.values()),
        "items": sum(entity.get("kind") == "item" for entity in entities.values()),
        "doors": sum(entity.get("kind") == "door" for entity in entities.values()),
        "containers": sum(entity.get("kind") == "container" for entity in entities.values()),
        "recipes": len(scenario.get("recipes") or []),
        "entities": len(entities),
    }


def normalize_attempt(payload: dict[str, Any], data: Path, path: Path) -> dict[str, Any] | None:
    run = payload.get("run") if isinstance(payload.get("run"), dict) else payload
    scenario_id = run.get("scenario_id")
    run_id = run.get("id") or run.get("run_id")
    if not isinstance(scenario_id, str) or not isinstance(run_id, str):
        return None
    analysis = run.get("completion_analysis") if isinstance(
        run.get("completion_analysis"), dict) else {}
    verification = run.get("verification") if isinstance(run.get("verification"), dict) else {}
    verdict = analysis.get("verdict")
    verification_status = verification.get("status")
    status = str(run.get("status") or "unknown")
    if verification_status == "achieved" and verdict == "pass":
        outcome = "pass"
    elif status in {"running", "ready", "paused", "cancelled", "budget_exceeded"}:
        outcome = "incomplete"
    elif status == "error" and str(run.get("reason") or "").startswith("Interrupted by process restart"):
        outcome = "incomplete"
    elif status in {"blocked", "error", "stalled", "failed"}:
        outcome = "fail"
    elif status == "succeeded":
        outcome = "review"
    else:
        outcome = "unknown"
    breakdown = run.get("model_call_breakdown")
    general_calls = reasoning_calls = 0
    general_elapsed_ms = reasoning_elapsed_ms = 0
    if isinstance(breakdown, dict):
        for purpose, metrics in breakdown.items():
            if not isinstance(metrics, dict):
                continue
            completed = int(metrics.get("completed") or 0)
            failed = int(metrics.get("failed") or 0)
            calls = completed + failed
            elapsed_ms = int(metrics.get("elapsed_ms") or 0)
            if purpose in {"decision", "decision_repair"}:
                general_calls += calls
                general_elapsed_ms += elapsed_ms
            else:
                reasoning_calls += calls
                reasoning_elapsed_ms += elapsed_ms
    else:
        general_calls = int(run.get("model_calls") or 0)
        supervisor = run.get("dungeon_master")
        reasoning_calls = (
            int(supervisor.get("model_calls") or 0) if isinstance(supervisor, dict) else 0
        ) + int(analysis.get("model_calls") or 0)
    return {
        "run_id": run_id,
        "scenario_id": scenario_id,
        "status": status,
        "outcome": outcome,
        "actions": int(run.get("actions") or 0),
        "model_calls": int(run.get("model_calls") or 0),
        "general_llm_calls": general_calls,
        "general_llm_avg_seconds": (
            round(general_elapsed_ms / general_calls / 1000, 3) if general_calls else None),
        "reasoning_llm_calls": reasoning_calls,
        "reasoning_llm_avg_seconds": (
            round(reasoning_elapsed_ms / reasoning_calls / 1000, 3) if reasoning_calls else None),
        "elapsed_seconds": float(run.get("elapsed_seconds") or 0),
        "created_at": run.get("created_at"),
        "verdict": verdict,
        "verification_status": verification_status,
        "successful": run.get("successful"),
        "reason": run.get("reason") or "",
        "source": path.relative_to(data).as_posix(),
        "decision_policy": run.get("decision_policy") or "directed",
        "tokens_used": int(run.get("tokens_used") or 0),
        "agency_metrics": (
            run.get("agency_metrics") if isinstance(run.get("agency_metrics"), dict) else None),
        "agency_result": (
            run.get("agency_result") if isinstance(run.get("agency_result"), dict) else None),
    }


def _artifact_paths(data: Path) -> list[Path]:
    paths = list((data / "runs").glob("*/summary.json"))
    evaluations = data / "evaluations"
    if evaluations.exists():
        paths.extend(evaluations.glob("*-live-state.json"))
    return sorted(set(paths))


def load_attempts(data: Path) -> tuple[list[dict[str, Any]], list[str]]:
    attempts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for path in _artifact_paths(data):
        try:
            attempt = normalize_attempt(read_json(path), data, path)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            warnings.append(f"Skipped {path.name}: {type(error).__name__}")
            continue
        if attempt is None:
            continue
        previous = attempts.get(attempt["run_id"])
        if previous is None or path.parent.parent.name == "runs":
            attempts[attempt["run_id"]] = attempt
    return sorted(attempts.values(), key=lambda item: (
        item.get("created_at") or "", item["run_id"]
    ), reverse=True), warnings


def dashboard_overview(root: Path, data: Path) -> dict[str, Any]:
    standard = read_standard(root)
    attempts, warnings = load_attempts(data)
    by_scenario: dict[str, list[dict[str, Any]]] = {
        item["scenario_id"]: [] for item in standard
    }
    for attempt in attempts:
        if attempt["scenario_id"] in by_scenario:
            by_scenario[attempt["scenario_id"]].append(attempt)
    scenarios = []
    for item in standard:
        history = by_scenario[item["scenario_id"]]
        latest_pass = next((attempt for attempt in history if attempt["outcome"] == "pass"), None)
        latest = latest_pass or next((attempt for attempt in history if attempt["actions"] > 0), None)
        scenarios.append({
            **item,
            "description": scenario_description(data, item["scenario_id"]),
            "stats": scenario_stats(data, item["scenario_id"]),
            "latest": latest,
            "attempt_count": len(history),
            "status": latest["outcome"] if latest else "not_run",
        })
    agency_attempts = [
        attempt for attempt in attempts
        if attempt.get("decision_policy") in {"agency", "strict_agency"}]
    scored = [
        attempt for attempt in agency_attempts
        if (attempt.get("agency_metrics") or {}).get("solver_agreement") is not None]
    return {
        "scenarios": scenarios,
        "warnings": warnings,
        "kpis": {
            "total": len(scenarios),
            "passed": sum(item["status"] == "pass" for item in scenarios),
            "failed": sum(item["status"] == "fail" for item in scenarios),
            "incomplete": sum(item["status"] == "incomplete" for item in scenarios),
            "not_run": sum(item["status"] == "not_run" for item in scenarios),
        },
        "agency": {
            "runs": len(agency_attempts),
            "successes": sum(attempt["outcome"] == "pass" for attempt in agency_attempts),
            "autonomous_runs": sum(
                (attempt.get("agency_result") or {}).get("label") == "autonomous"
                for attempt in agency_attempts),
            "mean_solver_agreement": (
                sum(attempt["agency_metrics"]["solver_agreement"] for attempt in scored) / len(scored)
                if scored else None),
            "mean_prompt_tokens": (
                sum(attempt["agency_metrics"].get("prompt_tokens_mean") or 0
                    for attempt in agency_attempts
                    if isinstance(attempt.get("agency_metrics"), dict))
                / max(1, len(agency_attempts))),
            "controller_issued_actions": sum(
                int((attempt.get("agency_result") or {}).get(
                    "controller_issued_actions") or 0)
                for attempt in agency_attempts),
        },
    }
