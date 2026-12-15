import json

from npc_sim.adventure_dm_experiment import highlight, recorded_reviews


def test_dm_replay_preserves_original_and_highlights_cited_current_evidence():
    payload = {"team": {"npc": {"observation": {
        "observation_revision": "obs-1", "self": {"inventory": [{"id": "key"}]}},
        "memory": {"goal_progress": {"pending": ["bell"]}}}},
        "evidence": [{"id": "run:1", "kind": "action_result", "payload": {"outcome": "APPLIED"}},
                     {"id": "run:2", "kind": "verification", "payload": {"status": "active"}}],
        "citation_ids": ["run:1", "run:2"]}
    messages = [{"role": "system", "content": "rules"},
                {"role": "user", "content": json.dumps(payload)}]
    changed = highlight(messages)
    current = json.loads(changed[-1]["content"])["current_evidence"]
    assert current["actors"]["npc"]["self"]["inventory"][0]["id"] == "key"
    assert current["latest_action"]["id"] == "run:1"
    assert current["latest_verification"]["id"] == "run:2"
    assert "current_evidence" not in json.loads(messages[-1]["content"])
    report = {"events": [
        {"kind": "dungeon_master_request", "actor_id": "npc", "cycle": 2, "payload": {"messages": messages}},
        {"kind": "dungeon_master_review", "actor_id": "npc", "cycle": 2, "payload": {"verdict": "defeat"}}]}
    assert recorded_reviews(report)[0]["messages"] == messages
