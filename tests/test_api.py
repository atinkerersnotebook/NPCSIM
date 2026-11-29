import json
import shutil
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import npc_sim.app as application
from npc_sim.storage import read_json
from npc_sim.proxy import Proxy
from test_controller import assessment_response


ROOT = Path(__file__).resolve().parent.parent


def test_versioned_millhaven_scenario_titles(tmp_path, monkeypatch):
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    for scenario_id in ("millhaven-instant", "grand-theft-millhaven"):
        shutil.copy(ROOT / "data" / "scenarios" / f"{scenario_id}.json", scenarios)
    monkeypatch.setattr(application, "DATA", tmp_path)
    response = TestClient(application.app).get("/api/scenarios")
    assert response.status_code == 200
    choices = {choice["id"]: choice for choice in response.json()["scenarios"]}
    assert choices["millhaven-instant"]["title"] == "Millhaven VII - Tin Cans and String Test"
    assert choices["millhaven-instant"]["public_details"]
    assert choices["millhaven-instant"]["has_private_details"] is False
    assert "private_details" not in choices["millhaven-instant"]
    assert len(choices["millhaven-instant"]["agent_slots"]) == 12
    assert choices["grand-theft-millhaven"]["title"] == "Millhaven VI-I - Grand Theft Millhaven"


def test_scenario_catalog_never_exposes_private_details(tmp_path, monkeypatch):
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    source = read_json(ROOT / "data" / "scenarios" / "escape-room.json")
    source["public_details"] = "A public arrival briefing."
    source["private_details"] = "NPC-only secret: the key belonged to the caretaker."
    (scenarios / "escape-room.json").write_text(json.dumps(source), encoding="utf-8")
    monkeypatch.setattr(application, "DATA", tmp_path)

    choice = TestClient(application.app).get("/api/scenarios").json()["scenarios"][0]

    assert choice["public_details"] == "A public arrival briefing."
    assert choice["has_private_details"] is True
    assert "private_details" not in choice
    assert "caretaker" not in json.dumps(choice)


def test_live_event_projection_keeps_original_details_available(monkeypatch):
    from types import SimpleNamespace
    original = {"id": "run:1", "sequence": 1, "kind": "proxy_request",
                "payload": {"model": "test", "messages": [{"content": "x" * 1_000_000}]}}
    active = SimpleNamespace(run={"id": "run"}, events=SimpleNamespace(events=[original]))
    monkeypatch.setattr(application.app.state, "controller", active, raising=False)
    client = TestClient(application.app)
    compact = client.get("/api/events?compact=true")
    assert len(compact.content) < 1000
    assert compact.json()["events"][0]["payload"]["technical_payload_omitted"] is True
    assert "messages" not in compact.json()["events"][0]["payload"]
    assert client.get("/api/events/1?run_id=run").json() == original
    assert client.get("/api/events").json()["events"] == [original]
    assert client.get("/api/events/1?run_id=old").status_code == 409
    assert client.get("/api/events/2?run_id=run").status_code == 404
    assert client.get("/api/events?compact=true&after=1").json()["events"] == []


def test_player_can_take_an_authoritative_action_without_model_decision(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    monkeypatch.setattr(application.Controller, "_describe_world_state", AsyncMock())
    with TestClient(application.app) as client:
        initial = client.post("/api/control/start", json={"scenario_id": "escape-room"}).json()
        actor_id = initial["run"]["actor_id"]
        payload = {
            "run_id": initial["run"]["id"], "actor_id": actor_id,
            "action_id": "look", "arguments": {}, "command": "look",
        }
        response = client.post("/api/adventure/action", json=payload)

        assert response.status_code == 200
        played = response.json()
        assert played["run"]["status"] == "paused"
        assert played["run"]["actions"] == 1
        assert played["observation"]["self"]["actor_id"] == actor_id
        events = client.get("/api/events").json()["events"]
        kinds = [event["kind"] for event in events]
        assert kinds.index("action_request") < kinds.index("action_result") < kinds.index("verification")
        assert events[-1]["kind"] == "control"
        stale = {**payload, "run_id": "0" * 32}
        assert client.post("/api/adventure/action", json=stale).status_code == 409


def test_recorded_story_pages_and_resumable_backfill(tmp_path, monkeypatch):
    from npc_sim.storage import StoryStore, write_json
    from types import SimpleNamespace

    run_id = "a" * 32
    directory = tmp_path / "runs" / run_id
    write_json(directory / "run.json", {"id": run_id, "actor_id": "otter"})
    observed = {"narrative": "A courtyard.", "self": {"location_id": "yard", "body": {
        "carrying": {"rule": "item_count", "limit": 2}}}, "visible_entities": []}
    raw = [("observation", observed, 1439),
           ("decision", {"action_id": "look", "justification": "I should look."}, 1439),
           ("action_request", {"action_id": "look", "arguments": {}}, 1439),
           ("action_result", {"outcome": "REJECTED", "explanation": "Nothing changes.",
                              "observation": observed}, 1440),
           ("finished", {"status": "blocked", "reason": "Time ran out."}, 1440)]
    events = []
    for index, (kind, payload, minute) in enumerate(raw, 1):
        event = {"id": f"{run_id}:{index}", "sequence": index, "actor_id": "otter", "cycle": 1,
                 "kind": kind, "payload": payload, "village_minute": minute}
        write_json(directory / "events" / f"{index:06}.json", event)
        events.append(event)
    monkeypatch.setattr(application, "DATA", tmp_path)
    monkeypatch.setattr(application.app.state, "controller", SimpleNamespace(run=None), raising=False)
    client = TestClient(application.app)
    store = StoryStore(directory, run_id)
    store.append(events[0])
    assert store.page()["cursor"] == 1
    import asyncio
    asyncio.run(application._backfill_story(store, directory))
    asyncio.run(application._backfill_story(store, directory))
    page = client.get(f"/api/story/{run_id}", params={"limit": 1}).json()
    assert page["backfilling"] is False and page["error"] is None
    assert page["days"] == [1, 2]
    paragraphs = []
    cursor = 0
    while True:
        page = client.get(f"/api/story/{run_id}", params={"limit": 1, "after": cursor}).json()
        paragraphs.extend(page["paragraphs"])
        if page["next"] is None:
            break
        assert page["next"] > cursor
        cursor = page["next"]
    assert len({p["id"] for p in paragraphs}) == len(paragraphs)
    assert [p["sequence"] for p in paragraphs] == [1, 3, 4, 5]
    assert "I should look" in paragraphs[1]["text"]
    assert "Nothing changes" in paragraphs[2]["text"]
    assert client.get(f"/api/story/{run_id}", params={"day": 2}).json()["paragraphs"][0]["sequence"] == 4
    assert client.get(f"/api/story/{run_id}", params={"limit": 101}).status_code == 422


def test_incremental_story_merges_confirmed_action_and_keeps_team_voice(tmp_path):
    from npc_sim.storage import StoryStore
    from npc_sim.story import build_narrative

    run_id = "b" * 32
    initial = {"role": "A scout.", "narrative": "A room.", "self": {"location_id": "room",
               "body": {"carrying": {"rule": "item_count", "limit": 1}}},
               "visible_entities": [{"id": "key", "name": "Key", "description": "A brass key."}]}
    events = []
    for sequence, (kind, payload) in enumerate([
        ("observation", initial),
        ("decision", {"action_id": "take", "justification": "I want the key."}),
        ("action_request", {"action_id": "take", "arguments": {"target": "key"}}),
        ("action_result", {"outcome": "APPLIED", "explanation": "You pick up the key.",
                           "observation": initial}),
        ("finished", {"status": "succeeded"}),
    ], 1):
        events.append({"id": f"{run_id}:{sequence}", "sequence": sequence,
                       "actor_id": "otter", "cycle": 1, "kind": kind, "payload": payload})
    store = StoryStore(tmp_path, run_id, team=True)
    for event in events:
        store.append(event)
        store.append(event)
    actual = store.page()["paragraphs"]
    expected = build_narrative(events, "otter")
    assert [paragraph["text"] for paragraph in actual] == [paragraph.text for paragraph in expected]
    assert store.position() == 5
    assert StoryStore(tmp_path, run_id).page()["paragraphs"] == actual


def test_incremental_story_uses_profile_names_instead_of_slot_ids(tmp_path):
    from npc_sim.storage import StoryStore

    run_id = "c" * 32
    initial = {"role": "A swimmer.", "narrative": "A room.", "self": {
        "location_id": "room", "body": {"carrying": {"rule": "item_count", "limit": 1}}},
        "visible_entities": []}
    store = StoryStore(
        tmp_path, run_id, team=True,
        actor_names={"benchmark-otter": "Nia d'Otter"})
    store.append({
        "id": f"{run_id}:1", "sequence": 1, "actor_id": "benchmark-otter",
        "cycle": 1, "kind": "observation", "payload": initial})

    text = store.page()["paragraphs"][0]["text"]
    assert "Nia d'Otter" in text
    assert "Benchmark Otter" not in text


def test_story_report_formats_are_projection_only(tmp_path):
    from npc_sim.storage import StoryStore

    run_id = "d" * 32
    store = StoryStore(tmp_path, run_id)
    store.append({"id": f"{run_id}:1", "sequence": 1, "actor_id": "otter", "cycle": 1,
                  "kind": "observation", "payload": {
                      "narrative": "At the forge.", "self": {"location_id": "forge",
                          "body": {"carrying": {"rule": "item_count", "limit": 2}}},
                      "visible_entities": []}})

    narrative = store.page(report_format="narrative")["paragraphs"]
    sitrep = store.page(report_format="sitrep")["paragraphs"]
    bluf = store.page(report_format="bluf")["paragraphs"]

    assert store.page(report_format="narrative")["paragraphs"] == narrative
    assert sitrep[0]["text"].startswith("Situation:")
    assert all(label in sitrep[0]["text"] for label in ("Progress:", "Blockers:", "Next action:"))
    assert "Situation observed and recorded." in sitrep[0]["text"]
    assert "None established by this entry." in sitrep[0]["text"]
    assert bluf[0]["text"].startswith("Current result:")
    with pytest.raises(ValueError, match="Unknown report format"):
        store.page(report_format="unknown")


def test_story_sitrep_uses_verified_action_results(tmp_path):
    from npc_sim.storage import StoryStore

    run_id = "f" * 32
    store = StoryStore(tmp_path, run_id)
    observation = {"narrative": "At the forge.", "self": {"location_id": "forge",
        "body": {"carrying": {"rule": "item_count", "limit": 2}}}, "visible_entities": []}
    events = [
        {"kind": "observation", "payload": observation, "cycle": 1},
        {"kind": "decision", "payload": {"action_id": "open", "justification": "I need the box."}, "cycle": 1},
        {"kind": "action_request", "payload": {"action_id": "open", "arguments": {"target": "box"}}, "cycle": 1},
        {"kind": "action_result", "payload": {"outcome": "REJECTED", "explanation": "The box is locked.",
            "observation": observation}, "cycle": 1},
        {"kind": "finished", "payload": {"status": "blocked", "reason": "The box remains locked."}, "cycle": 1},
    ]
    for sequence, item in enumerate(events, 1):
        store.append({"id": f"{run_id}:{sequence}", "sequence": sequence,
                      "actor_id": "otter", **item})

    paragraphs = {entry["sequence"]: entry["text"] for entry in
                  store.page(report_format="sitrep")["paragraphs"]}
    assert "Action outcome recorded as REJECTED." in paragraphs[3]
    assert "The proposed action was rejected" in paragraphs[3]
    assert "Reassess the constraints and choose another action." in paragraphs[3]
    assert "Attempt ended with status blocked." in paragraphs[5]


def test_story_compact_formats_use_recorded_metadata_and_preserve_story(tmp_path, monkeypatch):
    import json
    import shlex
    from types import SimpleNamespace
    from npc_sim.storage import StoryStore, write_json

    run_id = "1" * 32
    directory = tmp_path / "runs" / run_id
    write_json(directory / "run.json", {"id": run_id, "actor_id": "otter"})
    observed = {"narrative": 'At the forge. "The key is here."',
                "self": {"location_id": "forge", "body": {"carrying": {"rule": "item_count", "limit": 2}}},
                "visible_entities": []}
    raw = [
        ("observation", observed, 500),
        ("decision", {"action_id": "take", "justification": "I need the key."}, 500),
        ("action_request", {"action_id": "take", "arguments": {"target": "key"}}, 500),
        ("action_result", {"outcome": "APPLIED", "explanation": "You pick up the key.",
                           "observation": observed}, 505),
        ("finished", {"status": "succeeded"}, 505),
    ]
    store = StoryStore(directory, run_id)
    for sequence, (kind, payload, minute) in enumerate(raw, 1):
        event = {"id": f"{run_id}:{sequence}", "run_id": run_id, "schema_version": "1.0",
                 "sequence": sequence, "actor_id": "otter", "cycle": 1, "kind": kind,
                 "payload": payload, "village_minute": minute}
        write_json(directory / "events" / f"{sequence:06}.json", event)
        store.append(event)

    monkeypatch.setattr(application, "DATA", tmp_path)
    monkeypatch.setattr(application.app.state, "controller", SimpleNamespace(run=None), raising=False)
    client = TestClient(application.app)
    source = store.page()["paragraphs"]
    for fmt in ("brevity", "metar", "salute", "telegraphic", "headline", "sbar", "logfmt", "adr", "rfc2119"):
        response = client.get(f"/api/story/{run_id}", params={"format": fmt, "limit": 2})
        assert response.status_code == 200
        page = response.json()
        assert page["format"] == fmt
        assert [p["id"] for p in page["paragraphs"]] == [p["id"] for p in source[:2]]
        assert page["next"] == source[1]["sequence"]
        if fmt not in {"telegraphic", "headline", "metar", "logfmt"}:
            assert source[0]["text"] in page["paragraphs"][0]["text"]
    assert store.page(report_format="brevity")["paragraphs"][1]["text"].startswith("RS ")
    metar = store.page(report_format="metar")["paragraphs"][1]["text"]
    assert shlex.split(metar)[:4] == ["RS", "D1-0825", "otter", "forge"]
    assert shlex.split(metar)[4] == source[1]["text"]
    logfmt = store.page(report_format="logfmt")["paragraphs"][1]["text"]
    fields = dict(part.split("=", 1) for part in shlex.split(logfmt))
    assert fields["act"] == "take" and fields["target"] == "key"
    assert fields["outcome"] == "APPLIED" and fields["text"] == source[1]["text"]
    assert '"The key is here."' in store.page(report_format="telegraphic")["paragraphs"][0]["text"]
    assert "Decision: Not independently recorded" in store.page(report_format="adr")["paragraphs"][0]["text"]
    assert "Recommendation: Not recorded" in store.page(report_format="sbar")["paragraphs"][0]["text"]
    assert store.page()["paragraphs"] == source
    assert client.get(f"/api/story/{run_id}", params={"format": "invalid"}).status_code == 422
    assert json.loads(store.page(report_format="metar")["paragraphs"][0]["text"].split(" ", 4)[4]) == source[0]["text"]


def test_story_formats_handle_missing_legacy_metadata_and_empty_pages(tmp_path):
    from npc_sim.storage import StoryStore

    store = StoryStore(tmp_path, "2" * 32)
    with store._connect() as db:
        db.execute("INSERT INTO paragraphs VALUES (1, ?, 'otter', NULL, ?, 1, '{}')",
                   ("2" * 32 + ":1", "An old story."))
    assert store.page(report_format="brevity")["paragraphs"][0]["text"] == "UN An old story."
    assert 'UN - "otter" "-"' in store.page(report_format="metar")["paragraphs"][0]["text"]
    assert "Location: -" in store.page(report_format="salute")["paragraphs"][0]["text"]
    with pytest.raises(ValueError, match="Unknown report format"):
        store.page(after=1, report_format="invalid")


def test_story_backfill_reports_missing_event_instead_of_silent_empty_page(tmp_path):
    import asyncio
    from npc_sim.storage import StoryStore, write_json

    run_id = "c" * 32
    store = StoryStore(tmp_path, run_id)
    write_json(tmp_path / "events" / "000002.json", {
        "id": f"{run_id}:2", "sequence": 2, "actor_id": "otter", "cycle": 1,
        "kind": "finished", "payload": {"status": "blocked", "reason": "Stopped."},
    })
    asyncio.run(application._backfill_story(store, tmp_path))
    assert store.position() == 0
    assert "Missing narrative source event" in application._story_errors.pop(run_id)


@pytest.mark.asyncio
async def test_stream_cursor_skips_loaded_history_and_unchanged_snapshots(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    recorded = [{"id": f"run:{i}", "sequence": i, "kind": "proxy_request",
                 "payload": {"messages": ["private context"]}} for i in range(1, 4)]
    active = SimpleNamespace(run={"id": "run"}, events=SimpleNamespace(events=recorded),
                             status=lambda: {"run": {"id": "run"}})
    monkeypatch.setattr(application, "controller", lambda request: active)
    request = SimpleNamespace(headers={}, is_disconnected=AsyncMock(return_value=False))
    response = await application.stream(request, run_id="run", after=2, compact=True)
    iterator = response.body_iterator
    try:
        assert "event: snapshot" in await anext(iterator)
        next_event = await anext(iterator)
        assert "id: run:3" in next_event and "private context" not in next_event
        assert "heartbeat" in await anext(iterator)
        assert "heartbeat" in await anext(iterator)
    finally:
        await iterator.aclose()


@pytest.fixture(autouse=True)
def local_assessment_fixture(monkeypatch):
    async def assess(self, model, messages, correlation_id, timeout):
        return assessment_response(messages), {}
    monkeypatch.setattr(Proxy, "assess", assess)


def test_admin_controls_inspection_and_actor_need_isolation(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        choices = client.get("/api/scenarios").json()["scenarios"]
        assert {"escape-room", "two-locked-rooms"} <= {choice["id"] for choice in choices}
        assert client.get("/api/state").json()["run"] is None
        initial = client.post("/api/control/start", json={}).json()
        assert initial["run"]["status"] == "ready"
        assert initial["world"]["entities"]["key"]["location"] == "box"
        assert "key" not in [e["id"] for e in initial["observation"]["visible_entities"]]
        actor_id = initial["run"]["actor_id"]
        toggled = client.put(f"/api/actors/{actor_id}/needs/sleep", json={"enabled": True}).json()
        assert toggled["world"]["actors"][actor_id]["needs"]["sleep"]["enabled"]
        assert toggled["observation"]["self"]["needs"][1]["enabled"]
        assert "rest" in [action["id"] for action in toggled["observation"]["actions"]]
        assert client.put("/api/actors/unknown/needs/sleep", json={"enabled": True}).status_code == 409
        assert client.get("/api/state").json()["run"]["status"] == "ready"
        assert client.get("/api/events").json()["events"][-1]["kind"] == "observation"
        current = client.get("/api/events").json()
        assert client.get("/api/events", params={"after": 2}).json()["events"] == current["events"][2:]
        assert client.get("/api/transcript").json()["events"] == current["events"]
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["id"] != initial["run"]["id"]
        assert len(client.get("/api/history").json()["runs"]) == 2
        archived = client.get(f"/api/history/{initial['run']['id']}").json()
        assert archived["run"]["status"] == "cancelled"
        state_path = data / "worlds" / initial["run"]["world_id"] / "world-state.json"
        assert read_json(state_path)["actors"][actor_id]["needs"]["sleep"]["enabled"]


@pytest.mark.parametrize("scenario_id", ["rock-paper-scissors", "tic-tac-toe"])
def test_games_are_selectable_and_start_two_players_without_premature_success(tmp_path, monkeypatch, scenario_id):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        choices = client.get("/api/scenarios").json()["scenarios"]
        assert any(choice["id"] == scenario_id for choice in choices)
        response = client.post("/api/control/start", json={"scenario_id": scenario_id})
        assert response.status_code == 200
        initial = response.json()
        assert initial["run"]["status"] == "ready"
        assert initial["run"]["goal"]["status"] == "active"
        assert set(initial["run"]["agents"]) == {"nova", "atlas"}
        if scenario_id == "rock-paper-scissors":
            assert initial["world"]["rps"] == {"pending": {}, "history": []}
        else:
            assert initial["world"]["tic_tac_toe"] == {"history": []}
        for agent in initial["run"]["agents"].values():
            if scenario_id == "rock-paper-scissors":
                assert agent["observation"]["rps"]["rounds_total"] == 5
                action = "play_rps"
            else:
                assert agent["observation"]["tic_tac_toe"]["board"] == [None] * 9
                action = "play_tic_tac_toe"
            assert action in {action["id"] for action in agent["observation"]["actions"]}


def test_moonwake_scenario_is_selectable_and_keeps_default_unchanged(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        choices = client.get("/api/scenarios").json()["scenarios"]
        assert any(choice["id"] == "moonwake-treasures" for choice in choices)
        response = client.post("/api/control/start", json={"scenario_id": "moonwake-treasures"})
        assert response.status_code == 200
        initial = response.json()
        assert initial["run"]["scenario_id"] == "moonwake-treasures"
        assert initial["run"]["goal"]["type"] == "treasures_returned"
        assert initial["world"]["voyage"]["turns"] == 0
        assert initial["config"]["world"]["scenario"] == "escape-room"
        assert initial["run"]["config"]["budgets"]["max_actions"] == 400
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["scenario_id"] == "moonwake-treasures"
        assert reset["world"]["voyage"]["turns"] == 0


def test_five_asymmetric_scenarios_are_selectable_with_distinct_bodies(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    expected = {"river-crossing", "sealed-vault", "fallen-observatory", "flooded-lighthouse", "divided-temple"}
    with TestClient(application.app) as client:
        choices = client.get("/api/scenarios")
        assert choices.status_code == 200
        assert expected <= {choice["id"] for choice in choices.json()["scenarios"]}
        for scenario_id in sorted(expected):
            response = client.post("/api/control/start", json={"scenario_id": scenario_id})
            assert response.status_code == 200
            state = response.json()
            assert state["run"]["scenario_id"] == scenario_id
            assert state["config"]["world"]["scenario"] == "escape-room"
            actors = list(state["world"]["actors"].values())
            assert len(actors) == 2
            assert actors[0]["body"]["capabilities"] != actors[1]["body"]["capabilities"]
            assert state["world"]["skill_uses"] == {}
            assert state["observation"]["skill_challenges"]
            assert len(state["run"]["agents"]) == 2


def test_admin_origin_and_path_guards(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        assert client.post("/api/control/start", json={}, headers={"Origin": "https://untrusted.example"}).status_code == 403
        assert client.get("/api/state", headers={"Host": "untrusted.example"}).status_code == 403
        assert client.get("/api/history/not-a-run").status_code == 400
        assert client.post("/api/control/invented", json={}).status_code == 404
        assert client.post("/api/control/start", json={"scenario_id": "../secret"}).status_code == 422
        assert client.get("/api/health", headers={"Host": "192.168.1.20:8000"}).status_code == 403
        monkeypatch.setenv("NPCSIM_LAN_HOST", "192.168.1.20")
        assert client.get("/api/health", headers={"Host": "192.168.1.20:8000"}).status_code == 200
        assert client.get("/api/health", headers={"Host": "192.168.1.21:8000"}).status_code == 403
        assert client.post("/api/control/start", json={}, headers={
            "Host": "192.168.1.20:8000", "Origin": "https://untrusted.example"}).status_code == 403
        assert client.get("/api/health", headers={
            "Host": "192.168.1.20:8000", "Origin": "http://192.168.1.20:8000"}).status_code == 200
        monkeypatch.setenv("NPCSIM_LAN_HOST", "example.com")
        assert client.get("/api/health", headers={"Host": "192.168.1.20:8000"}).status_code == 403


def test_agent_catalog_edit_assignment_and_frozen_episode(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        catalog = client.get("/api/agents").json()["agents"]
        raven = next(profile for profile in catalog if profile["id"] == "raven")
        choices = client.get("/api/scenarios").json()["scenarios"]
        storm = next(choice for choice in choices if choice["id"] == "storm-signal")
        assert {slot["profile_id"] for slot in storm["agent_slots"]} == {"raven", "badger", "otter"}
        raven["personality"] = "A patient and skeptical scout."
        assert client.put("/api/agents/raven", json=raven).status_code == 200
        assert read_json(data / "agents" / "raven.json")["personality"] == raven["personality"]
        response = client.post("/api/control/start", json={
            "scenario_id": "escape-room", "agent_assignments": {"npc-001": "raven"}})
        assert response.status_code == 200
        initial = response.json()
        assert "fly" in initial["world"]["actors"]["npc-001"]["body"]["capabilities"]
        assert initial["run"]["agent_profiles"]["npc-001"]["personality"] == raven["personality"]
        raven["personality"] = "A different persona."
        assert client.put("/api/agents/raven", json=raven).status_code == 200
        assert client.get("/api/state").json()["run"]["agent_profiles"]["npc-001"]["personality"] != raven["personality"]
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["agent_assignments"] == {"npc-001": "raven"}
        assert reset["run"]["agent_profiles"]["npc-001"]["personality"] == raven["personality"]
        assert client.put("/api/agents/badger", json=raven).status_code == 422
        assert client.put("/api/agents/Raven", json={**raven, "id": "Raven"}).status_code == 409
        invalid = {**raven, "id": "../outside"}
        assert client.put("/api/agents/raven", json=invalid).status_code == 422
        invalid = {**raven, "body": {**raven["body"], "capacity": -1}}
        assert client.put("/api/agents/raven", json=invalid).status_code == 422
        invalid = client.post("/api/control/start", json={
            "scenario_id": "storm-signal",
            "agent_assignments": {"raven": "nova", "badger": "badger", "otter": "otter"}})
        assert invalid.status_code == 409
        assert "incompatible" in invalid.json()["detail"]
        assert client.get("/api/state").json()["run"]["id"] == reset["run"]["id"]


def test_agent_markdown_api_persists_partial_updates_and_freezes_new_adventures(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        raven = next(profile for profile in client.get("/api/agents").json()["agents"] if profile["id"] == "raven")
        first = "# Soul\n\nPatient, curious and careful.\n"
        response = client.put("/api/agents/raven", json={**raven, "documents": {"SOUL.md": first}})
        assert response.status_code == 200
        assert response.json()["documents"]["SOUL.md"] == first
        assert (data / "agents" / "raven" / "SOUL.md").read_text(encoding="utf-8") == first
        assert "documents" not in read_json(data / "agents" / "raven.json")
        initial = client.post("/api/control/start", json={
            "scenario_id": "escape-room", "agent_assignments": {"npc-001": "raven"}}).json()
        assert initial["run"]["agent_profiles"]["npc-001"]["documents"]["SOUL.md"] == first
        second = "# Soul\n\nA quieter and more cautious temperament.\n"
        assert client.put("/api/agents/raven", json={**raven, "documents": {"SOUL.md": second}}).status_code == 200
        frozen = client.get("/api/state").json()["run"]["agent_profiles"]["npc-001"]
        assert frozen["documents"]["SOUL.md"] == first
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["agent_profiles"]["npc-001"]["documents"]["SOUL.md"] == second
        assert reset["world"]["actors"]["npc-001"]["body"]["capabilities"] == raven["body"]["capabilities"]
        for name in ("../outside.md", "people/../../outside.md", "people\\outside.md"):
            assert client.put("/api/agents/raven", json={**raven, "documents": {name: "Invalid"}}).status_code == 422
        conflict = client.put("/api/agents/raven", json={
            **raven, "personality": "An incompatible legacy edit.", "documents": {}})
        assert conflict.status_code == 422
        assert "customized" in conflict.json()["detail"]


def test_select_and_reset_two_room_scenario_without_changing_default(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        initial = client.post("/api/control/start", json={"scenario_id": "two-locked-rooms"}).json()
        assert initial["run"]["scenario_id"] == "two-locked-rooms"
        assert initial["world"]["exit_location"] == "outside"
        assert initial["run"]["goal"]["type"] == "actor_at_exit_location"
        assert initial["config"]["world"]["scenario"] == "escape-room"
        configured = client.put("/api/config", json=initial["config"]).json()
        assert configured["run"]["config"]["world"]["scenario"] == "two-locked-rooms"
        assert client.post("/api/control/start", json={"scenario_id": "unknown"}).status_code == 409
        assert client.get("/api/state").json()["run"]["id"] == initial["run"]["id"]
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["scenario_id"] == "two-locked-rooms"
        assert reset["world"]["entities"]["box"]["name"] == "Box"
        assert reset["world"]["entities"]["box"]["health"] == 50


def test_npc_only_policy_starts_intractable_team_and_validates_mode(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        payload = {"scenario_id": "sealed-vault", "skill_mode": "npc_only",
                   "agent_assignments": {"thief": "raven", "mage": "mage"}}
        response = client.post("/api/control/start", json=payload)
        assert response.status_code == 200
        state = response.json()
        assert state["run"]["skill_mode"] == "npc_only"
        assert state["run"]["status"] == "ready"
        capabilities = state["world"]["actors"]["thief"]["body"]["capabilities"]
        assert "fly" in capabilities and "lockpicking" not in capabilities
        challenge = next(challenge for challenge in state["observation"]["skill_challenges"]
                         if challenge["id"] == "pick_gallery_lock")
        assert "Requires lockpicking" in challenge["reason"]
        reset = client.post("/api/control/reset", json={})
        assert reset.status_code == 200
        assert reset.json()["run"]["skill_mode"] == "npc_only"
        assert client.post("/api/control/start", json={**payload, "skill_mode": "invented"}).status_code == 422


def test_dungeon_master_configuration_is_editable_and_frozen_per_episode(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        config = client.get("/api/dungeon-master").json()
        assert config["name"] == "Dungeon Master"
        initial = client.post("/api/control/start", json={}).json()
        assert initial["run"]["dungeon_master"]["config"]["enabled"] is True
        config["name"] = "Oracle"
        assert client.put("/api/dungeon-master", json=config).status_code == 200
        assert read_json(data / "dungeon-master.json")["name"] == "Oracle"
        assert client.get("/api/state").json()["run"]["dungeon_master"]["config"]["name"] == "Dungeon Master"
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["dungeon_master"]["config"]["name"] == "Oracle"
        assert client.put("/api/dungeon-master", json={**config, "capabilities": ["grant_lockpicking"]}).status_code == 422


def test_pirate_scenario_is_listed_selectable_and_resettable(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        choices = client.get("/api/scenarios").json()["scenarios"]
        assert any(choice["id"] == "saltglass-passage" and
                   choice["title"] == "The Saltglass Passage" for choice in choices)
        initial = client.post("/api/control/start", json={"scenario_id": "saltglass-passage"}).json()
        assert initial["run"]["scenario_id"] == "saltglass-passage"
        assert initial["world"]["exit_location"] == "escape-quay"
        assert initial["run"]["goal"]["type"] == "entity_prepared"
        assert initial["run"]["config"]["budgets"] == {
            "max_actions": 300, "max_model_calls": 360, "max_seconds": 3600, "repetition_window": 3}
        assert initial["world"]["actors"][initial["run"]["actor_id"]]["body"]["capacity"] == 8
        assert initial["config"]["budgets"]["max_actions"] == 30
        assert initial["config"]["world"]["scenario"] == "escape-room"
        assert "shore-key" not in {entity["id"] for entity in initial["observation"]["visible_entities"]}
        configured = client.put("/api/config", json=initial["config"]).json()
        assert configured["run"]["config"]["budgets"] == initial["run"]["config"]["budgets"]
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["run"]["id"] != initial["run"]["id"]
        assert reset["run"]["scenario_id"] == "saltglass-passage"
        assert reset["world"]["entities"]["signal-float"]["health"] == 30
        assert "rigging-mallet" not in reset["world"]["entities"]
        assert "ready-skiff" not in reset["world"]["entities"]
        assert reset["run"]["config"]["budgets"] == initial["run"]["config"]["budgets"]


def test_completed_attempt_has_grade_memory_and_manual_reassessment(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        initial = client.post("/api/control/start", json={"scenario_id": "sandwich-kitchen"}).json()
        assert client.post("/api/control/assess", json={}).status_code == 409
        ended = client.post("/api/control/cancel", json={}).json()
        assert ended["run"]["status"] == "cancelled"
        assert ended["run"]["successful"] is False
        assert ended["run"]["completion_analysis"]["verdict"] == "fail"
        reassessed = client.post("/api/control/assess", json={}).json()
        assert reassessed["run"]["id"] == initial["run"]["id"]
        assert reassessed["run"]["completion_analysis"]["status"] == "completed"
        memory = read_json(data / "scenario-memory" / "sandwich-kitchen.json")
        assert len(memory["failures"]) == 1
        archived = client.get(f"/api/history/{initial['run']['id']}").json()
        assert archived["run"]["completion_analysis"]["story"] == reassessed["run"]["completion_analysis"]["story"]


def test_bakery_clock_api_validation_persistence_and_reset(tmp_path, monkeypatch):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data" / "scenarios", data / "scenarios")
    shutil.copy(ROOT / "data" / "config.json", data / "config.json")
    monkeypatch.setattr(application, "DATA", data)
    with TestClient(application.app) as client:
        assert client.put("/api/clock", json={"rate": 120}).status_code == 409
        choices = client.get("/api/scenarios").json()["scenarios"]
        assert "bread-bakery" in {choice["id"] for choice in choices}
        initial = client.post("/api/control/start", json={"scenario_id": "bread-bakery"}).json()
        assert initial["world"]["clock"] == {
            "seconds": 0, "real_seconds": 0, "rate": 120, "running": False, "mode": "decision_paused"}
        for rate in (0, 601, "NaN", "Infinity"):
            assert client.put("/api/clock", json={"rate": rate}).status_code == 422
        updated = client.put("/api/clock", json={"rate": 240}).json()
        assert updated["world"]["clock"]["rate"] == 240
        assert updated["world"]["clock"]["seconds"] == 0
        assert client.get("/api/state").json()["world"]["clock"]["rate"] == 240
        assert client.get("/api/events").json()["events"][-1]["kind"] == "clock_rate"
        assert updated["world"]["clock"]["mode"] == "decision_paused"
        assert client.put("/api/clock", json={"rate": 120, "mode": "invalid"}).status_code == 422
        changed = client.put("/api/clock", json={"rate": 240, "mode": "continuous"}).json()
        assert changed["world"]["clock"]["mode"] == "continuous"
        assert client.put("/api/clock", json={"rate": 60}).json()["world"]["clock"]["mode"] == "continuous"
        reset = client.post("/api/control/reset", json={}).json()
        assert reset["world"]["clock"]["rate"] == 120
        assert reset["world"]["clock"]["seconds"] == 0
        assert reset["world"]["clock"]["mode"] == "decision_paused"
        client.post("/api/control/start", json={"scenario_id": "escape-room"})
        assert client.put("/api/clock", json={"rate": 120}).status_code == 409
