# Observation-only NPC decisions specification

## Purpose

This specification moves the choice of each action from the controller to the
NPC, while keeping the world exactly as deterministic and authoritative as it
is today. The world still owns rules, validation, state and results. The
controller still owns bookkeeping, legality checks and safety. The NPC owns the
decision: which advertised action to take next, using only what it has
observed.

It also makes that decision a good fit for small local models (1.7B to 4B).
The model gets a short, relevant prompt, a small shortlist of candidate
actions, and a constrained answer format. Its probabilities over the
shortlist are recorded so its behaviour can be measured, varied and replayed.

## Background: what Moonwake run three showed

Evidence from the run three transcript (run `5dea37112f2444a7af849ef09d30b5d6`,
scenario `moonwake-treasures`, 149 actions, verified success) and the public
repository at commit `13572d4`:

1. `_objective_planning_brief()` placed an `action_id` and `arguments` in
`memory.objective_brief` before 148 of 149 decisions. The NPC model chose
exactly that action and those arguments in all 148. In 115 decisions its
justification was the brief's instruction text, word for word. The one
independent choice came at action 18, when the brief named no step.
2. The system prompt tells the model to treat the brief as authoritative, and
the brief tells it to choose an alternative only if the listed step is no
longer available. Every prompt advertised 13 to 57 available action and
target combinations (median 32); the instructions excluded all but one.
3. The brief draws on scenario ground truth. In `_objective_priority_decision()`
it reads `scenario.entities` to find a hidden key, its parent container,
whether that container is jammed and which visible item has damage. In the
escape room, turn 1 produced "Acquire the visible tool needed to expose the
objective key" before the NPC had observed a key.
4. Each decision prompt was about 11,900 tokens for an answer of about 84.
Roughly 6,000 of the system prompt's 16,000 characters cover scenarios
that were not running (village, livestock, mining, bakery clock,
rock-paper-scissors, teammates). The persona is sent twice.
5. The capacity rule treats only `goal_progress` items as required. The
bearing chart, needed to sail home, was not listed anywhere in the payload,
and the controller's brief dropped it.
6. `plan_steps` was used in 0 of 149 decisions.
7. Decisions are sampled at a fixed temperature of 0.2 (`Proxy._completion`),
and the brief is deterministic, so runs two and three were identical for
their first 113 actions.

## Goals

1. The NPC chooses every ordinary action from observed information, with no
named step supplied by the controller.
2. No controller output that reaches the NPC is derived from scenario ground
truth the NPC has not observed.
3. Decision prompts fit a 4B model comfortably: target 1,500 to 3,000 prompt
tokens.
4. Variation between runs comes from recorded, seeded sampling over valid
choices, not from noise or invalid actions.
5. The NPC's effective decision rate, agreement with the deterministic solver
and choice entropy are measured on every run.
6. Personas produce measurably different routes through the same world.

## Non-goals

1. Changing world rules, scenario content, success conditions or the Dungeon
Master's role.
2. Removing the deterministic controller. It remains available as a baseline
(`decision_mode: deterministic`) and as the source of legality checks.
3. Guaranteeing that every scenario is solvable by a small model in agency
mode. Moonwake may not be, at first.
4. Replacing the existing directed mode. It remains the default until the
acceptance criteria below are met.

## Terms

**Directed mode:** current behaviour. The brief names an action and the NPC
is instructed to prefer it.

**Agency mode:** the behaviour this specification adds. The controller
supplies state and a shortlist; the NPC chooses.

**Earned knowledge:** anything the NPC has observed in this episode: room and
entity descriptions, action results, advertised actions, and facts it has
written in its own notebook.

**Ground truth:** scenario definition data (`scenario.entities` and similar)
that the NPC has not observed.

**Shortlist:** three to six legal candidate actions, built from earned
knowledge, shown to the NPC in shuffled order.

**Solver choice:** the action `_deterministic_decision()` or
`_objective_planning_brief()` would have taken in the same state. Recorded for
measurement only in agency mode, never sent to the NPC.

## Target architecture

```
World (unchanged)            Controller                         NPC (LLM)
rules, state, results  --->  observation + earned memory  --->  choose one option
                             legality checks                    from shortlist,
                             shortlist builder                  or "other"
                             warnings, not choices              (letter + reason)
                             solver choice (recorded only)
                      <---   validate, veto illegal/futile  <---
```

The controller stops choosing. It describes the situation, offers candidates,
attaches warnings, and rejects only illegal or known-futile actions with a
reason the NPC can act on.

## Normative requirements

### REQ-001: Decision policy setting

Add a run setting `decision_policy` with values `directed` (default) and
`agency`. It is independent of `decision_mode`; agency requires
`decision_mode: llm` so `_deterministic_decision()` does not pre-empt the
model. Starting an agency run with any other decision mode is rejected with a
clear error.

### REQ-002: No ground truth in NPC-facing output

In agency mode, every value that reaches the NPC prompt (brief, shortlist,
tags, warnings, navigation summary) is computed only from earned knowledge.

- Planner helpers used for NPC-facing output must not read `scenario.entities`
or other scenario definitions for entities the NPC has not observed.
- The hidden-key, jammed-container and tool-damage lookups in
`_objective_priority_decision()` move behind a flag that is off in agency
mode, or are rewritten to use observed facts (a container that failed to
open, an inspected description, an advertised `hit` action).
- A test fails the build if any NPC-facing string names an entity id absent
from the NPC's discoveries at that point in the episode.

### REQ-003: Goal-level brief

In agency mode `memory.objective_brief` is replaced by `memory.situation`:

```
{
  "pending": ["moon-coins", "star-atlas", "returned_home"],
  "required_later": [
    {"item": "bearing-chart", "why": "Sailing needs the completed cutter, hired navigator, carried chart and high tide."}
  ],
  "blocked_last_turn": {"action": "take", "target": "moon-coins", "reason": "Your bag is full."}
}
```

It contains no `action_id`, `arguments`, `focus` or instruction to prefer a
step.

### REQ-004: required_later

The controller maintains `memory.required_later` from observed world text
that names a requirement for a route, vehicle, lock or return trip.

- Entries cite the observation text they came from.
- An entry is removed when its requirement is satisfied for the last time
(for example, after the return voyage).
- The capacity guidance in the prompt and every warning treat these items as
reserved.

### REQ-005: Shortlist builder

Each agency decision includes a shortlist of three to six candidates and an
`other` option.

- Candidates are legal under the current observation (`availability` not
`blocked`).
- Candidates are drawn from neutral, earned-knowledge tags, for example:
`unexplored exit`, `unopened container`, `item with a stated use`,
`frees N units`, `named in last result`, `prerequisite named in last result`,
`pending goal item here`, `goal location`.
- The builder does not rank or score. Candidates are shuffled with the run's
seeded random generator before display.
- Actions that failed or changed nothing under unchanged conditions are
excluded and listed once as "already tried: no change".
- `other` expands to the full advertised menu in the next call. A choice made
through `other` is still validated normally.
- Hard cap: 6 candidates plus `other`. If more qualify, the builder keeps at
least one candidate per tag before filling the rest at random.

### REQ-006: Warnings, not choices

The controller may attach a warning to a candidate when earned knowledge
predicts harm, for example:

`C) drop bearing chart (frees 1) WARNING: required later for sailing home.`

Warnings never remove a legal candidate. The controller may veto only:

1. an action the world would reject under the current observation, or
2. an exact repeat of an action that failed or changed nothing under unchanged
conditions.

A veto returns the reason to the NPC, which chooses again. After two vetoes in
one turn the controller falls back per REQ-014.

### REQ-007: Compact decision prompt

The agency decision prompt has three parts.

**System message (target under 2,500 characters):**

```
You are {name}, exploring a world you do not know yet. The world is fixed and
follows its rules exactly. You choose what to do next.

Use only what you have seen, your own body and inventory, and the options
offered. Never invent objects or outcomes.
Choose exactly one option. Prefer options that move a pending goal forward
or reach something you have not tried yet. Do not repeat an action that
changed nothing. Before dropping an item, check "Needed later".
Carrying the goal items is not completion; put them down where the goal says.

Answer with one option letter and one sentence explaining your own reason.
```

Then the persona (REQ-011), then modules whose triggers are present
(REQ-012).

**User message (target under 2,000 tokens):**

```
Goal: {objective}
Still needed: {pending}
Needed later: {required_later items with reasons}
You are in: {location name}. {current room description}
Carrying {used}/{limit}: {item units, comma separated}
Last result: {action}: {outcome}, {explanation}
Your notes: {notebook, at most 10 lines}
Known places: {navigation summary: unexplored exits, last-seen locations of known items}
Options:
 A) {candidate} ({tags}) {warning if any}
 B) ...
 F) other: see every available action
```

**Response:** constrained by grammar to `{"choice": "<letter>", "reason": "<one sentence>"}`.

Route-memory dumps, the dependency planner, unchanged-observation blocks and
compression instructions are not sent in agency mode.

### REQ-008: Constrained output and recorded probabilities

- Agency decisions use grammar- or schema-constrained output from the local
inference server so the response is always one valid option letter and a
reason.
- The controller requests token probabilities for the choice token and
records the normalised distribution over offered letters with each
decision.
- llama-server supports grammar-constrained output and token probabilities;
confirm the exact request parameters against the deployed build and record
them in the run's model identity.

### REQ-009: Seeded sampling

- The choice is sampled from the recorded distribution at a configurable
temperature (`agency.temperature`, default 0.7), using the run seed and turn
number.
- `temperature: 0` selects the highest-probability letter, which gives a
deterministic agency baseline.
- Seed, temperature, distribution and sampled letter are written to the
decision event so any run can be replayed exactly.
- The hard-coded `temperature: 0.2` in `Proxy._completion` becomes a per-task
setting; directed mode keeps 0.2.

### REQ-010: NPC notebook

- The NPC may add, change or remove notebook lines by including an optional
`"notes"` field (a list of at most three short strings) in its answer on
turns where the shortlist includes a newly discovered fact, or every
fifth turn.
- The notebook holds at most ten lines. Oldest lines drop first unless the NPC
marks a line `keep`.
- Notebook lines are beliefs, not facts. They are shown to the NPC as "Your
notes" and never used by the controller for legality or verification.

### REQ-011: Persona sent once

Send the persona's Markdown documents once. Drop the legacy `name`,
`identity`, `personality`, `operating_rules` and `constraints` fields when the
documents are present. Send MEMORY.md and people/INDEX.md only when they hold
authored content.

### REQ-012: Gated modules

Move each scenario-specific block of `INSTRUCTIONS` into a module sent only
when its trigger is present:

Module | Trigger

Multi-agent | other actors or a role in the observation

Skill challenges | `skill_challenges` present

Rock-paper-scissors | `play_rps` advertised

Village | any `village_*` or supplier-order action, `maintenance.jobs`, `research.enabled`, `livestock.enabled` or `mining.enabled`

Clock and batches | simulation clock present

Secondary goals and operator conversation | `secondary_goals` or `operator_conversation` present

Compression | payload carries a compression object (agency mode sends none)

This requirement also applies to directed mode.

### REQ-013: Persona preferences

Each persona may declare up to four tie-break preferences, for example
`prefers: inspect before acting`, `prefers: unexplored exits`,
`prefers: keep tools`. The shortlist builder includes at least one candidate
matching a declared preference when one is legal. The preference text is
included in the persona section of the prompt. The builder never orders by
preference.

### REQ-014: Fallback and recovery labelling

- If the model fails to answer, times out twice, or is vetoed twice in one
turn, the controller may take the solver choice.
- Every controller-issued action in agency mode, including recovery steps,
local-loop recovery and deterministic plan steps, is marked
`issued_by: controller` in the action event.
- Run results are labelled `autonomous` (no controller-issued actions),
`assisted` (one or more) or `recovery` (the run was reopened after a
failure condition), plus `failure`.
- Moonwake-specific recoveries (enforced chart, pace, dig order and
return-chart recovery) are disabled in agency mode.

### REQ-015: Plans from the NPC

At a subgoal boundary (a pending item changes, or a new area is entered) the
NPC may return up to five `plan_steps` with its choice. The controller
executes them without further model calls while each step's preconditions
and advertised schema still match, and calls the NPC again on the first
failure, mismatch or new discovery. Plan steps executed this way count as NPC
decisions, not controller-issued actions.

### REQ-016: Decision record

Each agency decision event records:

1. the situation block and shortlist as shown (letters, tags, warnings),
2. the probability distribution over letters, temperature and seed,
3. the sampled letter and the NPC's reason,
4. the solver choice for the same state (not shown to the NPC),
5. whether the two match,
6. veto or fallback details, if any,
7. prompt and completion token counts.

## Proposed configuration

```
{
  "decision_mode": "llm",
  "decision_policy": "agency",
  "agency": {
    "temperature": 0.7,
    "seed": 20261215,
    "shortlist_min": 3,
    "shortlist_max": 6,
    "notebook_lines": 10,
    "plan_steps_max": 5,
    "max_vetoes_per_turn": 2,
    "record_solver_choice": true,
    "scenario_recoveries": false
  }
}
```

## Metrics

Reported per run and per batch of runs:

Metric | Meaning | Healthy range in agency mode

Solver agreement | Share of decisions matching the solver choice | Well below 100%

Mean choice entropy | Spread of the recorded distributions, in bits | Above 0, not near uniform

Distinct trajectories | Different action sequences across N seeds | More than 1

Success rate | Verified goal per run | Reported against the deterministic baseline

Actions to finish | Story actions per successful run | Reported against the baseline

Invalid and vetoed choices | Share of decisions vetoed or failed | Low and falling

Controller-issued actions | Count per run | 0 for an autonomous result

Prompt tokens per decision | Mean and maximum | Under 3,000

## Rollout

**Phase 1: escape room.** Agency mode with shortlist, constrained output and
recorded probabilities. Ten seeds at temperature 0.7 and one at 0. Compare
with a `decision_mode: deterministic` run. Exit when success rate is at least
8 in 10 with solver agreement below 90%.

**Phase 2: Moonwake.** Add `situation`, `required_later`, warnings, notebook
and plan steps. Disable Moonwake-specific recoveries. Ten seeds per persona
for two personas. Exit when at least one run is labelled autonomous, and
report actions to finish against the deterministic baseline.

**Phase 3: model size.** Repeat phase 1 and phase 2 with a smaller model
(for example a 1.7B instruct model). Retrain the decision adapter on
shortlist-format examples drawn from multiple valid orderings of each
scenario's dependency graph, with no brief, before comparing.

## Tests

1. Agency prompts contain no `action_id`, `arguments` or "Prefer this
authoritative" text.
2. No NPC-facing string names an entity absent from the NPC's discoveries
(escape room turn 1 must not mention a key).
3. A shortlist never contains a blocked action or an action that already
failed under unchanged conditions.
4. Shortlist order differs across seeds for the same state.
5. A drop of a `required_later` item carries a warning.
6. With no triggers present, the system prompt contains no gated module.
7. The persona appears once.
8. Replaying a run with the same seed and recorded distributions reproduces
the same action sequence.
9. Every controller-issued action is marked and changes the result label to
assisted.

## Acceptance criteria

1. In the escape room, agency mode succeeds in at least 8 of 10 seeded runs
with no controller-issued actions in at least 6 of them.
2. Across those runs, solver agreement is below 90% and at least two distinct
trajectories appear.
3. Mean prompt size is under 3,000 tokens.
4. No test from the list above fails in directed or agency mode.
5. Directed mode results on existing scenarios are unchanged apart from the
gated modules and single persona.

## Common-sense enhancement extensions

These are optional, independently measurable extensions. They must not be
enabled merely because an LLM is described as "larger" or "smarter."

1. **Prompt guardrails — implemented** — scenario-neutral rules to preserve keys, tools,
   goal items, vehicles, containers and route prerequisites.
2. **Semantic candidate tags — implemented** — classify observations and shortlist options
   as keys, tools, fragile items, goal prerequisites, destructive actions or
   ordinary exploration.
3. **DM safety confirmation — implemented** — require a second constrained confirmation
   before destructive use of a carried or observed key/tool.
4. **Irreversible-action veto — implemented** — allow veto only when earned knowledge proves
   an action would destroy a currently required prerequisite.
5. **Earned-progress ledger — implemented** — include a compact observation-derived history
   such as `box opened → key exposed` and `door unlocked → go is now useful`.
6. **Larger-model option** — selected model profile: Qwen3-8B Q4_K_M
   (`Qwen3-8B-Q4_K_M.gguf`, 5.03 GB), run without 4B-specific LoRA adapters.
   Keep the 4B profile available for rollback and A/B testing.
7. **Common-sense regression training — seed cases implemented** — retain cases such as
   `hit key with rock → key broken → run blocked` and evaluate them across
   multiple prompt orderings before training or promoting a decision adapter.
   Exportable cases live in `npc_sim/agency_training.py`; full adapter
   fine-tuning remains a rollout activity rather than an automatic runtime
   operation.

Directed prompt implementation note: scenario instruction modules are now
derived by `Scenario.instruction_modules` and frozen into each run's memory.
Universal rules remain in the base directed prompt; multi-agent, RPS, village,
skill-challenge, clock and secondary-goal details are appended only when the
scenario declares them or the current observation proves a dynamic trigger.
Persona documents are rendered with the configured character name
generalized, so a name such as Finch is not repeated in global system rules.

Promotion criteria for each extension:

- It reduces irreversible failures without turning solver agreement back
  into a directed policy.
- It preserves observation-only prompts and the deterministic world's
  authoritative legality checks.
- Its effect is measured in a same-seed directed/agency comparison.
- It can be disabled independently, with per-run attribution in the
  decision record.

## Open questions

1. Should the solver choice remain available to the NPC as one shortlist
candidate (tagged neutrally like any other), or be excluded entirely?
2. Does the Dungeon Master's defeat ruling need a longer patience window in
agency mode, since exploration will take more turns?
3. Which room descriptions need to be generated from current state before
phase 2, given that stale text (fed crabs that still block the crossing,
a built cutter still described as a hull) will mislead an NPC that is
actually reading it?