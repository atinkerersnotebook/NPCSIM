# NPCSIM engine scenario test standard

This document defines the standard scenario progression for validating the
NPCSIM engine without running every scenario variation. It is the default
engine regression set unless a change is explicitly limited to one of the
deferred specialist modes.

The run order, grade, and gate are intentionally aligned. Grades measure engine
and coordination complexity, not how clever a solution is. Within a tier, a
larger number is more complex. A scenario's **Builds on** column identifies
the earlier results to check first when it fails.

## Standard test gates

| Gate | Scenarios | Entry condition |
| --- | ---: | --- |
| BASIC | 1-5 | Automated tests pass. |
| INTERMEDIATE | 6-7 | Every BASIC scenario passes. |
| DIFFICULT | 8-13 | Every INTERMEDIATE scenario passes. |
| ADVANCED | 14-18 | Every DIFFICULT scenario passes. |

## Progression at a glance

| Gate | # | Scenario | Grade | Builds on |
| --- | ---: | --- | --- | --- |
| **BASIC** | 1 | `escape-room` | `BASIC-1` | none |
|  | 2 | `sleepy-room` | `BASIC-2` | 1 |
|  | 3 | `forgotten-workshop` | `BASIC-3` | 2 |
|  | 4 | `rock-paper-scissors` | `BASIC-4` | none |
|  | 5 | `tic-tac-toe` | `BASIC-5` | 4 |
| **INTERMEDIATE** | 6 | `zork` | `INTERMEDIATE-1` | 1 |
|  | 7 | `saltglass-passage` | `INTERMEDIATE-2` | 6 |
| **DIFFICULT** | 8 | `ravenhall-mystery` | `DIFFICULT-1` | 5, 6 |
|  | 9 | `divided-temple` | `DIFFICULT-2` | 5, 6 |
|  | 10 | `storm-signal` | `DIFFICULT-3` | 9 |
|  | 11 | `moonwake-treasures` | `DIFFICULT-4` | 6, 7 |
|  | 12 | `glassworks-relay` | `DIFFICULT-5` | 3, 7, 11 |
|  | 13 | `millhaven` | `DIFFICULT-6` | 1, 6 |
| **ADVANCED** | 14 | `millhaven-snapshot-i` | `ADVANCED-1` | 11, 13 |
|  | 15 | `millhaven-warehouse-teamwork` | `ADVANCED-2` | 14 |
|  | 16 | `grand-theft-millhaven` | `ADVANCED-3` | 12, 13 |
|  | 17 | `halls-of-odin` | `ADVANCED-4` | 12 |
|  | 18 | `millhaven-generation-17` | `ADVANCED-5` | 13, 14, 17 |

Run the complete automated Python suite before beginning an engine scenario
progression:

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

Automated tests are required but do not replace the scenario progression. The
scenario runs exercise model decisions, controller/world integration, the
frozen scenario, authoritative completion evaluation, assessment, and
persistence together.

With the backend running, the CLI can start and observe each representative:

```powershell
.\.venv\Scripts\python.exe -m npc_sim.cli start --scenario escape-room
.\.venv\Scripts\python.exe -m npc_sim.cli run
.\.venv\Scripts\python.exe -m npc_sim.cli status
.\.venv\Scripts\python.exe -m npc_sim.cli assess
```

Repeat with the scenario IDs in the progression. Use the UI when a run needs
interactive player control, an explicit budget extension, or a save/reopen
operation.

## Gate details

### Gate: BASIC

#### Phase - Single-actor world operations

| # | Scenario | New behavior |
| ---: | --- | --- |
| 1 | `escape-room` | Movement, observation, inventory, locks, keys, containers, breakage, alternate routes, and `actor_outside_start_location`. |
| 2 | `sleepy-room` | Sleep need, rest/recovery, and actions blocked by exhaustion. |
| 3 | `forgotten-workshop` | Food need, consumables, recovery, and `actor_at_exit_location`. |

#### Phase - Isolated game and turn semantics

| # | Scenario | New behavior |
| ---: | --- | --- |
| 4 | `rock-paper-scissors` | Two actors, private simultaneous commitments, reveal timing, repeated rounds, and match completion. |
| 5 | `tic-tac-toe` | Two actors, alternating turns, visible shared state, legal move filtering, and win/draw evaluation. |

### Gate: INTERMEDIATE

#### Phase - Exploration and preparation

| # | Scenario | New behavior |
| ---: | --- | --- |
| 6 | `zork` | Larger traversal graph, hidden routes, mechanisms, exploration memory, multiple treasures, and required intact entities. |
| 7 | `saltglass-passage` | A larger pirate-island map combined with distributed clues, nine preparation recipes, exploration, and construction of a seaworthy final entity. |

### Gate: DIFFICULT

#### Phase - Evidence and deduction

| # | Scenario | New behavior |
| ---: | --- | --- |
| 8 | `ravenhall-mystery` | Interviews, evidence, private knowledge, accusation, and mystery-goal verification. This is the clue/deduction scenario; `halls-of-odin` is not. |

#### Phase - Voyage

| # | Scenario | New behavior |
| ---: | --- | --- |
| 11 | `moonwake-treasures` | Provisioning, treasure retrieval, and a staged voyage and return. |

#### Phase - Cooperative actors

| # | Scenario | New behavior |
| ---: | --- | --- |
| 9 | `divided-temple` | Two actors with complementary capabilities, shared dependencies, and item or progress handoffs. |
| 10 | `storm-signal` | Three actors beginning separately, parallel work, rendezvous, information sharing, and multi-stage assembly. |

#### Phase - Irreversible precision assembly

| # | Scenario | New behavior |
| ---: | --- | --- |
| 12 | `glassworks-relay` | Recipes, assembly dependencies, preparation state, failure outputs, required intact entities, hidden assignment disclosure, exact irreversible ordering, and terminal task failure. |

#### Phase - Legacy village

| # | Scenario | New behavior |
| ---: | --- | --- |
| 13 | `millhaven` | One implicit actor interacting with world-managed, non-playable villager entities, shared stocks, ownership, specialists, and deliveries. This is the final DIFFICULT scenario and bridge into ADVANCED village operation. |

### Gate: ADVANCED

#### Phase - Bounded village operations

| # | Scenario | New behavior |
| ---: | --- | --- |
| 14 | `millhaven-snapshot-i` | Twelve AI actors, stationary residents, a deadline, required orders/plans, and service preparation. |
| 15 | `millhaven-warehouse-teamwork` | Stock rules, warehouse tasks, shared cart capacity, task amendments, a bounded active team, and instant communication. |
| 16 | `grand-theft-millhaven` | Village investigation, interviews, evidence, conclusion checking, one mobile investigator, and eleven stationary residents. |

#### Phase - Autonomous and persistent systems

| # | Scenario | New behavior |
| ---: | --- | --- |
| 17 | `halls-of-odin` | Fifteen persistent independent actors, relationships, travel, trade, promises, alternative quest routes, ordered relic recovery, and continued simulation after primary quest completion. |
| 18 | `millhaven-generation-17` | Full autonomous village operation across simulated days: schedules, needs, work, economy, communication, maintenance, research, mining, livestock, events, midnight carryover, and persistence without resetting state. This is the final graded scenario. |

For village-specific release criteria, also apply
[MILLHAVEN-TEST-CRITERIA.md](MILLHAVEN-TEST-CRITERIA.md). This standard selects
which village variants to run; the Millhaven document defines the deeper
scenario evidence and invariants.

## Cross-cutting overlays

Overlays do not receive separate grades or change the main run order. Apply them
only after their base scenario passes.

| Overlay | Apply at | Procedure | Evidence |
| --- | --- | --- | --- |
| Save/reopen | 5, 13, 18 | Save a safe active checkpoint, load it as a separate episode, resume it, and verify unchanged actor, inventory, clock, goal, and subsystem state. | Original and loaded run histories, frozen scenarios, and pre/post state reconciliation. |
| Typed execution | 18 | Run the equivalent `millhaven-generation-23` scenario, whose village day policy enables `typed_execution`. | The normal #18 result plus deterministic typed-plan and execution evidence from Generation 23. |

For #18, continue the same world through at least one midnight and, for release
validation, use the multi-day evidence requirements in
[MILLHAVEN-TEST-CRITERIA.md](MILLHAVEN-TEST-CRITERIA.md). A fresh Day 1 is not a
multi-day result and a reset between days invalidates the continuity claim.

The current typed-execution implementation is village-specific. It is not a
valid overlay for #5 or #8. Add those non-village typed-execution checks only
after the engine supports typed plans outside `VillageDayPolicy`.

## Scenario run requirements

For every required scenario:

1. Start a fresh episode from the checked-in scenario definition.
2. Use the scenario's default cast and skill policy unless the issue under test
   requires a documented override.
3. Record the commit, model and provider configuration, decision seed when
   available, changed local files, and any budget or run-mode override.
4. Preserve the run directory, frozen scenario, event history, and final
   summary as evidence.
5. Use the authoritative world evaluator rather than narrative success, a plan,
   an action claim, or a Dungeon Master verdict alone.
6. For saves and continuations, reopen the same frozen scenario and verify that
   goal, actor, inventory, clock, and relevant subsystem state remain consistent.
7. Do not replace a required representative with a content variant unless the
   repository change is known to affect only that variant. A normal passing
   representative does not waive a scenario-specific regression test when the
   changed subsystem is enabled only in another variation.

## Pass criteria

A scenario passes the standard when all applicable conditions hold:

- The world starts without a scenario-validation or initialization error.
- Actors receive legal observations and only their authorized actor-local state.
- The expected action, turn, inventory, needs, and subsystem transitions are
  accepted or rejected for the correct reason.
- Rejected, blocked, `NO_CHANGE`, recovery, save/reopen, and malformed-decision
  paths do not corrupt the world or actor state.
- The authoritative goal evaluator reports the achieved state for the
  scenario's frozen configuration.
- The completed assessment reports `verdict=pass`. A scenario that terminates
  reports `successful=true`; a continuing village or persistent quest passes
  this point when the authoritative goal is achieved and its assessment is
  passing without being forced into an inappropriate terminal outcome.
- Village scenarios additionally satisfy the relevant completion checks in
  [MILLHAVEN-TEST-CRITERIA.md](MILLHAVEN-TEST-CRITERIA.md). A daily village
  continuing toward midnight is not a failure solely because it did not stop
  at the moment its goal became achieved.
- No unexplained crash, server failure, lost state, duplicate settlement,
  teleportation, unauthorized information disclosure, or unbounded no-progress
  loop occurs.

A model making an ineffective decision is not by itself proof of an engine
defect. Classify the failure before changing the engine:

- **Engine failure:** an invalid legal transition, incorrect evaluator result,
  corrupt or inconsistent state, unauthorized observation, crash, or
  save/reopen break.
- **Controller failure:** incorrect turn selection, broken recovery, invalid
  prompt/action adaptation, or failure to apply a valid decision.
- **Assessment failure:** the authoritative world passed but completion review
  disagrees with the frozen evidence.
- **Model/agent failure:** the model repeatedly chooses poor, unavailable, or
  invalid actions while world and controller behavior is correct.

## Deferred scenarios

These are specialist engine modes and are intentionally outside the standard
18-scenario progression:

| Scenario | Add it back when testing |
| --- | --- |
| `bread-bakery` | Timed production, shared ovens/mixers, batches, and bakery state. |
| `bbq-pitmaster` | Continuous process control and temperature regulation. |
| `erp-invoice-exception` | Virtual terminal workflows, business-record validation, and audit controls. |

## Maintaining this standard

Update this document when a scenario adds a genuinely new engine branch,
control model, goal evaluator, actor relationship, persistence mode, or
subsystem. Do not add another test merely for new content if an existing
representative exercises the same mechanics. When a representative becomes
obsolete, replace it with the closest scenario that covers the same branches
and document the reason in the same change.
