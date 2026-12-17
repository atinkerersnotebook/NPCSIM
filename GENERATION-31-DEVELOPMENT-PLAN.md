# Generation 31 - Strict agency and reflective self-review

## Goal

Make action repetition a measurable model failure rather than an engine failure.
Generation 31 separates the guarantees of strict agency from the optional
reflective-agency experiment, so adding a review step cannot filter actions,
invent controller decisions, terminate an episode, or weaken the evidence used
to judge autonomy.

The target behavior is:

- strict agency receives every currently world-legal action and chooses without
  controller ranking, veto, recovery action or fallback;
- reflective agency uses the same complete legal menu, but the NPC may propose,
  review and replace its own action before execution;
- repeated unchanged inspections are strongly represented as earned facts;
- a failed or incoherent reflection is recorded and bypassed, never promoted to
  a terminal engine error;
- successful reflection improves action diversity without increasing
  controller-issued actions.

## Why this update is needed

Generation 30 route summaries, missing-goal state and route intents improved
long-running progress, but live strict-agency runs still exposed three separate
problems:

1. The model repeatedly selected `search green-chest` after authoritative
   `NO_CHANGE` results against an unchanged chest.
2. A prompt-only instruction was insufficient. The model could acknowledge the
   repetition and still select the same target.
3. The first reflective design was treated as a mandatory gate. Contradictory
   review output (`approved: true` with a different final letter), invalid route
   intent, or a still-suspicious alternative exhausted decision repair and
   blocked the run.

Those are policy failures, not reasons to abort the episode.

## Policy taxonomy

### Strict agency

`strict_agency` is the law-only baseline.

Required guarantees:

- The NPC receives the complete current world-legal action menu.
- The controller does not rank, shortlist, veto for safety, remove an exhausted
  action, confirm destructive actions or issue a fallback decision.
- The controller may validate output schema, action legality and earned
  identifiers because those are protocol checks, not policy choices.
- Earned memory may include prior outcomes, target-state fingerprints,
  exhausted-route facts, frontier state, capacity state and goal verification.
- Earned memory is informational. It must not contain a recommended action.
- A route intention names a strategic earned target. In strict mode it does
  not have to equal the immediate action target, because the action may inspect
  a tool or prerequisite while pursuing the strategic target.
- Invalid protocol output may be repaired once, but protocol failure must be
  reported separately from world progress.

Strict agency remains the benchmark for what the base decision model can do
without policy assistance.

### Reflective agency

`reflective_agency` is an experimental decision policy, not a hidden controller.
It retains strict-agency action availability and replaces the single decision
pass with bounded NPC self-review.

The policy loop is:

1. The proposal pass selects one action from the full legal menu.
2. A deterministic trigger classifier marks the proposal as suspicious only
   when earned history supports that classification.
3. If no trigger applies, execute the proposal immediately.
4. If a trigger applies, the reflection pass reviews the same full legal menu.
5. Reflection may keep the proposal or choose another advertised action.
6. A reflected alternative is checked for protocol validity and the same
   repetition trigger.
7. At most two reflection passes may occur for one turn.
8. If reflection produces no useful, valid alternative, execute the original
   NPC proposal and emit an explicit `agency_reflection_skipped` event.
9. Reflection failure never increments controller-issued actions and never
   ends the episode by itself.

The executable meaning of a review comes from its selected letter/action. A
redundant `approved` boolean is diagnostic only:

- same selected action: effectively approved;
- different selected action: effectively reconsidered;
- contradictory boolean plus selected action: record the boolean as
  `reported_approved`, but use the action identity.

## Reflection triggers

Reflection is conditional and bounded. A proposal is suspicious only for an
earned reason:

- inspection of a target whose own state fingerprint is unchanged after a
  prior `NO_CHANGE` result;
- exact repetition of a prior `NO_CHANGE` or `REJECTED` action under the same
  interaction state;
- travel on a route in an earned exhausted cycle;
- drop, place or give of a pending objective away from its observed delivery
  destination;
- execution of an NPC plan step whose prerequisite observation is no longer
  present.

The following must not trigger reflection by themselves:

- elapsed wall time;
- token count;
- solver disagreement;
- a low-probability model choice;
- a controller ranking or preference;
- an unrelated world-state revision.

## Prompt contracts

### Proposal payload

The proposal receives:

- goal and world-verified pending/completed checks;
- complete current action menu;
- current observation and inventory;
- inspection ledger;
- recent attempts;
- earned frontier and route graph;
- capacity summary;
- active route intention.

The controller does not author the plan. It supplies the active dependency-track
constraints, evidence and current blocker. The NPC derives and returns a plan
for each track:

```json
{
  "track_id": "need:food",
  "objective": "Recover hunger before travel.",
  "steps": [
    "Open the earned lunch-tin source.",
    "Acquire the bread.",
    "Eat the carried bread."
  ],
  "next_dependency": "Open the lunch tin.",
  "invalidates_when": "Hunger is recovered or the source state is disproven.",
  "evidence_ids": ["lunch-tin", "bread"]
}
```

The controller validates track and evidence IDs, persists accepted NPC plans,
and removes a plan when authoritative post-action reconciliation changes its
track.

### Inspection ledger

Each visible inspected target includes:

```json
{
  "target_id": "green-chest",
  "action": "search",
  "attempts": 3,
  "last_outcome": "NO_CHANGE",
  "state_unchanged": true,
  "retry_condition": "Only after the target's own state changes or a successful action changes its contents."
}
```

The ledger is target-state based. An unrelated inventory or location change
must not reset it. Unlocking, opening, changing contents or another successful
target mutation may reset the relevant entry.

### Reflection payload

The reflection pass receives:

- the complete legal menu;
- proposed letter, action, arguments and reason;
- the exact earned trigger;
- inspection ledger and repeated-target list;
- recent action outcomes;
- active route intention and route frontier.

The instruction must explicitly say:

- do not switch from one inspection verb to another on the same unchanged
  target;
- if the proposal is rejected, select a different advertised action;
- do not claim approval while selecting a different action;
- the final route intention must cite an earned target;
- if no better legal option is justified, keep the proposal and explain why.

The last rule prevents reflection failure from becoming a controller choice.

## Structured contracts

### Proposal

The proposal remains `AgencyChoice`:

```json
{
  "choice": "A",
  "reason": "short earned reason",
  "route_intent": {
    "kind": "explore_frontier",
    "target_id": "earned ID",
    "evidence": "earned fact",
    "reason": "short strategic reason",
    "max_turns": 4
  }
}
```

### Reflection

```json
{
  "selected_action": "A",
  "reported_approved": false,
  "reason": "why this action is preferable",
  "route_intent": {
    "kind": "resolve_observed_prerequisite",
    "target_id": "earned ID",
    "evidence": "earned fact",
    "reason": "short strategic reason",
    "max_turns": 4
  }
}
```

`selected_action` is authoritative. `reported_approved` is retained only for
measurement and contradiction detection.

## Failure handling

Reflection failures are advisory failures:

| Failure | Engine behavior |
|---|---|
| timeout/model unavailable | one bounded retry, then use original proposal |
| invalid JSON/schema | emit validation error, use original proposal |
| unseen route-intent target | emit rejection, use original proposal |
| selected action is still suspicious | attempt the second reflection, then use original proposal |
| contradictory approval flag | derive meaning from selected action and record both |
| route intent/action mismatch in strict mode | accept if target is earned; strategy and immediate action may differ |
| all reflection attempts fail | execute original NPC proposal; never call a solver |

No reflection failure may:

- set the episode to `blocked`;
- mark the action controller-issued;
- reduce the advertised strict menu;
- auto-select a controller action;
- silently disappear from the event log.

## Event and metric schema

Record the following events:

- `agency_reflection_triggered`;
- `agency_reflection`;
- `agency_reflection_skipped`;
- `agency_route_intent_rejected`.

`agency_reflection` must include:

- run, cycle and actor identity;
- trigger reason;
- proposed action and target;
- selected action and target;
- effective approval;
- reported approval;
- whether the target changed;
- whether the final action is still suspicious;
- model-call usage and latency;
- route-intent validation result.

Add aggregate metrics:

- reflection-trigger rate;
- useful reconsideration rate;
- same-target alternative rate;
- repeated-action suppression rate;
- reflection fallback rate;
- reflection-caused episode termination count;
- extra tokens and calls per reflected turn;
- controller-issued actions;
- strict-menu size and action coverage.

`reflection-caused episode termination count` must be zero.

## P0: Freeze the policy contract

### Work

- [ ] Add `reflective_agency` as a distinct decision policy.
- [ ] Keep `strict_agency` reflection-disabled by definition.
- [ ] Move the current `action_reflection` implementation behind the new
  policy rather than using a misleading flag on strict agency.
- [ ] Update API/UI contracts and labels to explain the distinction.
- [ ] Keep a saved-run compatibility path for existing strict runs carrying an
  `action_reflection` field.

### Acceptance checks

- Strict agency presents the full legal menu and makes exactly one primary
  decision call for ordinary turns.
- Reflective agency presents the same menu in proposal and reflection passes.
- No controller action is produced by either policy.

## P1: Stabilize target-state memory

### Work

- [ ] Version inspection state with a target-only fingerprint.
- [ ] Record per-action attempts and last authoritative outcome.
- [ ] Reset an entry only after a successful mutation of that target or its
  contents.
- [ ] Exclude unrelated location, inventory and revision changes.
- [ ] Add compact prompt rendering for repeated targets and exhaustion.
- [ ] Add a direct-need preflight that exposes carried or reachable items with
  an advertised action satisfying an active blocking need.
- [ ] Maintain parallel earned dependency tracks for each active goal/need.
  Each track persists until world evidence completes or disproves it and
  records blocker, evidence, plan, next dependency and invalidation condition.
- [ ] Reconcile every dependency track immediately after the authoritative
  action result, before the next decision request.
- [ ] Create a separate persistent obstacle objective whenever an observed
  entity is jammed; retire it only when the jam is resolved or disproven.
- [ ] Treat discarding a directly useful consumable as a reflection trigger.
- [ ] Track whether each observed key still has a matched locked use and stop
  assisted agency from reacquiring keys whose earned use is complete.

### Acceptance checks

- Searching an unchanged chest ten times produces a single clear unchanged
  ledger row, not a new candidate status each turn.
- Unlocking or opening the chest permits one fresh inspection.
- When carried bread and an advertised `eat` action can satisfy active hunger,
  the next proposal sees a direct need opportunity and dropping the bread is
  flagged for reflection.
- The hunger track and exit track coexist: hunger can temporarily block
  movement without erasing the preserved unlock/open/cross exit plan.
- A jammed cabinet creates an `obstacle:cabinet` track until the world reports
  the cabinet open, broken, or no longer jammed.
- BASIC scenario behavior remains unchanged.

## P2: Implement non-fatal reflective self-review

### Work

- [ ] Add proposal and reflection phases with a maximum of two reflection
  calls.
- [ ] Use explicit selected-action identity as the authoritative review result.
- [ ] Record contradictory `reported_approved` values without rejecting the
  episode.
- [ ] Validate the reflected route intention for earned targets only in strict
  reflective mode.
- [ ] Fall back to the original NPC proposal after timeout, invalid output,
  invalid route intent or two unsuccessful reflections.
- [ ] Emit `agency_reflection_skipped` for every fallback.

### Acceptance checks

- No reflection error can set the episode to `blocked`.
- No reflection fallback calls `_deterministic_decision()`, a solver or a
  controller action.
- A useful reflected alternative executes.
- A failed reflection permits the next turn to proceed.

## P3: Prevent verb switching on unchanged targets

### Work

- [ ] Mark every inspection action on an unchanged target in the reflection
  payload.
- [ ] Require the reviewer to choose another target or a state-changing action.
- [ ] Add target-level, not just action-level, suspicion detection.
- [ ] Detect immediate inventory churn for the same key, tool or objective:
  take-to-drop and drop-to-take without an intervening successful use.
- [ ] Allow a key drop only when it genuinely frees capacity for an active
  blocking-need sequence.
- [ ] Keep the full menu visible even when an option carries a reflection
  warning.

### Acceptance checks

- Reflecting a repeated `search green-chest` cannot replace it with
  `look green-chest` merely to bypass the warning.
- The reviewer may still select `unlock chest-lock` or leave the room.
- A key dropped to make room for food cannot be reacquired before the food is
  taken and used.
- An active need with a known source is included in the persistent plan even
  before movement is currently rejected, so the NPC does not strand itself by
  leaving the source location.
- Once the only observed matching lock is unlocked, assisted agency does not
  put the key back into its shortlist; strict mode still advertises the action.

## P4: Improve strict route commitment without action filtering

### Work

- [ ] Treat strict route intent as strategic commitment, separate from the
  immediate legal action.
- [ ] Validate that the intent target is earned.
- [ ] Do not reject a strict action because it examines a different local
  prerequisite while pursuing the committed route.
- [ ] Preserve bounded intent expiry on discovery, acquisition, delivery,
  no-change result and turn count.

### Acceptance checks

- A strict NPC may pursue an earned chest through a visible key or lock
  action without rewriting or violating the route-intent contract.
- No hidden room or item identifier enters the route-intent record.

## P5: Benchmark strict and reflective agency

Run each policy with at least five fixed seeds and the same local model:

| Policy | Search/loop aids | Reflection calls | Full legal menu |
|---|---|---:|---|
| strict_agency | earned facts only | 0 | yes |
| reflective_agency | earned facts + self-review | 0-2 per suspicious turn | yes |
| agency | existing assisted controls | according to config | filtered shortlist |

Record:

- completion and actions;
- tokens and model calls;
- repeated unchanged target inspections;
- distinct targets inspected during a loop;
- route changes after reflection;
- valid/invalid route intentions;
- reflection fallbacks and terminal failures;
- controller-issued actions;
- active time and prompt-token mean/max.

### Primary acceptance checks

1. No reflection-caused episode termination.
2. Reflective strict Zork reaches at least 20 actions without an unchanged
   `green-chest` search streak longer than two actions.
3. Reflective strict Zork leaves the workshop or selects an alternate target
   after an unchanged chest result.
4. Controller-issued actions remain zero in strict and reflective agency.
5. The strict and reflective proposal menus are identical for the same
   observation.
6. Reflection adds no unseen identifier to the NPC context.
7. BASIC 5/5 regression remains intact.

## P6: Dashboard and replay

### Work

- [ ] Add policy labels for strict and reflective agency.
- [ ] Display reflection-triggered, accepted, changed and skipped outcomes.
- [ ] Add a target-level repeated-inspection timeline.
- [ ] Save raw proposal and reflected choice for deterministic replay.
- [ ] Add side-by-side strict/reflective completion and token comparison.

### Acceptance checks

- A reviewer can distinguish “model chose repetition” from
  “reflection could not resolve repetition.”
- Saved and live metrics use the same event definitions.

## Non-goals

1. Reflection does not infer hidden scenario ground truth.
2. Reflection does not become a deterministic solver or controller fallback.
3. Strict agency does not gain safety vetoes or filtered action availability.
4. Reflection does not promise scenario completion for every model or seed.
5. Reflection does not automatically receive a lower risk or higher priority
   action list selected by the controller.

## Rollout gates

### Gate 1 - engine safety

- Reflection failure cannot stop the episode.
- Tests cover timeout, invalid schema, invalid route intent and suspicious
  reflected alternatives.
- Existing strict-agency actions remain controller-free.

### Gate 2 - repetition quality

- Reflective agency interrupts the unchanged green-chest loop.
- Same-target verb switching is eliminated.
- Alternative target selection is visible in event evidence.

### Gate 3 - benchmark value

- At least 3 of 5 reflective-agency Zork runs outperform their matching
  strict-agency seeds on actions or locations reached.
- No run has a controller-issued action.
- Additional reflection tokens are reported and discussed rather than hidden.
