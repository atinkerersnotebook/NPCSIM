# Generation 27 - Independent NPC services specification

## Purpose

Generation 27 introduces opt-in execution of any NPC as an independent service.
The world remains authoritative and shared. The first delivery moves exactly one
selected NPC out of the central controller while all other NPCs retain their
current in-process execution.

This generation changes NPC execution ownership, not simulation rules. It must
not grant an NPC hidden knowledge, allow duplicate actions, or require a
particular model size or inference server. A 3B-4B model, a larger model, or a
remote model endpoint may be selected per NPC service.

## Goals

1. Let an operator bind any actor in an episode to an external NPC service.
2. Start safely with one externally executed actor and zero external actors as
   the backward-compatible default.
3. Give each NPC service its own private identity, memory, planning state and LLM
   endpoint.
4. Keep world validation, inventory, clock, movement, communication and action
   ordering authoritative in one world service.
5. Support later movement of additional actors to independent services without
   changing the external protocol or world rules.
6. Preserve pause, step, save, load, restart, diagnostics and operator controls.
7. Support model endpoints with only OpenAI-compatible chat/completions and
   model-list operations in the first slice.

## Non-goals

- Running one copied authoritative world per NPC.
- Making a world actor's private state visible to other NPCs or model endpoints.
- Depending on a single commercial model, model server, quantization or GPU
  runtime.
- Providing unrestricted internet access or arbitrary tool access to an NPC.
- Replacing deterministic world validation with model judgment.
- Guaranteeing real-time wall-clock reaction under arbitrary model latency.
- Implementing all possible external-agent concurrency in the first slice.

## Terms

- **Coordinator**: the existing NPCSIM controller, responsible for episode
  control, run state, action ordering and shared event records.
- **World service**: the authoritative process implementing observations and
  world transitions. It remains shared by every actor.
- **NPC service**: a long-running process that owns one actor's cognitive turn
  loop and LLM requests.
- **External actor**: an actor whose cognitive work is leased to an NPC service.
- **Internal actor**: an actor whose cognitive work remains in the coordinator.
- **Turn lease**: an idempotent, expiring grant for one actor to produce one
  decision or deterministic wait result.
- **Cognitive checkpoint**: the actor's private memory, plans, wait state,
  counters and last processed event revision.

## Current constraints

The current controller owns one asynchronous worker, selects an actor for each
turn, and stores separate per-actor memory in its `agents` map. The built-in MCP
world permits actor selection, but its server mutates one selected binding and
the current multi-agent mode assumes a single local process.

Generation 27 MUST therefore not give multiple client processes ownership of the
same mutable MCP connection. The coordinator MUST continue to serialize world
operations in the first slice. Independent NPC services receive actor-scoped
observations and return decisions; they do not mutate the world directly.

## Target architecture

```mermaid
flowchart LR
    UI[Player / Admin / API] --> CO[Coordinator]
    CO --> WS[Authoritative World and Clock]
    CO --> IS[Internal NPC Execution]
    CO <--> BR[External NPC Broker]
    BR <--> NS[NPC Service: selected actor]
    NS --> LM[Configured LLM endpoint]

    WS --> CO
    NS --> CK[Private Cognitive Checkpoint]
    CO --> EE[Canonical Events and Episode Save]
```

In later phases, the broker may lease multiple actors concurrently:

```mermaid
flowchart LR
    CO[Coordinator / World Ordering] <--> B[Event and Turn Broker]
    B <--> N1[NPC A Service]
    B <--> N2[NPC B Service]
    B <--> NN[NPC N Service]
    N1 --> L1[LLM A]
    N2 --> L2[LLM B]
    NN --> LN[LLM N]
```

## Normative requirements

### REQ-001: Opt-in actor binding

- `in-process` MUST remain the default execution mode.
- The configuration MUST identify an external binding by stable `actor_id`.
- An operator MUST be able to bind and release any actor without editing that
  actor's documents or profile.
- An episode MUST reject an unknown actor, duplicate binding or endpoint with an
  invalid scheme.
- The first release MUST permit at most one external actor per episode. This is
  a configuration limit, not a protocol limit.
- Binding changes while a run is active MUST be rejected unless the episode is
  safely paused and no turn lease is outstanding.

### REQ-002: Per-agent model configuration

An external binding MUST allow these independent settings:

- `endpoint` and optional model identifier;
- timeout, token environment variable and response format;
- local service base URL;
- authentication token environment variable for the NPC service;
- health-check and turn lease timeouts;
- model generation limits and retry policy;
- optional profile or LoRA adapter identifier, if supported by the endpoint.

The NPC service MUST NOT store credentials in run files, events or logs. A run
save MAY store the endpoint, model name and environment-variable name; it MUST
NOT store the environment-variable value.

An internal actor MAY continue using the existing global proxy configuration.

### REQ-003: Coordinator ownership

The coordinator MUST remain authoritative for:

- actor turn selection in the first slice;
- pause, resume, step, cancel and run completion;
- acquiring and validating NPC service turn leases;
- applying or rejecting every world action;
- action and model budgets;
- canonical event order;
- completion review and final narrative events;
- episode saves and restores.

An NPC service MUST NOT write directly to world-state files, run files, the
event store or another actor's checkpoint.

### REQ-004: Exactly-once effective actions

- Every turn lease MUST have a stable unique ID, run ID, world ID, actor ID,
  session ID, cognitive checkpoint revision and world-observation revision.
- A repeated request with the same lease ID MUST return the same recorded result
  or an explicit `completed`/`expired` state.
- The coordinator MUST reject a decision whose lease is expired, belongs to a
  different episode/actor, or refers to an outdated observation revision.
- The coordinator MUST submit at most one effective world action for a lease.
- A transport timeout is not evidence that the worker or world did not complete
  its operation. Recovery MUST query lease and action status before retrying.
- World actions MUST retain the existing request-ID idempotency checks.

### REQ-005: Privacy boundary

The turn envelope for actor A MUST contain only:

- A's persona/profile and permitted public/private documents;
- A's actor-scoped observation and available actions;
- A's goal, memory, plan and prior-action feedback;
- the shared clock fields already available to A;
- bounded protocol/control metadata needed to execute the turn.

The envelope MUST NOT contain the full world state, another actor's memory,
another actor's private documents, hidden scenario details, global model
credentials or privileged operator state.

An NPC service authentication token MUST authorize only its configured actor
and run. The world service and admin API MUST reject actor impersonation.

### REQ-006: Decision contract

The first external worker response MUST be compatible with the existing
`Decision` model:

- `action_id` and `arguments`;
- `justification`, `expected_outcome` and optional `subgoal`;
- optional `plan_steps` using the existing typed plan contract.

The service MAY additionally return cognitive-checkpoint updates and diagnostics
separated from the decision. World validation remains the final gate.

The coordinator MUST apply the same invalid-action recovery and deterministic
typed-plan behavior to external and internal decisions.

### REQ-007: NPC service API

The first version of the service protocol is `npc-service/0.1` and MUST expose:

| Method and path | Purpose |
|---|---|
| `GET /health` | Readiness, protocol version, actor capability and model endpoint health |
| `GET /npc/{actor_id}` | Bound actor metadata without private memory |
| `POST /leases/{lease_id}/execute` | Execute one idempotent cognitive turn |
| `GET /leases/{lease_id}` | Recover status/result after an uncertain response |
| `POST /checkpoint/load` | Load a trusted actor checkpoint during controlled recovery |
| `POST /checkpoint/export` | Export the actor checkpoint for episode save/failover |

The service MUST return explicit machine-readable errors for unavailable model,
invalid checkpoint, actor mismatch, expired lease, malformed model output and
cancelled execution. Broad catches that turn an error into a fabricated decision
are prohibited.

### REQ-008: Liveness and cancellation

- The coordinator MUST health-check an external service before moving an actor
  to external execution and before resuming after a service restart.
- Each lease MUST have a monotonic deadline measured in wall time.
- Pause MUST prevent new leases and cancel or mark any outstanding lease as
  invalid. The model process MAY finish internally, but its late result MUST
  NOT be applied.
- Service or model unavailability MUST pause safely at the last confirmed world
  action boundary unless the operator explicitly chooses a different policy.
- The first slice MUST NOT silently route an external actor back to the global
  model. Failover to in-process mode requires explicit operator confirmation and
  a current cognitive checkpoint.

### REQ-009: Checkpointing and migration

An external actor checkpoint MUST contain a version, actor/run identity, sequence
number, memory, plan, wait state, counters and last accepted world/action
revision. It MUST NOT contain hidden world state.

Checkpoint boundaries MUST occur:

- after every accepted or rejected action is confirmed;
- after an external actor service returns a deterministic result;
- before a binding change;
- before pause, save, shutdown and explicit migration.

Migration into or out of an external service MUST occur only while paused at a
safe boundary. The coordinator MUST verify the checkpoint actor, run, revision
and schema before activation. Failed migration MUST leave the previous binding
and checkpoint recoverable.

### REQ-010: Event and diagnostic visibility

The canonical event stream MUST record, at minimum:

- external binding and unbinding;
- service health/connectivity transitions;
- lease creation, completion, expiry and cancellation;
- model endpoint and selected model identifier, without credentials;
- model request timing, token/use telemetry when available and retry count;
- checkpoint sequence and migration outcome;
- the same observation, decision and action-result semantics used by internal
  actors.

Operator diagnostics MUST distinguish coordinator delay, queue delay, model
latency, validation failure and world-action latency.

### REQ-011: Small-model compatibility

The worker and protocol MUST permit a 3B-4B decision model without requiring a
large-model fallback. The system SHOULD use:

- bounded, self-contained context;
- strict JSON/schema-constrained generation where supported;
- advertised actions and typed plan steps;
- concise memory and observation projections;
- deterministic validation and bounded repair attempts;
- the coordinator's existing deterministic execution for routine follow-through.

Invalid JSON, unsupported action IDs or repeated stale decisions MUST pause or
surface as worker errors according to the same safeguards as internal execution.
The system MUST NOT invent a valid action merely because a smaller model failed.

### REQ-012: Real-time readiness

The first slice retains the current shared clock and turn scheduler. Independent
execution MUST establish service and lease boundaries without requiring the
clock to move independently per NPC.

A later concurrent phase MAY wake several external NPCs from personally relevant
events. It MUST introduce a world revision/optimistic-action contract so competing
actions are serialized or rejected, and it MUST preserve deterministic event
replay. Multiple inference calls may run concurrently while world transitions
remain serialized in the world service.

### REQ-013: Backward compatibility

- Existing scenarios, profiles, saves and in-process runs MUST work without an
  external-agent configuration.
- New run/save fields MUST be optional and versioned.
- Old saves MUST reopen in `in-process` mode unless they contain a complete and
  healthy external binding.
- Existing controller decision, prompt, action and persistence tests MUST remain
  valid for internal actors.
- Removing a worker configuration MUST not alter authoritative world state.

## Proposed configuration

```json
{
  "external_agents": {
    "jory": {
      "service_url": "http://127.0.0.1:9101",
      "service_token_environment": "NPCSIM_JORY_SERVICE_TOKEN",
      "llm": {
        "base_url": "http://127.0.0.1:9911/v1",
        "model": "qwen3-4b",
        "token_environment": "NPCSIM_JORY_LLM_TOKEN",
        "timeout_seconds": 30
      }
    }
  }
}
```

The exact location of this model MAY be adjusted to existing `AppConfig` patterns,
but actor bindings MUST remain separate from persona/profile assignment.

## Turn lease example

```json
{
  "protocol": "npc-service/0.1",
  "lease_id": "01J...",
  "run_id": "...",
  "world_id": "...",
  "actor_id": "jory",
  "session_id": "...",
  "expires_at": "2026-11-30T14:00:00Z",
  "observation_revision": "...",
  "cognitive_revision": 42,
  "goal": {},
  "observation": {},
  "memory": {},
  "typed_plan": [],
  "operation": "decide"
}
```

The example is illustrative. Public schemas MUST be Pydantic models and emitted
as JSON Schema for tests and operators.

## Safe failure behavior

| Condition | Required behavior |
|---|---|
| Service unavailable before resume | Keep paused; show health error |
| Service lost during model call | Do not apply the uncertain result; recover lease status first |
| Model returns empty/invalid output | Record explicit worker error; bounded retry policy; pause at safe boundary |
| Observation revision changed | Reject decision and request a fresh observation/lease |
| Lease expires | Ignore late result; create no world action |
| World action is committed but response is lost | Recover by request ID/result ledger; do not resubmit effectively |
| Checkpoint mismatch | Refuse migration and preserve prior binding |
| Service returns another actor | Reject as protocol/authentication failure |
| Operator cancels episode | Reject outstanding and future leases |

## Hardware guidance

The architecture MUST not hard-code 64 GB VRAM or a 40 GB RAM assumption. It
should support one loaded 3B-4B model at first, then multiple model processes or a
shared inference server. Deployment guidance SHOULD measure weight memory, KV
cache, context size, concurrent slots, tokens/second and latency instead of
claiming a fixed number of supported agents.

## Security and deployment

- Bind local NPC services to loopback by default.
- Require authentication before accepting any non-loopback service binding.
- Keep the actor service separate from the admin API.
- Redact authorization headers, token values and private prompt bodies from
  logs by default.
- Permit only the configured model endpoint; do not expose shell, code editing,
  filesystem or unrestricted MCP tools to an NPC service.
- Treat all model output as untrusted data and validate it before use.

## Acceptance criteria

1. With no external binding, an existing multi-agent Millhaven run behaves as
   before and all existing focused tests pass.
2. An operator can select any one actor, start its service, and bind it while the
   episode is safely paused.
3. The selected actor completes successive model decisions through its dedicated
   3B-4B endpoint; other actors continue in-process.
4. The selected actor's private checkpoint is saved, service-restarted and
   recovered without losing or duplicating an action.
5. The same actor can be moved back in-process at a safe checkpoint.
6. A stale, repeated, expired or actor-mismatched lease cannot mutate the world.
7. Service/model outage pauses safely with a visible reason and no fabricated
   decision.
8. Admin diagnostics identify which execution mode and model produced each
   model decision without revealing private state or credentials.
9. Running one 3B-4B endpoint and one external actor does not require an
   independent world process per NPC.

