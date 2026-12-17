from pathlib import Path

from npc_sim.models import Scenario
from npc_sim.storage import read_json
from npc_sim.world import World
from test_world import act


ROOT = Path(__file__).resolve().parent.parent


def test_borrowed_time_rescue_requires_evidence_and_both_agents_to_escape(tmp_path):
    scenario = Scenario.model_validate(read_json(ROOT / "data" / "scenarios" / "borrowed-time.json"))
    detective = World(scenario, tmp_path / "world.json", "borrowed-time", "detective", "detective-session")
    nell = detective.bind("nell-voss", "nell-session")

    assert detective.evaluate_goal(scenario.goal_type)["status"] == "active"
    assert act(detective, "read", target="coded-note")["outcome"] == "APPLIED"
    assert act(detective, "trace_freight_route", target="route-board")["code"] == "NOT_CARRIED"

    assert act(detective, "go", target="office-press-door")["outcome"] == "APPLIED"
    assert act(detective, "read", target="shift-slip")["outcome"] == "APPLIED"
    assert act(detective, "take", target="shift-slip")["outcome"] == "APPLIED"
    assert act(detective, "go", target="office-press-door")["outcome"] == "APPLIED"
    assert act(detective, "go", target="office-pawn-door")["outcome"] == "APPLIED"
    assert act(detective, "read", target="pawn-claim")["outcome"] == "APPLIED"
    assert act(detective, "take", target="pawn-claim")["outcome"] == "APPLIED"
    assert act(detective, "go", target="office-pawn-door")["outcome"] == "APPLIED"
    assert act(detective, "trace_freight_route", target="route-board")["outcome"] == "APPLIED"

    assert act(detective, "go", target="office-yard-gate")["outcome"] == "APPLIED"
    assert act(detective, "take", target="yard-lockpicks")["outcome"] == "APPLIED"
    assert act(detective, "go", target="yard-boathouse-path")["outcome"] == "APPLIED"
    assert act(detective, "free_nell", target="boathouse-lock")["outcome"] == "APPLIED"
    assert act(detective, "go", target="boathouse-escape-door")["outcome"] == "APPLIED"
    assert detective.evaluate_goal(scenario.goal_type)["status"] == "active"
    assert act(nell, "go", target="boathouse-escape-door")["outcome"] == "APPLIED"

    assert detective.evaluate_goal(scenario.goal_type)["status"] == "achieved"