import json

from npc_sim import skill_memory


def _steps():
    return [
        {
            "action_id": "look",
            "arguments": {"target": "chart-chest"},
            "expected_outcome": "Reveal the chart lock.",
        },
        {
            "action_id": "unlock",
            "arguments": {"target": "chart-lock", "item": "iron-key"},
            "expected_outcome": "Unlock the chart chest.",
        },
    ]


def test_verified_skill_matches_only_compatible_scenario_and_actions(tmp_path):
    skill = skill_memory.promote(
        tmp_path, "moonwake-treasures", "treasures_returned", "scenario-v1",
        "Open the chart chest", ["open", "look", "go"], _steps(), "a" * 32,
    )

    matches = skill_memory.matching(
        tmp_path, "moonwake-treasures", "treasures_returned", "scenario-v1",
        ["look", "open", "go"],
    )

    assert matches == [skill]
    assert skill_memory.matching(
        tmp_path, "moonwake-treasures", "treasures_returned", "scenario-v2",
        ["look", "open", "go"],
    ) == []
    assert skill_memory.matching(
        tmp_path, "moonwake-treasures", "treasures_returned", "scenario-v1",
        ["look"],
    ) == []


def test_skill_is_demoted_after_low_confidence_failure(tmp_path):
    skill = skill_memory.promote(
        tmp_path, "moonwake-treasures", "treasures_returned", "scenario-v1",
        "Open the chart chest", ["look", "open"], _steps(), "a" * 32,
    )

    skill_memory.record_failure(tmp_path, "moonwake-treasures", skill.id)
    skill_memory.record_failure(tmp_path, "moonwake-treasures", skill.id)

    memory = json.loads(skill_memory.memory_path(tmp_path, "moonwake-treasures").read_text())
    assert memory["skills"][0]["failures"] == 2
    assert memory["skills"][0]["status"] == "demoted"
    assert skill_memory.matching(
        tmp_path, "moonwake-treasures", "treasures_returned", "scenario-v1",
        ["look", "open"],
    ) == []
