import json

import httpx
import pytest

from npc_sim import lora_experiment
from npc_sim.models import Decision
from npc_sim.storage import read_json, write_json


def test_training_tokens_mask_prompt_without_truncating_targets():
    class Tokenizer:
        def apply_chat_template(self, messages, *, tokenize, add_generation_prompt):
            return [11, 12, 13] if add_generation_prompt else [11, 12, 13, 14, 15]

    messages = [{"role": "user", "content": "prompt"},
                {"role": "assistant", "content": "answer"}]
    ids, labels = lora_experiment.training_tokens(Tokenizer(), messages, 5)
    assert ids == [11, 12, 13, 14, 15]
    assert labels == [-100, -100, -100, 14, 15]
    with pytest.raises(ValueError, match="not truncating"):
        lora_experiment.training_tokens(Tokenizer(), messages, 4)


def test_training_tokens_reject_mismatched_assistant_boundary():
    class Tokenizer:
        def apply_chat_template(self, messages, *, tokenize, add_generation_prompt):
            return [11, 12] if add_generation_prompt else [11, 13, 14]

    with pytest.raises(ValueError, match="assistant boundary"):
        lora_experiment.training_tokens(Tokenizer(), [], 10)


def test_prepare_keeps_benchmark_separate_and_hidden_key_out_of_initial_prompt(tmp_path, monkeypatch):
    benchmark = [{"sequence": index, "messages": [{"role": "user", "content": f"held out {index}"}],
                  "observation": {}} for index in range(3)]
    monkeypatch.setattr(lora_experiment, "recorded_prompts", lambda _: benchmark)
    lora_experiment.prepare(tmp_path, "test-run")

    train = [json.loads(line) for line in (tmp_path / "train.jsonl").read_text().splitlines()]
    validation = [json.loads(line) for line in (tmp_path / "validation.jsonl").read_text().splitlines()]
    hashes = [{lora_experiment.prompt_hash(row["messages"][:-1]) for row in rows}
              for rows in (train, validation)]
    hashes.append({lora_experiment.prompt_hash(row["messages"]) for row in benchmark})
    assert hashes[0].isdisjoint(hashes[1] | hashes[2])
    assert hashes[1].isdisjoint(hashes[2])
    assert "train-0-key" not in train[0]["messages"][-2]["content"]
    assert any(json.loads(row["messages"][-1]["content"])["action_id"] == "drop" for row in train)
    for row in train + validation:
        lora_experiment.validate_decision(row["messages"][-1]["content"], row["observation"])


def test_decision_validation_rejects_unadvertised_actions():
    response = Decision(action_id="invented", arguments={}, justification="test",
                        expected_outcome="test").model_dump_json()
    with pytest.raises(ValueError, match="Unadvertised action"):
        lora_experiment.validate_decision(response, {"actions": []})


def test_benchmark_records_invalid_output_and_restores_adapter(tmp_path, monkeypatch):
    observation = {"actions": [{"id": "open", "arguments_schema": {
        "type": "object", "properties": {"target": {"const": "chest"}},
        "required": ["target"], "additionalProperties": False}}]}
    write_json(tmp_path / "benchmark-prompts.json", [{
        "sequence": 10, "messages": [{"role": "user", "content": "test"}],
        "observation": observation,
    }])
    scales = []
    requests = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 7}])
        payload = json.loads(request.content)
        if request.url.path == "/lora-adapters":
            scales.append(payload[0]["scale"])
            return httpx.Response(200, json=payload)
        requests.append(payload)
        decision = Decision(action_id="open", arguments={"target": "chest"},
                            justification="Inspect the container.", expected_outcome="Open it.")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": decision.model_dump_json()
                                    if scales[-1] == 0 else "malformed JSON"},
                         "finish_reason": "stop"}],
            "usage": {"completion_tokens": 30},
        })

    real_client = httpx.Client
    monkeypatch.setattr(lora_experiment.httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handler), **kwargs))
    lora_experiment.benchmark(tmp_path, "http://127.0.0.1:9221", "test", 1)

    report = read_json(tmp_path / "benchmark-results.json")
    assert report["summary"]["base"]["valid"] == 1
    assert report["summary"]["lora"]["valid"] == 0
    assert report["rows"][1]["error"]
    assert scales == [0.0, 1.0, 0.0]
    assert all(request["seed"] == 42 and request["cache_prompt"] is False for request in requests)


@pytest.mark.parametrize("url", [
    "https://example.com",
    "http://127.0.0.1:9221@example.com",
])
def test_benchmark_rejects_remote_endpoints_before_reading_prompts(tmp_path, url):
    with pytest.raises(ValueError, match="loopback"):
        lora_experiment.benchmark(tmp_path, url, "test", 1)
