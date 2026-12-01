# Millhaven Generation 27 - Independent NPC services

## Goal

Make an individual NPC executable as an independent long-running service with
its own LLM endpoint, while preserving NPCSIM's authoritative shared world,
privacy, determinism, controls and saves. The first implementation extracts one
operator-selected actor. The protocol and registry support moving any actor out,
and later releases can enable additional external actors.

See [the Generation 27 specification](./GENERATION-27-INDEPENDENT-NPC-SERVICES-SPEC.md)
for normative protocol, safety and acceptance requirements.

## Delivery strategy

Generation 27 is split into three increments:

1. **P0 - one external actor, central turn ordering**: validates process,
   endpoint, checkpoint and idempotency boundaries without concurrent world
   mutation.
2. **P1 - event-driven external execution**: lets the external actor sleep and
   wake on relevant events rather than receiving every scheduler poll.
3. **P2 - multiple concurrent cognitive workers**: supports several independent
   services and models with world revision conflict handling.

P0 is the first release gate. P1 and P2 MUST NOT be implemented by weakening P0
privacy, checkpoint or exactly-once behavior.

## Compatibility decision

- Existing in-process execution remains default.
- No existing scenario or save requires an NPC service.
- An external service returns a normal `Decision`; it does not get direct write
  access to the world.
- One actor may be external in Generation 27 P0.
- Any actor ID can be selected; the implementation must not contain a hard-coded
  Millhaven resident exception.
- Any OpenAI-compatible model endpoint may be used per actor. A 3B-4B model is
  the initial local test configuration, not a schema restriction.

## P0.0: Define and test the contracts

### Work

- [ ] Add versioned Pydantic models for `ExternalAgentConfig`, `AgentBinding`,
  `TurnLease`, `TurnLeaseResult`, `CognitiveCheckpoint` and protocol errors.
- [ ] Add `external_agents` to configuration without breaking existing config
  files. Make omitted bindings equivalent to all-in-process execution.
- [ ] Emit the public protocol as JSON Schema and freeze a fixture for version
  `npc-service/0.1`.
- [ ] Add validation for actor identity, URL, environment-variable names,
  timeouts and the one-external-actor P0 limit.
- [ ] Add a protocol test double that can delay, duplicate, reject, restart and
  lose a response without mutating the world.

### Acceptance checks

- Old `data/config.json` shapes load unchanged.
- Unknown actors, duplicate bindings and credential values in the config body
  fail validation clearly.
- The schema round-trips a complete lease and a checkpoint fixture.
- No controller behavior changes when the registry is empty.

## P0.1: Extract the actor decision boundary

### Work

- [ ] Introduce an `AgentExecutor` interface with `execute_lease` and
  `export_checkpoint` operations.
- [ ] Implement `InProcessAgentExecutor` by moving the existing prompt/decision
  call behind the interface without changing prompt content, memory semantics or
  validation.
- [ ] Make the controller request an executor from an actor registry instead of
  calling its single global `Proxy` directly for actor decisions.
- [ ] Keep text generation, completion assessment and dungeon-master calls under
  the coordinator/global proxy in P0.
- [ ] Preserve typed plan execution and deterministic steps after actor
  selection.

### Acceptance checks

- Existing focused controller, proxy and typed-plan tests pass through the new
  interface.
- Internal decisions produce the same action model, prompt, telemetry and events
  for a representative fixture.
- No actor executor can call a world operation directly.

## P0.2: Build the first NPC service

### Work

- [ ] Add a `npc_sim.agent_service` entry point exposing the Generation 27 HTTP
  API on loopback by default.
- [ ] Load one actor configuration and one OpenAI-compatible LLM endpoint.
- [ ] Reuse the existing prompt codec, `Proxy`, private document context and
  `Decision` validation rather than creating a second prompt implementation.
- [ ] Constrain generation with schema JSON mode when the endpoint supports it;
  retain explicit validation when it does not.
- [ ] Store in-flight lease results in a bounded local journal keyed by lease ID.
- [ ] Implement health, lease execution/status and checkpoint load/export
  endpoints with explicit protocol errors.
- [ ] Redact prompts, authorization values and private memory from default logs.

### Acceptance checks

- The service starts with a 3B-4B OpenAI-compatible endpoint and passes its
  readiness check only when the required model is reachable.
- Repeating a completed lease returns the same result.
- A request for the wrong actor or run is rejected.
- Empty or malformed model output produces a visible error, never an action.

## P0.3: Add coordinator-side external execution

### Work

- [ ] Implement `ExternalAgentExecutor` with authenticated health, execute and
  lease-recovery calls.
- [ ] Add a turn broker that creates leases only at an in-process scheduler turn.
- [ ] Require matching run, world, actor, session, observation revision and
  cognitive revision before applying a result.
- [ ] Apply the existing action budget, action-schema, world revision and
  idempotency checks after an external result arrives.
- [ ] Add bounded deadlines for health and leases, distinguishing connection,
  timeout, model and validation errors.
- [ ] Pause safely on an uncertain external response; query lease status before
  any retry or replacement lease.
- [ ] Add no silent in-process fallback for a configured external actor.

### Acceptance checks

- One external actor and the remaining internal actors complete alternating
  turns in the existing shared world.
- A stale lease result, wrong actor, expired lease or changed observation cannot
  mutate the world.
- A lost HTTP response cannot duplicate an effective action.
- Pause/cancel invalidates late results and creates no later lease.

## P0.4: Persist, recover and migrate actor state

### Work

- [ ] Move external actor cognition into a versioned checkpoint while retaining
  an episode-safe mirror in the coordinator.
- [ ] Checkpoint after each confirmed external turn, rejection and wait result.
- [ ] Include external binding and executor health in run diagnostics and
  resumable episode data without persisting tokens.
- [ ] Extend safe save validation to verify every external checkpoint matches the
  saved actor/session identity.
- [ ] Add paused-episode commands to bind, migrate and release one actor.
- [ ] Require explicit operator confirmation before migrating back to in-process
  execution.
- [ ] Restore or reject a checkpoint before creating the actor's next lease.

### Acceptance checks

- Save, stop the coordinator and NPC service, restart both, then continue the
  same run without duplicate action or lost private memory.
- Moving an actor from external to internal and back preserves plan, memory,
  wait and counter state at one safe boundary.
- A checkpoint with the wrong run, actor or predecessor revision is rejected
  while the previous recoverable binding remains intact.

## P0.5: Operator configuration and observability

### Work

- [ ] Add Admin controls to list actors, execution mode, service endpoint health,
  model identifier, lease state and checkpoint sequence.
- [ ] Permit binding/rebinding only while safely paused and with no outstanding
  lease; use confirmation for release or fallback migration.
- [ ] Show a clear unavailable-model/service state and the recovery action.
- [ ] Extend technical events with binding, lease, timeout, retry, checkpoint and
  migration records.
- [ ] Add actor/model labels to existing model-call telemetry while avoiding
  private prompt and credential exposure in the UI.
- [ ] Add a local PowerShell development script for starting one configured NPC
  service and one existing NPCSIM coordinator.

### Acceptance checks

- The operator can select any cast member in a multi-agent scenario for external
  execution; there is no resident-specific branch in the binding UI.
- Player view does not expose service URLs, private checkpoints or credentials.
- Technical view clearly identifies coordinator, model and world latency.
- The local script starts and stops only its specifically identified processes.

## P0 release fixture and quality gates

Use a short frozen Millhaven fixture with at least:

- one successful travel/action sequence;
- one deterministic `plan_steps` sequence;
- one local conversation or notice;
- one timed wait;
- one invalid/stale external decision;
- one delayed response, lost response and process restart.

Run matched in-process and one-external-actor episodes with the same scenario,
seed, action list and clock policy. Behavior does not need identical prose, but
world actions and outcomes must remain legal and privacy-equivalent.

P0 passes only when:

1. Existing in-process suite passes.
2. A 3B-4B endpoint completes the fixture for one selected actor without an
   external larger-model fallback.
3. External and internal actors share one authoritative world and cannot see
   each other's private memory.
4. Duplicate/expired/late lease tests create no duplicate or unauthorized action.
5. Service restart recovery succeeds at both pre-action and post-action uncertain
   boundaries.
6. Save/load and bind/release migration pass without schema errors.
7. Service outage, invalid output and checkpoint mismatch pause visibly.
8. Credentials and private memory are absent from ordinary logs/events.

## P1: Event-driven single external actor

### Work

- [ ] Define personally relevant event subscriptions for the external actor.
- [ ] Let the service remain idle between wake revisions instead of receiving
  scheduler polling requests.
- [ ] Support long-lived service state with a bounded observation cache and the
  same privacy-scoped wake reasons used by in-process agents.
- [ ] Include reconnect cursors and missed-event recovery after broker disconnect.
- [ ] Keep the coordinator authoritative for clock progression and action order.

### Acceptance checks

- The external actor receives no lease for unrelated private events or unchanged
  timers.
- Reconnect neither duplicates nor omits a relevant wake.
- Model-call count falls without changing visible world outcomes or increasing
  missed deadlines.

## P2: Multiple independent real-time NPC workers

### Work

- [ ] Remove the one-external-actor configuration limit after P0/P1 recovery
  tests pass.
- [ ] Allow multiple model calls to run concurrently, with a separate lease per
  actor and service.
- [ ] Define world optimistic revision checks and deterministic rejection/order
  rules for simultaneous action intents.
- [ ] Add event-bus transport with replay, acknowledgements and at-least-once
  delivery compensated by idempotent consumers.
- [ ] Add per-actor budgets and concurrency controls, plus a global model/GPU
  admission limit.
- [ ] Document local deployments using separate model processes, a shared
  inference server, or shared weights with per-NPC adapters.
- [ ] Validate deterministic replay with two or more workers producing actions
  concurrently.

### Acceptance checks

- Two or more independently hosted NPCs make decisions concurrently without
  lost, duplicate or unordered effective actions.
- A stale competing action is explicitly rejected/replanned against a new world
  observation.
- Inventory, money, locations and communication ledgers remain conserved.
- Event replay produces the same authoritative world transitions and action
  sequence.

## Model and runtime investigation

This is a measured implementation track, not a prerequisite assumption:

- [ ] Benchmark one 3B and one 4B candidate at representative observation and
  memory sizes, recording context tokens, generation time, latency and memory.
- [ ] Compare unstructured JSON, provider JSON mode and schema-constrained
  generation for valid-decision rate.
- [ ] Measure one model process per NPC versus one shared inference server.
- [ ] Test compatible per-NPC adapters without claiming cross-runtime model
  compatibility before evidence.
- [ ] Set a bounded repair count and compare it with direct safe pause/replan.
- [ ] Escalate to a larger model only through explicit configuration or a
  documented hybrid policy; do not silently switch endpoints or models.

## Telemetry and performance gates

Record these dimensions per actor and model endpoint:

- queue wait;
- prompt construction;
- model first-token and total latency;
- prompt/completion tokens and provider cache reads;
- invalid/repair rate;
- action validation rejection rate;
- lease timeout/recovery rate;
- checkpoint size and recovery time;
- VRAM, shared system-memory use and concurrent requests;
- world clock seconds advanced during a decision.

The first target is reliable isolation and recovery, not a fixed throughput.
Establish a baseline for NPCSIM before assigning a production concurrency limit.

## Suggested implementation order

1. Contracts and fixtures.
2. Executor abstraction with internal implementation.
3. External NPC service and fake LLM tests.
4. Coordinator integration with in-process world.
5. Lease/idempotency fault-injection tests.
6. Checkpoint/save/restart/migration tests.
7. Admin visibility and local startup tooling.
8. One real 3B-4B Millhaven run and evidence.
9. P1 event wakes.
10. P2 multiple concurrent workers.

## Non-regression and release evidence

- [ ] Existing scenario generation, saves, admin controls and story output.
- [ ] Existing actor privacy and private-document boundaries.
- [ ] Existing in-process round-robin and village scheduling.
- [ ] Existing typed-plan execution and anti-idle behavior.
- [ ] Existing idempotent world-action and save validation behavior.
- [ ] Test transcript for the one-external-agent happy path.
- [ ] Fault-injection transcript for timeout, restart, stale lease and migration.
- [ ] Small-model quality/cost report with representative prompts and metrics.
- [ ] Update `README.md` with the optional one-agent service workflow only after
  the P0 release passes.
