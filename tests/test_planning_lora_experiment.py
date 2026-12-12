import copy
import json

import httpx
import pytest

from npc_sim import planning_lora_experiment as experiment
from npc_sim.lora_experiment import prompt_hash, validate_decision


def test_dataset_split_and_semantic_labels(tmp_path):
    experiment.prepare(tmp_path)
    datasets = [[json.loads(line) for line in (tmp_path / f"{split}.jsonl").read_text().splitlines()]
                for split in ("train", "validation")]
    assert {row["family"] for row in datasets[0]} == {
        "escape-room", "fallen-observatory", "flooded-lighthouse"}
    assert {row["kind"] for row in datasets[1]} == {"unfinished", "prerequisite", "loop"}
    assert {prompt_hash(row["messages"][:-1]) for row in datasets[0]}.isdisjoint(
        prompt_hash(row["messages"][:-1]) for row in datasets[1])
    for row in datasets[0] + datasets[1]:
        experiment.validate_case(row)
        validate_decision(row["messages"][-1]["content"], row["observation"])
        assert json.loads(row["messages"][-1]["content"]) == row["decision"]
        assert "zork" not in json.dumps(row).lower()
        assert "decision-gauntlet" not in json.dumps(row).lower()


def test_completed_work_and_unobserved_routes_rejected():
    row = experiment.make_case("escape-room", "unfinished", "test")
    container = row["observation"]["visible_entities"][0]["id"]
    bad = copy.deepcopy(row)
    bad["decision"].update(action_id="open", arguments={"target": container})
    with pytest.raises(ValueError, match="completed work"):
        experiment.validate_case(bad)
    row = experiment.make_case("fallen-observatory", "loop", "test")
    bad = copy.deepcopy(row)
    target = bad["decision"]["arguments"]["target"]
    next(e for e in bad["observation"]["visible_entities"] if e["id"] == target).pop("leads_to")
    with pytest.raises(ValueError, match="observed route"):
        experiment.validate_case(bad)
    bad = copy.deepcopy(row)
    bad["decision"]["arguments"]["target"] = bad["memory"]["recent"][-1]["arguments"]["target"]
    with pytest.raises(ValueError, match="observed route"):
        experiment.validate_case(bad)


def test_prerequisite_requires_observed_support():
    row = experiment.make_case("flooded-lighthouse", "prerequisite", "test")
    row["observation"]["visible_entities"][-1]["description"] = "A beacon."
    with pytest.raises(ValueError, match="explicitly observed"):
        experiment.validate_case(row)


def test_scoped_world_trajectory_observed_and_disjoint(tmp_path):
    experiment.prepare_scoped(tmp_path)
    train, validation, heldout = [
        [json.loads(line) for line in (tmp_path / f"{split}.jsonl").read_text().splitlines()]
        for split in ("train", "validation", "test")]
    assert {prompt_hash(row["messages"][:-1]) for row in train}.isdisjoint(
        prompt_hash(row["messages"][:-1]) for row in validation)
    assert {prompt_hash(row["messages"][:-1]) for row in train + validation}.isdisjoint(
        prompt_hash(row["messages"][:-1]) for row in heldout)
    assert any(row["step"] == "climbing-rope" for row in heldout)
    assert all(row["step"] != "climbing-rope" for row in train + validation)
    first = train[0]
    assert "sun medallion" not in first["messages"][-2]["content"].lower()
    assert "sun-medallion" not in first["messages"][-2]["content"]
    assert all(row["observation"]["self"]["actor_id"] == "npc-001" for row in train + validation)
    for row in train + validation + heldout:
        decision = validate_decision(row["messages"][-1]["content"], row["observation"])
        assert decision.arguments["target"] in {
            entity["id"] for entity in row["observation"]["visible_entities"]}
        assert row["outcome"] == "APPLIED"
    after_search = next(row for row in train if row["step"] == "bookcase-stair")
    assert after_search["memory"]["recent"][-1]["action_id"] == "search"
    assert json.loads(after_search["messages"][-1]["content"])["action_id"] == "go"
    assert not list(tmp_path.glob("world-*"))


def test_benchmark_interleaves_checks_accuracy_and_restores_scales(tmp_path):
    paths = [tmp_path / "global.gguf", tmp_path / "scoped.gguf"]
    scales = [1.0, 1.0]
    responses = []
    original = experiment.make_case("escape-room", "unfinished", "test")
    target = original["decision"]
    case = {"scope": "global", "case": "unfinished", "index": 0,
            "expected_action": target["action_id"], "expected_arguments": target["arguments"],
            "observation": original["observation"], "messages": [{"role": "user", "content": "test"}]}

    def handler(request):
        if request.url.path == "/lora-adapters" and request.method == "GET":
            return httpx.Response(200, json=[{"id": i, "path": str(path), "scale": scales[i]}
                                            for i, path in enumerate(paths)])
        if request.url.path == "/lora-adapters":
            for item in json.loads(request.content):
                scales[item["id"]] = item["scale"]
            return httpx.Response(200, json={})
        payload = json.loads(request.content)
        assert payload["seed"] == 42 and payload["temperature"] == 0
        assert payload["cache_prompt"] is False
        responses.append(tuple(scales))
        decision = copy.deepcopy(target)
        if scales == [0.0, 1.0]:
            decision.update(action_id="open", arguments={"target":
                            original["observation"]["visible_entities"][0]["id"]})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(decision)},
                                                     "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                                  "total_tokens": 15}})

    report = {"rows": [], "scales_restored": False}
    with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:9221") as client:
        experiment.run_benchmark_requests(client, paths, [case], report, tmp_path / "report.json", rounds=2)
    assert len(responses) == 8 and all(responses.count(value) == 2 for value in experiment.CONDITIONS.values())
    assert scales == [0.0, 0.0] and report["scales_restored"]
    assert report["summary"]["scoped"]["global"]["valid"] == 2
    assert report["summary"]["scoped"]["global"]["accuracy"] == 0
    assert report["summary"]["global"]["global"]["accuracy"] == 1


def test_benchmark_restores_scales_after_switch_error(tmp_path):
    paths = [tmp_path / "global.gguf", tmp_path / "scoped.gguf"]
    scales = [1.0, 1.0]
    fail = True

    def handler(request):
        nonlocal fail
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": i, "path": str(path), "scale": scales[i]}
                                            for i, path in enumerate(paths)])
        if fail:
            fail = False
            return httpx.Response(500)
        for item in json.loads(request.content):
            scales[item["id"]] = item["scale"]
        return httpx.Response(200, json={})

    case = {"scope": "global", "case": "test", "index": 0, "expected_action": "take",
            "expected_arguments": {}, "observation": {}, "messages": []}
    report = {"rows": [], "scales_restored": False}
    with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:9221") as client:
        with pytest.raises(httpx.HTTPStatusError):
            experiment.run_benchmark_requests(client, paths, [case], report, tmp_path / "report.json")
    assert scales == [0.0, 0.0] and report["scales_restored"]
