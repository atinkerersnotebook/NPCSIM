# Adventure Generation 2 update plan

## Goal and scope

Make autonomous adventures more efficient, observable, and generalizable without
relying on a hardcoded solution. This is Generation 2 of the adventure-agent
improvements, not a renumbering of the existing Millhaven generations.

The world remains authoritative for actions and success. NPC decisions use only
their own observations, memory, and advertised actions. Preserve independent NPC
and DM services, adapter scoping, existing scenarios, saves, and safety guards.
Do not retrain or promote a LoRA until the evaluation gates below justify it.

## Baseline and verified findings

Reference: [the final Generation 1 run](./data/evaluations/planning-lora/quest-recovery/autonomous-a1d10db4caac44e1ad6116df431addf5.json).
It succeeded in 67 actions, 667.392 seconds, with all three relics returned and
the NPC home; completion assessment passed. There were no operator puzzle
actions. The run is one sample and does not establish a success rate.

- There are 67 decision events, 33 `loop_recovery` events, 42 model choices of
  `look`, and 21 world `NO_CHANGE` results. A recovery event can represent
  normalization or a prerequisite override, not necessarily a repeated-action
  loop; compute turn-level replacement rates separately from event counts.
- At cycles 52-54 the brief proposed `go hall-arch`, but recovery searched the
  ledger, lantern and delivered medallion. The current recovery explicitly
  excludes `go` briefs. At cycles 58-60 the brief and recovery favored
  inspections/searches before crossing the newly opened bridge.
- The DM returned 13 defeats in 34 reviews; all 13 were deferred by engine
  safeguards. At cycle 45 it claimed no key was available after the chest was
  unlocked; at cycle 63 it noted the bell was not home without recognizing that
  the NPC was carrying it. These are misleading defeat reasons, not evidence
  that every other review was correct.
- The DM's latest-observation context **already includes inventory**: both the
  brass key at cycle 45 and the carried bell at cycle 63 are present. Prompt
  salience, stale evidence, and model reasoning need investigation; simply
  adding inventory again is not established as a fix.
- The run counter of 134 includes 67 NPC decision calls and 67 DM adjudication
  description calls. The 34 DM progress-review calls are counted separately;
  completion assessment is also separate. These are not 67 missing decision
  calls or evidence of duplicate inference. Review responses report 361,842
  tokens; reported latency and wall time require phase-level instrumentation.
- `llama4:8b` is a serving alias, not the identity of the loaded Qwen3-4B
  GGUF. Record both. The scenario-specific adapter has seen related Hollow Hill
  training examples; success does not prove generalization or that the adapter
  memorized the complete solution. Earlier isolated comparisons showed no
  held-out scoped exact-action improvement.

The assertion that the model made *no* useful independent decisions and the
estimated 30-action optimum are hypotheses, not established metrics. The
model's raw choice, the brief, the final action and the result must be joined
per turn and independently labeled before drawing that conclusion.

## P0: Establish reproducible measurement

1. Build an offline analyzer for existing event logs and a versioned per-turn
   trace: observation revision, brief, raw model choice, every replacement and
   reason, dispatched action, result, progress, and objective changes. Join by
   run, actor, cycle and request/lease IDs; tolerate retries, multiple overrides,
   missing events and multi-actor rounds. Do not equate `APPLIED` with useful
   progress. Record unknown where the evidence is insufficient.
2. Separately report raw-choice/brief agreement, unique overridden turns,
   no-change/rejected actions, novel observed progress, discoveries, completed
   prerequisites, deliveries, pauses and success. Sample and manually label
   independent model decisions using a frozen rubric and disagreement review.
3. Freeze the existing run and its exact configuration as a historical
   reference, not a deterministic baseline to replay live. Capture model and
   adapter identities, prompt format, seeds, budgets and revision for new runs.

**Acceptance:** the analyzer reconciles all 67 dispatched actions and 21
`NO_CHANGE` results in the reference run, 67 decisions and 33 recovery
events, without counting multiple replacements as multiple turns. It identifies
partial/missing trace data rather than guessing. Tests include retries,
multiple actors and missing/duplicate events.

### Frozen preliminary labeling rubric (v1)

- **Useful:** the chosen action itself is supported by observed evidence and
  produces a new discovery, completed prerequisite, delivery, or necessary
  traversal toward a known objective.
- **Not useful:** the dispatched choice has an authoritative `NO_CHANGE` or
  rejection and the trace shows no corresponding discovery or state change.
- **Unknown:** evidence is missing, the model's choice was overridden, or an
  `APPLIED` result does not establish an objective contribution. Do not assign
  usefulness solely from brief agreement or an applied action.

Applying this rubric to the nine historical turns where the raw model choice
disagreed with the brief and was dispatched: cycles 3, 17, 36, 51 and 58 are
not useful; cycles 2, 15, 25 and 27 are unknown. This is a preliminary
single-reviewer sample, not an independent disagreement-reviewed assessment.
The analyzer reproduces 67 matched actions, 21 `NO_CHANGE`, 67 decisions and
33 recovery events for the source SHA-256
`d0c2ff435cce3f2dbbc2455583b8c725f95e55872899ad38f8baaef8ebea005b`.

## P1: Fix recovery priorities and exploration

1. Allow recovery to use a current brief's `go` step as well as local actions,
   only after checking the current observation, schema, target requirements,
   staleness and unchanged failed attempts. Respect higher-priority treasure,
   supply and lock prerequisites. Do not force a blocked exit or re-enter a
   known travel cycle merely because a brief says to go.
2. Rank useful local interactions using observed evidence and active objectives.
   Avoid searching delivered relics and already exhausted/irrelevant objects
   when a valid objective step or frontier exists. Do **not** globally ban
   non-objective items or searches: a lantern, room or ledger could hide a key
   or clue in another scenario. Retry when observations change.
3. After a successful world change reveals an accessible unexplored exit,
   prefer it over speculative local searches when no stronger prerequisite is
   available. Check the current advertised target and requirements; do not
   infer hidden destinations, ignore new local objectives, or cross hazards.
4. Preserve bounded stagnation detection and its explicit pause. A useful
   verified step must not be overwritten by a lower-priority recovery rule.

**Acceptance:** focused regressions reproduce the cycle 52-54 and 58-61 states
and select the valid route/frontier, while blocked, stale, repeated, unrevealed
and changed-state cases remain safe. Tests also cover a non-objective item that
really does hide a prerequisite, delivery, multi-room routes and other goal
types. On a fresh Hollow Hill validation set, no delivered relic is searched
by fallback and the previously observed bridge detour does not recur.

An initial Generation 2 run `f46bfc8b9aab4d1b85b3ade640d7b21a` completed
autonomously in 57 actions with 12 `NO_CHANGE` results; the world verified all
four conditions and completion assessment passed. The bridge was crossed on
the action immediately after it was opened. It still searched non-objective
objects after the first delivery, so it did not meet the provisional 50-action
or 10-`NO_CHANGE` targets. A frontier-priority adjustment then produced a
paused 33-action run `aadf0cefb92442c18e651bde0ca1673f` because it moved away
before the objective was revealed. That attempt was saved as
`a7e4692397244c929acc4133f44cd79d`; a revealed-goal guard and regression
test were added before the next fresh run.

A subsequent run `acea517d91bc42c888cc298a89197325` delivered the moss seal
and copper bell, then paused at 46 actions without finding the sun medallion.
The general preference for an older unexplored route had sent the NPC out of
the study before it searched a local prerequisite; once all known locations
were visited, it could not route back to that unfinished investigation.
That broad preference was removed. Newly opened, currently traversable
frontiers still receive priority, and a regression test protects the local
prerequisite case. The paused run was saved as
`4e3488424961446b816287d66e7f1753`.

The next fresh run `d4c31cd0f0ce47c8a0728a64e6b7ac0e` succeeded in 57 actions
and 665.055 seconds, without operator puzzle actions. All four world checks
were true and completion assessment passed. The trace recorded 13 `NO_CHANGE`
results and 20 final-choice overrides. The NPC crossed the bridge immediately
after repairing it, but searched the ledger, lantern and hall after delivering
the first relic. A subsequent, narrower change prefers an observed unexplored
route at a visible delivered-treasure site, while retaining local searches
when no such route exists. A fresh validation run
`cd1767b224274cf6ada9c8b173caae2a` succeeded with all four checks and the
completion assessment passing, in 56 actions and 729.960 seconds, without
operator puzzle actions. It avoided those three entry-hall searches, crossed
the bridge immediately after repair, and recorded 11 `NO_CHANGE` results and
15 final-choice overrides. It did not meet the provisional 50-action and
10-`NO_CHANGE` targets. Its 41 DM reviews reported 448,657 tokens and
542.541 seconds of request latency; the default cadence was not changed.

An experimental guard treated an already successful inspection as exhausted
when the local world advertised that repeating it would return `NO_CHANGE`.
A fresh run `16bdff1e8f6748ebb8500ba7f8e1bea1` succeeded in 55 actions, with
10 `NO_CHANGE` results and immediate bridge traversal, but the guard redirected
the first repeated look into another unproductive entry-hall search. Those
figures match the earlier five-run medians and do not establish an improvement.
The experimental guard was removed rather than increasing overrides without
evidence. The saved report was reconstructed from the persistent event store
after its monitor failed to serialize the event sequence.

## P2: Diagnose decision quality, not just prompt obedience

1. Reconstruct the action table actually sent in representative shorthand and
   uncompressed prompts. Test the first-row/`look` hypothesis; do not assume it
   is true or permanently put `go` first without evidence.
2. Run a paired offline experiment on at least 30 frozen, diverse observed
   decision states, including travel, local interaction, blocked exits, and
   no-valid-brief cases. For each state test original, reversed and seeded
   shuffled action rows with at least three recorded seeds; hold all other
   content, model, adapter scales, decoding settings and cache behavior fixed.
   Validate that only action-row order changes and the action schema is intact.
   Use separate held-out states to confirm any selected ordering.
3. Report paired action changes, `look` share, schema validity, and independently
   labeled useful/legal choices with uncertainty. A lower `look` share alone is
   not an improvement. Include legitimate inspection cases and measure any
   regression in them.
4. Compare base model, global adapter, and global-plus-scenario adapter on
   identical held-out states and fresh episodes. Measure both normal guarded
   operation and offline/shadow raw decisions without the objective brief; never
   disable world validation or dispatch unsafe shadow actions. Clearly separate
   planner performance from model contribution. Retain the existing fallback
   adapter behavior for other scenarios.

**Acceptance:** publish per-condition results and failures with frozen inputs
and seeds. Adopt an ordering or adapter only if held-out useful-choice performance
improves without reducing schema validity or legitimate inspection accuracy.
No new LoRA training is authorized by this plan alone; if justified, propose
separate data, training, holdout and rollback criteria first.

Preliminary replay, interrupted to give the fresh episode exclusive service
capacity: four states, three seeds and three row orders, with all 36 choices
passing advertised-action validation. `look` appeared 9/12 times in the original
order, 3/12 reversed, and 4/12 shuffled. These observations are not an
independently labeled usefulness evaluation or held-out confirmation; no new
ordering has been adopted. The partial report is preserved separately.

An expanded replay exposed a potentially unbounded model response; that
partial report is retained. The replay now records and enforces a 512-token
response limit. In a separate diagnostic, the problematic reversed-order
response hit that limit and failed JSON validation, rather than hanging or
being counted as a valid choice. Comparisons using different limits must not
be combined.

The bounded 30-state, three-seed replay attempted 90 requests per order.
Original/reversed/shuffled produced respectively 61/90, 14/89 and 16/89
`look` choices among schema-valid responses. Advertised-action validation
passed for all 268 schema-valid responses; reversed and shuffled each had
one truncated, invalid response. Among 88 complete pairs, 47 changed action
under reversal and 47 under shuffling. These are not independently labeled
usefulness or world-legality results, and the sample is not a held-out
confirmation. In a separate 10-state held-out replay, all 90 responses were
schema-valid and advertised-valid; original/reversed/shuffled chose `look`
7/30, 3/30 and 3/30 times. A paired shadow replay explicitly removed the brief:
all 90 responses were schema-valid and advertised-valid, with `look` counts
26/30, 8/30 and 14/30. These are small, unlabeled offline samples, not proof
that either ordering produces more useful actions. No action order was changed.

## P3: Improve DM evidence and reduce cost safely

1. Replay the 13 defeat reviews offline with their exact prompts, current actor
   inventory, last action result and verification evidence. Measure whether
   compact, explicitly structured current facts and revision-linked evidence
   improve judgments versus the existing prompt; retain privacy boundaries and
   avoid treating non-observation as proof of absence.
2. Evaluate configurable/event-driven review cadence against the existing
   per-round behavior. Compare at least current cadence, every 4 rounds, and
   event-triggered review. Immediate review must remain available for genuine
   irreversible failure, explicit terminal evidence, and other existing
   safety-critical triggers; define how pending review behaves on pause,
   resume, budget exhaustion and multi-actor rounds. Preserve defaults until
   results support a change and retain authoritative defeat safeguards.
3. Separately measure review, adjudication narration and completion assessment.
   Evaluate structured/optional narration without silently removing configured
   functionality. Keep world success and safety checks independent of the DM.

**Acceptance:** replay cases for the carried key and bell cannot produce an
unsupported defeat; a genuinely irreversible failure is still reviewed and
handled. Compare paired runs for false defeats, missed/delayed genuine failures,
reviews, tokens and elapsed time. A proposed default must reduce median DM
review calls by at least 50% versus per-round baseline without missed critical
reviews or reduced verified completion on the validation set.

Preliminary replay of six earlier defeat cases returned six defeats with the
original prompt and two with current-evidence highlighting; both conditions had
valid citations. This is not a full accuracy audit, does not yet include all
13 cases, and does not justify changing the default. The partial report is
preserved separately.

A later paired replay attempted all 13 cases. Eleven pairs had valid responses
in both conditions: all 11 original responses and three highlighted responses
were defeats. The remaining two cases each had one connection error, which is
preserved in the report. The highlighted responses for cycles 45 and 63 were
`continue`; all 24 valid responses cited supplied IDs. Three highlighted
defeats remain, and this replay does not test genuinely irreversible failures
or establish a safe review cadence. No default was changed. The initially
concurrent replay encountered connection resets, so it was resumed alone;
request latencies are not a controlled comparison.

A separate clean sequential replay completed all 13 pairs without connection
errors: the original prompt returned 13 defeats and highlighting returned
four. The cycle 45 and 63 highlighted responses were `continue`, all citations
were valid, and the model/adapter identity was unchanged. This improves the
observed replay but still leaves four defeat votes and does not establish
correctness on genuine failure cases or justify a default change.

An additional real-world-engine regression deliberately breaks the only viable
exit in the escape room. With per-round, four-round, and event-triggered review,
the world independently reports failure immediately after the fifth action,
the run ends blocked, and completion assessment reports failure. This tests one
irreversible failure path, not whether the language model would correctly
identify it or whether other critical events are reviewed promptly. Comparative
live cadence runs are still required before changing the default.

Two exploratory fresh Hollow Hill episodes used the same controller and
authorized adapters as the five per-round runs. The four-round run
`2092c41677164b34a5473ac03542e012` succeeded in 53 actions and 378.004 seconds,
with seven `NO_CHANGE` results and 13 reviews. The event-triggered run
`4e5ae1946c234a93bc59ab7e84accbf7` succeeded in 54 actions and 296.341 seconds,
with nine `NO_CHANGE` results and 10 reviews. Both passed completion assessment,
verified all four world checks, crossed the repaired bridge immediately, and
retained the same adapter stacks. The DM voted defeat in seven and six reviews,
respectively; all were deferred by the world safeguards. The prior five
per-round runs had medians of 55 actions, 683.050 seconds, 10 `NO_CHANGE`
results and 37 reviews. These are unseeded, unpaired single pilot runs, not
proof of equivalent safety or a basis for a default change. They did not
include operator puzzle actions.

## P4: Correct telemetry and attribution

1. Keep the requested/served alias and add the actual resolved model identity,
   quantization and optional content hash, plus active adapter identities and
   scales, to run metadata and decision/DM telemetry. Do not expose credentials,
   private paths or other sensitive configuration by default. Keep aliases
   usable for existing clients.
2. Add correlated started/completed/failed/retried events with elapsed time and
   token usage where the provider reports it. Separate NPC decisions, repairs,
   DM progress reviews, adjudication descriptions, action/world narration and
   completion assessment. Distinguish application requests, service retries and
   actual provider calls; unknown provider counts must remain unknown.
3. Document the legacy `run.model_calls` budget semantics rather than silently
   changing them. Add an explicit per-purpose breakdown and a reconciliation
   formula; preserve old save/event readers and existing budget behavior unless
   a separately migrated change is approved.

**Acceptance:** the reference run is explained as 67 decisions plus 67
adjudication descriptions in `run.model_calls`, with 34 separate DM reviews;
new traces reconcile each emitted request, completion, failure and retry.
Tests cover aliases differing from actual models, missing usage, failures,
retries, independent services, backward compatibility and redaction.

## P5: End-to-end release gate

- Run at least five fresh bounded episodes per selected configuration on Hollow
  Hill, with recorded seeds, no operator puzzle actions or altered scenarios.
  Include the original configuration as a paired baseline where feasible.
- Also evaluate at least one held-out adventure **not present in the scoped
  LoRA's training data**, and a structurally different scenario. Verify the
  scenario-specific adapter is not loaded outside its binding; use base/global
  and the normal fallback as appropriate. Record training-set provenance and
  inspect for content leakage; an unseen scenario alone does not isolate LoRA
  effects from runtime assistance.
- Each run reports verified completion, action count, time, `NO_CHANGE`,
  turn-level overrides, model-choice quality, phase-level calls/tokens/latency,
  false defeat and pause reasons. Preserve failed runs and report all attempts.
  The world checks, not the model or DM narrative, decide success.
- Provisional Hollow Hill target: all five fresh runs verified successful, median
  at most 50 actions and at most 10 `NO_CHANGE` actions; 30 actions is an
  unverified stretch target, not a proven optimum. Report individual results
  and uncertainty; five successes are not a reliability guarantee.
- Release only if focused regression tests and relevant scenario/service tests
  pass, privacy and budgets are unchanged, no critical DM trigger is missed,
  and held-out scenarios show no material regression against paired baselines.
  If targets fail, diagnose and iterate without weakening world rules or
  concealing failures.

Validation caveats: a broad focused selection produced 12 failures. Eleven
controller failures were reproduced against an isolated unchanged `HEAD`
baseline; the remaining configuration assertion expects the repository's
original example agent bindings rather than the active local NPC binding.
The same five unrelated Dungeon Master test failures were also reproduced
against that baseline. These results do not constitute a passing full suite.

Five fresh Hollow Hill episodes on the final controller all achieved the four
world checks, passed completion assessment and used no operator puzzle
actions. Their action counts were 56, 55, 54, 55 and 55 (median 55);
`NO_CHANGE` counts were 11, 10, 9, 8 and 10 (median 10). The median elapsed
time was 683.050 seconds, final-choice overrides 17, and DM reviews 37.
Each crossed the bridge on the action after repair and none searched a
delivered relic. All used controller SHA-256
`a64a0306dfdc59c780831921aaf5b495a51dd5f8c0793458f391145ffcb4b05e`.
Live episode inference seeds were not recorded. The 50-action target was missed;
these five runs do not establish reliability, seed reproducibility, or
generalization to another scenario. Paired held-out scenario and cadence
comparisons remain release gates.

A fresh Locked Room episode `489f1ea8cb974508997f0026a71c2382` also
completed autonomously in five actions and 28.026 seconds; the world verified
success and completion assessment passed. The scoped Hollow Hill adapter was
not loaded: the NPC service used the global planning adapter and its normal
`decision-lora-f16.gguf` fallback. This is a structurally different scenario
and outside the Hollow Hill scoped adapter's dataset, but the fallback was
trained on renamed Locked Room variants, so this is not an independent
generalization test or a paired baseline comparison.

A fresh Forgotten Workshop episode `158915e5adab4bb98616ed1f967028d9`
completed in 17 actions and 118.911 seconds with world verification and a
passing completion assessment, no operator puzzle actions, three `NO_CHANGE`
results and four final-choice overrides. It used the global plus normal
fallback adapters, not the Hollow Hill scoped adapter. The published training
generators use Hollow Hill variants for the scoped adapter, Locked Room variants
for the fallback, and synthetic cases inspired by three other named families for
the global adapter; Forgotten Workshop is not an explicit training scenario.
Its shared puzzle patterns and the single unpaired run still limit any
generalization claim. The successful Hollow Hill save and its adapter stack were
restored afterward.

Optional NPC decision seeds were subsequently added and recorded in leases and
decision events. Seeds 1001 through 1005 each completed a fresh Hollow Hill
episode; seeds 1002-1005 took 55, 55, 56 and 54 actions. Seed 1006 paused
after 13 actions when a model response exceeded the independent service's
timeout. A bounded replay of that prompt produced truncated invalid JSON at
512 tokens. The service also masked an empty timeout exception with an HTTP
500; that error reporting was corrected. Seeded decisions now have a
512-token default response bound, with truncated responses handled by the
normal repair path. Earlier seeded successes used the previous unbounded
setting and are not validation samples for the new limit. The seed affects
NPC sampling only, not the DM or world, and does not guarantee reproducible
episodes.

A fresh seed-1006 rerun with the 512-token bound
`6b0775560bd641d4bfa8580aede4949d` completed in 54 actions and 614.475
seconds. The world verified all four checks and completion assessment passed;
there were nine `NO_CHANGE` results, one rejection, 17 final-choice overrides,
37 DM reviews, and no operator puzzle actions. All 54 decision and lease
events recorded seed 1006, and the adapter stacks were unchanged. The run
passed the earlier stopping point, but did not establish that it encountered
the identical prompt or that every truncated response can be repaired.

Four further fresh bounded runs completed with all four checks true and
completion assessments passing. No operator puzzle actions were issued; seed
and adapter checks passed throughout. Results:

| NPC seed | Run ID | Actions | Seconds | NO_CHANGE | Rejected | Overrides | DM reviews | Defeat deferrals |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1006 | `6b0775560bd641d4bfa8580aede4949d` | 54 | 614.475 | 9 | 1 | 17 | 37 | 5 |
| 1007 | `7c00bf4090cf4898bc75537790f0c512` | 55 | 657.482 | 10 | 1 | 17 | 38 | 15 |
| 1008 | `8c2fbdcb5b854352893ab68a9973c2fe` | 56 | 699.422 | 11 | 1 | 17 | 39 | 13 |
| 1009 | `0a6994f520f048bdac48dd60b2e8a050` | 56 | 703.643 | 11 | 1 | 18 | 38 | 18 |
| 1010 | `1ee0284856eb4217baa58db28310bc4a` | 59 | 760.932 | 11 | 1 | 18 | 41 | 6 |

These five bounded runs had medians of 56 actions, 11 `NO_CHANGE` results,
699.422 seconds, 17 final-choice overrides, and 38 DM reviews. Both the
provisional 50-action and 10-`NO_CHANGE` targets were missed. The 1010 run's
rejected action attempted to open a locked chest; a rejection is not silently
counted as `NO_CHANGE`. The five successes do not establish reliability,
independent model usefulness, or safe DM cadence. Disagreement-reviewed
labels, paired held-out adapter and cadence comparisons, and broader
critical-event safety evaluation remain release gates. The active main backend
and NPC service require a safe restart to load the new source; the isolated
test service was used for these results.

## Order of delivery

P0 measurement precedes P1-P4 comparisons. P1 recovery, P2 model experiments,
P3 DM experiments and P4 telemetry can be developed independently after P0;
P5 requires their selected changes and regression results. Keep each change
reversible and document configuration defaults and measured outcomes.
