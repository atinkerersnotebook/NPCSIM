import argparse
import asyncio
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.responses import HTMLResponse

from npc_sim.models import (
    CognitiveCheckpoint,
    NpcServiceError,
    ProxyConfig,
    TurnLease,
    TurnLeaseResult,
)
from npc_sim.proxy import EmptyModelResponse, Proxy


def create_app(*, actor_id: str, proxy_config: ProxyConfig, service_token: str | None = None,
               scenario_id: str | None = None) -> FastAPI:
    app = FastAPI(title=f"NPCSIM {actor_id} service")
    app.state.actor_id = actor_id
    app.state.proxy_config = proxy_config
    app.state.proxy = Proxy(proxy_config)
    app.state.results: dict[str, TurnLeaseResult] = {}
    app.state.usage: dict[str, dict[str, int]] = {}
    app.state.checkpoint: CognitiveCheckpoint | None = None
    app.state.running: dict[str, asyncio.Task[TurnLeaseResult]] = {}
    app.state.service_token = service_token
    app.state.started_at = datetime.now(timezone.utc).isoformat()
    app.state.activity: list[dict[str, Any]] = []
    app.state.current: dict[str, Any] = {
        "state": "idle",
        "goal": None,
        "location": None,
        "narrative": None,
        "available_actions": [],
        "decision": None,
        "last_result": None,
    }

    def observation_view(lease: TurnLease) -> dict[str, Any]:
        observation = lease.observation
        self_state = observation.get("self") or {}
        location = observation.get("location") or {}
        return {
            "actor_id": self_state.get("actor_id"),
            "location_id": self_state.get("location_id") or location.get("id"),
            "location_description": location.get("description"),
            "narrative": observation.get("narrative"),
            "available_actions": [
                {
                    "id": action.get("id"),
                    "description": action.get("description"),
                    "availability": action.get("availability"),
                }
                for action in observation.get("actions", [])
            ],
            "inventory": self_state.get("inventory", []),
            "visible_entities": [
                {"id": entity.get("id"), "description": entity.get("description")}
                for entity in observation.get("visible_entities", [])
            ],
        }

    def record(event: str, **details: Any) -> None:
        app.state.activity.append({
            "at": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **details,
        })
        del app.state.activity[:-100]

    def authorize(authorization: str | None) -> None:
        if app.state.service_token and authorization != f"Bearer {app.state.service_token}":
            raise HTTPException(status_code=401, detail="Invalid NPC service token")

    @app.get("/health")
    async def health(authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            models = await app.state.proxy.models()
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as error:
            raise HTTPException(status_code=503, detail=f"NPC model endpoint unavailable: {error}") from error
        selected_model = app.state.proxy_config.model_for("decision")
        if selected_model and selected_model not in models:
            raise HTTPException(status_code=503, detail=f"NPC model is not loaded: {selected_model}")
        return {
            "status": "ready",
            "protocol": "npc-service/0.1",
            "actor_id": app.state.actor_id,
            "model": selected_model or (models[0] if len(models) == 1 else None),
            "base_url": app.state.proxy_config.base_url,
            "scenario_id": scenario_id,
        }

    @app.get("/npc/{requested_actor}")
    async def npc(requested_actor: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        if requested_actor != app.state.actor_id:
            raise HTTPException(status_code=404, detail="This service is bound to another actor")
        return {"actor_id": app.state.actor_id, "protocol": "npc-service/0.1"}

    async def execute(lease: TurnLease) -> TurnLeaseResult:
        started = time.monotonic()
        record("lease_started", lease_id=lease.lease_id, run_id=lease.run_id,
               observation_revision=lease.observation_revision, model=lease.model,
               location_id=(lease.observation.get("self") or {}).get("location_id"))
        base = {
            "lease_id": lease.lease_id, "run_id": lease.run_id,
            "world_id": lease.world_id, "actor_id": lease.actor_id,
        }
        if lease.actor_id != app.state.actor_id:
            result = TurnLeaseResult(**base, status="failed", error=NpcServiceError(
                code="actor_mismatch", message="Lease actor does not match this service"))
            record("lease_failed", lease_id=lease.lease_id,
                   error="actor_mismatch", latency_ms=round((time.monotonic() - started) * 1000))
            return result
        if scenario_id is not None and lease.scenario_id != scenario_id:
            result = TurnLeaseResult(**base, status="failed", error=NpcServiceError(
                code="scenario_mismatch",
                message="Synchronize NPC services for this scenario before making decisions.",
                retryable=False))
            record("lease_failed", lease_id=lease.lease_id, error="scenario_mismatch")
            return result
        app.state.current.update({
            "state": "thinking",
            "lease_id": lease.lease_id,
            "run_id": lease.run_id,
            "goal": lease.goal.get("objective"),
            **observation_view(lease),
            "mode": lease.memory.get("mode"),
            "objectives": lease.memory.get("objectives", []),
            "available_skills": lease.available_skills,
            "decision": None,
            "last_result": None,
        })
        model = lease.model or app.state.proxy_config.model_for("decision")
        if not model:
            result = TurnLeaseResult(**base, status="failed", error=NpcServiceError(
                code="model_unavailable", message="No decision model is configured", retryable=False))
            record("lease_failed", lease_id=lease.lease_id,
                   error="model_unavailable", latency_ms=round((time.monotonic() - started) * 1000))
            app.state.current.update(state="failed", last_result="model_unavailable")
            return result
        try:
            messages = list(lease.messages)
            if lease.available_skills:
                messages.append({
                    "role": "system",
                    "content": (
                        "Verified NPC skills are available for the current world state. They are "
                        "evidence-backed procedures, not commands: choose the first applicable step "
                        "only when its preconditions match the current observation and advertised "
                        "actions. Prefer a matching skill to inventing a new procedure. The world "
                        "engine will still validate and apply the selected action.\n"
                        + json.dumps(lease.available_skills, ensure_ascii=True, separators=(",", ":"))
                    ),
                })
            request_view = {
                "lease_id": lease.lease_id,
                "model": model,
                "messages": messages,
                "decision_seed": lease.decision_seed,
            }
            app.state.current["model_request"] = request_view
            record("model_request_sent", **request_view)
            if lease.decision_seed is None:
                decision, metadata = await app.state.proxy.choose(
                    model, messages, lease.lease_id, app.state.proxy_config.timeout_seconds)
            else:
                decision, metadata = await app.state.proxy.choose(
                    model, messages, lease.lease_id, app.state.proxy_config.timeout_seconds,
                    seed=lease.decision_seed)
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as error:
            retryable = isinstance(error, (httpx.RequestError, EmptyModelResponse))
            if isinstance(error, httpx.HTTPStatusError):
                retryable = error.response.status_code in {408, 429} or error.response.status_code >= 500
            code = "model_unavailable" if isinstance(error, (httpx.RequestError, httpx.HTTPStatusError)) \
                else "invalid_model_output"
            message = str(error) or f"{type(error).__name__} while contacting the NPC model"
            result = TurnLeaseResult(**base, status="failed", error=NpcServiceError(
                code=code,
                message=message, retryable=retryable))
            record("lease_failed", lease_id=lease.lease_id, error=code, detail=message,
                   latency_ms=round((time.monotonic() - started) * 1000))
            app.state.current.update(state="failed", last_result=code)
            return result
        usage = metadata.get("usage")
        if isinstance(usage, dict):
            reported = {key: value for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                        if isinstance((value := usage.get(key)), int) and not isinstance(value, bool) and value >= 0}
            if reported:
                app.state.usage[lease.lease_id] = reported
        checkpoint = CognitiveCheckpoint(
            run_id=lease.run_id, world_id=lease.world_id, actor_id=lease.actor_id,
            session_id=lease.session_id, revision=lease.cognitive_revision + 1,
            predecessor_revision=lease.cognitive_revision,
            observation_revision=lease.observation_revision,
            memory=lease.memory, goal=lease.goal,
        )
        app.state.checkpoint = checkpoint
        result = TurnLeaseResult(
            **base, status="completed", decision=decision, checkpoint=checkpoint,
            model=model, model_calls=1)
        record("decision_completed", lease_id=lease.lease_id, action_id=decision.action_id,
               subgoal=decision.subgoal, model=model, checkpoint_revision=checkpoint.revision,
               arguments=decision.arguments, justification=decision.justification,
               expected_outcome=decision.expected_outcome, plan=decision.plan,
               latency_ms=round((time.monotonic() - started) * 1000))
        app.state.current.update(
            state="decision_ready",
            decision={
                "action_id": decision.action_id,
                "arguments": decision.arguments,
                "subgoal": decision.subgoal,
                "justification": decision.justification,
                "expected_outcome": decision.expected_outcome,
                "plan": decision.plan,
                "plan_steps": [step.model_dump(mode="json") for step in decision.plan_steps],
            },
            available_skills=lease.available_skills,
            last_result="completed",
        )
        return result

    async def execute_cached(lease: TurnLease) -> TurnLeaseResult:
        try:
            result = await execute(lease)
            app.state.results[lease.lease_id] = result
            return result
        finally:
            app.state.running.pop(lease.lease_id, None)

    @app.post("/leases/{lease_id}/execute", response_model=TurnLeaseResult)
    async def execute_lease(lease_id: str, lease: TurnLease, response: Response,
                            authorization: str | None = Header(default=None)):
        authorize(authorization)
        if lease.lease_id != lease_id:
            raise HTTPException(status_code=400, detail="Lease path and body IDs differ")
        existing = app.state.results.get(lease_id)
        if existing is not None:
            if lease_id in app.state.usage:
                response.headers["X-NPCSIM-Usage"] = json.dumps(app.state.usage[lease_id], separators=(",", ":"))
            return existing
        existing_task = app.state.running.get(lease_id)
        if existing_task is None:
            existing_task = asyncio.create_task(execute_cached(lease))
            app.state.running[lease_id] = existing_task
        result = await asyncio.shield(existing_task)
        if lease_id in app.state.usage:
            response.headers["X-NPCSIM-Usage"] = json.dumps(app.state.usage[lease_id], separators=(",", ":"))
        return result

    @app.get("/leases/{lease_id}", response_model=TurnLeaseResult)
    async def get_lease(lease_id: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        result = app.state.results.get(lease_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Lease not found")
        return result

    @app.post("/leases/{lease_id}/acknowledge")
    async def acknowledge_lease(lease_id: str, acknowledgement: dict[str, Any],
                                authorization: str | None = Header(default=None)):
        authorize(authorization)
        result = app.state.results.get(lease_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Lease not found")
        observation = acknowledgement.get("observation") or {}
        self_state = observation.get("self") or {}
        location = observation.get("location") or {}
        outcome = acknowledgement.get("outcome")
        memory = acknowledgement.get("memory")
        if memory is not None:
            if not isinstance(memory, dict):
                raise HTTPException(status_code=422, detail="Acknowledgement memory must be an object")
            checkpoint = app.state.checkpoint
            if (checkpoint is not None and result.checkpoint is not None
                    and checkpoint.run_id == result.run_id
                    and checkpoint.actor_id == result.actor_id
                    and checkpoint.revision == result.checkpoint.revision):
                checkpoint = checkpoint.model_copy(update={
                    "memory": memory,
                    "observation_revision": str(
                        observation.get("observation_revision") or checkpoint.observation_revision),
                })
                app.state.checkpoint = checkpoint
        app.state.current.update({
            "state": "action_applied" if outcome == "APPLIED" else "action_not_applied",
            "last_result": outcome,
            "last_result_code": acknowledgement.get("code"),
            "last_result_explanation": acknowledgement.get("explanation"),
            "location_id": self_state.get("location_id") or location.get("id"),
            "location_description": location.get("description"),
            "narrative": observation.get("narrative") or app.state.current.get("narrative"),
            "available_actions": [
                {"id": action.get("id"), "description": action.get("description"),
                 "availability": action.get("availability")}
                for action in observation.get("actions", [])
            ],
            "inventory": self_state.get("inventory", app.state.current.get("inventory", [])),
            "visible_entities": [
                {"id": entity.get("id"), "description": entity.get("description")}
                for entity in observation.get("visible_entities", [])
            ],
            "mode": memory.get("mode") if isinstance(memory, dict) else app.state.current.get("mode"),
            "objectives": (memory.get("objectives", [])
                          if isinstance(memory, dict) else app.state.current.get("objectives", [])),
        })
        record("action_result", lease_id=lease_id, outcome=outcome,
               code=acknowledgement.get("code"), explanation=acknowledgement.get("explanation"),
               location_id=app.state.current.get("location_id"))
        return {"acknowledged": True}

    @app.get("/api/status")
    async def status(authorization: str | None = Header(default=None)):
        authorize(authorization)
        checkpoint = app.state.checkpoint
        completed = list(app.state.results.values())
        return {
            "actor_id": app.state.actor_id,
            "protocol": "npc-service/0.1",
            "status": "ready",
            "started_at": app.state.started_at,
            "model": app.state.proxy_config.model_for("decision"),
            "model_base_url": app.state.proxy_config.base_url,
            "active_leases": sorted(app.state.running.keys() - app.state.results.keys()),
            "completed_leases": len(completed),
            "failed_leases": sum(result.status == "failed" for result in completed),
            "checkpoint_revision": checkpoint.revision if checkpoint else None,
            "checkpoint_observation_revision": checkpoint.observation_revision if checkpoint else None,
            "current": dict(app.state.current),
            "activity": list(reversed(app.state.activity[-100:])),
        }

    @app.get("/admin", response_class=HTMLResponse)
    async def admin(authorization: str | None = Header(default=None)):
        authorize(authorization)
        actor = app.state.actor_id
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{actor.title()} NPC monitor</title>
<style>
:root {{ color-scheme: dark; font-family: Inter, system-ui, sans-serif; background:#111318; color:#e8ebf0; font-size:14px }}
body {{ margin:0 }} main {{ width:100%; box-sizing:border-box; padding:12px }}
h1 {{ margin:0; font-size:1.6rem; text-transform:capitalize }} h2 {{ margin:0 0 8px; font-size:1rem }}
.muted {{ color:#9aa4b2 }}
.grid {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:8px; margin:8px 0 }}
.card {{ min-width:0; background:#1b1f27; border:1px solid #303746; border-radius:6px; padding:10px }}
.wide {{ grid-column:1/-1 }} .span-2 {{ grid-column:span 2 }}
.value {{ font-size:1.15rem; font-weight:700; margin-top:2px }} table {{ width:100%; border-collapse:collapse; table-layout:fixed }}
th,td {{ text-align:left; border-bottom:1px solid #303746; padding:6px 8px; vertical-align:top; overflow-wrap:anywhere }}
th {{ color:#9aa4b2; font-size:.72rem; text-transform:uppercase }} code {{ color:#9fd7ff; font-size:.78rem }}
p {{ margin:4px 0 }} pre {{ margin:6px 0 0; padding:8px; max-height:26rem; overflow:auto; white-space:pre-wrap; background:#11151d; border:1px solid #303746; border-radius:4px; font-size:.78rem; color:#c8d7e8 }}
details summary {{ cursor:pointer; color:#9fd7ff }} .message {{ margin:6px 0; padding:8px; background:#141820; border-left:3px solid #4b76a8; border-radius:3px }}
.error {{ color:#ff9b9b }} .ok {{ color:#9de2b0 }}
@media (max-width:900px) {{ .grid {{ grid-template-columns:repeat(2,minmax(0,1fr)) }} .span-2 {{ grid-column:span 2 }} }}
@media (max-width:520px) {{ .grid {{ grid-template-columns:1fr }} .span-2,.wide {{ grid-column:1 }} }}
</style></head><body><main>
<h1>{actor} monitor</h1><div class="muted">Independent NPC service · <span id="updated">connecting…</span></div>
<div class="grid">
<div class="card"><div class="muted">Service</div><div class="value" id="status">—</div></div>
<div class="card"><div class="muted">Active leases</div><div class="value" id="active">—</div></div>
<div class="card"><div class="muted">Completed</div><div class="value" id="completed">—</div></div>
<div class="card"><div class="muted">Checkpoint</div><div class="value" id="checkpoint">—</div></div>
</div><div class="grid">
<div class="card span-2"><div class="muted">Current NPC state</div><div class="value" id="npc-state">idle</div><div id="goal"></div></div>
<div class="card"><div class="muted">Location</div><div class="value" id="location">—</div><div class="muted" id="location-detail"></div></div>
<div class="card"><h2>Inventory</h2><div id="inventory">—</div></div>
<div class="card span-2"><div class="muted">Current scene</div><div id="narrative">No turn received yet.</div></div>
<div class="card span-2"><h2>Latest decision</h2><div id="decision">Waiting for a model decision…</div></div>
<div class="card wide"><h2>Latest model request</h2><div id="model-request">Waiting for a model request…</div></div>
<div class="card span-2"><h2>Available actions</h2><div id="actions">—</div></div>
<div class="card span-2"><h2>Visible entities</h2><div id="entities">—</div></div>
<div class="card wide"><h2>Scenario objectives</h2><div id="objectives">—</div></div>
</div><div class="card"><h2>Activity log</h2><table><thead><tr><th>Time</th><th>Event</th><th>Details</th></tr></thead><tbody id="activity"><tr><td colspan="3">Waiting for activity…</td></tr></tbody></table></div>
<script>
const esc=v=>String(v ?? '').replace(/[&<>"']/g,c=>({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
let renderedRequestKey=null;
let openActivityRequests=new Set();
async function refresh() {{
  try {{
    const r=await fetch('/api/status', {{cache:'no-store'}}); if(!r.ok) throw new Error(await r.text());
    const d=await r.json(); document.querySelector('#status').textContent=d.status;
    document.querySelector('#active').textContent=d.active_leases.length;
    document.querySelector('#completed').textContent=d.completed_leases;
    document.querySelector('#checkpoint').textContent=d.checkpoint_revision ?? 'none';
    document.querySelector('#updated').textContent='updated '+new Date().toLocaleTimeString()+' · '+d.model;
    const c=d.current || {{}}; document.querySelector('#npc-state').textContent=c.state || 'idle';
    document.querySelector('#goal').textContent=c.goal || 'No goal received';
    document.querySelector('#location').textContent=c.location_id || 'unknown';
    document.querySelector('#location-detail').textContent=c.location_description || '';
    document.querySelector('#narrative').textContent=c.narrative || 'No observation narrative';
    const v=c.decision; document.querySelector('#decision').innerHTML=v ?
      `<strong>${{esc(v.action_id)}}</strong> <code>${{esc(JSON.stringify(v.arguments))}}</code><p>${{esc(v.justification)}}</p><p class="muted">Expected: ${{esc(v.expected_outcome)}}</p><p>Subgoal: ${{esc(v.subgoal || '—')}}</p><p>Plan: ${{esc((v.plan || []).join(' → ') || '—')}}</p>` : 'Waiting for a model decision…';
    const request=c.model_request;
    const requestKey=request ? request.lease_id || '' : '';
    const previousRequest=document.querySelector('#model-request');
    const openRequestMessages=new Set(requestKey === renderedRequestKey ?
      [...previousRequest.querySelectorAll('details[open]')].map(item=>item.dataset.messageIndex) : []);
    document.querySelector('#model-request').innerHTML=request ?
      `<p class="muted">Model: ${{esc(request.model)}} · lease ${{esc(request.lease_id)}}${{request.decision_seed == null ? '' : ' · seed '+esc(request.decision_seed)}}</p>${{(request.messages || []).map((message,index)=>
        `<details data-message-index="${{index}}"${{requestKey === renderedRequestKey ? (openRequestMessages.has(String(index)) ? ' open' : '') : (index === (request.messages.length - 1) ? ' open' : '')}}><summary>${{index+1}}. ${{esc(message.role)}}</summary><div class="message"><pre>${{esc(message.content)}}</pre></div></details>`).join('')}}` :
      'Waiting for a model request…';
    renderedRequestKey=requestKey;
    document.querySelector('#actions').innerHTML=(c.available_actions || []).map(a=>
      `<p><strong>${{esc(a.id)}}</strong> — ${{esc(a.description || '')}} <span class="muted">[${{esc(a.availability)}}]</span></p>`).join('') || '—';
    document.querySelector('#entities').innerHTML=(c.visible_entities || []).map(e=>`<p><strong>${{esc(e.id)}}</strong> — ${{esc(e.description || '')}}</p>`).join('') || '—';
    const objectives=c.objectives || [];
    document.querySelector('#objectives').innerHTML=objectives.map(o=>
      `<p><strong>${{esc(o.target || o.id)}}</strong> — ${{esc(o.kind || 'objective')}} <span class="muted">[${{esc(o.status)}}]</span>${{o.location ? ' · '+esc(o.location) : ''}}</p>`).join('') || 'No scenario objectives';
    document.querySelector('#inventory').innerHTML=(c.inventory || []).map(i=>`<code>${{esc(typeof i==='string'?i:JSON.stringify(i))}}</code>`).join('<br>') || 'empty';
    if (c.last_result) {{ document.querySelector('#npc-state').textContent=(c.state || 'idle')+' · '+c.last_result; }}
    openActivityRequests=new Set([...document.querySelectorAll('#activity details[open]')].map(item=>item.dataset.activityKey));
    document.querySelector('#activity').innerHTML=d.activity.map(x=>{{
      const {{at,event,...detail}}=x;
      const body=JSON.stringify(detail,null,2);
      const activityKey=detail.lease_id ? event+':'+detail.lease_id : event+':'+at;
      return `<tr><td>${{esc(new Date(at).toLocaleTimeString())}}</td><td class="${{event.endsWith('failed')?'error':'ok'}}">${{esc(event)}}</td><td>${{event === 'model_request_sent' ? `<details data-activity-key="${{esc(activityKey)}}"${{openActivityRequests.has(activityKey) ? ' open' : ''}}><summary>Show model request</summary><pre>${{esc(body)}}</pre></details>` : `<code>${{esc(JSON.stringify(detail))}}</code>`}}</td></tr>`;
    }}).join('') || '<tr><td colspan="3">No activity yet</td></tr>';
  }} catch(e) {{ document.querySelector('#status').textContent='unavailable'; document.querySelector('#updated').textContent=String(e); }}
}}
refresh(); setInterval(refresh,1000);
</script></main></body></html>"""

    @app.post("/checkpoint/load")
    async def load_checkpoint(checkpoint: CognitiveCheckpoint,
                              authorization: str | None = Header(default=None)):
        authorize(authorization)
        if checkpoint.actor_id != app.state.actor_id:
            raise HTTPException(status_code=400, detail="Checkpoint actor does not match this service")
        current = app.state.checkpoint
        if current is not None and checkpoint.run_id == current.run_id \
                and checkpoint.revision <= current.revision:
            raise HTTPException(status_code=409, detail="Checkpoint does not advance the bound run")
        app.state.checkpoint = checkpoint
        app.state.current.update({
            "state": "checkpoint_loaded",
            "mode": checkpoint.memory.get("mode"),
            "objectives": checkpoint.memory.get("objectives", []),
            "goal": checkpoint.goal.get("objective"),
            "run_id": checkpoint.run_id,
        })
        return {"loaded": True, "revision": checkpoint.revision}

    @app.post("/checkpoint/export")
    async def export_checkpoint(authorization: str | None = Header(default=None)):
        authorize(authorization)
        if app.state.checkpoint is None:
            raise HTTPException(status_code=404, detail="No cognitive checkpoint loaded")
        return app.state.checkpoint.model_dump(mode="json")

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--actor", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9101)
    parser.add_argument("--llm-url", default="http://127.0.0.1:9080/v1")
    parser.add_argument("--model", default="text-helper")
    parser.add_argument("--scenario")
    parser.add_argument("--token-environment")
    parser.add_argument("--enable-thinking", action=argparse.BooleanOptionalAction, default=None)
    args = parser.parse_args()
    token = os.environ.get(args.token_environment) if args.token_environment else None
    app = create_app(
        actor_id=args.actor,
        scenario_id=args.scenario,
        proxy_config=ProxyConfig(
            base_url=args.llm_url, decision_model=args.model,
            token_environment=args.token_environment,
            enable_thinking=args.enable_thinking),
        service_token=token,
    )
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
