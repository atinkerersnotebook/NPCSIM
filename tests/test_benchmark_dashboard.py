import json

from npc_sim.benchmark_dashboard import dashboard_overview, normalize_attempt, read_standard, scenario_stats


def test_standard_has_the_current_eighteen_scenarios():
    scenarios = read_standard(__import__("pathlib").Path(__file__).resolve().parent.parent)
    assert len(scenarios) == 18
    assert scenarios[0]["scenario_id"] == "escape-room"
    assert scenarios[-1]["number"] == 18
    assert len({scenario["scenario_id"] for scenario in scenarios}) == 18
    assert scenarios[8]["gate"] == "DIFFICULT"
    order = {scenario["scenario_id"]: scenario["number"] for scenario in scenarios}
    assert order["moonwake-treasures"] > order["storm-signal"]


def test_attempt_pass_requires_world_achievement_and_assessment_pass(tmp_path):
    payload = {
        "run": {
            "id": "a" * 32, "scenario_id": "escape-room", "status": "succeeded",
            "actions": 6, "model_calls": 12, "elapsed_seconds": 30,
            "verification": {"status": "achieved"},
            "completion_analysis": {"verdict": "pass"},
        }
    }
    path = tmp_path / "runs" / ("a" * 32) / "summary.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    normalized = normalize_attempt(payload, tmp_path, path)
    assert normalized is not None and normalized["outcome"] == "pass"
    payload["run"]["completion_analysis"]["verdict"] = "fail"
    assert normalize_attempt(payload, tmp_path, path)["outcome"] == "review"
    payload["run"]["status"] = "cancelled"
    payload["run"]["completion_analysis"] = {}
    assert normalize_attempt(payload, tmp_path, path)["outcome"] == "incomplete"


def test_attempt_includes_general_and_reasoning_call_averages(tmp_path):
    payload = {
        "run": {
            "id": "b" * 32, "scenario_id": "divided-temple", "status": "succeeded",
            "actions": 41, "model_calls": 76,
            "model_call_breakdown": {
                "decision": {"completed": 34, "failed": 0, "elapsed_ms": 76305},
                "decision_repair": {"completed": 1, "failed": 0, "elapsed_ms": 1920},
                "adjudication_context": {"completed": 41, "failed": 0, "elapsed_ms": 16869},
                "dm_review": {"completed": 14, "failed": 0, "elapsed_ms": 152209},
                "completion_assessment": {"completed": 1, "failed": 0, "elapsed_ms": 4767},
            },
        }
    }
    path = tmp_path / "runs" / ("b" * 32) / "summary.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload), encoding="utf-8")

    attempt = normalize_attempt(payload, tmp_path, path)

    assert attempt is not None
    assert attempt["general_llm_calls"] == 35
    assert attempt["general_llm_avg_seconds"] == 2.235
    assert attempt["reasoning_llm_calls"] == 56
    assert attempt["reasoning_llm_avg_seconds"] == 3.104


def test_dashboard_marks_missing_scenarios_not_run(tmp_path):
    root = tmp_path
    (root / "data" / "runs").mkdir(parents=True)
    standard = "\n".join(
        f"| {'**BASIC**' if index == 1 else ''} | {index} | `{scenario}` | `BASIC-{index}` | none |"
        for index, scenario in enumerate([
            "escape-room", "sleepy-room", "forgotten-workshop", "rock-paper-scissors",
            "tic-tac-toe", "zork", "saltglass-passage",
            "ravenhall-mystery", "divided-temple", "storm-signal", "moonwake-treasures",
            "glassworks-relay", "millhaven", "millhaven-snapshot-i",
            "millhaven-warehouse-teamwork",
            "grand-theft-millhaven", "millhaven-generation-17", "halls-of-odin",
        ], start=1)
    )
    (root / "ENGINE-TEST-STANDARD.md").write_text(standard, encoding="utf-8")
    overview = dashboard_overview(root, root / "data")
    assert overview["kpis"]["not_run"] == 18
    assert all(item["latest"] is None for item in overview["scenarios"])


def test_dashboard_includes_scenario_descriptions():
    root = __import__("pathlib").Path(__file__).resolve().parent.parent
    overview = dashboard_overview(root, root / "data")
    escape = next(item for item in overview["scenarios"] if item["scenario_id"] == "escape-room")
    assert escape["description"] == "Leave the room."


def test_dashboard_includes_cast_and_world_statistics():
    root = __import__("pathlib").Path(__file__).resolve().parent.parent
    stats = scenario_stats(root / "data", "rock-paper-scissors")
    assert stats["npcs"] == stats["playable"] == 2
    assert stats["locations"] == 1
    assert stats["entities"] >= stats["locations"]
    moonwake = scenario_stats(root / "data", "moonwake-treasures")
    assert moonwake["npcs"] >= moonwake["playable"]


def test_dashboard_does_not_hide_completed_result_behind_unstarted_episode(tmp_path):
    root = tmp_path
    (root / "data" / "runs").mkdir(parents=True)
    scenarios = [f"scenario-{index}" for index in range(1, 19)]
    (root / "ENGINE-TEST-STANDARD.md").write_text("\n".join(
        f"| {'**BASIC**' if index == 1 else ''} | {index} | `{scenario}` | `TEST-{index}` | none |"
        for index, scenario in enumerate(scenarios, start=1)
    ), encoding="utf-8")
    for run_id, status, actions, verdict in [
        ("a" * 32, "succeeded", 10, "pass"),
        ("c" * 32, "running", 1, None),
        ("b" * 32, "ready", 0, None),
    ]:
        directory = root / "data" / "runs" / run_id
        directory.mkdir()
        payload = {
            "id": run_id, "scenario_id": "scenario-1", "status": status,
            "actions": actions, "model_calls": actions * 2, "elapsed_seconds": actions,
            "created_at": (
                "2026-12-03T00:00:00" if status == "running"
                else f"2026-12-{1 if actions else 2:02d}T00:00:00"),
            "verification": {"status": "achieved"} if actions else {},
            "completion_analysis": {"verdict": verdict} if verdict else {},
        }
        (directory / "summary.json").write_text(json.dumps(payload), encoding="utf-8")
    overview = dashboard_overview(root, root / "data")
    assert overview["scenarios"][0]["latest"]["run_id"] == "a" * 32
    assert overview["scenarios"][0]["status"] == "pass"
