# Generation 30 - Earned frontier and capacity planning

## Goal

Make an agency-driven NPC sustain useful progress through a multi-room scenario
without receiving a hidden route or a controller-selected next action. The first
target is Zork: an NPC that has collected two relics must recognize the missing
third relic, conserve or release carrying capacity, leave exhausted routes, and
return the complete set to the entry hall.

Generation 30 preserves the Generation 29 decision policies:

- `directed` remains the controller-guided compatibility baseline;
- `agency` adds safety, progress and recovery aids while the NPC chooses;
- `strict_agency` remains law-only and receives earned information, not a
  recommended route, filtered intent, or controller fallback.

## Evidence from the Zork trial

The first three-policy trial established the current ceiling:

| Policy | Result | Actions | Tokens | Controller actions |
|---|---|---:|---:|---:|
| deterministic | blocked at start | 0 | 1,360 | 0 |
| agency | paused at runner guard | 302 | 517,797 | 0 |
| strict agency | paused at runner guard | 302 | 561,288 | 0 |

Agency carried the brass key, sun medallion and moss seal. Strict agency
completed the sun medallion condition and carried the moss seal. Both left the
copper bell and `returned_home` pending, then repeated known travel among the
study, sun chamber, gallery, workshop and cellar routes.

The problem is not action legality. It is missing earned frontier and capacity
state in the form the model needs to choose a new useful action:

1. The model cannot see a compact summary of which goal items are missing,
   where they were last observed, and which locations remain untested.
2. Carrying capacity is visible as inventory and a body limit, but there is no
   explicit reservation/utility summary for required relics, keys, tools and
   disposable objects.
3. Travel result history records movement but does not summarize repeated
   two-edge oscillation and exhausted routes as one durable fact.
4. Known rooms and exits are stored without a compact “frontier score” or
   explicit reason an exit is worth trying.
5. The deterministic solver has no initial Zork decision, so it provides no
   baseline and cannot yet serve as a valid benchmark comparator.

## Non-goals

1. No scenario ground truth may enter an NPC-facing prompt before the NPC has
   earned it.
2. No new world transition, lock rule, item, objective or success condition is
   introduced.
3. Agency and strict agency do not receive a named “next action” selected by
   the controller.
4. Strict agency does not gain safety vetoes, action ranking, futile-action
   filtering or deterministic fallback.
5. No pathfinding shortcut may reveal hidden contents or hidden destinations.
6. This generation does not claim that every model or seed must solve Zork.

## Target architecture

```text
World                         Controller memory                 NPC
observations/results  --->    earned route graph        --->    selects an
                              frontier summaries               advertised action
                              capacity reservations
                              missing-goal frontier
                              exhausted-loop ledger

Authoritative action <--- validation/world rules <--- response
```

The additions are **facts and constraints**, not decisions. In agency mode the
controller may still use neutral tags and bounded safety controls. In strict
agency the same facts are shown in a plain law/state section, with no ranking or
recommendation.

## P0: Define earned navigation and capacity contracts

### Work

- [x] Add a versioned `FrontierSummary` containing:
  - current location;
  - visited locations;
  - each observed exit and its last known destination;
  - `untried`, `traversed`, `exhausted`, `blocked` and `unavailable` state;
  - last traversal result and unchanged revision count;
  - only personally observed route requirements.
- [x] Add an `EarnedItemSummary` containing:
  - carried and last-seen entities;
  - inventory units;
  - whether the entity is a pending objective, observed prerequisite,
    reusable key/tool, disposable item or unknown;
  - the observation/action text that earned each classification.
- [x] Add a `CapacitySummary` containing:
  - body limit, held units and remaining units;
  - carried entries reserved for pending objectives;
  - carried entries with continuing observed use;
  - unclassified/disposable candidates;
  - the observed action that would free capacity.
- [x] Keep every classification provenance-based. “Useful” or “disposable”
  must be derived from observations, known action schemas or prior successful
  use; it must not be inferred from scenario definitions unavailable to the NPC.
- [x] Add strict schemas and focused prompt/provenance tests for each new
  summary.

### Acceptance checks

- No NPC-facing identifier appears unless it is in discoveries, inventory or
  an advertised action.
- A hidden key/copper bell is never listed by location before observation.
- Existing episode saves load with omitted Generation 30 summaries.
- Strict agency and agency receive equivalent facts; only agency may receive
  optional neutral steering tags.

## P1: Detect and summarize exhausted travel

### Work

- [x] Detect repeated two-edge and bounded six-location cycle windows using only earned
  route edges and current observations.
- [x] Compress repeated movement into facts such as:
  - `quiet-study ↔ sun-chamber traversed 12 times; no new entity/result`;
  - `crossed-gallery ↔ iron-stair traversed repeatedly; no pending target seen`.
- [x] Record the changed condition needed to retry an exhausted route:
  new key/tool, newly opened exit, new inventory capacity, changed tide/clock,
  or a newly observed entity.
- [x] Add a bounded route-attempt ledger per edge and per directed cycle.
- [x] Preserve ordinary route observations; do not block travel in strict mode.
- [x] In agency mode, exclude only exact exhausted no-progress travel under the
  existing unchanged-state rule. In strict mode, surface the exhaustion fact and
  leave the action advertised.

### Acceptance checks

- A 12-step study/chamber loop appears as one recent fact rather than twelve
  equivalent menu prompts.
- A route becomes retryable when its observation fingerprint changes.
- Strict agency retains the route option and produces zero controller-issued
  actions while the loop fact is visible.

## P2: Build an earned missing-object frontier

### Work

- [x] Combine `goal_progress.pending`, observed entities, inventory and route
  history into a `MissingGoalFrontier`.
- [x] For every pending objective, record:
  - carried now;
  - last personally observed at a named location;
  - seen but unreachable under current requirements;
  - never personally observed.
- [x] Summarize locations/exits that are unexplored or have not been exhausted.
- [x] Explain route reachability from current earned facts only:
  blocked by capacity, observed key/lock state, grip, skill, body size or
  known clock/tide requirement.
- [x] Ensure “never observed” produces an exploration frontier, not a guessed
  container, room or route.
- [x] Add a missing-goal frontier entry after each decision:
  `copper-bell: never observed; remaining frontier: ...`.

### Acceptance checks

- After two relics are carried, the prompt explicitly distinguishes them from
  the missing copper bell.
- No prompt names the copper bell’s hidden location before discovery.
- The NPC sees that revisiting two exhausted rooms does not expose a new target.

## P3: Make capacity decisions explicit

### Work

- [x] Track inventory reservations for:
  - pending goal items;
  - named key/tool prerequisites with an observed target;
  - consumables needed by an observed blocking need;
  - unclassified carried objects.
- [x] Treat a carried key as reusable while a matching observed lock remains
  locked; otherwise move it to unreserved/disposable.
- [x] Treat Zork relics as reserved while `goal_progress` still lists them as
  pending or returned-home delivery is incomplete.
- [x] Add neutral capacity prompts:
  - current units/limit;
  - what would fit after each possible drop;
  - which advertised actions would consume an item;
  - which carried objects currently have no observed remaining use.
- [x] Keep strict-agency facts non-directive: show the capacity table and
  consequences, but do not choose which object to drop.
- [x] Preserve indestructible-key world semantics introduced before Generation
  30; a key is not a weapon or a damage target.

### Acceptance checks

- Carrying a brass key plus two relics visibly explains the capacity pressure.
- Dropping a reserved relic produces an explicit warning in agency mode.
- Strict agency receives the same capacity truth without a warning veto.
- A no-longer-needed key becomes disposable only after its last observed lock
  use is complete.

## P4: Add a bounded frontier-planning response

### Work

- [x] Permit bounded NPC-declared route intentions, not controller plan
  steps:
  - `explore frontier`;
  - `resolve observed prerequisite`;
  - `acquire known item`;
  - `return to objective location`;
- [x] Keep at most one active intention, cite one earned entity/location, and
  expire on:
  movement success, new discovery, failed action, fingerprint change or
  repeated-cycle detection.
- [x] Do not auto-execute an intention; the NPC still selects an advertised
  action every turn.
- [x] Record the intention, cited evidence, expiry and whether the NPC followed
  it.
- [x] Add a strict-mode variant with identical fields but no controller
  assessment of which intention is best.

### Acceptance checks

- An intention cannot name an unseen room/item.
- New discovery cancels stale route intention.
- A route intention does not become a deterministic action or hidden solver
  brief.
- Zork completed autonomously with world verification in 335 actions and
  902,541 tokens; all three relics were delivered, the NPC returned home, and
  controller-issued actions were zero.

## P5: Repair the deterministic baseline for exploration

### Work

- [ ] Give `_deterministic_decision()` an observation-only initial Zork policy:
  choose a locally advertised untried route or prerequisite using earned
  route/capacity summaries.
- [ ] Reuse the Generation 30 summaries rather than reading hidden Zork
  definition entities.
- [ ] Keep the deterministic baseline as a measurement comparator only.
- [ ] Emit deterministic selection provenance so tests can prove it did not
  inspect hidden scenario content.

### Acceptance checks

- Deterministic Zork produces a legal first action instead of blocking at action
  zero.
- A replay with the same observation and seed produces the same baseline.
- No deterministic helper reads an unobserved entity from `scenario.json`.

## P6: Benchmark and dashboard integration

### Work

- [ ] Add a Zork gate runner for `deterministic`, `agency` and `strict_agency`.
- [ ] Record:
  - actions and tokens;
  - distinct locations and exits traversed;
  - untried-frontier count;
  - repeated-cycle actions;
  - items found, carried and returned;
  - capacity pressure and drops;
  - controller-issued actions;
  - solver agreement;
  - prompt token mean/max.
- [ ] Add the policy comparison to the benchmark dashboard.
- [ ] Preserve the BASIC regressions and the DM-optimized deterministic timings.

## Test matrix

1. Frontier summary contains no unseen identifier.
2. Repeated two-edge travel is summarized once and reset by a changed
   observation.
3. A pending relic carried now appears reserved in capacity state.
4. A no-longer-needed key becomes unreserved only after its observed use is
   complete.
5. Missing copper bell produces an “unobserved” frontier, not a guessed room.
6. Strict agency exposes routes and consequences but receives no
   recommendation, veto, safety overlay or fallback.
7. Agent plan intent cites earned evidence and expires on new discovery.
8. Deterministic Zork makes a legal initial decision without reading hidden
   entities.
9. BASIC action counts do not regress materially and DM narration remains
   optimized.
10. Same seed + recorded shortlist distributions replay the same route choices.

## Rollout gates

### Gate 1 - state summaries

- Zork run prompt remains below 3,000 tokens mean.
- The NPC receives accurate missing-goal, frontier and capacity summaries after
  each observation.
- No ground-truth leak test fails.

### Gate 2 - agency route quality

- At least 3 of 5 agency Zork runs reach the entry hall with all three relics
  within 180 actions.
- Repeated travel after an exhausted loop falls by at least 50% from the
  Generation 29 baseline.
- No controller-issued actions in at least one successful run.

### Gate 3 - strict agency

- At least 1 of 5 strict-agency Zork runs completes within 250 actions.
- Strict runs have zero controller-issued actions, zero safety vetoes and zero
  hidden solver-choice exposure.
- Strict and agency prompts show the same earned state facts; only optional
  steering/safety policy differs.

### Gate 4 - BASIC regression

- All five BASIC scenarios still pass under deterministic, agency and strict
  agency.
- Any action-count regression on BASIC is reported separately from prompt and
  DM improvements.

## Expected artifacts

- `GENERATION-30-DEVELOPMENT-PLAN.md`
- focused frontier/capacity schema tests;
- Zork multi-seed benchmark output;
- updated benchmark dashboard comparison;
- no new scenario content or hidden solution fixture.
