import os
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import npc_sim.app as application
from npc_sim.local_inference import LocalInferenceManager
from npc_sim.models import AppConfig, LocalInferenceConfig
from npc_sim.process_utils import service_python
from npc_sim.storage import read_json, write_json


ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(os.name != "nt", reason="pythonw.exe is Windows-specific")
def test_missing_venv_pythonw_does_not_switch_interpreters(tmp_path):
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").touch()
    with pytest.raises(RuntimeError, match="pythonw.exe"):
        service_python(tmp_path)


def test_escape_room_defaults_to_independent_llama4_inference():
    config = AppConfig.model_validate(read_json(ROOT / "data" / "config.json"))

    assert config.world.scenario == "escape-room"
    assert config.local_inference.enabled
    assert config.local_inference.model_alias == "llama4:8b"


def test_llama_server_command_includes_agent_lora(tmp_path, monkeypatch):
    model_path = tmp_path / "llama4.gguf"
    lora_path = tmp_path / "escape-room-lora.gguf"
    model_path.touch()
    lora_path.touch()
    monkeypatch.setattr(shutil, "which", lambda _: "C:\\tools\\llama-server.exe")
    config = LocalInferenceConfig(
        enabled=True,
        lora_path_environment="NPCSIM_ESCAPE_ROOM_LORA_PATH",
    )

    command = LocalInferenceManager.command(
        config,
        9201,
        {
            "NPCSIM_LLAMA_MODEL_PATH": str(model_path),
            "NPCSIM_ESCAPE_ROOM_LORA_PATH": str(lora_path),
        },
    )

    assert command == [
        "C:\\tools\\llama-server.exe",
        "--model", str(model_path.resolve()),
        "--host", "127.0.0.1",
        "--port", "9201",
        "--alias", "llama4:8b",
        "--ctx-size", "16384",
        "--parallel", "1",
        "--lora", str(lora_path.resolve()),
    ]


def test_llama_server_rejects_cache_directory_as_model(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "C:\\tools\\llama-server.exe")

    with pytest.raises(RuntimeError, match="must point to a GGUF model file"):
        LocalInferenceManager.command(
            LocalInferenceConfig(enabled=True),
            9201,
            {"NPCSIM_LLAMA_MODEL_PATH": str(tmp_path)},
        )


def test_llama_cli_serve_used_when_llama_server_is_missing(tmp_path, monkeypatch):
    model_path = tmp_path / "model.gguf"
    model_path.touch()
    monkeypatch.setattr(
        shutil, "which",
        lambda name: "C:\\tools\\llama.exe" if name == "llama" else None,
    )

    command = LocalInferenceManager.command(
        LocalInferenceConfig(enabled=True),
        9201,
        {"NPCSIM_LLAMA_MODEL_PATH": str(model_path)},
    )

    assert command[:2] == ["C:\\tools\\llama.exe", "serve"]
    assert command[2:4] == ["--model", str(model_path.resolve())]
    assert command[command.index("--ctx-size") + 1] == "16384"
    assert command[command.index("--parallel") + 1] == "1"


def test_persisted_paths_allow_startup_without_model_environment(tmp_path, monkeypatch):
    model, adapter = tmp_path / "model.gguf", tmp_path / "dm.gguf"
    model.touch()
    adapter.touch()
    monkeypatch.setattr(shutil, "which", lambda _: "llama-server")
    config = LocalInferenceConfig(enabled=True, model_path=str(model), lora_path=str(adapter))
    command = LocalInferenceManager.command(config, 9204, {})
    assert command[command.index("--model") + 1] == str(model.resolve())
    assert command[command.index("--lora") + 1] == str(adapter.resolve())
    replacement = tmp_path / "replacement.gguf"
    replacement.touch()
    overridden = LocalInferenceManager.command(config, 9204, {"NPCSIM_LLAMA_MODEL_PATH": str(replacement)})
    assert overridden[overridden.index("--model") + 1] == str(replacement.resolve())


def test_global_and_matching_npc_scenario_adapters_are_loaded_without_changing_fallback(tmp_path, monkeypatch):
    files = {name: tmp_path / f"{name}.gguf" for name in ("model", "global", "fallback", "zork")}
    for path in files.values():
        path.touch()
    monkeypatch.setattr(shutil, "which", lambda _: "llama-server")
    config = LocalInferenceConfig(
        model_path=str(files["model"]), global_lora_path=str(files["global"]),
        lora_path=str(files["fallback"]), scenario_lora_paths={"zork": str(files["zork"])})

    command = LocalInferenceManager.command(config.for_scenario("zork"), 9201, {})
    assert [command[index + 1] for index, value in enumerate(command) if value == "--lora"] == [
        str(files["global"].resolve()), str(files["zork"].resolve())]
    fallback = LocalInferenceManager.command(config.for_scenario("escape-room"), 9201, {})
    assert str(files["zork"].resolve()) not in fallback
    assert str(files["fallback"].resolve()) in fallback
    assert config.lora_path == str(files["fallback"])


def test_scenario_adapter_cannot_be_accidentally_shared_by_all_npcs():
    config = read_json(ROOT / "data" / "config.json")
    config["local_inference"]["scenario_lora_paths"] = {"zork": "one-npc.gguf"}

    with pytest.raises(ValueError, match="individual external_agents NPC"):
        AppConfig.model_validate(config)


@pytest.mark.parametrize("scoped", [False, True])
def test_sync_routes_escape_room_agent_to_its_local_inference_server(
        tmp_path, monkeypatch, scoped):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    config_path = data / "config.json"
    config = read_json(config_path)
    config["external_agents"]["npc-001"] = {
        "local_inference": {
            "lora_path_environment": "NPCSIM_ESCAPE_ROOM_LORA_PATH",
        }
    }
    if scoped:
        config["external_agents"]["npc-001"]["local_inference"]["scenario_lora_paths"] = {
            "escape-room": "escape-specialist.gguf", "zork": "hollow-hill-specialist.gguf"}
    write_json(config_path, config)
    monkeypatch.setattr(application, "DATA", data)
    monkeypatch.setattr(application.Controller, "_describe_world_state", AsyncMock())
    monkeypatch.setattr(application, "_stop_port_processes", lambda _: None)

    async def no_wait(*_args, **_kwargs):
        return None

    async def start_inference(_self, _actor_id, _config, port):
        if scoped:
            assert _config.lora_path == "escape-specialist.gguf"
            assert _config.lora_path_environment is None
        return f"http://127.0.0.1:{port}/v1"

    monkeypatch.setattr(application, "_wait_for_port_free", no_wait)
    monkeypatch.setattr(application, "_wait_for_actor", no_wait)
    monkeypatch.setattr(
        LocalInferenceManager, "command",
        staticmethod(lambda _config, _port, environ=None: ["llama-server"]),
    )
    monkeypatch.setattr(LocalInferenceManager, "start", start_inference)
    monkeypatch.setattr(LocalInferenceManager, "stop_all", no_wait)

    class Process:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self):
            return 0

        def kill(self):
            pass

    with TestClient(application.app) as client:
        started = client.post("/api/control/start", json={"scenario_id": "escape-room"})
        assert started.status_code == 200
        def start_process(args, **_kwargs):
            if os.name == "nt":
                assert Path(args[0]).name.lower() == "pythonw.exe"
            return Process()

        monkeypatch.setattr(application.subprocess, "Popen", start_process)

        response = client.post("/api/agent-services/sync", json={})

        assert response.status_code == 200, response.text
        payload = response.json()
        actor_id = started.json()["run"]["actor_id"]
        assert payload["services"] == [{
            "actor_id": actor_id,
            "port": 9101,
            "inference_port": 9201,
            "model": "llama4:8b",
        }]
        agent_config = payload["state"]["config"]["external_agents"][actor_id]
        assert agent_config["llm"]["base_url"] == "http://127.0.0.1:9201/v1"
        assert agent_config["llm"]["decision_model"] == "llama4:8b"
        assert agent_config["local_inference"]["enabled"] is True
        assert agent_config["local_inference"]["lora_path_environment"] == \
            "NPCSIM_ESCAPE_ROOM_LORA_PATH"
