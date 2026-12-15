import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from npc_sim.models import DependencyStep, StrictModel
from npc_sim.storage import read_json, write_json


class LearnedSkill(StrictModel):
    id: str
    scenario_id: str
    scenario_hash: str
    goal_type: str
    milestone: str
    trigger_actions: list[str] = Field(min_length=1)
    steps: list[DependencyStep] = Field(min_length=1)
    source_run_id: str
    successes: int = Field(default=1, ge=0)
    failures: int = Field(default=0, ge=0)
    status: Literal["candidate", "verified", "demoted"] = "verified"

    @model_validator(mode="after")
    def valid_skill(self) -> "LearnedSkill":
        if len(set(self.trigger_actions)) != len(self.trigger_actions):
            raise ValueError("Learned skill trigger actions must be unique")
        if not self.steps:
            raise ValueError("Learned skills require at least one step")
        return self

    @property
    def confidence(self) -> float:
        return self.successes / max(1, self.successes + self.failures)


class SkillMemory(StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    scenario_id: str
    skills: list[LearnedSkill] = Field(default_factory=list)


def scenario_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def memory_path(data: Path, scenario_id: str) -> Path:
    return data / "skill-memory" / f"{scenario_id}.json"


def load(data: Path, scenario_id: str) -> SkillMemory:
    path = memory_path(data, scenario_id)
    if not path.exists():
        return SkillMemory(scenario_id=scenario_id)
    memory = SkillMemory.model_validate(read_json(path))
    if memory.scenario_id != scenario_id:
        raise ValueError("Skill memory belongs to another scenario")
    return memory


def _save(data: Path, memory: SkillMemory) -> None:
    write_json(memory_path(data, memory.scenario_id), memory.model_dump(mode="json"))


def matching(data: Path, scenario_id: str, goal_type: str, version: str,
             advertised_actions: list[str]) -> list[LearnedSkill]:
    advertised = set(advertised_actions)
    return sorted((
        skill for skill in load(data, scenario_id).skills
        if skill.status == "verified" and skill.scenario_id == scenario_id
        and skill.scenario_hash == version and skill.goal_type == goal_type
        and skill.steps[0].action_id in advertised
        and set(skill.trigger_actions) <= advertised
        and skill.confidence >= .6
    ), key=lambda skill: (skill.confidence, skill.successes), reverse=True)


def promote(data: Path, scenario_id: str, goal_type: str, version: str,
            milestone: str, trigger_actions: list[str], steps: list[dict[str, Any]],
            source_run_id: str) -> LearnedSkill:
    normalized = sorted(set(trigger_actions))
    fingerprint = json.dumps({
        "scenario_id": scenario_id, "version": version, "goal_type": goal_type,
        "milestone": milestone, "trigger_actions": normalized, "steps": steps,
    }, sort_keys=True, separators=(",", ":"))
    skill_id = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:20]
    memory = load(data, scenario_id)
    existing = next((skill for skill in memory.skills if skill.id == skill_id), None)
    if existing is not None:
        existing.successes += 1
        existing.source_run_id = source_run_id
        existing.status = "verified"
        skill = existing
    else:
        skill = LearnedSkill(
            id=skill_id, scenario_id=scenario_id, scenario_hash=version,
            goal_type=goal_type, milestone=milestone, trigger_actions=normalized,
            steps=[DependencyStep.model_validate(step) for step in steps],
            source_run_id=source_run_id,
        )
        memory.skills.append(skill)
    _save(data, memory)
    return skill


def record_failure(data: Path, scenario_id: str, skill_id: str) -> None:
    memory = load(data, scenario_id)
    skill = next((item for item in memory.skills if item.id == skill_id), None)
    if skill is None:
        return
    skill.failures += 1
    if skill.confidence < .5:
        skill.status = "demoted"
    _save(data, memory)

