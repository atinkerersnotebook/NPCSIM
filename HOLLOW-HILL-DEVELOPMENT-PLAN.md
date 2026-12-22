# Hollow Hill Development Plan

Status: proposed
Owner: engine and agent maintainers across NPCWORLD, NPCAGENT, NPCSUPERVISOR, NPCSIM-2
Primary spec: Hollow-Hill-Spec.md (21 Dec 2026)

## Goal

Implement HH-01 through HH-08 so Hollow Hill behavior is explainable and stable:

- world truth remains authoritative;
- Ada only acts on earned knowledge;
- action selection and any rewrite are fully attributable;
- legal movement and puzzle progression remain physically consistent.

## Scope and guardrails

In scope:

- memory and objective-learning correctness;
- repeat/travel handling from applied outcomes;
- atomic puzzle state transitions;
- consistent observations and menu labels;
- per-turn decision provenance chain;
- rejection reason quality;
- deterministic and paired-seed verification.

Out of scope:

- changes to Hollow Hill map topology;
- puzzle mechanics, item costs, carrying capacity, or physical win rule;
- hidden policy shortcuts that select actions on Ada's behalf.

## Implementation order

## Phase 0: baseline fixtures and checkpoints

Purpose: lock reproducible evidence before behavior edits.

- Freeze canonical run fixtures from episode-0002 and scenario snapshots.
- Keep and extend fast checkpoint smoke tests.
- Add acceptance-test harness placeholders for T01-T06.

Exit criteria:

- checkpoint smoke suites run in under one second per repo;
- fixture replay can target specific decision turns.

## Phase 1 (P0): memory and objective correctness

### HH-01 episode-memory reset and restore

- Initialize location, inventory, visited rooms, and route history from the
  active world start snapshot.
- Scope mutable facts by run/scenario/episode/branch/actor.
- On fresh reset, clear scenario-specific facts (routes, known items, pending
  goals, repeat counters, local plans).
- On resume, restore matching checkpoint and replay subsequent applied events
  exactly once.

Primary repos:

- NPCAGENT: runtime memory lifecycle and route history state.
- NPCSUPERVISOR/NPCSIM-2: reset and resume orchestration checks.

### HH-02 ledger-based objective learning

- Mark visitor ledger as an instruction source.
- Keep objective unknown until successful `look_at(visitor_ledger)`.
- Persist structured learned objective with source item and event reference.
- Track relic status transitions from observed results only: outstanding,
  carried, deposited.
- Keep world completion independent from learned-objective narration.

Primary repos:

- NPCWORLD: instruction-source metadata and event payload quality.
- NPCAGENT: learned objective state and transitions.
- NPCSUPERVISOR: do not inject unread ledger details.

### HH-03 legal transit and repeat policy based on applied outcomes

- Count only applied actions as travel or progress.
- Do not treat replaced/rejected proposals as executed movement.
- Allow legal transit through known junctions when it serves reachable goals.
- Trigger repeat flags from equivalent interaction state only.
- Clear flags when relevant evidence changes.

Primary repos:

- NPCAGENT: repeat and route-intent logic.
- NPCSUPERVISOR: reflection boundary behavior in assisted mode.

### HH-04 atomic puzzle transitions

- Apply challenge state effects in one revision:
  item transfer + mechanism state + linked-open state + challenge record.
- Failed prerequisite checks leave all linked state unchanged.
- Retried command IDs are idempotent and do not double-consume items.

Primary repos:

- NPCWORLD: challenge execution and transition atomicity.

Phase 1 exit criteria:

- T01, T02, and T04 pass.

## Phase 2 (P1): room work history and observability quality

### HH-05 room-work model

- Track per room: observed exits, finished interactions, blockers, and
  unexplored options.
- Derive visited flags from one canonical trip record.
- Prefer reachable untried exits when no higher-priority known work exists.

### HH-06 observation and menu consistency

- Render descriptions and action menu from one world revision and actor-visible
  scope.
- Normalize target identifiers for `args.target` and `args.door` before
  rendering labels.
- Suppress malformed entries and emit diagnostics; never guess missing targets.

Primary repos:

- NPCWORLD: observation/menu generation.
- NPCSIM-2: rendering and diagnostics visibility.
- NPCAGENT: planner consumption of room-state facts.

Phase 2 exit criteria:

- T03 and T05 pass.

## Phase 3 (P1/P2): decision provenance and rejection feedback

### HH-07 reconstructible decision chain

- Record for each decision: identity, input snapshot, original proposal,
  review steps, final selector, and world result.
- Preserve contradictory review metadata but use selected action identity as
  executable truth.
- Ensure one execution accounting path when supervisor and world records are
  reconciled.

### HH-08 factual rejection feedback

- Return reason code (for example `NOT_ADJACENT`), current location, and visible
  legal exits for rejected moves.
- Ensure rejection does not mutate location, clock, inventory, or revision.

Primary repos:

- NPCSUPERVISOR: review and translation records.
- NPCWORLD: rejection codes and no-mutation guarantees.
- NPCSIM-2: operator-facing diagnostics panels.

Phase 3 exit criteria:

- T06 passes.

## Phase 4: controlled comparison and release gate

Run paired assisted vs independent seeds with fixed model and runtime settings.

Minimum report set:

- completion and ledger-read completion rates;
- median decisions and moves for completed runs;
- rejected proposals, changed actions, failed reviews;
- model calls and token usage per arm (missing metrics remain null).

Release blockers:

- state-integrity mismatch;
- hidden fact leakage;
- unexplained proposal-to-execution discrepancies.

## Test matrix

- T01: scenario switch/restart/resume memory isolation.
- T02: ledger read, skip, reread, and deposit-state transitions.
- T03: legal transit and repeat-loop thresholds with evidence-based reset.
- T04: puzzle prerequisites, single-consume success, idempotent retry.
- T05: observation/menu consistency and rejected-move wording equivalence.
- T06: decision chain reconciliation across proposal/review/execution.

## Current accelerators already in place

- NPCAGENT checkpoint smoke suite for Hollow Hill decision gates.
- NPCWORLD checkpoint smoke suite for gate legality and world result codes.
- Exportable completed-run execution log for fixture derivation.

## Rollout strategy

1. Land P0 changes behind focused tests first.
2. Enable richer diagnostics in staging while keeping behavior stable.
3. Run paired-seed comparison.
4. Promote to default only after all T01-T06 checks and comparison report pass.
