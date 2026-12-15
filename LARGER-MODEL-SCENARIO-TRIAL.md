# Larger Local Models for Planning-Heavy Scenarios

Experiment date: December 14, 2026.

## Bottom line

We trialed Qwen3.5-9B and Qwen3.8-27B against a fresh run of the existing
Qwen3-4B-plus-LoRA configuration on Saltglass Passage and Moonwake Treasures.

**Neither larger model completed either quest within the tested budget.**
Both successfully crafted Saltglass's prerequisite mallet, which the fresh
4B control did not. The 9B model also crafted Moonwake's storm lantern.
These are real improvements in intermediate behavior, not completed goals.
The larger inference profiles were substantially slower.

The existing live configuration was left unchanged. These results do not
justify automatically replacing the working 4B setup with 27B.

## What was compared

| NPC inference profile | Quantization | Weight file (GiB) | NPC adapters | Reasoning configuration |
| --- | --- | ---: | --- | --- |
| Qwen3-4B-Instruct-2507, control | Q4_K_M | 2.326 | Global planning + decision LoRA | Off |
| Qwen3.5-9B | Q4_K_M | 5.241 | None | On, 512-token thinking budget |
| Qwen3.8-27B | Q4_K_M | 18.071 | None | On, 512-token thinking budget |

The original installation's `llama4:8b` name is an alias, not its actual
architecture: the weights are Qwen3-4B-Instruct-2507. The trial control used
the clearer alias `qwen3-4b-control`.

The 4B adapters were deliberately **not** loaded into different base models.
This compares practical inference profiles, not parameter count alone:
model generation, reasoning mode, output verbosity, and adapters also differ.
Weight-file size is not a measurement of peak VRAM use.

### Controls and limits

- One fresh, unseeded episode per model/scenario: six valid episodes.
- Same frozen starting scenario memory, agent profiles/documents, and scenarios
  for every condition. Memory was accumulated historical memory, not blank.
  Each episode had a separate writable data directory.
- Same controller and world implementation throughout; controller SHA-256:
  `f14e534342fd4802ed1de9f142da0f897887b9f5694e6331fe4d24562b1d9bf4`.
- Same external DM: Qwen3-4B with `dm-lora-f16.gguf`. Only NPC inference changed;
  adjudication context, DM review, and completion assessment remained with the DM.
- Isolated llama.cpp server and NPC service, one candidate model at a time.
  Existing production NPC/DM services were not restarted or reconfigured.
- All candidate servers used a 16,384-token context, one slot, and launch flag
  `--predict 2048`; larger models additionally used `--reasoning-budget 512`.
  Unseeded proxy requests did not supply their own `max_tokens`; these are
  recorded server launch settings, not independently proven hard token ceilings.
  The largest recorded NPC completion was 1,443 tokens.
- Uniform NPC timeout 120 seconds, lease timeout 150 seconds, one model retry.
- Stop at terminal result, automatic pause, approximately 900 wall seconds, or
  80 actions. No puzzle actions or manual resumes were supplied.

The wall limit was a **soft pause threshold**, checked every five seconds.
An in-flight turn could finish before the pause completed. Consequently the
longest episode lasted 969.199 seconds, not exactly 900. No run reached 80 actions.
Budget-paused episodes were saved for possible later resumption.

## Episode benchmarks

Elapsed time excludes model startup. It is time **until termination or pause**,
not time to a successful solution. `APPLIED` means a world action took effect;
it does not necessarily mean objective progress.

| Model | Scenario | Result | Actions | Elapsed (s) | APPLIED | NO_CHANGE | REJECTED |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| 4B + LoRAs | Saltglass | Navigation-stagnation pause | 14 | 163.556 | 9 | 2 | 3 |
| 4B + LoRAs | Moonwake | DM-blocked | 21 | 139.443 | 10 | 11 | 0 |
| 9B | Saltglass | Time-budget pause | 22 | 925.330 | 12 | 9 | 1 |
| 9B | Moonwake | Time-budget pause | 25 | 908.868 | 14 | 11 | 0 |
| 27B | Saltglass | Time-budget pause | 13 | 904.225 | 7 | 5 | 1 |
| 27B | Moonwake | Time-budget pause | 14 | 969.199 | 7 | 7 | 0 |

**World-verified successes: 0/6.** Both Saltglass goal checks remained false
in every condition. All three Moonwake checks remained false in every
condition. The blocked 4B Moonwake episode also failed completion assessment;
paused episodes had no completed terminal assessment.

There were **no failed recorded provider calls** in the valid batch. These
outcomes must not be described as six inference crashes, or as proof that
the larger models could never solve the scenarios with more time.

### NPC decision latency and output

These are completed `decision` calls only, excluding repair calls and DM work.
Completion-token counts include generated reasoning where reported; they do
not isolate useful planning from reasoning or JSON verbosity.

| Model | Scenario | Calls | Mean (s) | Median (s) | Maximum (s) | Mean completion tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 4B + LoRAs | Saltglass | 14 | 2.288 | 2.162 | 4.597 | 51.2 |
| 4B + LoRAs | Moonwake | 21 | 1.598 | 1.555 | 3.206 | 47.5 |
| 9B | Saltglass | 22 | 28.937 | 28.366 | 41.769 | 955.6 |
| 9B | Moonwake | 25 | 26.530 | 25.130 | 41.763 | 901.2 |
| 27B | Saltglass | 13 | 62.826 | 60.920 | 89.217 | 686.9 |
| 27B | Moonwake | 14 | 61.673 | 59.412 | 81.297 | 681.1 |

Relative to the corresponding fresh control, mean decision latency was
approximately **12.6-16.6 times higher for 9B** and **27.5-38.6 times higher
for 27B**. These are profile-level costs, not isolated model-size penalties.
The larger profiles generated much more output per decision.

### Startup and decoding

Startup was measured once per model, with the same server reused for its
second scenario. These are cached-local-model observations, not cold-download
or repeatable cold-cache benchmarks.

| Model | Startup (s) | Aggregate decode tokens/s |
| --- | ---: | ---: |
| 4B + LoRAs | 1.548 | 53.81 |
| 9B | 2.569 | 35.39 |
| 27B | 5.663 | 11.84 |

Decode throughput is total generated tokens divided by total evaluation time
from completed NPC server log samples, including repair requests. It excludes
prompt processing and DM calls. Tokenizers and workloads differ, so this is
not a standardized cross-model throughput test.

DM review remained a substantial cost. Its cumulative recorded review time
was 117.465/83.894 seconds for the control's Saltglass/Moonwake episodes,
241.188/222.774 seconds for 9B, and 74.074/92.121 seconds for 27B. An unchanged
DM still has variable cost because the NPC produces a different trajectory.

## What actually improved

### Saltglass: the missing tool prerequisite was executed

- The control never crafted the mallet; it stopped after 14 actions.
- 9B acquired the marlinspike, billet, and cord, then executed the correct
  `lash` recipe on action 16.
- 27B acquired the marlinspike and executed the same recipe on action 12,
  using accessible materials without first picking up the billet and cord.

Both crafting results were authoritative `APPLIED` / `PREPARED` world results,
not claims in model narration. Their event sequences are 400 for 9B and 309
for 27B. However, neither subsequently completed skiff preparation. Both
returned to low-value local interactions after crafting.

Thus 27B used fewer actions to reach this milestone than 9B, but that does
not make it faster: its per-decision inference was much slower.

### Moonwake: 9B made a lantern, but neither model reached the treasures

9B read and took the travel journal, later collected the lantern wick and
spark strips, and executed `light_lantern` on action 22. Event 553 confirms
an authoritative `APPLIED` / `PREPARED` result.

It still searched repeatedly and did not use the journal to complete the
voyage or recover a treasure. The 27B run spent its budget reading/searching
and moving through the home, study, and roof, reaching the storage loft on
action 14. It did not craft the lantern or recover either treasure.

### Recovery remained part of the system

| Model | Scenario | Invalid validation events | Overridden turns | Failed-repair fallbacks |
| --- | --- | ---: | ---: | ---: |
| 4B + LoRAs | Saltglass | 0 | 0 | 0 |
| 4B + LoRAs | Moonwake | 2 | 10 | 1 |
| 9B | Saltglass | 1 | 1 | 0 |
| 9B | Moonwake | 0 | 3 | 0 |
| 27B | Saltglass | 0 | 0 | 0 |
| 27B | Moonwake | 0 | 0 | 0 |

Invalid events are validation attempts, not distinct failed turns. The
control's Moonwake repair fallback prevented a repeated invalid choice from
becoming an episode error; 9B's Saltglass repair succeeded. Controller overrides
mean executed behavior is not attributable solely to the model.

All conditions still received some DM `defeat` verdicts. Many were deferred
by the existing controller safeguards. For example, the 9B Saltglass DM
claimed that the unavailable mallet made progress impossible, yet the NPC
later crafted that mallet. Upgrading NPC inference did not repair DM reasoning.

## Interpretation and recommendation

The fresh control reproduced the same failure classes as the
[previous recovery validation](FIVE-SCENARIO-BENCHMARK.md): Saltglass
stagnation and Moonwake DM defeat. Larger profiles demonstrated a useful
new intermediate capability, but **a model-size upgrade alone did not
establish end-to-end reliability**.

These traces are consistent with several remaining bottlenecks: repeatedly
prioritizing local search, failing to carry a newly made tool into the next
dependency, incomplete travel planning, and premature DM defeat judgments.
They do not isolate the causal contribution of each bottleneck.

Recommendation:

1. Keep the existing 4B production configuration; no model was promoted.
2. Prefer 9B over 27B for the next bounded planning experiment: it achieved
   both observed crafting milestones and offered much lower decision latency.
   This is a candidate for further testing, not a proven overall winner.
3. Test selective larger-model planning at genuine dependency stalls rather
   than paying its cost on every simple action. Such routing is **not**
   implemented or enabled by this experiment.
4. Evaluate dependency continuation and DM defeat grounding before claiming
   these quests are fixed. Then repeat with multiple seeds, both equal-time
   and equal-action budgets, and matched reasoning/output settings.

One unseeded sample per condition cannot establish success rates, LoRA
superiority, or universal model rankings. Time-limited runs are censored
observations, not demonstrations of ultimate model incapability.

## Evidence, setup correction, and preservation

- [Valid six-episode summary](data/evaluations/larger-planning-model-trials-2026-12-14-attempt2/summary.json)
- [Frozen-input manifest and hashes](data/evaluations/larger-planning-model-trials-2026-12-14-attempt2/manifest.json)
- [Independent complete-history audit and call metrics](data/evaluations/larger-planning-model-trials-2026-12-14-attempt2/audit.json)
- [Post-trial live-service checks](data/evaluations/larger-planning-model-trials-2026-12-14-attempt2/live-validation.json)

The valid output directory also contains per-model inference commands,
properties, adapter identities, startup metadata, and server logs. Each
model/scenario subdirectory retains its result, reconstructed trace, complete
event archive/recent events, world data, and any saved paused episode.

The [first setup batch](data/evaluations/larger-planning-model-trials-2026-12-14/summary.json)
is preserved separately and **excluded** from every performance table above.
All six initial attempts paused at zero actions because the temporary NPC
service required a scenario binding that unscoped-adapter leases did not send.
The harness was corrected to leave that isolated service unbound. No production
protocol or scenario-validation rule was weakened.

An independent audit reconstructed all six valid histories from SQLite
archives plus recent JSON events and verified contiguous sequences, matched
action/result counts, outcome totals, model identities, adapter isolation,
and unchanged controller/input hashes. There were no incomplete action turns
or duplicate event IDs. Production configuration and original scenario memory
were unchanged after the experiment.

The live Hollow Hill episode remained `succeeded`, with run ID
`fbb66e76c7fc46c68765ca3afc1c9c09`. Its global-plus-Hollow-Hill NPC adapters
and the DM adapter remained loaded; backend, NPC, DM, and inference endpoints
were responsive. Both isolated trial ports, 9111 and 9211, were free afterward.
No new production code was changed, and no new full-suite or easier-scenario
regression run is claimed for this isolated benchmark.

## Follow-up: selective 9B dependency planning

The next experiment implemented the proposed routing rather than replacing
every NPC decision with a larger model. Configuration and activation
instructions are in the [README](README.md#selective-dependency-planner-opt-in).
The feature is off by default and was enabled only in isolated trial directories.

### Implemented behavior

- Routine choices still use the existing 4B-plus-LoRA NPC endpoint.
- After three consecutive non-progress actions, a separate 9B endpoint can
  supply up to six dependency steps. Calls are bounded to six per actor/episode
  in this configuration and count against the normal episode model budget.
- Steps execute without another routine model call, but each must match the
  current advertised action schema and target requirements before dispatch.
  A future action may become available after an earlier prerequisite.
- Every planned action records its actual outcome and observed state change.
  A prediction is not a verified postcondition or a completed world objective.
  No-change/rejected results invalidate the remaining plan.
- Crafting interrupts speculative continuation: the planner receives the
  actual output location before planning its collection/use. Invalid plans
  and step failures are retained in the NPC's own planning memory.
- Blocking needs and treasure delivery retain priority. Counters/plans
  survive save/resume. Transport failures remain visible; there is no silent
  switch to another provider.

### Final implementation comparison

One fresh unseeded run per condition/scenario used the same frozen inputs as
the larger-model trial. Both conditions used the same updated controller,
the same 4B NPC adapters, and unchanged DM service. The separate 9B planner
had no 4B adapters, a 512-token thinking budget, and an explicit request
limit of 2,048 output tokens. Episode observation limits remained 900 seconds
and 80 actions; none of these four runs reached either bound.

| Condition | Scenario | Result | Actions | Elapsed (s) | 9B calls | Planned actions dispatched |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 4B control | Saltglass | Navigation-stagnation pause | 15 | 132.940 | 0 | 0 |
| 4B control | Moonwake | DM-blocked | 20 | 140.430 | 0 | 0 |
| 4B + selective 9B | Saltglass | Stalled | 17 | 239.129 | 3 | 5 |
| 4B + selective 9B | Moonwake | Navigation-stagnation pause | 28 | 295.935 | 6 | 6 |

Saltglass's selective run crafted the mallet; its control did not. However,
a later plan again omitted collecting the mallet. Current-schema validation
blocked the proposed use of that uncarried tool before world dispatch.
Of its five dispatched planned actions, four changed observed state; one
returned no change and invalidated its plan.

Moonwake's six dispatched planned actions changed observed state, but it
did not craft the lantern or recover either treasure. It exhausted the
configured six planner calls before the navigation guard paused it.

Mean planner-call latency was **22.626 seconds in Saltglass** and
**18.533 seconds in Moonwake**. Routine decision means remained
3.942 and 2.225 seconds, respectively. All nine planner responses produced
a first step valid at acceptance; later steps could still become unavailable
and were independently revalidated. No recorded provider calls failed.

**World-verified successes remained 0/4.** Every goal check remained false.
The selective architecture works as a bounded, observable capability, but
this sample does not establish a more reliable solution. Nor should its
shorter unsuccessful runs be called faster solutions than the earlier
all-9B trials. The trajectories and milestones differ.

Planned follow-through also inherits the existing deterministic-action DM
review cadence, so timing reflects both selective inference and a different
sequence/cadence of DM reviews. This is not an isolated reasoning-model test.

### Evidence and validation

- [Final comparison summary](data/evaluations/selective-planner-trial-2026-12-14-attempt2/summary.json)
- [Input/source manifest](data/evaluations/selective-planner-trial-2026-12-14-attempt2/manifest.json)
- [Complete-history audit and call accounting](data/evaluations/selective-planner-trial-2026-12-14-attempt2/audit.json)
- [Live-service preservation checks](data/evaluations/selective-planner-trial-2026-12-14-attempt2/live-validation.json)
- [Earlier development batch](data/evaluations/selective-planner-trial-2026-12-14/summary.json)

The development batch exposed an overly strict rule requiring future action
IDs to be advertised before their prerequisites executed. That rule was fixed,
and crafting-boundary replanning was added before the final comparison.
The development results are preserved separately, not pooled into its table.

The final comparison's controller SHA-256 was
`b7ab8b1580ac964a551a68c9cb3d01c103e415c275e7254dd9aaa3f4f77a768d`.
Afterward, a two-line private-context instruction was added to the planner
prompt; it was unit-tested, not rebenchmarked. The audit verifies that this
is the only post-trial change to the recorded implementation sources.

The final focused controller/recovery tests plus full proxy/trace tests passed
**34 tests**. The frontend configuration build passed; its view/configuration
tests also verify preserving the planner when ordinary model settings change.
No full repository test-suite pass is claimed.

The audit reconstructed archived and recent events, matched every dispatched
action/result, checked planner bounds and model identities, and verified
unchanged production configuration and original scenario memory. Trial ports
9111, 9211, and 9212 were free after cleanup; live services and the successful
Hollow Hill episode remained intact. The optional planner was **not enabled
in production**: these outcomes do not justify promoting it as a quest fix.

## Continued completion refinement

These are development iterations after the comparisons above, not additional
equal-budget samples. Puzzle rules, frozen starting memory and the live
configuration remain unchanged. Only autonomous NPC actions are dispatched.

### Execution and grounding repairs

- Invalid future steps trigger immediate bounded replanning rather than losing
  their dependency intent to a routine 4B decision. Plans continue after travel.
- A future step can retrieve a personally observed prerequisite through known
  open routes, collect a produced tool and free capacity by putting aside an
  unneeded item. Required treasures remain protected.
- A bounded ledger records actual observed production and other state changes.
  Inputs disappearing during preparation are marked absent, not assumed still
  available. This is visibility evidence, not access to hidden consumption rules.
- The response grammar grounds the first step in current advertised schemas
  and unblocked targets while preserving future actions unlocked by earlier
  steps. Exact-length Draft 7 tuple alternatives were tested against the
  installed llama.cpp; its ignored `prefixItems` syntax was not used.
- Actual progress resets repetition strikes. Verified movement along a generated
  shortest observed retrieval route does not count as aimless navigation;
  unmatched movement still has the original stagnation limit.
- The supported planner-call ceiling is now 60 and proxy timeout ceiling 600
  seconds. Defaults remain six calls and 15 seconds; remaining episode time
  still caps an individual request.

### Development outcomes

The 9B iterations used a 32,768-token context, 1,024-token server thinking
budget and explicit 4,096-token request ceiling. Attempt 1 allowed 40 planner
calls; attempt 2 allowed 60. Both retained the 4B-plus-LoRA routine NPC and
the existing DM. Elapsed times exclude server startup and measure time to
pause, **not time to a solution**.

| Iteration | Scenario | Result | Actions | Elapsed (s) | Planner calls |
| --- | --- | --- | ---: | ---: | ---: |
| 1, selective 9B | Saltglass | Navigation pause | 38 | 760.281 | 18 |
| 1, selective 9B | Moonwake | Navigation pause | 24 | 551.467 | 16 |
| 2, selective 9B | Saltglass | Navigation pause | 42 | 737.281 | 15 |
| 2, selective 9B | Moonwake | Navigation pause | 32 | 871.520 | 18 |

Neither iteration completed either goal. Saltglass reached the wreck beach
with its crafted mallet, but did not connect the brittle crate to the missing
crossing materials. The first iteration also tried to recover consumed mallet
ingredients; the observed-change repair prevented that specific regression in
the second. Moonwake learned and used journal travel, but still lost the
dependency chain for the cutter and subsequent voyage.

These are not controlled latency comparisons: attempt 1 included five small
grammar-compatibility probes, and a later 27B trial overlapped part of attempt
2 on the same GPU/shared DM. Source changes also separate the iterations.

Two 27B setup/infrastructure batches are preserved but excluded from
model-performance conclusions:

- Attempt 3: both episodes errored with zero actions because the old
  configuration schema rejected the requested 240-second timeout. No planner
  inference ran.
- Attempt 4: Saltglass paused after nine actions and no planner calls when the
  shared DM returned HTTP 502. Moonwake paused after four actions and one
  planner request when its 120-second HTTP timeout expired. This batch
  overlapped attempt 2; contention and request configuration prevent treating
  it as a reasoning-quality result. Live configuration, memory and model
  identities were preserved, but perfect shared-service availability is not
  claimed.

Evidence and complete-history audits:

- [Iteration 1](data/evaluations/adventure-completion-refinement-2026-12-14-attempt1/audit.json)
- [Iteration 2](data/evaluations/adventure-completion-refinement-2026-12-14-attempt2/audit.json)
- [Invalid setup batch 3](data/evaluations/adventure-completion-refinement-2026-12-14-attempt3-27b/audit.json)
- [Infrastructure batch 4](data/evaluations/adventure-completion-refinement-2026-12-14-attempt4-27b/audit.json)

The final retrieval/timeout implementation passed 40 focused Python tests,
20 frontend configuration/view tests and the frontend production build.
This is not a full-suite pass: the broader recovery selection has two known
fixture failures, `test_nonprogress_stalls_and_pause_reset` and
`test_proxy_recovery_resumes_same_world_and_actor`. The former's fake-look
assumption conflicts with existing recovery; the latter constructs an
`httpx.ConnectError` without the request required by existing error rendering.

### Serialized 27B progress and the supervisor context defect

The next fresh batch used selective Qwen3.8-27B, Q4_K_M, without 4B
adapters: 32,768 context, low reasoning effort, a 2,048-token thinking
launch budget, explicit 8,192-token request ceiling and 300-second timeout.
The routine NPC and DM remained unchanged. No heavyweight trial overlapped it.

| Scenario | Result | Actions | Elapsed (s) | Planner calls |
| --- | --- | ---: | ---: | ---: |
| Saltglass | DM transport pause | 58 | 2,786.703 | 17 |
| Moonwake | Remaining-deadline read timeout | 75 | 5,398.544 | 27 |

27B broke the crate, made the grappling line and brush knife, and reached
the smugglers' camp in Saltglass. In Moonwake it found the workshop and
mallet, recovered the home-floor key/nails, and acquired further tools.
These remained partial results, not successes.

Saltglass exposed a concrete infrastructure defect: the DM request contained
16,752 tokens before chat-template overhead, exceeding its 16,384-token
context. The inference server's HTTP 400 was forwarded as HTTP 502; this was
not proof that reasoning had failed. Detailed planner change history was being
duplicated into the supervisor prompt alongside repeated historical states.

The correction omits that duplicated ledger only from DM requests and trims
older evidence toward a 32,000-character target. Current team facts, the
latest action and verification, original citation IDs and explicit omission
counts are retained. Full NPC memory and saved history remain intact.
Reconstructing the **unprojected** saved state reproduced exactly 16,752
original tokens; the corrected request measured **11,325**, retaining 28 of
40 evidence events. See the [exact overflow reproduction](data/evaluations/adventure-completion-refinement-2026-12-14-attempt5-27b/context-overflow-validation.json).

Moonwake's authored execution allowance was 5,400 seconds, not the larger
pre-scenario configuration value. Its final request had only approximately
19 seconds remaining; the log shows cancellation during prompt processing.
Saltglass's authored allowance was 3,600 seconds. Neither pause establishes
that a 27B planner could not complete the remaining dependencies.

The [complete fresh-batch audit](data/evaluations/adventure-completion-refinement-2026-12-14-attempt5-27b/audit.json)
preserves both safe checkpoints and unchanged live-state checks. The original
DM projection and harness were snapshotted before further changes.

The corrected implementation passed **69 focused Python tests**, plus the
previously verified 20 frontend tests and production build. Five additional
assertion failures in the broader DM test module were reproduced with the
original DM projection loaded in memory; they were not introduced or fixed
by this context correction. No full-suite pass is claimed.

### Saved-checkpoint continuation (in progress)

The two episodes were continued serially from their saved attempt 5 states,
without manual puzzle actions, using the corrected DM projection and a
14,400-second episode allowance. The planner call and action limits were
unchanged. This is a continuation with a larger time budget, not a fresh
equal-budget comparison.

Saltglass run `d51592b16b534b57baa86c2075e330f9` reached the authoritative
world goal after **174 total actions**, **49 planner calls** and **10,591.572
seconds** cumulative time. Both `prepared_item` and `served_on_target` were
true. Its separate narrative assessment timed out, so `successful` remains
`null`: the world goal is achieved, but a passing review has not been
established. The independent DM service was launched with a 30-second
inference timeout; the precise cause of this assessment timeout remains
unconfirmed.

Moonwake run `3cac63cbc26d4e57be5ab560010b351a` was abandoned at the user's
request to try a less planner-intensive strategy. Its latest recorded progress
was 146 actions and 47 planner calls; it had not completed the goal. The
in-flight continuation was stopped rather than finalized, so its copied
`result.json` is not a result for this run and the complete-history audit
is unavailable. A live-state comparison immediately after shutdown matched
the original baseline.

### Stall-only Moonwake trial

The new policy resumed from the same 75-action checkpoint with
`continue_after_progress: false`. The 4B model handled routine decisions;
the 27B planner was called once during this continuation. After 10 additional
actions and 385.484 seconds, the attempt paused at 85 actions because the
planner's six-step route retraced itself and hit the existing navigation
guard. All three final goal checks remained false. This single unseeded run
does not establish that the policy is faster or more reliable end to end.

The [complete-history audit](data/evaluations/adventure-stall-only-comparison-2026-12-14/audit.json)
confirmed unchanged live state and observation scope. The controller now rejects
an immediately reversed planned move only when the observed passage leads
back to the previous location and the prior move produced no observed
progress. Other moves and the existing navigation limits remain unchanged.
Run `c43fce5077674e6c837877441923bf95` continued from the saved
85-action checkpoint with this check and the stall-only policy. It paused
again at 89 actions after two additional planner calls and 498.159 seconds:
a passage was blocked and the subsequent route still did not produce
verified progress. All goal checks remained false. The
[continuation audit](data/evaluations/adventure-stall-only-retry-2026-12-14/audit.json)
confirmed unchanged live state and observation scope. The reversal check
was not demonstrated to solve this new failure.

The second pause occurred during a plan to retrieve a personally observed
item along a known route. The navigation guard now recognizes planned moves
only when they match the next step on a shortest observed route to a later
`take` target. Applying the check to the saved observation recognized the
next passage; unrelated movement and failed moves remain subject to the
original guard. Continuing from the 89-action checkpoint, the NPC reached
the workshop, collected the jar and opened the sea door by action 96
without another 27B call. At the user's request the continuation was stopped
at 201 actions, 52 planner calls and 13,176.904 cumulative seconds. Its
three final goal checks remained false. A resumable checkpoint was saved as
`254fbb179aaf418ea35a6a11d4e9af73`. The logged planner read error was
caused by intentionally stopping the isolated planner to pause the run.
The [audit](data/evaluations/adventure-stall-only-retry2-2026-12-14/audit.json)
confirmed unchanged live state and complete action histories. A minor
source change was made after launch, so the current source hash differs
from the implementation loaded for this run. An overall improvement has
not been established.
