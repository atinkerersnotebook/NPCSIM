import assert from "node:assert/strict";
import { test } from "node:test";
import { adminTriage, adventureStatus, canAskQuestions, canExtendBudget, canReopenAdventure, controlCommandDisabled, dashboardTab, isAdminView, playerCommandVisible, playerPrimaryCommand, simulationClock, villageClockText, villageClockTime, viewMode, viewNavigation } from "../src/view-mode.ts";
import { budgetExtensionSchema, configSchema, dungeonMasterConfigSchema, runModeSchema } from "../src/contracts.ts";

test("Admin config round trips retain the separate optional stall planner", () => {
  const proxy = { base_url: "http://127.0.0.1:9211/v1", model: "routine-4b",
    token_environment: null, timeout_seconds: 15 };
  const config = {
    schema_version: "1.0", proxy,
    world: { transport: "stdio", scenario: "escape-room", command: null, args: [], url: null },
    budgets: { max_actions: 80, max_model_calls: 160, max_seconds: 900, repetition_window: 4 },
    local_inference: { enabled: false, executable: "llama-server",
      model_path_environment: "NPCSIM_LLAMA_MODEL_PATH", lora_path_environment: null,
      model_alias: "routine-4b", port_start: 9201, startup_timeout_seconds: 300 },
    stall_planner: {
      llm: { ...proxy, base_url: "http://127.0.0.1:9212/v1", model: null,
        reasoning_model: "planner-9b", timeout_seconds: 120 },
      scenario_ids: ["saltglass-passage"], max_calls: 6
    }
  };
  const parsed = configSchema.parse(config);
  const saved = structuredClone(parsed);
  saved.proxy.model = "another-routine-model";
  assert.deepEqual(configSchema.parse(saved).stall_planner, parsed.stall_planner);
  assert.equal(parsed.stall_planner?.llm.reasoning_model, "planner-9b");
  assert.deepEqual(parsed.stall_planner?.scenario_ids, ["saltglass-passage"]);
  assert.equal(parsed.stall_planner?.continue_after_progress, true);
  saved.stall_planner!.continue_after_progress = false;
  assert.equal(configSchema.parse(saved).stall_planner?.continue_after_progress, false);
  assert.equal(configSchema.parse({ ...config, stall_planner: undefined }).stall_planner, null);
});

test("DM configuration accepts review settings and defaults older configurations", () => {
  const config = {
    schema_version: "1.0", enabled: true, name: "DM", identity: "Supervisor",
    personality: "Fair", capabilities: ["observe_team", "review_progress"],
    operating_rules: ["Use evidence"], constraints: ["Respect the world"]
  };
  const defaults = dungeonMasterConfigSchema.parse(config);
  assert.equal(defaults.review_cadence, "rounds");
  assert.equal(defaults.review_interval_rounds, 1);
  assert.equal(defaults.highlight_current_evidence, false);
  const settings = { review_cadence: "events", review_interval_rounds: 4, highlight_current_evidence: true };
  assert.deepEqual(dungeonMasterConfigSchema.parse({ ...config, ...settings }), { ...defaults, ...settings });
  assert.equal(dungeonMasterConfigSchema.safeParse({ ...config, review_interval_rounds: 0 }).success, false);
  assert.equal(dungeonMasterConfigSchema.safeParse({ ...config, review_cadence: "other" }).success, false);
});

test("Player highlights the safe next command, including eligible recovery", () => {
  assert.deepEqual(["idle", "ready", "running", "paused", "error"].map(status => playerPrimaryCommand(status)),
    ["start", "run", "pause", "resume", undefined]);
  assert.equal(playerPrimaryCommand("error", true), "reopen");
  assert.equal(playerPrimaryCommand("paused", true), "resume");
});

test("Pause remains available while a running turn is in flight", () => {
  const controls = { playbackActive: false, busy: false, interactionBusy: false, inFlight: true };
  assert.equal(controlCommandDisabled("pause", "running", controls), false);
  assert.equal(controlCommandDisabled("run", "running", controls), true);
  assert.equal(controlCommandDisabled("resume", "paused", controls), true);
  assert.equal(controlCommandDisabled("pause", "running", {...controls, busy: true}), true);
});

test("Admin triage chooses the latest current-run rejection and the most-used frozen budget", () => {
  const budgets = { max_actions: 100, max_model_calls: 50, max_seconds: 200 };
  const state = { run: { id: "current", actions: 85, model_calls: 10, elapsed_seconds: 15, config: { budgets } },
    config: { budgets: { ...budgets, max_actions: 1000 } } };
  const result = (sequence, outcome = "REJECTED", run_id = "current") => ({ sequence, run_id, kind: "action_result", payload: { outcome } });
  const latest = result(12);
  const events = [latest, result(18, "APPLIED"), result(1), result(20, "REJECTED", "prior")];
  assert.deepEqual(adminTriage(state, events), { lastFailure: latest, pressure: { label: "Actions", used: 85, limit: 100 } });
  assert.equal(adminTriage({ ...state, run: { ...state.run, run_until_complete: true } }, events)?.pressure, undefined);
  assert.equal(adminTriage({ ...state, run: null }, events), null);
});

test("run mode requires an explicit boolean and current run ID", () => {
  assert.deepEqual(runModeSchema.parse({run_id: "run", run_until_complete: true}),
    {run_id: "run", run_until_complete: true});
  for (const invalid of [
    {run_id: "", run_until_complete: true}, {run_id: "run"},
    {run_id: "run", run_until_complete: "true"},
    {run_id: "run", run_until_complete: true, unknown: 1}
  ]) assert.equal(runModeSchema.safeParse(invalid).success, false);
});

test("budget extension requires a saved world and an active or budget-exhausted adventure", () => {
  for (const status of ["ready", "running", "paused", "budget_exceeded"]) {
    assert.equal(canExtendBudget(status, true), true);
    assert.equal(canExtendBudget(status, false), false);
  }
  for (const status of ["idle", "succeeded", "error", "blocked", "stalled", "cancelled"]) {
    assert.equal(canExtendBudget(status, true), false);
  }
});

test("village timeout recovery is offered only for saved MCP timeout worlds", () => {
  const run = {
    status: "error", reason: "Timed out while waiting for response to ClientRequest. Waited 15.0 seconds.",
    goal: {type: "village_restored"}
  };
  assert.equal(canReopenAdventure(run, true), true);
  assert.equal(canReopenAdventure(run, false), false);
  assert.equal(canReopenAdventure({...run, reason: "Another error."}, true), false);
  assert.equal(canReopenAdventure({...run, reason: "TimeoutError"}, true), true);
  assert.equal(canReopenAdventure({...run, reason: "TimeoutError"}, false), false);
  assert.equal(canReopenAdventure({...run, goal: {type: "other"}}, true), false);
  assert.equal(playerCommandVisible("reopen", "error"), true);
});

test("village retry history recovery is offered for the read-only action error", () => {
  const reason = "MCP tool world_act failed: Error executing tool world_act: Cannot access world retry history C:\\old\\world-state.requests.sqlite3: attempt to write a readonly database";
  const run = {status: "error", reason, goal: {type: "village_restored"}};
  assert.equal(canReopenAdventure(run, true), true);
  assert.equal(canReopenAdventure({...run, reason: reason.replace("world_act", "world_observe")}, true), false);
});

test("recoverable daily AI defeat offers reopening but real world defeat does not", () => {
  const run = {
    status: "blocked", reason: "Dungeon Master rules that the team must admit defeat.",
    goal: {type: "village_restored"},
    verification: {status: "active", evidence: {
      completion_scope: "full_village_day", daily_requirements_recoverable: true
    }}
  };
  assert.equal(canReopenAdventure(run, true), true);
  assert.equal(playerCommandVisible("reopen", "blocked"), true);
  assert.equal(canReopenAdventure(run, false), false);
  assert.equal(canReopenAdventure({...run, reason: "The world reported an impossible goal."}, true), false);
  assert.equal(canReopenAdventure({...run, verification: {
    status: "blocked", evidence: run.verification.evidence
  }}, true), false);
  assert.equal(canReopenAdventure({...run, verification: {
    status: "active", evidence: {completion_scope: "full_village_day"}
  }}, true), false);
});

test("budget extension payload accepts independent additions and rejects invalid amounts", () => {
  const request = {run_id: "run", add_actions: 0, add_model_calls: 100, add_seconds: 0};
  assert.deepEqual(budgetExtensionSchema.parse(request), request);
  for (const invalid of [
    {...request, add_model_calls: 0}, {...request, add_actions: -1},
    {...request, add_model_calls: 1.5}, {...request, add_seconds: Infinity},
    {...request, add_model_calls: NaN}, {...request, run_id: ""},
    {...request, add_actions: "100"}, {...request, unknown: true}
  ]) assert.equal(budgetExtensionSchema.safeParse(invalid).success, false);
});

test("village clock formatting uses time of day and distinguishes overnight availability", () => {
  assert.equal(villageClockTime(485), "08:05");
  assert.equal(villageClockTime(1440), "00:00 on day 2");
  assert.equal(villageClockText("Available again at minute 485. Wait 30 minutes."),
    "Available again at 08:05. Wait 30 minutes.");
  assert.equal(villageClockText("Sleeping until minute 1800."), "Sleeping until 06:00 on day 2.");
  assert.equal(villageClockText("Minute 485 waits 30 minutes."), "Minute 485 waits 30 minutes.");
});

test("current simulation clock covers village, bakery and BBQ but hides untimed adventures", () => {
  assert.deepEqual(simulationClock({village: {minute: 485}}), {time: "08:05", description: "Day 1"});
  assert.deepEqual(simulationClock({village: {minute: 1800}}), {time: "06:00", description: "Day 2"});
  assert.deepEqual(simulationClock({clock: {seconds: 0}}), {time: "00:00:00", description: "Simulated elapsed time"});
  assert.deepEqual(simulationClock({bbq: {elapsed_seconds: 90}}), {time: "00:01:30", description: "Simulated elapsed time"});
  assert.equal(simulationClock({}), null);
  assert.equal(simulationClock(null), null);
  assert.equal(simulationClock(undefined), null);
});

test("clock follows a newer authoritative observation without inventing future time", () => {
  assert.deepEqual(simulationClock({village: {minute: 1380}}, {village: {minute: 1440}}),
    {time: "00:00", description: "Day 2"});
  assert.deepEqual(simulationClock({village: {minute: 1440}}, {village: {minute: 1380}}),
    {time: "00:00", description: "Day 2"});
  assert.deepEqual(simulationClock(null, {village: {minute: 1440}}),
    {time: "00:00", description: "Day 2"});
});

test("private questions remain available after the adventure ends when saved knowledge exists", () => {
  for (const status of ["ready", "running", "paused", "succeeded", "blocked", "stalled",
    "budget_exceeded", "cancelled", "error"]) {
    assert.equal(canAskQuestions(status, true), true);
    assert.equal(canAskQuestions(status, false), false);
  }
  assert.equal(canAskQuestions("idle", true), false);
  assert.equal(canAskQuestions("unknown", true), false);
});

test("the player view is the default and admin view requires an explicit URL selection", () => {
  assert.equal(isAdminView(""), false);
  assert.equal(isAdminView("?view=player"), false);
  assert.equal(isAdminView("?view=unknown"), false);
  assert.equal(isAdminView("?view=admin"), true);
  assert.equal(isAdminView("?other=value&view=admin"), true);
});

test("all views, including Play adventure, are addressable from every page", () => {
  assert.equal(viewMode(""), "player");
  assert.equal(viewMode("?view=unknown"), "player");
  assert.equal(viewMode("?view=admin"), "admin");
  assert.equal(viewMode("?view=world"), "world");
  assert.equal(viewMode("?view=play"), "play");
  assert.equal(viewMode("?view=supply"), "supply");
  assert.equal(viewMode("?view=benchmarks"), "benchmarks");
  for (const view of ["player", "play", "admin", "world", "supply", "benchmarks"] as const) {
    const markup = viewNavigation(view);
    assert.equal((markup.match(/aria-current=/g) ?? []).length, 1);
    assert.ok(markup.includes('href="/"'));
    assert.ok(markup.includes('href="/?view=play"'));
    assert.ok(markup.includes("Play adventure"));
    assert.ok(markup.includes('href="/?view=admin"'));
    assert.ok(markup.includes('href="/?view=world"'));
    assert.ok(markup.includes('href="/?view=supply"'));
    assert.ok(markup.includes('href="/?view=benchmarks"'));
  }
});

test("dashboard tabs restore deep links and default to setup without an episode", () => {
  assert.equal(dashboardTab("", false, false), "cast");
  assert.equal(dashboardTab("", true, false), "cast");
  assert.equal(dashboardTab("", false, true), "live");
  assert.equal(dashboardTab("#story", true, true), "story");
  assert.equal(dashboardTab("#technical", true, false), "technical");
  assert.equal(dashboardTab("#technical", false, true), "live");
  for (const tab of ["npc-agent", "village-policy", "settings"]) {
    assert.equal(dashboardTab(`#${tab}`, true, true), tab);
    assert.equal(dashboardTab(`#${tab}`, false, true), "live");
  }
  assert.equal(dashboardTab("#play", false, true), "live");
  assert.equal(dashboardTab("#unknown", false, false), "cast");
});

test("player controls expose only the actions relevant to the current adventure", () => {
  const commands = ["start", "run", "pause", "resume", "reset", "step", "assess"];
  const visible = (status: string) => commands.filter(command => playerCommandVisible(command, status));
  assert.deepEqual(visible("idle"), ["start"]);
  assert.deepEqual(visible("ready"), ["start", "run", "reset"]);
  assert.deepEqual(visible("running"), ["start", "pause", "reset"]);
  assert.deepEqual(visible("paused"), ["start", "resume", "reset"]);
  for (const status of ["succeeded", "blocked", "error", "cancelled", "stalled", "budget_exceeded"]) {
    assert.deepEqual(visible(status), ["start", "reset"]);
  }
  assert.equal(playerCommandVisible(undefined, "ready"), false);
});

test("player status distinguishes defeat, interruptions and review errors from success", () => {
  assert.equal(adventureStatus("ready"), "Ready to play");
  assert.equal(adventureStatus("blocked"), "Admitted defeat");
  assert.equal(adventureStatus("error"), "Adventure interrupted");
  assert.equal(adventureStatus("succeeded", { status: "pending", verdict: null }), "Reviewing the outcome");
  assert.equal(adventureStatus("succeeded", { status: "running", verdict: null }), "Reviewing the outcome");
  assert.equal(adventureStatus("succeeded", { status: "completed", verdict: "fail" }), "Adventure not successful");
  assert.equal(adventureStatus("succeeded", { status: "completed", verdict: "pass" }), "Adventure successful");
  assert.equal(adventureStatus("succeeded", { status: "error", verdict: null }), "Outcome review unavailable");
});
