# Sprint-Ready Task Board

Status date: 2026-12-21
Source backlog: ENGINE-BACKLOG.md
Planning source: HOLLOW-HILL-DEVELOPMENT-PLAN.md

## Scope snapshot

Open backlog items mapped in this board: 77

Epic counts included:

| Epic | Open items |
|---|---:|
| Hollow Hill epistemic integrity and decision provenance | 9 |
| Hollow Hill acceptance checks | 6 |
| NPC attributes and skill-gated decisions | 8 |
| NPC attributes acceptance checks | 3 |
| Incremental adventure story building | 4 |
| Animated town map and personalized walking NPCs | 6 |
| Demand-driven supplier orders: next-day negotiation | 4 |
| Travelling merchants: local offers vs optional research | 4 |
| Nella merchant downtime | 5 |
| Generation 8 reliability release gates | 22 |
| Resilient Village storage and fixtures | 4 |
| Millhaven generations and village memory | 2 |

## Owner lanes

| Lane | Responsibility |
|---|---|
| World | NPCWORLD world state, legality, challenge transitions, rejection codes |
| Agent | NPCAGENT memory, planning, repeat control, objective learning |
| Supervisor | NPCSUPERVISOR translation, review chain, selector attribution |
| Monitor/UI | NPCSIM-2 diagnostics, rendering consistency, observability |
| Core/App | NPCSIM persistence, projections, API migration, benchmark orchestration |
| QA/Bench | paired-seed runs, replay fixtures, release evidence |

## Effort scale

| Label | Meaning |
|---|---|
| S | 1 to 2 dev-days |
| M | 3 to 5 dev-days |
| L | 1 to 2 dev-weeks |
| XL | multi-sprint |

## Dependency keys

| Key | Depends on |
|---|---|
| D0 | none |
| D1 | fixture and checkpoint harness |
| D2 | HH-01 and HH-02 complete |
| D3 | HH-03 and HH-04 complete |
| D4 | HH-05 and HH-06 complete |
| D5 | HH-07 and HH-08 complete |
| D6 | capability schema and migration complete |

## Sprint sequence and task board

| Order | Sprint | Task bundle | Source mapping | Priority | Owner lane | Effort | Dependency | Exit gate |
|---:|---|---|---|---|---|---|---|---|
| 1 | Sprint 0 | Freeze Hollow Hill fixtures, extend checkpoint harness, wire T01 to T06 scaffolds | Hollow Hill plan phase 0 | P0 | QA/Bench + Core/App | M | D0 | reproducible turn-targeted replay |
| 2 | Sprint 1 | HH-01 episode-memory reset and restore correctness | Hollow Hill item 1 | P0 | Agent + Supervisor | L | D1 | T01 pass |
| 3 | Sprint 1 | HH-02 ledger-based objective learning and earned objective state | Hollow Hill item 2 | P0 | Agent + World + Supervisor | L | D1 | T02 pass |
| 4 | Sprint 1 | HH-04 atomic puzzle transitions and idempotent retry behavior | Hollow Hill item 4 | P0 | World | M | D1 | T04 pass |
| 5 | Sprint 2 | HH-03 legal transit and repeat guardrails from applied outcomes | Hollow Hill item 3 | P0 | Agent + Supervisor | L | D2 | T03 partial pass |
| 6 | Sprint 2 | HH-05 room-work model and canonical visit history | Hollow Hill item 5 | P1 | Agent | M | D3 | room-state consistency checks |
| 7 | Sprint 2 | HH-06 single-revision observation and menu consistency | Hollow Hill item 6 | P1 | World + Monitor/UI | M | D3 | T05 pass |
| 8 | Sprint 3 | HH-07 decision provenance chain per turn | Hollow Hill item 7 | P1 | Supervisor + Core/App | L | D4 | T06 partial pass |
| 9 | Sprint 3 | HH-08 rejection feedback reason codes and non-mutation guarantee | Hollow Hill item 8 | P2 | World + Supervisor | M | D4 | T06 pass |
| 10 | Sprint 3 | Hollow Hill controlled comparison and release evidence report | Hollow Hill item 9 and acceptance set | P1 | QA/Bench + Core/App | M | D5 | assisted vs independent comparison report |
| 11 | Sprint 4 | Capability schema, defaults, bounds, and migration for legacy scenarios | NPC attributes item 1 | P1 | Core/App + World | L | D1 | migration tests pass |
| 12 | Sprint 4 | Author capability data per NPC with permanent and temporary modifiers | NPC attributes item 2 | P1 | World + Core/App | M | D6 | scenario authoring path validated |
| 13 | Sprint 4 | Supervisor uses capability facts in ranking/explanations without action fabrication | NPC attributes item 3 | P1 | Supervisor | M | D6 | translation/ranking tests pass |
| 14 | Sprint 5 | Optional skill or attribute requirements for world actions/challenges | NPC attributes item 4 | P1 | World | L | D6 | deterministic capability checks pass |
| 15 | Sprint 5 | Capability-aware rejection and challenge feedback reason codes | NPC attributes item 5 | P1 | World + Supervisor | M | D6 | feedback reason coverage complete |
| 16 | Sprint 5 | Reflection and assisted rationale uses capabilities without hidden-state leaks | NPC attributes item 6 | P2 | Agent + Supervisor | M | D6 | privacy and leakage tests pass |
| 17 | Sprint 5 | Capability focused tests and replay determinism, plus benchmark dimensions | NPC attributes items 7 to 8 | P1 | QA/Bench | M | D6 | archetype comparison report |
| 18 | Sprint 6 | Capability acceptance gates (all 3) | NPC attributes acceptance checks | P1 | QA/Bench | S | D6 | all capability acceptance checks pass |
| 19 | Sprint 6 | Incremental adventure story projection implementation and persistence | Story building section (4 items) | P1 | Core/App + Monitor/UI | XL | D1 | long-run story latency and parity checks |
| 20 | Sprint 7 | Animated map first wave for Millhaven opt-in | Animated map section (6 items) | P2 | Monitor/UI + Core/App | XL | D1 | static or animated parity and accessibility checks |
| 21 | Sprint 8 | Next-day supply negotiation behavior and validation | Next-day negotiation section (4 items) | P1 | Agent + World + QA/Bench | L | D1 | negotiation acceptance checks pass |
| 22 | Sprint 9 | Merchant local-offer evaluation and bounded settlement tests | Travelling merchants section (4 items) | P2 | Agent + World | M | D1 | offer-vs-research regressions pass |
| 23 | Sprint 9 | Nella downtime fulfillment, brokerage constraints, and store fallback | Nella downtime section (5 items) | P2 | Agent | M | D1 | multi-day downtime scenario pass |
| 24 | Sprint 10 | Generation 8 reliability release gates complete | Generation 8 section (22 items) | P0 | All lanes + QA/Bench | XL | D1 | seven-day reliability evidence complete |
| 25 | Sprint 11 | Resilient Village storage and fixture rollout | Resilient Village section (4 items) | P1 | World + Agent + QA/Bench | L | D1 | reproducible multi-day no-reset run |
| 26 | Sprint 12 | Millhaven generation and memory expansion decisions | Millhaven memory section (2 items) | P2 | Core/App + World | L | D1 | generation design decision record complete |

## Suggested milestone gates

| Milestone | Required completion |
|---|---|
| M1 Hollow Hill P0 complete | Sprint 0 to Sprint 2 items 1 to 5 |
| M2 Hollow Hill release-candidate | Sprint 3 items 8 to 10 |
| M3 Capability baseline | Sprint 4 and Sprint 5 items 11 to 17 |
| M4 Story and map foundations | Sprint 6 and Sprint 7 items 19 to 20 |
| M5 Reliability program close | Sprint 8 to Sprint 12 items 21 to 26 |

## Execution notes

- Preserve deterministic replay fixtures for every sprint that changes world-state semantics.
- Keep acceptance-test IDs stable so dashboards can compare results across branches.
- Block promotion on state-integrity mismatches and hidden-fact leakage.
- Treat token-metric gaps as null in reports, never zero.
