import { stateSchema, scenariosSchema, eventsSchema } from "./contracts.ts";
import type { State } from "./contracts.ts";
import { escape } from "./html.ts";
import { dashboardHeader } from "./view-mode.ts";

type Observation = NonNullable<State["observation"]>;
type Action = Observation["actions"][number];
type TranscriptLine = { kind: "command" | "result" | "system"; text: string };

function errorText(value: unknown): string {
  return value instanceof Error ? value.message : String(value);
}

export function startAdventurePlay(root: HTMLDivElement): void {
  root.className = "adventure-play";
  root.innerHTML = `${dashboardHeader("play", "TEXT ADVENTURE", "Take the lead", '<span class="live-dot connected"></span><span>World connected</span>')}
    <main class="adventure-shell">
      <section class="adventure-terminal" aria-label="Adventure transcript">
        <div class="terminal-heading"><div><span class="eyebrow">PLAYER PERSPECTIVE</span><h1 id="play-title">Choose an adventure</h1></div><span id="play-status" class="tag">LOADING</span></div>
        <section id="play-scene" class="play-scene" aria-labelledby="play-scene-label"><span id="play-scene-label" class="eyebrow">CURRENT SCENE</span><p></p></section>
        <div id="play-transcript" class="play-transcript" aria-live="polite" aria-label="Command history"></div>
        <form id="play-form" class="play-command"><span aria-hidden="true">&gt;</span><label class="sr-only" for="play-input">Enter a command</label><input id="play-input" autocomplete="off" spellcheck="true" placeholder="Try: look, take key, open box, go north…" disabled /><button class="button primary" type="submit" disabled>Enter</button></form>
        <p id="play-error" class="play-error" role="alert" hidden></p>
        <div id="play-suggestions" class="play-suggestions"></div>
      </section>
      <aside class="adventure-sidebar">
        <section class="panel adventure-setup"><div class="panel-heading"><div><span class="eyebrow">BEGIN OR SWITCH</span><h2>Adventure setup</h2></div></div>
          <label for="play-scenario">Scenario</label><select id="play-scenario"><option>Loading…</option></select>
          <label for="play-actor">Play as</label><select id="play-actor" disabled></select>
          <label for="play-decision-mode">Autonomous decision policy</label><select id="play-decision-mode"><option value="hybrid">Hybrid: engine fast paths, then LLM</option><option value="deterministic">Deterministic engine only</option><option value="llm">LLM decisions only</option></select>
          <p id="play-brief" class="muted"></p>
          <button id="play-new" class="button primary" type="button">Start new adventure</button>
        </section>
        <section class="panel"><div class="panel-heading"><div><span class="eyebrow">YOU</span><h2 id="play-character">Not selected</h2></div></div><div id="play-self"></div></section>
        <section class="panel"><div class="panel-heading"><div><span class="eyebrow">AROUND YOU</span><h2>Visible things</h2></div></div><div id="play-world"></div></section>
        <section class="panel"><div class="panel-heading"><div><span class="eyebrow">OBJECTIVE</span><h2>Your quest</h2></div></div><p id="play-objective" class="play-objective"></p></section>
      </aside>
    </main>`;

  const transcript = document.querySelector<HTMLDivElement>("#play-transcript")!;
  const scene = document.querySelector<HTMLDivElement>("#play-scene p")!;
  const input = document.querySelector<HTMLInputElement>("#play-input")!;
  const submit = document.querySelector<HTMLButtonElement>("#play-form button")!;
  const scenarioSelect = document.querySelector<HTMLSelectElement>("#play-scenario")!;
  const actorSelect = document.querySelector<HTMLSelectElement>("#play-actor")!;
  let state: State | null = null;
  let transcriptLines: TranscriptLine[] = [];
  let busy = false;
  let lastActor = "";

  async function api(path: string, method = "GET", body?: unknown): Promise<unknown> {
    const response = await fetch(`/api${path}`, { method, headers: { "Content-Type": "application/json" },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
    const payload = await response.json();
    if (!response.ok) {
      const detail = typeof payload === "object" && payload && "detail" in payload ? String(payload.detail) : `HTTP ${response.status}`;
      throw new Error(detail);
    }
    return payload;
  }

  function line(kind: TranscriptLine["kind"], text: string): void {
    if (!text.trim()) return;
    transcriptLines.push({ kind, text });
    transcriptLines = transcriptLines.slice(-120);
    transcript.innerHTML = transcriptLines.map(entry => `<div class="play-line ${entry.kind}"><span>${entry.kind === "command" ? "YOU" : entry.kind === "result" ? "WORLD" : "NPCSIM"}</span><p>${escape(entry.text)}</p></div>`).join("");
    transcript.scrollTop = transcript.scrollHeight;
  }

  function observationFor(actor: string): Observation | null {
    if (!state?.run) return null;
    if (state.observation?.self.actor_id === actor) return state.observation;
    return state.run.agents?.[actor]?.observation ?? null;
  }

  function usableActions(observation: Observation): Action[] {
    return observation.actions.filter(action => action.availability !== "blocked");
  }

  function render(): void {
    const run = state?.run;
    const status = document.querySelector<HTMLSpanElement>("#play-status")!;
    status.textContent = (run?.status ?? "idle").replaceAll("_", " ").toUpperCase();
    document.querySelector("#play-title")!.textContent = run?.title ?? "Choose an adventure";
    actorSelect.disabled = !run;
    const ids = run?.agents ? Object.keys(run.agents) : run ? [run.actor_id] : [];
    const previous = actorSelect.value || run?.actor_id || "";
    actorSelect.innerHTML = ids.map(id => `<option value="${escape(id)}">${escape(run?.agent_profiles?.[id]?.name ?? id)}</option>`).join("");
    if (ids.includes(previous)) actorSelect.value = previous;
    const actor = actorSelect.value;
    const observation = observationFor(actor);
    const character = run?.agent_profiles?.[actor];
    document.querySelector("#play-character")!.textContent = character?.name ?? "Not selected";
    document.querySelector("#play-objective")!.textContent = run?.goal.objective ?? "Choose a scenario and step into the world.";
    const canAct = Boolean(run && observation && !busy && !["running", "succeeded", "blocked", "stalled", "cancelled", "error", "budget_exceeded"].includes(run.status));
    scene.textContent = observation?.narrative || observation?.location.description || "Choose an adventure to enter the world.";
    input.disabled = !canAct;
    submit.disabled = !canAct;
    document.querySelector("#play-world")!.innerHTML = observation ? `
      <p class="play-location">${escape(observation.location.id.replaceAll("-", " "))}</p>
      ${observation.visible_entities.length ? `<ul>${observation.visible_entities.map(item => `<li><strong>${escape(item.id.replaceAll("-", " "))}</strong><span>${escape(item.description)}</span></li>`).join("")}</ul>` : "<p class=muted>Nothing remarkable is visible.</p>"}
      ${observation.visible_actors?.length ? `<p class="muted">Nearby: ${escape(observation.visible_actors.map(item => item.actor_id).join(", "))}</p>` : ""}` : "<p class=muted>Start an adventure to explore.</p>";
    document.querySelector("#play-self")!.innerHTML = observation ? `
      <p>${escape(character?.body.description ?? observation.self.body.description)}</p>
      <p><strong>Carrying:</strong> ${observation.self.inventory.length ? escape(observation.self.inventory.map(item => item.name).join(", ")) : "nothing"} (${observation.self.body.carrying.used}/${observation.self.body.carrying.limit})</p>
      <p><strong>Abilities:</strong> ${escape(observation.self.body.capabilities.join(", ") || "none")}</p>` : "<p class=muted>No character selected.</p>";
    const suggestions = observation ? usableActions(observation) : [];
    document.querySelector("#play-suggestions")!.innerHTML = suggestions.length ? `
      <span class="eyebrow">TRY A COMMAND</span><div>${suggestions.slice(0, 16).map(action => {
        const targets = Array.isArray((action as { targets?: unknown }).targets)
          ? (action as unknown as { targets: string[] }).targets : [];
        const target = targets[0];
        const schema = action.arguments_schema as {
          properties?: Record<string, { enum?: string[] }>; required?: string[]
        };
        const secondary = (schema.required ?? []).filter(name => name !== "target").flatMap(name => {
          const values = schema.properties?.[name]?.enum ?? [];
          return values.length === 1 ? [`with ${values[0].replaceAll("-", " ")}`] : [];
        });
        const command = `${action.id.replaceAll("_", " ")}${target ? ` ${target.replaceAll("-", " ")}` : ""}${secondary.length ? ` ${secondary.join(" ")}` : ""}`;
        return `<button type="button" class="command-chip" data-command="${escape(command)}" title="${escape(action.description)}">${escape(action.id.replaceAll("_", " "))}${target ? ` · ${escape(target.replaceAll("-", " "))}` : ""}</button>`;
      }).join("")}</div>` : "";
    if (actor && actor !== lastActor) {
      lastActor = actor;
      line("system", `You are now playing as ${character?.name ?? actor}.`);
    }
  }

  function parseCommand(command: string, observation: Observation): { action_id: string; arguments: Record<string, unknown> } {
    const clean = command.trim().toLowerCase()
      .replace(/^pick up\b/, "take")
      .replace(/^pick\s+(.+)\s+up$/, "take $1")
      .replace(/^examine\b/, "look")
      .replace(/^inspect\b/, "look");
    const actions = observation.actions;
    if (!clean) throw new Error("Enter a command.");
    const exact = actions.find(action => action.id.replaceAll("_", " ") === clean || action.id === clean);
    if (exact) {
      const schema = exact.arguments_schema as { required?: string[] };
      if (!(schema.required ?? []).length) return { action_id: exact.id, arguments: {} };
      throw new Error(`${titleForAction(exact)} needs ${schema.required?.join(" and ")}.`);
    }
    const verbText = actions.find(action => clean.startsWith(`${action.id.replaceAll("_", " ")} `)) ??
      actions.find(action => clean.startsWith(`${action.id} `));
    const directVerb = actions.find(action => clean.split(/\s+/)[0] === action.id || clean.split(/\s+/)[0] === action.id.replaceAll("_", ""));
    const action = verbText ?? directVerb;
    if (!action) throw new Error(`I don't recognize that command. Try: ${actions.map(item => item.id.replaceAll("_", " ")).join(", ")}.`);
    const rest = clean.slice(clean.indexOf(action.id.replaceAll("_", " ")) + action.id.replaceAll("_", " ").length).trim() || clean.split(/\s+/).slice(1).join(" ");
    const schema = action.arguments_schema as { properties?: Record<string, { type?: string; enum?: string[] }> };
    const properties = schema.properties ?? {};
    if (action.id === "say") return { action_id: action.id, arguments: { text: command.slice(command.indexOf(" ") + 1) } };
    const names = Object.keys(properties);
    if (names.length === 0) return { action_id: action.id, arguments: {} };
    const actionTargets = Array.isArray((action as { targets?: unknown }).targets)
      ? (action as unknown as { targets: string[] }).targets : [];
    const normalized = rest.replace(/\b(the|a|an|with|using)\b/g, " ").replace(/[^a-z0-9]+/g, " ").trim();
    const args: Record<string, unknown> = {};
    for (const name of names) {
      const values = properties[name]?.enum ?? (name === "target" ? actionTargets :
        name === "target" ? observation.visible_entities.map(item => item.id) : []);
      const match = [...values].sort((left, right) => right.length - left.length).find(value => {
        const candidate = value.replaceAll("_", " ").replaceAll("-", " ");
        return normalized === candidate || normalized.startsWith(`${candidate} `) ||
          normalized.endsWith(` ${candidate}`) || normalized.includes(` ${candidate} `);
      });
      if (match) args[name] = match;
      else if (values.length === 1) args[name] = values[0];
    }
    const missing = ((action.arguments_schema as { required?: string[] }).required ?? [])
      .filter(name => !(name in args));
    if (!missing.length) {
      const target = typeof args.target === "string" ? args.target : undefined;
      const targetReason = target ? action.target_requirements?.[target] : undefined;
      if (action.availability === "blocked" || targetReason) {
        throw new Error(targetReason || action.reason || `You cannot ${titleForAction(action)} right now.`);
      }
      return { action_id: action.id, arguments: args };
    }
    const choices = missing.map(name => {
      const values = properties[name]?.enum ?? [];
      return `${name}${values.length ? ` (${values.join(", ")})` : ""}`;
    });
    throw new Error(`${titleForAction(action)} needs ${choices.join(" and ")}. Try, for example: ${titleForAction(action)} ${actionTargets[0] ?? ""}${names.includes("item") ? ` with ${properties.item?.enum?.[0] ?? "item"}` : ""}.`.trim());
  }

  function titleForAction(action: Action): string {
    return action.id.replaceAll("_", " ");
  }

  async function refresh(): Promise<void> {
    state = stateSchema.parse(await api("/state"));
    render();
  }

  async function runCommand(command: string): Promise<void> {
    if (busy || !state?.run) return;
    const actor = actorSelect.value;
    const observation = observationFor(actor);
    if (!observation) return;
    const failure = document.querySelector<HTMLParagraphElement>("#play-error")!;
    failure.hidden = true;
    line("command", command);
    try {
      const parsed = parseCommand(command, observation);
      busy = true;
      render();
      state = stateSchema.parse(await api("/adventure/action", "POST", {
        run_id: state.run.id, actor_id: actor, ...parsed, command
      }));
      const history = eventsSchema.parse(await api("/events?compact=true&limit=20"));
      const result = [...history.events].reverse().find(event => event.kind === "action_result");
      const payload = result && typeof result.payload === "object" && result.payload !== null ? result.payload as {
        explanation?: unknown; outcome?: unknown; code?: unknown;
      } : null;
      line("result", typeof payload?.explanation === "string" ? payload.explanation : "The world recorded your command.");
    } catch (error) {
      const message = errorText(error);
      line("result", message);
      failure.hidden = true;
    } finally {
      busy = false;
      await refresh();
      input.value = "";
      input.focus();
    }
  }

  document.querySelector("#play-form")!.addEventListener("submit", event => {
    event.preventDefault();
    void runCommand(input.value);
  });
  document.querySelector("#play-suggestions")!.addEventListener("click", event => {
    const button = (event.target as Element).closest<HTMLButtonElement>("[data-command]");
    if (!button) return;
    input.value = button.dataset.command ?? "";
    void runCommand(input.value);
  });
  actorSelect.addEventListener("change", render);
  scenarioSelect.addEventListener("change", () => {
    const option = scenarioSelect.selectedOptions[0];
    document.querySelector("#play-brief")!.textContent = option?.title ?? "";
  });
  document.querySelector("#play-new")!.addEventListener("click", async () => {
    busy = true;
    render();
    try {
      state = stateSchema.parse(await api("/control/start", "POST", {
        scenario_id: scenarioSelect.value, player_controlled: true,
        decision_mode: document.querySelector<HTMLSelectElement>("#play-decision-mode")!.value
      }));
      transcriptLines = [];
      transcript.innerHTML = "";
      lastActor = "";
      line("system", "A new adventure begins.");
    } catch (error) {
      line("system", `Could not start: ${errorText(error)}`);
    } finally {
      busy = false;
      render();
    }
  });

  void (async () => {
    try {
      const [next, catalog] = await Promise.all([api("/state"), api("/scenarios")]);
      state = stateSchema.parse(next);
      const scenarios = scenariosSchema.parse(catalog).scenarios;
      scenarioSelect.innerHTML = scenarios.map(item => `<option value="${escape(item.id)}" title="${escape(item.public_details)}">${escape(item.title)}</option>`).join("");
      if (state.run) scenarioSelect.value = state.run.scenario_id;
      document.querySelector("#play-brief")!.textContent = scenarioSelect.selectedOptions[0]?.title ?? "";
      render();
    } catch (error) {
      line("system", `Could not load the game: ${errorText(error)}`);
    }
  })();

  const stream = new EventSource(`/api/stream?compact=true`);
  stream.addEventListener("snapshot", event => {
    if (busy) return;
    try {
      state = stateSchema.parse(JSON.parse((event as MessageEvent<string>).data));
      render();
    } catch { /* A later snapshot will replace malformed transient state. */ }
  });
  window.addEventListener("pagehide", () => stream.close(), { once: true });
}
