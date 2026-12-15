import json

import httpx
import pytest

from npc_sim.adventure_order_experiment import action_valid, recorded_states, reorder, run, summarize, without_brief
from npc_sim.models import Decision


def test_reorder_changes_only_action_rows_and_keeps_delta_copies_consistent():
    actions = [{"id": name, "arguments_schema": {"type": "object"}}
               for name in ("look", "search", "go")]
    payload = {"data": {"obs": {"current_essentials": {"actions": actions},
                                "changed": {"actions": actions.copy()}},
                        "memory": {"brief": "unchanged"}}}
    messages = [{"role": "system", "content": "instructions"},
                {"role": "user", "content": json.dumps(payload)}]
    result = reorder(messages, "reversed", 11)
    changed = json.loads(result[-1]["content"])["data"]
    assert [a["id"] for a in changed["obs"]["current_essentials"]["actions"]] == ["go", "search", "look"]
    assert changed["obs"]["changed"]["actions"] == changed["obs"]["current_essentials"]["actions"]
    assert changed["memory"] == payload["data"]["memory"]
    assert json.loads(messages[-1]["content"]) == payload


def test_reorder_refuses_inconsistent_action_copies():
    payload = {"obs": {"current_essentials": {"actions": [{"id": "look"}, {"id": "go"}]},
                       "changed": {"actions": [{"id": "go"}]}}}
    with pytest.raises(ValueError, match="copies differ"):
        reorder([{"role": "user", "content": json.dumps(payload)}], "shuffled", 1)


def test_advertised_validation_decodes_aliases_and_target_requirements():
    payload = {"compression": {"key_aliases": {"schema": "arguments_schema", "avail": "availability"},
                               "references": ["Locked"]},
               "data": {"obs": {"actions": [
                   {"id": "go", "schema": {"type": "object", "properties": {
                       "target": {"type": "string", "enum": ["door"]}}, "required": ["target"]},
                    "avail": "available", "targets": ["door"], "target_requirements": {"door": None}}]}}}
    messages = [{"role": "user", "content": json.dumps(payload)}]
    decision = Decision(action_id="go", arguments={"target": "door"},
                        justification="Travel.", expected_outcome="Enter.")
    assert action_valid(messages, decision)
    payload["data"]["obs"]["actions"][0]["target_requirements"]["door"] = {"$ref": 0}
    messages[-1]["content"] = json.dumps(payload)
    assert not action_valid(messages, decision)
    payload["data"]["obs"]["actions"][0]["target_requirements"]["door"] = None
    payload["data"]["obs"]["actions"][0]["schema"]["type"] = "not-a-json-schema-type"
    messages[-1]["content"] = json.dumps(payload)
    assert not action_valid(messages, decision)


def test_experiment_resumes_only_matching_identity_and_missing_conditions(tmp_path, monkeypatch):
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    messages = [{"role": "system", "content": "instructions"},
                {"role": "user", "content": json.dumps({"obs": {"actions": [
                    {"id": "look", "arguments_schema": schema, "targets": [], "availability": "available"}]}})}]
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"run_id": "run", "events": [
        {"actor_id": "npc", "cycle": 1, "kind": "proxy_request", "payload": {"messages": messages}},
        {"actor_id": "npc", "cycle": 1, "kind": "decision", "payload": {"action_id": "look"}}]}))
    output = tmp_path / "result.json"
    scale = [1.0]
    posts = []

    def respond(request):
        if request.method == "POST":
            posts.append(request)
            assert json.loads(request.content)["max_tokens"] == 512
            decision = Decision(action_id="look", arguments={}, justification="Inspect.",
                                expected_outcome="Observe.")
            return httpx.Response(200, json={"choices": [{"message": {
                "content": decision.model_dump_json()}}]})
        return httpx.Response(200, json={
            "/props": {"model_alias": "test", "model_path": r"C:\private\model.gguf"},
            "/v1/models": {"data": [{"id": "test", "meta": {"ftype": "Q4"}}]},
            "/lora-adapters": [{"path": r"C:\private\adapter.gguf", "scale": scale[0]}],
        }[request.url.path])

    real_client = httpx.Client
    monkeypatch.setattr("npc_sim.adventure_order_experiment.httpx.Client",
                        lambda **_kwargs: real_client(transport=httpx.MockTransport(respond)))
    run(source, output, "http://127.0.0.1:9201/v1", "test", 1, [11])
    assert len(posts) == 3
    saved = json.loads(output.read_text())
    assert saved["identity_before"]["model_file"] == "model.gguf"
    saved["results"].pop()
    output.write_text(json.dumps(saved))
    run(source, output, "http://127.0.0.1:9201/v1", "test", 1, [11], resume=True)
    assert len(posts) == 4
    scale[0] = 0.5
    with pytest.raises(ValueError, match="identity|adapter"):
        run(source, output, "http://127.0.0.1:9201/v1", "test", 1, [11], resume=True)


def test_shadow_removes_brief_and_unreferenced_compressed_text():
    payload = {"compression": {"references": ["brief-only", "still-used"]},
               "data": {"memory": {"objective_brief": {"focus": {"$ref": 0}},
                                   "plan": {"$ref": 1}},
                        "obs": {"actions": [{"id": "look"}]}}}
    original = [{"role": "user", "content": json.dumps(payload)}]
    changed = json.loads(without_brief(original)[0]["content"])
    assert "objective_brief" not in changed["data"]["memory"]
    assert changed["compression"]["references"] == [None, "still-used"]
    assert "objective_brief" in json.loads(original[0]["content"])["data"]["memory"]


def test_state_offset_reserves_disjoint_holdout():
    messages = [{"role": "user", "content": json.dumps({"obs": {"actions": [{"id": "look"}]}})}]
    events = []
    for cycle in range(10):
        events.extend([{"kind": "proxy_request", "actor_id": "npc", "cycle": cycle,
                        "payload": {"messages": messages}},
                       {"kind": "decision", "actor_id": "npc", "cycle": cycle,
                        "payload": {"action_id": "look"}}])
    report = {"events": events}
    selected = {state["cycle"] for state in recorded_states(report, 6)}
    held_out = {state["cycle"] for state in recorded_states(report, 4, offset=6)}
    assert len(selected) == 6 and len(held_out) == 4 and selected.isdisjoint(held_out)


def test_paired_summary_ignores_different_justifications_for_same_action():
    results = [{"cycle": 1, "actor_id": "npc", "seed": 11, "ordering": ordering,
                "schema_valid": True, "advertised_valid": True,
                "action": {"action_id": "look" if ordering != "shuffled" else "go",
                           "arguments": {}, "justification": ordering}}
               for ordering in ("original", "reversed", "shuffled")]
    summary = summarize(results)
    assert summary["complete_pairs"] == 1
    assert summary["changed_reverse"] == 0
    assert summary["changed_shuffle"] == 1
    assert summary["conditions"]["original"]["look_share_state_bootstrap_95"] is None
