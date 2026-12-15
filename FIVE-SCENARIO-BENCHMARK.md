# Five-scenario local-agent benchmark

**Date:** 13 December 2026  
**Result:** one success, two DM-blocked episodes, and two invalid-decision errors.

## Setup

These are five fresh, sequential episodes using the strategy and local services
from the preceding Locked Room run. Each uses `llm` decision mode and the
existing planner, loop recovery, world validation, and independent Dungeon
Master (DM). No operator puzzle actions were issued.

- Both inference servers used Qwen3-4B-Instruct-2507 Q4_K_M. The NPC alias
  `llama4:8b` is not the underlying model name.
- NPC adapters: `planning-global-f16.gguf` and `decision-lora-f16.gguf`.
  DM adapter: `dm-lora-f16.gguf`. All scales were 1.0; the adapter stacks
  were checked before and after each episode.
- DM cadence was one review per round. Decisions were unseeded.
- The controller used the working-tree code at commit `13572d4`, with
  uncommitted changes. The controller file's SHA-256 was
  `67c9e71d19cf08e935f42950ee6a280887417198689b60cbccc2b864dea3dcfa`.
- An external observation limit of 600 seconds or 80 actions was set per
  episode, checked approximately every five seconds. None reached either
  limit; all five stopped on their own.
- Scenario-specific budgets still applied. The first three used 180 actions,
  240 model calls, 14,400 seconds, and a repetition window of 24. Saltglass
  used 300 actions, 360 calls, 3,600 seconds, and a repetition window of 3;
  Moonwake used 400 actions, 480 calls, 5,400 seconds, and a repetition window
  of 4. Thus the controller settings were not identical in every respect.

The completed Locked Room episode immediately preceding this test is a
reference, not one of the five: **5 actions, 26.899 seconds**, no `NO_CHANGE`
results, world verification achieved, and assessment passed.

## Results

| Scenario | Status | Actions | Elapsed (s) | No change | Rejected | Recovery events | Final-choice overrides | DM requests | World / assessment |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Forgotten Workshop | Succeeded | 22 | 237.011 | 3 | 0 | 4 | 4 | 19 | Achieved / pass |
| The Unknown Room (`two-locked-rooms`) | Blocked | 34 | 313.228 | 12 | 1 | 14 | 8 | 21 | Active / fail |
| The Tired Traveler (`sleepy-room`) | Blocked | 1 | 5.867 | 1 | 0 | 0 | 0 | 1 | Active / fail |
| The Saltglass Passage | Error | 18 | 212.098 | 13 | 0 | 5 | 5 | 13 | Active / fail |
| The Moonwake Treasures | Error | 9 | 55.845 | 5 | 0 | 4 | 4 | 5 | Active / fail |

Across these samples, **1 of 5** completed; 34 of 84 executed actions returned
`NO_CHANGE`. This is a descriptive result for these five episodes, not an
estimate of reliability across scenarios or a controlled comparison with the
previous non-LoRA setup.

`NO_CHANGE` and `REJECTED` are authoritative world action outcomes. An applied
action does not necessarily mean useful progress: repeatedly moving between
rooms can be applied without advancing the goal. Recovery events are not the
same as final-choice overrides: a recovery can nominate the same action the
model chose. The override column counts reconstructable turns where the
model's final choice differed from the action sent to the world.

### Model and DM timing

| Scenario | Decision and repair (s) | DM review and repair (s) | DM verdicts: continue / defeat |
| --- | ---: | ---: | ---: |
| Forgotten Workshop | 56.072 | 161.491 | 17 / 1 |
| The Unknown Room | 65.158 | 221.427 | 16 / 5 |
| The Tired Traveler | 2.063 | 3.014 | 0 / 1 |
| The Saltglass Passage | 60.433 | 135.872 | 12 / 1 |
| The Moonwake Treasures | 24.158 | 23.928 | 2 / 3 |

Timings sum the recorded `model_call_finished` elapsed values for each purpose,
including repairs; they are not a complete exclusive wall-clock breakdown.
The Forgotten Workshop record has 19 DM requests but 18 recorded review
verdicts; it also records a failed review call and a completed repair call.
The header's legacy `model_calls` field is not treated as an independently
verified provider-call count.

## What happened

- **Forgotten Workshop:** the NPC reached the garden, with authoritative
  verification and completion assessment both passing. Four recovery events
  replaced its action choices; one DM defeat verdict did not end the episode.
- **The Unknown Room:** the NPC broke open the first box, obtained a silver
  key, and unlocked the first door. It later repeatedly crossed that door and
  searched already encountered objects. At action 34 the DM blocked the run
  for repeated lack of progress. Five defeat verdicts were recorded overall;
  the final one ended the episode.
- **The Tired Traveler:** after one unsuccessful search, the DM declared
  defeat, claiming no actions were available. The initial observation
  advertised `nap` as available, while movement was blocked by tiredness.
  The run ended before the NPC tried that recovery action; this is evidence
  of a premature defeat judgment, not proof that the rest of the scenario
  would have succeeded.
- **The Saltglass Passage:** 13 of 18 world actions produced `NO_CHANGE`.
  On the next decision, the model emitted the run's goal identifier as an
  action ID. Validation rejected it, and the repair repeated the invalid ID;
  the episode ended in error.
- **The Moonwake Treasures:** after reaching the roof terrace, the model chose
  `go home-stairs` twice, including its repair, although `roof-door` was the
  advertised target and the controller brief named that target. Validation
  rejected both choices and the episode ended in error.

The invalid decisions in the last two episodes were rejected **before** a
world action and therefore do not appear in the `REJECTED` action-outcome
column. Their traces each have an incomplete final decision turn.

## Interpretation and limitations

The configuration solved a differently structured task, but
this sample exposes important generalization and reliability problems:
premature DM defeat, route oscillation, unproductive searches, and failure to
recover after invalid structured decisions. The Locked Room result should not
be generalized to these more varied scenarios.

Each scenario was run once, without a recorded decision seed, on an existing
installation with scenario memory and training history that were not reset or
independently audited. In particular, the fallback decision adapter was
trained on renamed Locked Room variants. There is no matched no-LoRA or
controller-disabled condition here, so neither the adapters' causal effect
nor the model's independent contribution can be inferred. No scenario was
repeated and the two longer quests were not completed.

## Evidence

The machine-readable [summary](data/evaluations/five-scenario-benchmark-2026-12-13/summary.json)
and per-scenario records below include run IDs, verification, timing, outcome
counts, adapter identities, and assessment results. Full event histories are
retained under the corresponding `data/runs/<run_id>` directories. These
local data files are Git-ignored and may contain local paths; preserve or
redact them explicitly before sharing.

- [Forgotten Workshop](data/evaluations/five-scenario-benchmark-2026-12-13/forgotten-workshop.json)
  - `cde5e9d7269245f7841a7375e8911fcb`
- [The Unknown Room](data/evaluations/five-scenario-benchmark-2026-12-13/two-locked-rooms.json)
  - `25fb461e5d9c4498a0ee249d4f88a459`
- [The Tired Traveler](data/evaluations/five-scenario-benchmark-2026-12-13/sleepy-room.json)
  - `d9cb24e793ee4f46bff427e659772f29`
- [The Saltglass Passage](data/evaluations/five-scenario-benchmark-2026-12-13/saltglass-passage.json)
  - `ad2f6914025e42c0897d478f75ffd079`
- [The Moonwake Treasures](data/evaluations/five-scenario-benchmark-2026-12-13/moonwake-treasures.json)
  - `cbaba239de674c239d52a808fc0467e5`

## Follow-up: shared recovery fixes

Later on 13 December, the controller was updated without changing model
weights or weakening world action validation:

- Required recovery arguments are constructed for blocking needs, including
  the advertised minimum nap duration. Recovery can override an unrelated
  search, and a valid nap prevents an unsupported DM defeat.
- Single-actor exit planning inspects an observed closed door when an
  appropriate key has already been observed. It can retrieve that key along
  observed routes and drop an unrelated carried item to free capacity.
- After the model's repair fails, a validated current brief or recovery step
  can be dispatched instead. The invalid decisions and replacement remain
  explicitly logged. No replacement means the error is retained.
- The newly opened-exit and bounded navigation safeguards also cover
  `entity_prepared` objectives, such as Saltglass's skiff preparation.

The final controller SHA-256 was
`f14e534342fd4802ed1de9f142da0f897887b9f5694e6331fe4d24562b1d9bf4`.
The same local NPC and DM adapters were used in this six-episode rerun.

| Scenario | Original result | Final-code result | Actions | Elapsed (s) | No change |
| --- | --- | --- | ---: | ---: | ---: |
| Locked Room (reference) | Succeeded | Succeeded | 6 | 35.520 | 0 |
| Forgotten Workshop | Succeeded | Succeeded | 18 | 133.781 | 3 |
| The Unknown Room | Blocked | Succeeded | 27 | 267.530 | 9 |
| The Tired Traveler | Blocked | Succeeded | 2 | 4.666 | 0 |
| The Saltglass Passage | Invalid-decision error | Paused for navigation stagnation | 15 | 168.545 | 3 |
| The Moonwake Treasures | Invalid-decision error | DM-blocked | 21 | 157.862 | 11 |

All four successful episodes had world verification achieved and completion
assessment passed. Saltglass was saved as a resumable checkpoint,
`f818aecc4df54524a52be78e3120333a`. Its repeated jammed-float opening attempts
and backtracking still need a crafting-prerequisite policy. Moonwake ended
with another unsupported-sounding DM finding about the treasures' location;
the world had not verified completion. Neither longer quest is now a success.

There were no invalid-decision validation events in those two final live
runs, so they did **not** exercise the new repair fallback. Focused tests did
reproduce the original failure forms at the relevant world states: the goal
identifier used as an action ID after entering Saltglass's lower room, and
`home-stairs` selected from Moonwake's roof terrace. Both repeated invalid
repairs recovered through a validated current step without terminating the
episode.

An [intermediate iteration](data/evaluations/recovery-fix-validation-2026-12-13/summary.json)
is also preserved: Locked Room, Workshop, Unknown Room, and Tired Traveler
succeeded, while Saltglass stalled after 14 actions. That exposed the missing
preparation-goal coverage; Moonwake was not run in that interrupted batch.
The [final six-episode summary](data/evaluations/recovery-fix-final-validation-2026-12-13/summary.json)
preserves every final result, including the two unsuccessful longer quests.

These are still single, unseeded samples with accumulated scenario memory.
They demonstrate recovery of two previous failures and preservation of two
previous successes, not a complete repair of all scenarios or an isolated
LoRA improvement. Focused regression tests also cover prior treasure recovery,
newly opened bridges, and immediate stopping on irreversible world failure.

### Hollow Hill preservation check

The same final controller also completed Hollow Hill in **52 actions and
657.267 seconds**, with eight `NO_CHANGE` and one rejected world action. All
four authoritative goal checks were true and the completion assessment
passed. The NPC used its existing Hollow Hill-specific adapter alongside the
global planning adapter; the DM adapter was unchanged.

This was not an uninterrupted autonomous run: the NPC model timed out after
30 actions. A checkpoint was saved, service health was checked, and the same
episode was resumed through a control command. No operator puzzle action
was supplied. Both the [paused result](data/evaluations/recovery-fix-zork-regression-2026-12-13/zork.json)
and the [resumed final result](data/evaluations/recovery-fix-zork-regression-2026-12-13/zork-resumed.json)
are preserved for run `fbb66e76c7fc46c68765ca3afc1c9c09`.

The final focused controller/DM regression selection passed **33 tests**;
compilation and `git diff --check` passed. Broader exploratory selections were
not entirely green: existing tests tied to the installation's default scenario
and legacy controller-action expectations failed. No full-suite pass or
universal scenario compatibility is claimed.

### Follow-up: larger planning models

The [9B/27B model trial](LARGER-MODEL-SCENARIO-TRIAL.md) compares fresh
4B-plus-LoRA controls against Qwen3.5-9B and Qwen3.8-27B on Saltglass and
Moonwake with frozen starting memory and the same controller/DM. Both larger
profiles crafted Saltglass's mallet, and 9B also crafted Moonwake's lantern,
but none completed either quest within the tested budget. The report
separates time-limit pauses from errors and documents the substantial
latency cost. Production model selection was not changed.
