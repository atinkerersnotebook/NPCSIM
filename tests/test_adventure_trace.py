from npc_sim.adventure_trace import analyze


def event(kind, payload, sequence, actor="a", cycle=1):
    return {"id": f"run:{sequence}", "run_id": "run", "actor_id": actor,
            "session_id": actor, "cycle": cycle, "round_action_index": 0,
            "kind": kind, "payload": payload}


def test_trace_correlates_retries_overrides_and_actors_without_assuming_progress():
    events = [
        event("observation", {"observation_revision": "obs-1"}, 1),
        event("objective_planning_brief", {"action_id": "go", "arguments": {"target": "door"}}, 2),
        event("decision", {"action_id": "look", "arguments": {}}, 3),
        event("decision", {"action_id": "look", "arguments": {"target": "door"}}, 4),
        event("loop_recovery", {"rejected_action_id": "look", "replacement_action_id": "search"}, 5),
        event("loop_recovery", {"rejected_action_id": "search", "replacement_action_id": "go"}, 6),
        event("action_request", {"request_id": "req", "action_id": "go"}, 7),
        event("action_result", {"request_id": "req", "outcome": "APPLIED"}, 8),
        event("action_request", {"request_id": "req-b", "action_id": "look"}, 9, actor="b"),
        event("action_result", {"request_id": "other", "outcome": "NO_CHANGE"}, 10, actor="b"),
    ]
    events.append(events[7])
    trace = analyze({"run_id": "run", "events": events})
    assert trace["summary"]["decision_events"] == 2
    assert trace["summary"]["recovery_events"] == 2
    assert trace["summary"]["overridden_turns"] == 1
    assert trace["summary"]["final_choice_overrides"] == 0
    assert trace["turns"][0]["model_choice_overridden"] is None
    assert trace["summary"]["matched_action_results"] == 1
    assert trace["summary"]["duplicate_event_ids"] == ["run:8"]
    assert trace["turns"][0]["observed_progress"] is None
    assert trace["turns"][0]["requests"][0]["result"]["outcome"] == "APPLIED"
    assert trace["turns"][1]["issues"] == ["missing_action_result", "unmatched_action_result"]


def test_trace_flags_ambiguous_multiple_requests_and_missing_ids():
    trace = analyze({"events": [
        event("action_request", {"action_id": "look"}, 1),
        event("action_request", {"request_id": "second", "action_id": "search"}, 2),
        event("action_result", {"request_id": "second", "outcome": "NO_CHANGE"}, 3),
    ]})
    assert trace["summary"]["matched_action_results"] == 1
    assert trace["turns"][0]["issues"] == ["missing_action_result", "multiple_action_requests_in_turn"]


def test_trace_counts_final_choice_not_intermediate_recovery_events():
    trace = analyze({"events": [
        event("decision", {"action_id": "look"}, 1),
        event("loop_recovery", {"rejected_action_id": "look", "replacement_action_id": "search"}, 2),
        event("loop_recovery", {"rejected_action_id": "search", "replacement_action_id": "look"}, 3),
        event("action_request", {"request_id": "req", "action_id": "look"}, 4),
        event("action_result", {"request_id": "req", "outcome": "NO_CHANGE"}, 5),
    ]})
    assert trace["summary"]["overridden_turns"] == 1
    assert trace["summary"]["final_choice_overrides"] == 0
    assert trace["turns"][0]["model_choice_overridden"] is False


def test_trace_provenance_redacts_adapter_paths_and_preserves_known_fields():
    trace = analyze({"controller_sha256": "controller-hash",
                     "run": {"scenario_id": "zork", "model": "alias",
                             "config": {"budgets": {"max_actions": 100}}},
                     "npc_adapters": [{"path": r"C:\private\adapter.gguf", "scale": 0.5}],
                     "events": []}, source_sha256="source-hash")
    assert trace["provenance"]["source_sha256"] == "source-hash"
    assert trace["provenance"]["npc_adapters"] == [{"file": "adapter.gguf", "scale": 0.5}]
    assert trace["provenance"]["requested_model"] == "alias"


def test_trace_preserves_selective_planner_step_without_inventing_a_routine_decision():
    action = {"action_id": "lash", "arguments": {"target": "wood"}}
    trace = analyze({"events": [
        event("dependency_plan_step", {"milestone": "Make tool", **action}, 1),
        event("action_request", {"request_id": "req", **action}, 2),
        event("action_result", {"request_id": "req", "outcome": "APPLIED"}, 3),
    ]})
    assert trace["turns"][0]["plan_steps"][0]["source"] == "dependency_planner"
    assert trace["turns"][0]["plan_steps"][0]["action"] == action
    assert trace["summary"]["decision_events"] == 0
    assert trace["summary"]["incomplete_turns"] == 0
