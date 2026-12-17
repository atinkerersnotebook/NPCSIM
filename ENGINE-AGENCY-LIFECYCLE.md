# NPCSIM Engine, Agency, Planning, and Evaluation

This document describes how the world engine, NPC agency, optional reflection,
per-turn planning, and evaluation fit together. It uses the repository's agency
terms and design contracts. In particular, reflective agency is experimental;
its intended guarantees are described in [Generation 31](GENERATION-31-DEVELOPMENT-PLAN.md)
and should not be read as proof that every evaluation gate has passed.

## The Core Boundary

The engine owns world state and rules. It applies actions and reports
authoritative outcomes. The controller gathers observations, enforces protocol
and run limits, and coordinates model calls. The NPC owns its action choice in
agency modes. Reflection can help the NPC reconsider, but cannot take ownership
of the choice.

```text
World observation and earned history
                |
                v
     Pre-decision context and menu
                |
                v
       NPC agency proposal
                |
        optional reflection
                |
                v
 Protocol and world-law validation
                |
                v
     World applies the action
                |
                v
 Authoritative result and evaluation
                |
                +----> next decision, completion, or stop
```

NPC-facing facts must be earned from the current episode: observations, action
results, advertised actions, inventory, and the NPC's own notes. Scenario ground
truth that has not been observed is not decision context.

## Per-Turn Lifecycle

### 1. Observe and check the goal

The controller requests a fresh world observation, records it in episode
memory, and updates the available context. Before asking for another decision,
it asks the world to verify whether the objective is already complete. The
world's verification, not an NPC claim, determines completion.

### 2. Pre-planning and decision context

Pre-planning is the preparation that happens before an action is selected. It
should make the decision legible without smuggling in an answer:

1. Summarize the current observation, inventory, pending and completed goal
   checks, relevant prior outcomes, and known constraints.
2. Keep identifiers and claims tied to earned observations or currently
   advertised actions.
3. In directed mode, prepare the applicable objective/dependency guidance.
   This mode may include a controller-guided step.
4. In agency modes, provide the agency policy's permitted action menu and
   earned evidence. Do not send a controller-authored next action as if the NPC
   chose it.
5. Record the decision context and model request so the run can be inspected
   later.

The exact amount of assistance depends on policy. The legacy `agency` policy
may add neutral steering, safety, and progress aids. `strict_agency` is the
law-only baseline: it provides the complete world-legal menu and earned facts,
without ranking, policy vetoes, or a controller fallback. See
[Generation 29](GENERATION-29-DEVELOPMENT-PLAN.md) and
[Generation 30](GENERATION-30-DEVELOPMENT-PLAN.md) for the policy evolution.

### 3. Agency chooses

The NPC selects one action from the options it was given and may author or
revise its own dependency plan. The controller checks response schema, action
legality, and evidence references. Those checks protect the protocol and world
rules; they must not quietly replace the NPC's policy decision.

The controller may record a deterministic solver's choice for comparison, but
that choice is measurement data, not a recommendation sent to the NPC. The
engine remains the final authority on whether an action can be applied.

### 4. Optional reflection

Reflective agency adds a bounded self-review after the NPC proposes an action.
The intended Generation 31 loop is:

1. The NPC proposes an action from the full legal menu.
2. A deterministic trigger checks for an earned reason to reconsider, such as
   repeating an unchanged inspection or retrying a known-failed interaction.
3. If no trigger applies, the proposal proceeds without a reflection call.
4. If triggered, the reflection model sees the proposal, its evidence, prior
   outcomes, relevant patterns, and the same complete legal menu.
5. A valid alternative is still checked against the protocol and trigger
   rules. Reflection is bounded to at most two passes per turn.
6. If review fails, is incoherent, or offers no useful valid alternative, the
   original NPC proposal is used and the skipped review is recorded.

Reflection is advisory, not a mandatory gate. It cannot narrow the legal menu,
invent an action, issue a controller action, or stop the episode solely because
the review failed. The selected action identity is what matters; a separate
approval flag is diagnostic only.

### 5. Execute and reconcile

After validation, the controller sends the selected action to the world. The
world applies its rules and returns an authoritative result and state change.
The controller then records the request/result pair, updates earned history,
and reconciles NPC-authored plans against the new world state. Plans whose
requirements changed or were satisfied are revised or removed; the controller
does not rewrite them into a new action choice.

### 6. Post-action evaluation

Post-action evaluation answers two different questions:

- **What happened in the world?** Use the authoritative action result, updated
  observation, and world goal evaluation to determine progress, blockers, and
  completion.
- **How well did the decision process work?** Record decision validity,
  repetition, model calls, controller-issued actions, and relevant resource
  use. Keep protocol failures distinct from world failures and model-policy
  failures.

If the goal is still active, the next turn begins with a fresh observation. If
the world confirms completion or a terminal failure, the episode stops with
that verified result. Budget and operational safeguards remain controller
responsibilities and are not NPC decisions.

## Post-Run Evaluation

Run-level evaluation checks whether an engine or policy change improved
behavior without weakening correctness or autonomy. Useful measures include:

- authoritative completion and assessment;
- actions to completion, repeated-action loops, and invalid outputs;
- controller-issued actions, which should remain zero for strict agency;
- model calls, tokens, and latency;
- whether every NPC-facing fact was earned and every selected action was
  available under the run's policy.

Compare policies or models with the same scenario, observations, seeds, and
configuration where possible. Inspect event history and the frozen scenario
alongside aggregate scores so a better score cannot hide a change in evidence
or controller behavior. Use the ordered scenario gates in
[ENGINE-TEST-STANDARD.md](ENGINE-TEST-STANDARD.md); automated tests and scenario
runs cover different parts of the engine and do not replace one another.

## Quick Responsibility Check

| Stage | Owner | Must not do |
| --- | --- | --- |
| World rules and state | World engine | Accept an outcome that contradicts its rules |
| Observation and protocol | Controller | Reveal unearned scenario facts |
| Action selection | NPC in agency modes | Delegate its choice to a hidden solver |
| Reflection | NPC self-review, when enabled | Become mandatory or issue a controller action |
| Goal completion | World evaluation | Trust model assertion in place of verification |
| Run assessment | Evaluation tooling/operator | Conflate model, controller, and world failures |