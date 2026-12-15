# From shared inference to locally specialized NPC agents

## Experiment analysis for an article

**Status:** working analysis, 13 December 2026. Results describe this experiment,
not a general benchmark of all models or games.

## Executive summary

NPCSIM began this experiment with independent NPC services relying on a shared
LLM endpoint. The starting configuration did not give each NPC its own
inference server or its own LoRA adapter. The experiment progressively added
dedicated local llama.cpp inference, separately served NPC and Dungeon Master
(DM) agents, optional global and NPC/scenario-specific adapters, world-verified
goal tracking, loop recovery, and better diagnostics.

The most consequential result was not an isolated LoRA speedup. It was an
improvement in the **whole agent system**: after the controller and recovery
logic were revised, the NPC completed the multi-room Hollow Hill adventure
without operator puzzle actions. In five later bounded-seed runs, all four
world checks and completion assessments passed; the median was **56 actions**,
**11 no-change actions**, and **699.422 seconds**.

The evidence also sets clear limits:

- The original shared-server/no-LoRA configuration was not preserved as a
  matched Hollow Hill benchmark against the final controller. We cannot
  quantify an end-to-end speedup from that exact starting point.
- An earlier, same-controller Hollow Hill comparison with the NPC adapters
  off and on failed in **both** conditions. Later success followed changes to
  the controller as well as adapter configuration. This does not isolate a
  LoRA effect.
- Five successes are encouraging, not a statistically established reliability
  rate. The provisional median targets of 50 actions and 10 no-change actions
  were missed in the bounded-seed set.
- The DM sometimes made unsupported defeat judgments, and the engine's
  safeguards deferred them. More validation is required before changing its
  default review cadence or claiming dependable autonomous adjudication.

The strongest article angle is therefore **how local specialization, explicit
world authority, memory, recovery, and measurement can be combined to make
small-model agents more useful**—not that fine-tuning alone solved the game.

## 1. Starting point and test setup

### Architecture before this work

An NPC could already operate as an independent service, but its model requests
used a shared inference endpoint. Synchronizing the services did not preserve
the desired per-agent inference settings. There was no dedicated inference
link or agent-specific adapter in the starting configuration for this
experiment. The broader application already had a world engine, action
validation, and agent/controller logic; it was not a blank-slate chatbot.

The aim was to give an NPC its own local model connection, optionally attach
LoRA weights to that connection, and eventually give the DM independent
inference as well. A LoRA is a compact set of learned weight adjustments
applied to a compatible base model; it does not replace world rules or
constitute an independent model.

**Model identity matters:** the serving alias `llama4:8b` was used for the NPC
endpoint, but the actual weights were
**Qwen3-4B-Instruct-2507, Q4_K_M**, served through llama.cpp. The alias is not
evidence that a Llama model was used. The NPC and DM ultimately ran separate
services and inference endpoints, with separate adapters.

### The two main scenarios

- **Locked Room:** a small escape-room problem involving a box, key, and exit.
  It is useful for smoke tests and small comparisons, but not a proxy for
  complex adventure planning.
- **Beneath Hollow Hill** (`zork`): a multi-room adventure requiring the NPC to
  discover its assignment, resolve prerequisites and challenges, return three
  relics to the entry hall, and return home. The authoritative world verifies
  all four conditions. A passing narrative or DM opinion alone is not success.

Some experiments used a third scenario, **Forgotten Workshop**, to probe
transfer beyond the Hollow Hill-specific adapter.

### What the original baseline can—and cannot—tell us

There is **no preserved, matched end-to-end Hollow Hill result** for the exact
initial shared-endpoint/no-LoRA setup against the final implementation.
Instead, the project captured a sequence of narrower comparisons at different
stages. The nearest original shared-versus-dedicated inference comparison
replayed three recorded NPC prompts against the same base weights, without
adapters:

| Endpoint | Valid structured decisions | Median response time |
| --- | ---: | ---: |
| Dedicated local inference | 3/3 | 4.074 s |
| Shared `text-helper` | 0/3 | 10.400 s |

The shared responses repeated text and hit their output limit. Simple controls
worked on both endpoints, and the shared worker reproduced the structured
output problem when called directly; the precise cause was not established.
Because one condition failed and produced longer outputs, **the timing is not
a controlled inference-speed comparison**. This three-prompt replay is recorded
in the experiment session notes, rather than a standalone benchmark report.

## 2. First change: dedicated local NPC inference

The implementation added a managed llama.cpp process for an NPC, its own
loopback endpoint, model/adapter path validation, readiness checks, and
per-agent configuration. The world and coordinator remained responsible for
authoritative actions; the independent service returned decisions under a
turn lease. A single-agent checkpoint bug discovered during live testing was
fixed so consecutive decisions could be applied and acknowledged.

```text
World observation -> controller / objective context -> NPC service
                   -> dedicated llama.cpp + optional NPC adapters
                   -> validated action -> authoritative world result
                   -> independent DM review / narration / assessment
```

The DM has its own service, model endpoint and optional adapter. Its reviews
inform the episode; they do not grant world state changes or replace the
world's verification. This diagram describes the later architecture, not
the original shared-inference setup.

An initial dedicated-model Locked Room episode completed in seven actions.
Dedicated inference improved isolation and made per-agent model and adapter
selection possible. It did **not** make every part of the application
independent of the shared proxy: operator chat, world-edit proposals,
unbound in-process NPCs, and some global model-discovery functions could still
use it. NPC service synchronization was a separate operation rather than a
claim that every service automatically starts with the backend.

**Capability demonstrated:** an independent NPC can call its own local
llama.cpp server and receive validated, structured decisions, while the
engine retains world authority.

## 3. First NPC LoRA and Locked Room comparisons

The initial decision adapter was trained on **44 synthetic, world-verified
training examples** and evaluated on 10 related validation examples. It used
rank 8, query/value projection targets, and two epochs; the exported GGUF
adapter was about 5.9 MB. Validation loss fell from approximately 2.777 to
0.292, but teacher-forced loss is not itself a measure of game-playing
success. The examples were renamed escape-room variants, not broad adventure
training.

On three recorded prompts repeated three times per condition, both the base
model and adapter produced 9/9 schema-valid responses. Median latency was
4.963 s without the adapter and 2.631 s with it; the adapter's median output
was shorter. Those nine calls represent only three distinct prompts, and
shared-machine variability and output length limit the interpretation.
Separate raw-policy rollouts failed in both conditions.

The subsequent full-engine Locked Room test used LLM decisions and **disabled
the DM in both conditions**:

| Condition | Completed | Actions / NPC decisions | Episode time |
| --- | --- | ---: | ---: |
| Base NPC, no NPC LoRA | Yes | 7 | 21.939 s |
| NPC decision LoRA | Yes | 5 | 15.831 s |

The adapted run was 2 actions shorter and approximately 28% faster in this
**one-pair observation**. This is not a general performance claim, a
DM-enabled result, or evidence that the adapter will improve a different
scenario. The complete-controller comparison and the raw-policy failures also
show why a valid response or lower training loss is not enough on its own.

Sources: [NPC LoRA experiment](./data/evaluations/lora-experiment/experiment-results.json)
and [Locked Room engine comparison](./data/evaluations/lora-experiment/engine-agent-speed-20261211-104944/results.json).

## 4. Separate DM service and adapter

The DM's progress reviews, action narration, and completion assessment were
moved to an independently managed service with its own local inference
endpoint. A separate DM adapter was trained on **64 synthetic training
examples and 16 related-template validation examples**.

A synthetic paired benchmark reported valid output in 16/16 cases for both
base and adapter; both matched the checked verdict on 14/14 applicable cases.
Reported median latency was 1.216 s for the base and 0.934 s for the adapter.
The benchmark found **no accuracy improvement over the base**; the timing is
observational and does not prove a token-generation speedup.

An end-to-end Locked Room test deliberately made the application's shared
proxy unavailable: independent NPC decisions, DM reviews, narration and
final assessment still completed. That verifies independence for those
specific paths, not for every application feature.

In a separate three-run warm-service benchmark, the **NPC adapter was off**
and the **DM adapter on**. All three worlds verified completion; median
episode time was 48.735 s over eight median actions, or 50.851 s through final
assessment. A later single run with **both** adapters enabled succeeded in
five actions and 24.586 s, plus assessment. The latter is not a controlled
comparison against the three-run median.

Sources: [DM experiment](./data/evaluations/dm-lora/experiment-results.json),
[three-run Locked Room report](./data/evaluations/dm-lora/locked-room-full-benchmark-20261211-181811.md),
and [both-adapter episode](./data/evaluations/dm-lora/both-loras-episode-f1558284bdd14e6f83251e0b30638783.json).

## 5. Scaling up exposed the real problem

Hollow Hill was solvable, but early agents repeatedly inspected the same
objects or traveled through the same doors instead of acquiring and delivering
relics. One fresh goal-tracking attempt finished at 59 actions and 455.496 s
with only one relic delivered; it was interrupted by a service error and then
resumed, but continued looping. In another attempt, 37 of a 40-action window
were movement, with no relics delivered. A disposable copy of that world could
be completed through 28 legal scripted actions. That confirmed the state was
solvable; it did **not** prove 28 was a global optimum or count as an autonomous
agent success.

The important finding was that the failures involved the **whole
decision-and-recovery system**, not just the model. The NPC could have a
reasonable subgoal while selecting an unhelpful action; recovery could also
reinforce loops or divert the agent from a necessary prerequisite.

### State and runtime changes

The iterations added:

1. **World-verified progress memory:** actor-scoped completed and pending
   conditions and observed completed challenges, so the NPC could distinguish
   what it had achieved from what remained.
2. **Observed navigation and prerequisite handling:** use visible, traversable
   routes; recognize exposed items inside containers; inspect child locks;
   and route toward observed keys and prerequisites rather than assume hidden
   information.
3. **Durable memory of exhausted interactions:** avoid repeating unchanged
   actions while allowing reconsideration after observations change.
4. **Bounded stagnation recovery:** detect repeated travel or non-progress,
   attempt an evidence-based alternative, and pause rather than loop forever
   when no safe next step is known.
5. **Explicit errors and checkpoint handling:** preserve and report failures,
   rather than turning service failures into apparent decisions.

These are scaffolding and control improvements around the model. They do not
mean the model learned the puzzle or independently planned every action.

## 6. Global and scenario-specific LoRAs

The next design separated generic planning from specialization:

- An optional **global planning adapter** for general habits.
- An **NPC-001/Hollow Hill adapter**, selected only for that NPC and scenario.
- A normal fallback adapter for other scenarios; the Hollow Hill adapter is
  not supposed to load outside its binding.
- A separate DM adapter on the DM service.

The global training set contained 36 training and 9 validation examples; the
scoped set contained 28 training and 7 validation examples. In a 104-request
four-condition replay—base, global, scoped, and combined—all responses were
schema-valid. Every condition matched **18/18 generic** authored targets and
**0/8 scoped** target observations. Exact-target agreement can miss useful
alternatives, and the held-out scoped sample was small, but the experiment
did **not demonstrate scoped-adapter decision improvement**.

The next full-episode comparison used the same then-current controller, DM,
and scenario, with the two candidate NPC adapter scales off versus on:

| NPC adapters | Result | Actions | Episode time | Relics delivered | Operational stop |
| --- | --- | ---: | ---: | ---: | --- |
| Both off | Paused | 71 | 932.336 s | 0/3 | 15-minute limit |
| Global + scoped on | Paused | 69 | 702.270 s | 0/3 | 20 non-novel actions or 120 total actions |

Both failed to complete, and **different stopping bounds make their elapsed
times unsuitable as a success-speed comparison**. Later improvements changed
the controller, so the final successes cannot be treated as a controlled
adapter-only follow-up to this pair.

Sources: [planning training and evaluation](./data/evaluations/planning-lora/experiment-result.json)
and [full-episode comparison](./data/evaluations/planning-lora/current-context/full-episode-comparison.json).

## 7. First verified Hollow Hill completion

Further fixes addressed container pickup, observation-based route planning,
lock/key chains, observed lock inspection, progress accounting, and recovery
priority. The world and scenario rules were not weakened. An autonomous
episode eventually returned all three relics and the NPC home:

| Measure | First successful reference run |
| --- | ---: |
| Actions | 67 |
| Episode time | 667.392 s |
| World checks / completion assessment | 4/4 true / pass |
| World `NO_CHANGE` results | 21 |
| World rejections | 1 |
| Recorded recovery events | 33 |
| Raw model choices of `look` | 42 |
| DM defeat votes / reviews | 13 / 34 |
| Operator puzzle actions | 0 |

All 13 DM defeat votes were deferred by engine safeguards. Some reasons were
plainly unsupported: for example, one review claimed no key was available
when the NPC had just used it, and another failed to account for a carried
relic. Inventory was already present in context; merely adding it again was
not shown to be the fix.

The 33 recovery **events** are not automatically 33 unique final-action
overrides: an event can represent normalization or a prerequisite override.
Nor do these logs prove that every independent model decision was useless.
Those are separate questions requiring turn-level reconstruction and
independent labels.

Source: [first successful reference episode](./data/evaluations/planning-lora/quest-recovery/autonomous-a1d10db4caac44e1ad6116df431addf5.json)
and [reconstructed trace](./data/evaluations/planning-lora/quest-recovery/trace-a1d10db4.json).

## 8. Generation 2: less wasted work and better evidence

The reference success revealed that the engine could solve the adventure but
still waste actions and over-rely on recovery. Generation 2 focused on four
areas.

### Recovery and exploration

Recovery can now use a valid current objective brief—including a `go` step—
when observation, target, prerequisites and staleness checks permit it. It
avoids searching delivered objective items when a better observed step exists,
and prioritizes an immediately newly opened, traversable frontier. These are
conditional rules, not a blanket prohibition on searching a lantern or
ledger: a non-objective object might conceal a clue in another scenario.

Two over-broad frontier experiments caused pauses: one moved away before the
hidden objective was discovered, and another left a local prerequisite
unsearched after two deliveries. The broad preference was removed; the final
approach retained the narrower newly-opened-frontier and delivery-site
preferences. A later repeated-inspection guard was also removed after it
failed to improve the observed median and caused another unproductive search.
These failed adjustments matter: a shorter-looking heuristic can make a
different situation worse.

### Trace and telemetry

A per-turn analyzer joins observations, briefs, model choices, replacements,
action requests and world results. It distinguishes no-change, rejection,
observed progress and unknown usefulness. Model telemetry separates requested
alias from the resolved model and adapter identities, and reports task-purpose
calls, retries, latency and available usage without inventing unknown provider
counts.

The earlier 134-call header was not evidence of 67 duplicate NPC decisions:
it represented 67 NPC decisions plus 67 DM adjudication-description calls.
The 34 DM progress reviews and completion assessment were counted separately.

### Action-order experiment

The model often picked `look`; one hypothesis was that its position in the
action table biased the choice. A bounded replay used 30 recorded states,
three seeds and three row orders:

| Action-table order | `look` choices among schema-valid responses |
| --- | ---: |
| Original | 61/90 |
| Reversed | 14/89 |
| Shuffled | 16/89 |

All 268 schema-valid responses passed advertised-action validation; reversed
and shuffled each had one truncated invalid response. A separate 10-state
held-out replay and brief-free shadow replay were also run. Row order clearly
changed choices in this sample, but **lower `look` frequency does not prove
more useful or world-legal decisions**. Independent usefulness labels are
unfinished, so no production ordering was adopted.

### DM evidence and review cadence

In a clean sequential replay of 13 historical defeat cases, the original
prompts produced 13 defeat votes; highlighting current evidence produced four.
The two illustrative key and carried-relic cases changed to `continue`.
This was a selected set of previous defeat cases, not a general accuracy
benchmark, and four defeat votes remained.

Optional review schedules were also piloted:

| Schedule | Actions | Time | No-change | Reviews |
| --- | ---: | ---: | ---: | ---: |
| Four-round pilot | 53 | 378.004 s | 7 | 13 |
| Event-triggered pilot | 54 | 296.341 s | 9 | 10 |
| Earlier per-round five-run median | 55 | 683.050 s | 10 | 37 |

Both pilots completed, but these are **unpaired single runs** against a
different five-run summary; their apparent latency reduction does not prove
equivalent safety or establish a production default. An authoritative
irreversible-door failure was detected under each schedule in a separate
world-engine regression, but that is only one failure path, not proof that
every critical event receives timely DM review. Default cadence and evidence
highlighting remain unchanged.

Sources: [Generation 2 plan and results](./ADVENTURE-GENERATION-2-UPDATE-PLAN.md),
[action-order replay](./data/evaluations/planning-lora/quest-recovery/action-order-gen2-bounded-30.json),
and [DM evidence replay](./data/evaluations/planning-lora/quest-recovery/dm-evidence-gen2-sequential.json).

## 9. Final episode results

### Five unseeded validation runs

Five fresh Hollow Hill episodes on the then-current controller all completed
without operator puzzle actions, with all four checks true and completion
assessments passing. Actions were **56, 55, 54, 55, 55**; no-change counts
were **11, 10, 9, 8, 10**. Medians were 55 actions, 10 no-change, 683.050 s,
17 final-choice overrides, and 37 DM reviews. Each crossed the bridge on the
action immediately after repair; none searched a delivered relic. Inference
seeds were not recorded for these episodes.

### Seed handling and bounded reruns

Optional NPC decision seeds were then added and recorded in leases and
decision events. Seed 1006 initially paused after 13 actions because a model
response ran past the service timeout; an empty timeout exception was also
masked by an HTTP 500. A replay of that prompt hit a 512-token limit and
returned invalid truncated JSON. Error reporting was corrected, and seeded
decisions received a 512-token default bound; invalid output enters the
normal repair path. Earlier unbounded runs and the new bounded runs must not
be treated as one identical decoding configuration.

Five fresh bounded-seed episodes then completed:

| NPC seed | Actions | Seconds | No-change | Rejected | Final-choice overrides | DM reviews |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1006 | 54 | 614.475 | 9 | 1 | 17 | 37 |
| 1007 | 55 | 657.482 | 10 | 1 | 17 | 38 |
| 1008 | 56 | 699.422 | 11 | 1 | 17 | 39 |
| 1009 | 56 | 703.643 | 11 | 1 | 18 | 38 |
| 1010 | 59 | 760.932 | 11 | 1 | 18 | 41 |
| **Median** | **56** | **699.422** | **11** | **1** | **17** | **38** |

All five had four true world checks, passing completion assessments, unchanged
adapter stacks, recorded seeds on each decision and lease, and zero operator
puzzle actions. These are NPC sampling seeds only: they do not seed the DM or
world and do not guarantee whole-episode reproducibility.

Compared descriptively with the single 67-action reference, the bounded-set
median used 11 fewer actions (about **16% fewer**) and 10 fewer no-change
actions (about **48% fewer**). This is **not a paired comparison**: the
controller and decoding configuration changed, and the reference is one
episode. The bounded median time was higher than the reference's 667.392 s,
so these measurements do not support a speedup claim.

### Visible player-view run

A separate unseeded episode was started in the main player interface and
completed in **56 actions and 632.832 s**, with all four checks true and the
assessment passing. It recorded 45 applied, 10 no-change and one rejected
action; 19 recovery events; 37 DM reviews; and 14 deferred defeat votes. It
used the previously loaded main backend, not the later isolated service's
seed/timeout update. The interface itself needed a compatibility fix to
accept the new DM settings; its focused tests and production build passed.

This player-view result is a separate demonstration, not a sixth bounded
seeded sample. The UI can display a live episode or available playback; the
earlier five bounded runs were isolated tests, not live player-view sessions.

## 10. What transferred—and what remains unproven

A fresh Locked Room episode completed in five actions with the Hollow
Hill-specific adapter unloaded. However, the normal fallback adapter had
been trained on renamed Locked Room variants, so this is not an independent
generalization test.

A fresh Forgotten Workshop episode completed in 17 actions and 118.911 s,
with all world checks and assessment passing, three no-change results and
four final-choice overrides. The Hollow Hill-specific adapter was unloaded;
the global and normal fallback adapters were used. Forgotten Workshop was not
an explicit scenario in the identified training generators, but shared puzzle
patterns and a single unpaired run limit the conclusion.

Outstanding evidence gaps:

1. A fresh, paired **NPC adapters off versus on** comparison on the current
   controller, using matched scenarios and repeated seeds where feasible.
2. Independent, disagreement-reviewed labels for raw model choices, including
   usefulness and world legality—not just schema validity or brief agreement.
3. Repeated, paired evaluation of DM schedules, including broader irreversible
   failure and critical-event cases.
4. More genuinely held-out scenarios and a clearer account of shared patterns
   between training examples and evaluation.
5. Better evidence about reliability, costs and hardware contention across
   many runs; local execution does not imply free compute.
6. Resolution of the missed provisional targets and known broader test-suite
   failures. Focused Python selection: **91 passed**; the relevant UI test
   selection: **19 passed**, with a successful production build. These are
   not a claim that the full suite passes.

## 11. Article-ready conclusions

### Claims supported by the evidence

- NPCSIM can run an NPC and DM on separately managed local inference services,
  with distinct compatible LoRA adapters and world-validated actions.
- Scoped configuration can select an NPC/scenario adapter without loading
  that adapter for other scenarios.
- The revised system completed Hollow Hill autonomously across five recorded
  bounded-seed episodes, with the world—not the narrative—verifying success.
- The project measured and retained failures, including routing regressions,
  unsupported DM defeat votes, and a model-output timeout.
- Prompt layout, controller recovery, state memory, model serving, and
  instrumentation can all materially affect observed agent behavior.

### Claims to avoid

- “The LoRA solved the adventure” or “the LoRA caused the improvement.”
- “The model independently solved every puzzle” or “the model made no useful
  decisions.” Neither is established by independent turn labels.
- “Dedicated inference is X% faster than the original shared server.” The
  three-prompt comparison included failed, longer shared responses.
- “Five successes prove reliability,” “the DM is reliable,” or “the system
  generalizes to unseen games.”
- “This used Llama 4.” The tested weights were Qwen3 4B; `llama4:8b` was an
  alias.

### Suggested narrative

Start with the limitations of a shared model endpoint and a small NPC that
could perform a simple escape room but struggled with a longer adventure.
Explain the independent local services and optional specialization, then show
the surprise: adding adapters did not immediately solve the complex case.
Follow the evidence through verified state, route and prerequisite handling,
bounded recovery, and the first success. Close with the five-run results and
the continuing tension between a capable model, a helpful planner, and an
authoritative world. The experiment is as much about **measuring which layer
contributed** as it is about local inference.

## Evidence and reproducibility notes

- [Generation 2 plan, acceptance gates, and complete result notes](./ADVENTURE-GENERATION-2-UPDATE-PLAN.md).
- [NPC LoRA experiment and limitations](./data/evaluations/lora-experiment/experiment-results.json).
- [Early Locked Room engine comparison](./data/evaluations/lora-experiment/engine-agent-speed-20261211-104944/results.json).
- [Independent DM experiment](./data/evaluations/dm-lora/experiment-results.json).
- [Planning adapter provenance](./data/evaluations/planning-lora/experiment-result.json).
- [Earlier Hollow Hill adapter-off/on episodes](./data/evaluations/planning-lora/current-context/full-episode-comparison.json).
- [Planning-adapter prompt benchmark](./data/evaluations/planning-lora/current-context/behavioral-benchmark.json).
- [First successful Hollow Hill episode](./data/evaluations/planning-lora/quest-recovery/autonomous-a1d10db4caac44e1ad6116df431addf5.json).
- [Five bounded-seed result details](./ADVENTURE-GENERATION-2-UPDATE-PLAN.md#p5-end-to-end-release-gate).
- Bounded episode traces: [1006](./data/evaluations/planning-lora/quest-recovery/autonomous-gen2-default-seed-1006-bounded-6b0775560bd641d4bfa8580aede4949d.json),
  [1007](./data/evaluations/planning-lora/quest-recovery/autonomous-gen2-default-seed-1007-bounded-7c00bf4090cf4898bc75537790f0c512.json),
  [1008](./data/evaluations/planning-lora/quest-recovery/autonomous-gen2-default-seed-1008-bounded-8c2fbdcb5b854352893ab68a9973c2fe.json),
  [1009](./data/evaluations/planning-lora/quest-recovery/autonomous-gen2-default-seed-1009-bounded-0a6994f520f048bdac48dd60b2e8a050.json),
  [1010](./data/evaluations/planning-lora/quest-recovery/autonomous-gen2-default-seed-1010-bounded-1ee0284856eb4217baa58db28310bc4a.json).
- [Earlier seed-1006 timeout](./data/evaluations/planning-lora/quest-recovery/autonomous-gen2-default-seed-1006-8b6b1e160cbe4972bd89374f046d55bc.json).

Evaluation files are local experiment artifacts and may be ignored by Git.
Some machine-readable reports contain local filesystem paths. Before
publication or sharing, verify which evidence files are available to the
intended reader and review them for environment-specific information.
