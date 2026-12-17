import { z } from "zod";
import {
  stateSchema, eventSchema, eventsSchema, modelsSchema, scenariosSchema, historySchema, historyDetailSchema,
  recordedStorySchema, reportFormatSchema,
  agentsSchema, agentProfileSchema, skillModeSchema, turnModeSchema, decisionModeSchema,
  decisionPolicySchema, agencyConfigSchema, dungeonMasterConfigSchema, dungeonMasterRulingSchema,
  completionAnalysisSchema, npcChatSchema, budgetExtensionSchema, runModeSchema,
  episodeSaveRequestSchema, episodeLoadRequestSchema, episodeSavesSchema, episodeSaveResultSchema
} from "./contracts";
import type { AgentProfile, AgencyConfig, CompletionAnalysis, DungeonMasterConfig, SkillMode, TurnMode, DecisionMode, DecisionPolicy, State, RunEvent, RecordedStory } from "./contracts";
import { effectiveBody, profileText, slotLabel, validateAssignments } from "./agent-profiles";
import { evidenceReferences, explainEvidence } from "./evidence";
import { copyRecordedPages, villageTimeline } from "./story";
import { actorPerspective, agentPerspectives, discoveredEntities, goalPresentation, inventoryUnitsUsed, locationNetwork, nutritionLabel, teamLocationNetwork } from "./world-view";
import { batchTiming, clockHelp, clockTime } from "./bakery-view";
import { villageDashboardMarkup, villageMarkup, villageSummaryMarkup } from "./village-view";
import { adminTriage, adventureStatus, budgetSummary, canAskQuestions, canExtendBudget, canReopenAdventure, controlCommandDisabled, dashboardTab, isAdminView, playerCommandVisible, playerPrimaryCommand, simulationClock, villageClockText, viewMode, dashboardHeader, dashboardWorldSummary } from "./view-mode";
import type { DashboardTab } from "./view-mode";
import { startWorldMonitor } from "./world-monitor";
import { startTownSupply } from "./town-supply";
import { actionSpeedometerMarkup } from "./action-speedometer";
import { conditionText } from "./secondary-goals";
import { savedEpisodesMarkup } from "./episode-saves";
import { escape } from "./html";
import { renderDungeonAppeal } from "./dungeon-appeal";
import { mountScenarioPlayback } from "./scenario-playback.ts";
import { startAdventurePlay } from "./adventure-play.ts";
import { startBenchmarkDashboard } from "./benchmark-dashboard.ts";
import "./style.css";

const app = document.querySelector<HTMLDivElement>("#app");
if (!app) throw new Error("Missing application root");
if (viewMode(location.search) === "play") {
  startAdventurePlay(app);
} else if (viewMode(location.search) === "supply") {
  startTownSupply(app);
} else if (viewMode(location.search) === "benchmarks") {
  void startBenchmarkDashboard(app);
} else if (viewMode(location.search) === "world") {
  startWorldMonitor(app);
} else {
const adminView = isAdminView(location.search);
let focusBudget = adminView && new URLSearchParams(location.search).get("budget") === "extend";
app.className = adminView ? "admin-view" : "player-view";
document.title = adminView ? "NPCSIM · World Observatory" : "NPCSIM · Adventures";

app.innerHTML = `
  <main id="observatory" class="dashboard-page">
    ${dashboardHeader(adminView ? "admin" : "player", adminView ? "WORLD OBSERVATORY" : "THE ADVENTURE", adminView ? "Admin view" : "Player view",
      '<span class="live-dot"></span><span id="connection">Connecting</span>')}
    <div id="notice" class="notice" role="alert" hidden></div>
    ${dashboardWorldSummary("No active adventure",
      '<p><span id="episode-status" class="tag" role="status">NO EPISODE</span><span id="episode-name"></span></p>',
      '<div id="simulation-clock" class="monitor-time-cards" hidden></div>', "world-summary-title")}
    <section class="toolbar">
      <div class="controls" id="controls">
        ${adminView ? `<div class="scenario-picker"><label class="eyebrow" for="scenario-select">SCENARIO</label><select id="scenario-select" aria-label="Choose scenario"><option value="">Loading scenarios...</option></select></div>
        <button data-command="start" class="button subtle">＋ New episode</button>` : ""}
        <button data-command="step" class="button" data-admin-only title="Advance exactly one agent turn and pause">Step one turn →</button>
        <button id="run-command" data-command="run" class="button primary"${adminView ? "" : " hidden"} title="Run continuously until paused or a terminal condition">▶ Run continuously</button>
        <button data-command="pause" class="button"${adminView ? "" : " hidden"}>Ⅱ Pause</button>
        <button data-command="resume" class="button"${adminView ? "" : " hidden"} title="Resume continuous play; use Step one turn for interactive control">↗ ${adminView ? "Resume continuously" : "Continue"}</button>
        <button data-command="reopen" class="button" hidden>Continue unfinished day</button>
        ${adminView ? "" : '<button data-command="start" class="button primary">＋ New adventure</button><details class="adventure-management"><summary class="button subtle">Manage adventure</summary><div class="adventure-management-actions">'}
        <button data-command="reset" class="button subtle"${adminView ? "" : " hidden"}>↺ ${adminView ? "Reset" : "Restart"}</button>
        <button id="save-episode" class="button subtle" disabled>Save episode</button>
        <button id="load-episode" class="button subtle">Load saved episode</button>
        <button id="history-button" class="button subtle" type="button">Archive</button>
        ${adminView ? "" : "</div></details>"}
        <a class="button subtle" href="/api/transcript" data-admin-only>Export JSON</a>
      </div>
    </section>
    <nav class="dashboard-tabs" role="tablist" aria-label="Dashboard sections"></nav>
    <div id="dashboard-panels"></div>
    <section class="panel agent-setup">
      <div class="panel-heading"><div><span class="eyebrow">${adminView ? "CAST / TASK ASSIGNMENTS" : "YOUR NEXT ADVENTURE"}</span><h2>${adminView ? "Choose your agents" : "Choose your cast"}</h2></div><span class="tag">${adminView ? "NEXT EPISODE" : "NEXT ADVENTURE"}</span></div>
      <div id="scenario-details" class="scenario-details"></div>
      <p class="timeline-note">${adminView ? "Each agent brings its own personality, rules and physical abilities. Slots retain their task starting locations, not their original character's skills. Public details are safe to share; any NPC-only briefing is sent only to the model controlling an NPC." : "Choose the characters for this world, then click New adventure and Play. Each character brings their own personality and abilities. Scenario selection is available in Admin view."}</p>
      <details class="adventure-options" ${adminView ? "open" : ""}><summary>Skills & challenge options</summary>
      <div class="agent-editor">
        <label for="skill-mode">Skills policy</label>
        <select id="skill-mode"><option value="scenario">Scenario-specific profile skills (check required skills)</option><option value="npc_only">NPC skills only (allow impossible tasks)</option></select>
        <p id="skill-mode-help" class="muted" role="status"></p>
        <label for="turn-mode">Turn structure</label>
        <select id="turn-mode"><option value="round_robin">One action per Step (round robin)</option><option value="shared_round">One action per agent per Step (ordered shared round)</option></select>
        <p id="turn-mode-help" class="muted" role="status"></p>
        <label for="decision-mode">Agent execution mode</label>
        <select id="decision-mode"><option value="hybrid">Hybrid (deterministic fast paths, then LLM)</option><option value="deterministic">Deterministic engine only</option><option value="llm">LLM decisions only</option></select>
        <p id="decision-mode-help" class="muted" role="status"></p>
        <label for="decision-policy">NPC decision policy</label>
        <select id="decision-policy"><option value="directed">Directed (controller supplies a preferred step)</option><option value="agency">Agency (NPC chooses with safety/assistance)</option><option value="strict_agency">Strict agency (world law + LLM choice only)</option></select>
        <p id="decision-policy-help" class="muted" role="status"></p>
        <div id="agency-settings" hidden>
          <label for="agency-temperature">Sampling temperature (0-2)</label>
          <input id="agency-temperature" type="number" min="0" max="2" step="0.1" value="0.7" />
          <label for="agency-seed">Sampling seed</label>
          <input id="agency-seed" type="number" min="0" max="4294967294" step="1" value="20261215" />
          <label for="agency-token-budget">Token budget</label>
          <input id="agency-token-budget" type="number" min="1" step="1000" value="60000" />
          <label for="agency-shortlist-min">Minimum shortlist size</label>
          <input id="agency-shortlist-min" type="number" min="1" max="20" step="1" value="3" />
          <label for="agency-shortlist-max">Maximum shortlist size</label>
          <input id="agency-shortlist-max" type="number" min="1" max="20" step="1" value="6" />
          <label for="agency-notebook-lines">Notebook lines retained</label>
          <input id="agency-notebook-lines" type="number" min="1" max="50" step="1" value="10" />
          <label for="agency-plan-steps-max">Maximum NPC plan steps</label>
          <input id="agency-plan-steps-max" type="number" min="0" max="5" step="1" value="5" />
          <label for="agency-max-vetoes">Maximum vetoes per turn</label>
          <input id="agency-max-vetoes" type="number" min="0" max="10" step="1" value="2" />
          <label><input id="agency-semantic-tags" type="checkbox" checked /> Add semantic key/tool/destructive candidate tags</label>
          <label><input id="agency-destructive-confirmation" type="checkbox" checked /> Require Dungeon Master safety confirmation for destructive key/tool use</label>
          <label><input id="agency-protect-required" type="checkbox" checked /> Veto proven irreversible damage to required items</label>
          <label for="agency-max-confirmations">Maximum safety confirmations per turn</label>
          <input id="agency-max-confirmations" type="number" min="0" max="3" step="1" value="1" />
          <label><input id="agency-prompt-guardrails" type="checkbox" checked /> Include preserve-keys/tools prompt guardrails</label>
          <label><input id="agency-notebook-updates" type="checkbox" checked /> Allow earned notebook updates</label>
          <label><input id="agency-plan-steps" type="checkbox" checked /> Allow NPC plan-step follow-through</label>
          <label><input id="agency-route-intents" type="checkbox" checked /> Require bounded earned route intents</label>
          <label><input id="agency-action-reflection" type="checkbox" checked /> Reconsider suspicious repeated actions up to twice</label>
          <label><input id="agency-record-solver" type="checkbox" checked /> Record solver choice for measurement</label>
          <label><input id="agency-scenario-recoveries" type="checkbox" /> Allow scenario-specific recoveries</label>
        </div>
      </div>
      </details>
      <div id="agent-assignments" class="agent-assignment-grid"></div>
      <details class="inspector">
        <summary>Edit individual agent configurations</summary>
        <div class="agent-editor">
          <label for="profile-select">Agent profile</label><select id="profile-select" aria-label="Choose profile to edit"></select>
          <h3>Live Markdown configuration</h3>
          <p class="muted">Each NPC has its own template folder: identity, soul, operating guidance, operator expectations, authored background memory, alignment, proactive preferences and relationships. Changes affect new adventures only. Markdown cannot grant abilities or access to other NPCs' private state.</p>
          <label for="agent-document-select">Markdown file</label><select id="agent-document-select" aria-label="Choose agent Markdown file"></select>
          <p id="agent-document-path" class="muted"></p>
          <label for="agent-document-text">Document content (Markdown)</label><textarea id="agent-document-text" rows="16" spellcheck="false"></textarea>
          <button id="save-agent-document" class="button">Save Markdown document</button><span id="agent-document-message" role="status"></span>
          <h3>Machine settings & legacy summaries</h3>
          <p class="muted">JSON defines enforceable body abilities, size, grips, held-object limits, carrying limits and scenario_bodies. Markdown is the live persona; JSON identity/personality/rules remain legacy summaries. Editing those summaries updates only untouched default documents; edit customized guidance above. Change the ID to save a new agent.</p>
          <label for="profile-json">Agent machine configuration (JSON)</label><textarea id="profile-json" rows="20" spellcheck="false"></textarea>
          <button id="save-agent" class="button">Save agent configuration</button><span id="profile-message" role="status"></span>
        </div>
      </details>
    </section>
    <section class="panel agent-setup" id="dungeon-master-panel" data-admin-only>
      <div class="panel-heading"><div><span class="eyebrow">SUPERVISOR / NOT AN NPC</span><h2 id="dungeon-master-name">Dungeon Master</h2></div><span class="tag" id="dungeon-master-status">HYBRID / AI + WORLD</span></div>
      <p class="timeline-note">The world adjudicates every action. The Dungeon Master reviews the whole team's observed progress after each round and can declare defeat with cited evidence. Its privileged view is never shared with NPCs.</p>
      <div id="dungeon-master-rulings" class="dm-rulings" aria-label="Dungeon Master rulings" aria-live="polite"></div>
      <details class="inspector"><summary>Edit supervisor configuration (next episode)</summary>
        <div class="agent-editor"><p class="muted">Rename it Oracle, Overseer or Dungeon Master. Configure its personality, rules, capabilities or enabled status. Current episodes keep their frozen configuration. AI reviews use the selected proxy model and incur additional calls and episode time.</p>
          <label for="dungeon-master-json">Supervisor configuration (JSON)</label><textarea id="dungeon-master-json" rows="16" spellcheck="false"></textarea>
          <button id="save-dungeon-master" class="button">Save supervisor configuration</button><span id="dungeon-master-message" role="status"></span>
        </div>
      </details>
    </section>
    <section class="panel bakery-panel" id="bakery-panel" hidden>
      <div class="panel-heading"><div><span class="eyebrow">LIVE SIMULATION</span><h2>Bakery clock & batches</h2></div><span class="tag" id="clock-status"></span></div>
      <div class="bakery-clock">
        <div><span class="eyebrow">BAKERY TIME</span><strong id="bakery-time">00:00:00</strong></div>
        <div data-admin-only><span class="eyebrow">REAL CLOCK-RUNNING TIME</span><strong id="bakery-real-time">00:00:00</strong></div>
        <div data-admin-only><label for="clock-mode">Clock policy</label><select id="clock-mode"><option value="decision_paused">Pause during decisions (recommended)</option><option value="continuous">Continuous clock (challenge)</option></select></div>
        <div data-admin-only><label for="clock-rate">Time multiplier (1-600x)</label><input id="clock-rate" type="number" min="1" max="600" step="any" value="120" /><button id="save-clock" class="button">Apply clock settings</button></div>
      </div>
      <p class="timeline-note" id="clock-help" data-admin-only></p>
      <div class="batch-grid" id="bread-batches" aria-label="Bread batch timers"></div>
    </section>
    <section id="admin-triage" class="panel admin-triage" aria-labelledby="triage-title" hidden data-admin-only>
      <h2 id="triage-title">Live triage</h2><dl id="triage-items"></dl>
    </section>
    <section class="metrics" id="metrics"></section>
    ${adminView ? `<details class="panel budget-panel" id="budget-controls" hidden${focusBudget ? " open" : ""}>
      <summary>Run mode & call/action budget</summary>
      <p id="budget-usage" class="muted"></p>
      <label><input id="run-until-complete" type="checkbox" /> Run until complete (ignore budget limits)</label>
      <p class="muted">No action, model-call or active-time cap. Model charges can continue without a spending limit. Village cycles pause at the next midnight; other adventures stop at verified completion. Pause, errors and non-progress safeguards still apply. Changing this option does not start play.</p>
      <p class="muted">Add to this adventure only. Calls can incur model charges. Time is real active time, not the village clock. Supervisor and outcome-review calls are counted separately.</p>
      <form id="budget-form">
        <label>Extra model calls<input id="budget-calls" type="number" min="0" step="1" value="100" required /></label>
        <label>Extra actions<input id="budget-actions" type="number" min="0" step="1" value="100" required /></label>
        <label>Extra tokens<input id="budget-tokens" type="number" min="0" step="1000" value="60000" required /></label>
        <label>Extra active minutes<input id="budget-minutes" type="number" min="0" step="1" value="0" required /></label>
        <button id="extend-budget" type="submit" class="button">Add budget</button>
      </form>
      <p id="budget-message" role="status">Extending a stopped adventure leaves it paused. Press Resume when ready.</p>
    </details>` : ""}
    <section id="village-overview" class="village-panel" aria-label="${adminView ? "Village diagnostics" : "Village at a glance"}" hidden></section>
    <section id="team-overview" class="team-overview" aria-label="Team overview" hidden>
      <div class="team-left">
      </div>
      <section class="team-live" id="team-live" aria-label="Live team">
        <div class="team-perspectives-content">
        <div class="team-perspectives-heading"><div><span class="eyebrow">${adminView ? "LIVE TEAM / SEPARATE PERSPECTIVES" : "ON THE ADVENTURE"}</span><h2>${adminView ? "All agent perspectives" : "Your characters"}</h2></div><span class="tag green" data-admin-only>OBSERVATIONS STAY PRIVATE</span></div>
        <p class="timeline-note" data-admin-only>Watch every agent's surroundings, task focus and actions together. Turns remain sequential; private observations are not shared with teammates.</p>
        <div id="agent-perspectives" class="agent-perspectives" aria-label="Agent perspectives"></div>
        </div>
      </section>
    </section>
    <div class="workspace" id="workspace" data-admin-only>
      <div class="left-column" id="left-column">
        <section class="panel world-panel">
          <div class="panel-heading"><div><span class="eyebrow">01 / DISCOVERED</span><h2 id="world-title">The world</h2></div><span id="map-scope" class="tag green">DISCOVERED MAP</span></div>
          <div id="world-scene"></div>
          <div class="world-footer"><span><i class="legend-dot"></i> ${adminView ? "Actor" : "Character"}</span><span><i class="legend-dot orange"></i> Interactable</span><span>${adminView ? "Undiscovered objects stay hidden; full JSON is privileged" : "Only discovered places and objects appear here."}</span></div>
          <details class="inspector"><summary>Inspect full world JSON <span id="world-revision"></span></summary><pre id="world-json"></pre></details>
        </section>
        <section class="panel self-panel" id="self-panel" data-admin-only>
          <div class="panel-heading"><div><span class="eyebrow">02 / EMBODIMENT</span><h2>Self & constraints</h2></div><select id="actor-select" aria-label="Select actor"></select></div>
          <div id="self-content"></div>
        </section>
        <section class="panel" id="supplier-panel" data-admin-only>
          <div class="panel-heading"><div><span class="eyebrow">VILLAGE POLICY</span><h2>Adaptive supplier recommendations</h2></div></div>
          <p class="muted" id="supplier-availability"></p>
          <form id="supplier-form" hidden>
            <p class="muted">Choose other residents who can supply each good. Leaving all choices empty disables adaptive recommendations.</p>
            <p class="muted" id="supplier-residents"></p><div id="supplier-options"></div>
            <button type="submit" id="save-suppliers" class="button">Save supplier policy</button>
          </form>
          <p id="supplier-message" role="status"></p>
        </section>
        <section class="panel proxy-panel" id="connection-panel" data-admin-only>
          <div class="panel-heading"><div><span class="eyebrow">CONNECTION</span><h2>LLM proxy</h2></div><span id="proxy-status" class="tag">NOT CHECKED</span></div>
          <div class="proxy-url-row"><div><label for="proxy-url">OpenAI-compatible base URL</label><input id="proxy-url" value="http://127.0.0.1:9901/v1" /></div><button id="discover" class="button">Discover models</button></div>
          <div class="model-row">
            ${[["text", "text_generation", "Text generation"], ["decision", "decision", "Decision making"], ["reasoning", "reasoning", "Reasoning"], ["evaluation", "evaluation", "Evaluation"]].map(([modelPrefix, purpose, label]) => `
              <fieldset class="model-purpose"><legend>${label}</legend>
                <label for="${modelPrefix}-model-select">Model</label><select id="${modelPrefix}-model-select"><option value="">Use default model</option></select>
                <label for="${modelPrefix}-format-select">Prompt format</label><select id="${modelPrefix}-format-select"><option value="normal">Normal</option><option value="compact">Compact fields</option><option value="shorthand">Shorthand</option><option value="fact-shorthand">Fact shorthand</option></select>
                ${[["deduplicate", "Deduplicate"], ["relevant-memory", "Relevant memory"], ["aggregate-events", "Aggregate events"], ["perception-delta", "Perception delta"]].map(([option, optionLabel]) =>
                  `<label class="compression-toggle"><input id="${purpose}-${option}" type="checkbox" /> ${optionLabel}</label>`).join("")}
              </fieldset>`).join("")}
            <fieldset class="model-purpose"><legend>Experimental message compression</legend>
              <label for="default-model-select">Default model</label><select id="default-model-select"><option value="">Discover a model</option></select>
              <label for="message-format">Default prompt format</label><select id="message-format"><option value="normal">Normal</option><option value="compact">Compact fields</option><option value="shorthand">Shorthand structure</option><option value="fact-shorthand">Fact shorthand</option></select>
              <label for="action-context-mode">Action-result memory context</label><select id="action-context-mode"><option value="structured">Authoritative engine text only</option><option value="both">Engine text + LLM context</option><option value="narrative">LLM context replaces result wording</option></select>
              <label class="compression-toggle"><input id="use-memory-tiers" type="checkbox" /> Enable short/medium memory escalation</label>
              <label class="compression-toggle"><input id="message-deduplicate" type="checkbox" /> Deduplicate repeated values</label>
              <label class="compression-toggle"><input id="message-relevant-memory" type="checkbox" /> Relevant long-term memory</label>
              <label class="compression-toggle"><input id="message-aggregate-events" type="checkbox" /> Aggregate repeated events</label>
              <label class="compression-toggle"><input id="message-perception-delta" type="checkbox" /> Perception delta</label>
              <p class="muted">Fallbacks used by task types without an explicit override.</p>
            </fieldset>
          </div>
          <p class="muted">Decision selects NPC actions. Reasoning handles progress review and world proposals. Text generation answers NPC questions. Evaluation reviews completed stories.</p>
          <label for="report-format">Story report format</label><select id="report-format"><option value="narrative">Narrative</option><option value="sitrep">SITREP</option><option value="bluf">BLUF</option><option value="brevity">Brevity codes (NPCSIM)</option><option value="metar">Aviation-style slots</option><option value="salute">SALUTE</option><option value="telegraphic">Telegraphic</option><option value="headline">Headlinese</option><option value="sbar">SBAR</option><option value="logfmt">logfmt</option><option value="adr">ADR</option><option value="rfc2119">RFC 2119 style</option></select>
          <p class="muted">Changes Story display and copied Story text only. Canonical events, prompts and NPC actions remain unchanged.</p>
          <p class="muted">Telegraphic and headlinese omit articles. Other new formats preserve entry text; unknown fields are not inferred. Codes are NPCSIM-specific, not actual radio or aviation reports.</p>
          <p class="muted">Experimental settings apply immediately to a paused episode and are snapshotted for new episodes. Normal mode preserves existing prompts exactly.</p>
          <div class="proxy-actions"><span>No direct-provider fallback</span><button id="save-proxy" class="button">Save settings</button></div>
          <p id="proxy-message" class="muted"></p>
          <div class="agent-service-sync">
            <div><span class="eyebrow">INDEPENDENT NPC SERVICES</span><p id="agent-service-summary" class="muted">Loading scenario bindings…</p></div>
            <button id="sync-agent-services" class="button">Start independent agents</button>
          </div>
          <p id="agent-service-message" class="muted" role="status"></p>
        </section>
      </div>
      <div class="right-column" id="right-column">
        <section class="panel observation-panel" id="observation-panel">
          <div class="panel-heading"><div><span class="eyebrow">03 / NPC PERSPECTIVE</span><h2>What the agent sees</h2></div><span class="tag green">OBSERVED ONLY</span></div>
          <div id="observation-content"></div>
        </section>
        <section class="panel story-panel" id="story-panel">
          <div class="panel-heading"><div><span class="eyebrow">04 / THE ADVENTURE</span><h2>The NPC's story</h2></div><span class="tag green">FIRST PERSON</span></div>
          <p class="timeline-note">Observations, attempted actions and actual outcomes, in reading order.</p>
          <div id="story" class="story-feed" aria-label="NPC story"></div>
        </section>
        <section class="panel timeline-panel" id="technical-log" data-admin-only>
          <div class="panel-heading"><div><span class="eyebrow">05 / TECHNICAL LOG</span><h2>Decisions & interactions <span id="event-count" class="count">0</span></h2></div><a class="text-link" href="/api/transcript">Export JSON ↗</a></div>
          <p class="timeline-note">Recorded plans, concise explanations and confirmed actions — not private model chain-of-thought.</p>
          <div class="timeline-tools"><select id="event-filter" aria-label="Filter events"><option value="all">All interactions</option><option value="decision">Decisions</option><option value="action_result">Action results</option><option value="error">Errors & validation</option><option value="proxy_request">Proxy requests</option><option value="verification">Goal verification</option></select><span id="timeline-status">Waiting for an episode</span></div>
          <div id="timeline"></div>
        </section>
      </div>
      <div class="narrative-column" id="narrative-column">
        <section class="panel narrative-panel">
          <div class="panel-heading"><div><span class="eyebrow">${adminView ? "06 / THE STORY" : "THE STORY SO FAR"}</span><h2>An unexpected adventure</h2></div><button id="copy-story" class="button subtle" disabled>Copy story</button></div>
          <div id="story-day-tools" hidden><div class="timeline-tools"><label for="story-day">Story by day</label><select id="story-day" aria-label="Story by day"><option value="all">All days</option></select></div></div>
          <p class="narrative-note" id="narrative-note">A continuous account of what the NPC discovers, attempts and explains.</p>
          <div id="narrative" class="narrative-prose" aria-label="Adventure narrative"></div>
        </section>
        <section class="panel completion-panel" id="completion-panel">
          <div class="panel-heading"><div><span class="eyebrow">${adminView ? "07 / COMPLETION REVIEW" : "THE OUTCOME"}</span><h2>${adminView ? "Finished is not always successful" : "How did it turn out?"}</h2></div><button class="button subtle" data-command="assess" data-admin-only>Reassess story</button></div>
          <div id="completion-analysis" aria-live="polite"></div>
        </section>
        <section class="panel interaction-panel" aria-labelledby="npc-chat-heading">
          <h2 id="npc-chat-heading">Ask an NPC or traveller</h2>
          <p>Private conversation, including after the adventure ends or a save point is loaded. Only the selected person remembers it and answers from their own knowledge. Follow-up questions do not restart the world or change its result; loaded-copy questions use separate calls until you resume.</p>
          <form id="npc-chat-form">
            <label for="chat-actor">Speak privately with</label>
            <select id="chat-actor"></select>
            <label for="npc-question">Your question</label>
            <textarea id="npc-question" rows="3" maxlength="2000" required placeholder="What have you tried? What might you search next?"></textarea>
            <button type="submit" class="button">Ask privately</button>
          </form>
          <div id="npc-chat-history" class="interaction-chat" aria-live="polite"></div>
        </section>
        <section class="panel interaction-panel" aria-labelledby="world-edit-heading">
          <h2 id="world-edit-heading">Dungeon Master intervention</h2>
          <p>Describe a world change or side goal in plain English. Preview and approve it for this adventure only; the main objective stays unchanged.</p>
          <form id="world-edit-form">
            <label for="world-instruction">Proposed world change or secondary goal</label>
            <textarea id="world-instruction" rows="4" maxlength="4000" required placeholder="Give Otter a side goal to bring the bowl to Badger. Or add a concealed wall nook with a spare door key inside."></textarea>
            <button type="submit" class="button">Preview change</button>
          </form>
          <p class="timeline-note">Questions and proposals use the adventure's model-call budget. Interacting pauses play at a safe point; resume when ready.</p>
          <div id="world-edit-preview" aria-live="polite"></div>
          <h3>Side goals</h3>
          <p class="timeline-note">Optional tasks. All listed conditions must hold together; achieved goals stay achieved. The main objective still ends the adventure normally.</p>
          <div id="secondary-goals" aria-live="polite"></div>
        </section>
      </div>
    </div>
    <footer><span>${adminView ? "WORLD → OBSERVE → DECIDE → ACT → VERIFY" : "Their skills. Their choices. Their story."}</span><span data-admin-only>Python world · MCP actions · TypeScript UI · JSON persistence</span></footer>
  </main>
  <dialog id="history-dialog"><div class="dialog-heading"><h2>Episode archive</h2><button id="close-history" class="button">Close</button></div><div id="history-content"></div></dialog>
  <dialog id="save-episode-dialog"><div class="dialog-heading"><h2>Save episode</h2><button id="close-save-episode" class="button">Close</button></div>
    <p>Saving pauses at a safe point and captures the world, NPC memories and history. No model calls are made. The save remains unchanged when you continue playing.</p>
    <form id="save-episode-form"><label for="episode-save-name">Save name</label><input id="episode-save-name" maxlength="120" required />
      <button id="confirm-save-episode" class="button primary" type="submit">Save paused episode</button></form>
    <p id="episode-save-message" role="status"></p>
  </dialog>
  <dialog id="load-episode-dialog"><div class="dialog-heading"><h2>Saved episodes</h2><button id="close-load-episode" class="button">Close</button></div>
    <p>Load the exact saved moment as a separate copy. The original episode and save stay unchanged. Loaded copies never start automatically. Questions can incur model charges; loading does not.</p>
    <div id="episode-saves-content"></div><p id="episode-load-message" role="status"></p>
  </dialog>
`;

const tabLabels: [DashboardTab, string][] = adminView ?
  [["live", "Live"], ["cast", "Cast & setup"], ["story", "Story"], ["technical", "Technical"], ["npc-agent", "NPC agent"], ["village-policy", "Village policy"], ["settings", "Settings"]] :
  [["live", "Play"], ["cast", "Cast"], ["story", "Story"]];
let explicitTab = Boolean(location.hash);
const tabs = document.querySelector<HTMLElement>(".dashboard-tabs");
const panels = document.getElementById("dashboard-panels");
if (!tabs || !panels) throw new Error("Missing dashboard navigation");
const shell = document.createElement("div");
shell.className = "command-shell";
const playbackHost = document.createElement("div");
playbackHost.id = "scenario-playback-host";
playbackHost.className = "main-playback-tools";
const header = document.querySelector("#observatory > header");
if (!header) throw new Error("Missing dashboard header");
header.before(shell);
shell.append(header, tabs);
tabs.innerHTML = tabLabels.map(([id, label]) =>
  `<button type="button" role="tab" id="tab-${id}" aria-controls="panel-${id}" aria-selected="false" tabindex="-1">${label}</button>`).join("");
for (const id of adminView ? tabLabels.map(([id]) => id) : ["live", "cast", "story", "technical"]) {
  const panel = document.createElement("section");
  panel.id = `panel-${id}`;
  panel.className = "dashboard-panel";
  panel.setAttribute("role", "tabpanel");
  panel.setAttribute("aria-labelledby", `tab-${id}`);
  panel.tabIndex = 0;
  panels.append(panel);
}
function moveToTab(id: DashboardTab, ...selectors: string[]): void {
  const panel = document.getElementById(`panel-${id}`);
  if (!panel) throw new Error(`Missing panel ${id}`);
  for (const selector of selectors) {
    const node = document.querySelector(selector);
    if (!node) throw new Error(`Missing panel content ${selector}`);
    panel.append(node);
  }
}
moveToTab("cast", ".agent-setup", "#dungeon-master-panel");
moveToTab("live", "#admin-triage", "#bakery-panel", "#metrics", ...(adminView ? ["#budget-controls"] : []), "#team-overview");
const worldDetails = document.createElement("details");
worldDetails.className = "world-details panel";
worldDetails.innerHTML = "<summary>Explore the discovered world map</summary>";
const worldPanel = document.querySelector(".world-panel");
if (!worldPanel) throw new Error("Missing world panel");
worldDetails.append(worldPanel);
document.getElementById("panel-live")?.append(worldDetails);
if (adminView) {
  const villageDetails = document.createElement("details");
  villageDetails.className = "village-details panel";
  villageDetails.innerHTML = "<summary>Village diagnostics &amp; resident details</summary>";
  const villageOverview = document.getElementById("village-overview");
  if (!villageOverview) throw new Error("Missing village overview");
  villageDetails.append(villageOverview);
  document.getElementById("panel-live")?.append(villageDetails);
} else {
  moveToTab("live", "#village-overview");
}
moveToTab("story", "#narrative-column", "#story-panel", "#completion-panel");
moveToTab("technical", "#technical-log", "#self-panel", "#observation-panel");
if (adminView) {
  moveToTab("village-policy", "#supplier-panel");
  moveToTab("settings", "#connection-panel");
} else {
  moveToTab("technical", "#supplier-panel", "#connection-panel");
}
if (adminView) {
  const monitor = document.getElementById("panel-npc-agent");
  if (!monitor) throw new Error("Missing NPC agent panel");
  monitor.classList.add("npc-agent-monitor");
  monitor.innerHTML = `<div class="npc-agent-monitor-heading">
      <div><span class="eyebrow">INDEPENDENT NPC SERVICE</span><h2>NPC agent monitor</h2></div>
      <label>Agent <select id="npc-agent-monitor-select" aria-label="NPC agent service"></select></label>
    </div>
    <p class="muted" id="npc-agent-monitor-status">No independent NPC service is attached.</p>
    <iframe id="npc-agent-monitor-frame" title="Independent NPC agent monitor" hidden></iframe>`;
  element<HTMLButtonElement>("tab-npc-agent").hidden = true;
}
document.querySelector("#observatory > .workspace")?.remove();

let activeTab: DashboardTab | null = null;
function selectTab(tab: DashboardTab, updateHash = false): void {
  if (!tabLabels.some(([id]) => id === tab)) return;
  activeTab = tab;
  if (tab === "story" && (storyPageRun !== activeRun || !recordedPage)) void loadRecordedStory();
  for (const [id] of tabLabels) {
    const button = document.getElementById(`tab-${id}`);
    const panel = document.getElementById(`panel-${id}`);
    if (!button || !panel) throw new Error(`Missing tab ${id}`);
    button.setAttribute("aria-selected", String(id === tab));
    button.tabIndex = id === tab ? 0 : -1;
    panel.hidden = id !== tab;
  }
  if (updateHash) {
    explicitTab = true;
    history.replaceState(null, "", `#${tab}`);
  }
  if (updateHash) window.scrollTo({ top: 0 });
  if (tab === "live") requestAnimationFrame(updateGoalExpansion);
}
tabs.addEventListener("click", event => {
  const button = (event.target as Element).closest<HTMLButtonElement>("[role=tab]");
  if (button) selectTab(button.id.slice(4) as DashboardTab, true);
});
tabs.addEventListener("keydown", event => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const current = tabLabels.findIndex(([id]) => id === activeTab);
  const next = event.key === "Home" ? 0 : event.key === "End" ? tabLabels.length - 1 :
    (current + (event.key === "ArrowRight" ? 1 : -1) + tabLabels.length) % tabLabels.length;
  selectTab(tabLabels[next][0], true);
  document.getElementById(`tab-${tabLabels[next][0]}`)?.focus();
});
window.addEventListener("hashchange", () => {
  explicitTab = Boolean(location.hash);
  selectTab(dashboardTab(location.hash, adminView, Boolean(state?.run)));
});

let state: State | null = null;
let liveState: State | null = null;
let events: RunEvent[] = [];
let activeRun: string | null = null;
let busy = false;
let supplierFormKey = "";
let interactionBusy = false;
let chatOptions = "";
let chatMarkup = "";
let proposalMarkup = "";
let goalMarkup = "";
const dismissedProposals = new Set<string>();
let configured = false;
let filter = "all";
let timelineLimit = 100;
let timelineFrame: number | null = null;
const technicalEvents = new Map<string, RunEvent>();
let selectedActor = "";
let selectedMapLocation = "";
let selectedScenario = "";
let profiles: AgentProfile[] = [];
let scenarioChoices: z.infer<typeof scenariosSchema>["scenarios"] = [];
let assignments: Record<string, string> = {};
let skillMode: SkillMode = "scenario";
let turnMode: TurnMode = "shared_round";
let decisionMode: DecisionMode = "hybrid";
let decisionPolicy: DecisionPolicy = "directed";
let agencyConfig: AgencyConfig = {
  temperature: 0.7, seed: 20261215, token_budget: 60000, shortlist_min: 3, shortlist_max: 6,
  notebook_lines: 10, plan_steps_max: 5, max_vetoes_per_turn: 2,
  semantic_candidate_tags: true, destructive_action_confirmation: true,
  protect_required_items: true, max_safety_confirmations: 1,
  prompt_guardrails: true, notebook_updates: true, plan_steps: true,
  route_intents: true, action_reflection: true,
  record_solver_choice: true, scenario_recoveries: false
};
let dungeonMasterConfig: DungeonMasterConfig | null = null;
let archivedRuns = new Map<string, z.infer<typeof historySchema>["runs"][number]>();
let archivedRun: z.infer<typeof historySchema>["runs"][number] | null = null;
let archivedDay: number | null = null;
let archivedPage: RecordedStory | null = null;
let archiveRequest = 0;
let selectedStoryDay: number | null = null;
const savedReportFormat = localStorage.getItem("npcsim.reportFormat");
let selectedReportFormat = reportFormatSchema.safeParse(savedReportFormat).data ?? "narrative";
let copyingStory = false;
let recordedPage: RecordedStory | null = null;
let storyRequest = 0;
let storyPageRun: string | null = null;
let storyRefresh: number | null = null;
const playback = mountScenarioPlayback(playbackHost, {
  snapshotPath: sequence => `/api/world/playback/${sequence}`,
  onSnapshot: (payload, live) => {
    const next = live ? liveState : stateSchema.parse(payload);
    if (next) {
      applyState(next, true);
      renderTimeline(false);
    }
  },
  onError: message => notice(message)
});
const expanded = new Set<string>();
selectTab(dashboardTab(location.hash, adminView, false));

function element<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`Missing ${id}`);
  return node as T;
}
function pretty(value: unknown): string { return JSON.stringify(value, null, 2); }
function record(value: unknown): Record<string, unknown> {
  return z.record(z.string(), z.unknown()).parse(value);
}
function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
function setModelOptions(select: HTMLSelectElement, selected: string | null): void {
  const fallback = selected ?? "";
  select.innerHTML = `<option value="">Use default model</option>${fallback ? `<option value="${escape(fallback)}">${escape(fallback)}</option>` : ""}`;
  select.value = fallback;
}
function notice(message: string): void {
  const node = element<HTMLDivElement>("notice");
  node.textContent = message;
  node.hidden = !message;
}
async function api(path: string, method = "GET", body?: unknown): Promise<unknown> {
  const response = await fetch(`/api${path}`, {
    method, headers: { "Content-Type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) })
  });
  const payload: unknown = await response.json();
  if (!response.ok) {
    const failure = z.object({ detail: z.unknown() }).safeParse(payload);
    throw new Error(failure.success ? String(failure.data.detail) : `HTTP ${response.status}`);
  }
  return payload;
}

function applyState(next: State, playbackSnapshot = false): void {
  liveState = playbackSnapshot ? liveState : next;
  if (!playbackSnapshot && playback.active) return;
  state = next;
  renderNpcAgentMonitor(next.config.external_agents);
  const id = next.run?.id ?? null;
  if (id !== activeRun) {
    if (!explicitTab) selectTab(dashboardTab("", adminView, Boolean(next.run)));
    goalExpanded = false;
    activeRun = id;
    selectedActor = "";
    selectedStoryDay = null;
    selectedMapLocation = "";
    events = [];
    recordedPage = null;
    storyPageRun = null;
    storyRequest++;
    technicalEvents.clear();
    element("supplier-message").textContent = "";
    timelineLimit = 100;
    dismissedProposals.clear();
    element<HTMLSelectElement>("chat-actor").value = "";
    expanded.clear();
    selectedScenario = next.run?.scenario_id ?? next.config.world.scenario;
    if (adminView) element<HTMLSelectElement>("scenario-select").value = selectedScenario;
    assignments = next.run?.agent_assignments ? { ...next.run.agent_assignments } : {};
    skillMode = next.run?.skill_mode ?? "scenario";
    turnMode = next.run?.turn_mode ?? "shared_round";
    decisionMode = next.run?.decision_mode ?? "hybrid";
    decisionPolicy = next.run?.decision_policy ?? "directed";
    agencyConfig = next.run?.agency ?? agencyConfig;
    setAgencyControls();
    renderAssignments();
    renderTimeline();
  }

  if (!explicitTab) selectTab(dashboardTab("", adminView, Boolean(next.run)));
  if (!configured) {
    element<HTMLInputElement>("proxy-url").value = next.config.proxy.base_url;
    setModelOptions(element<HTMLSelectElement>("decision-model-select"), next.config.proxy.decision_model ?? next.config.proxy.model);
    setModelOptions(element<HTMLSelectElement>("text-model-select"), next.config.proxy.text_generation_model ?? next.config.proxy.model);
    setModelOptions(element<HTMLSelectElement>("reasoning-model-select"), next.config.proxy.reasoning_model ?? next.config.proxy.model);
    setModelOptions(element<HTMLSelectElement>("evaluation-model-select"), next.config.proxy.evaluation_model ?? next.config.proxy.model);
    setModelOptions(element<HTMLSelectElement>("default-model-select"), next.config.proxy.model);
    element<HTMLSelectElement>("text-format-select").value = next.config.proxy.text_generation_message_format ?? next.config.proxy.message_format;
    element<HTMLSelectElement>("decision-format-select").value = next.config.proxy.decision_message_format ?? next.config.proxy.message_format;
    element<HTMLSelectElement>("reasoning-format-select").value = next.config.proxy.reasoning_message_format ?? next.config.proxy.message_format;
    element<HTMLSelectElement>("evaluation-format-select").value = next.config.proxy.evaluation_message_format ?? next.config.proxy.message_format;
    for (const purpose of ["text_generation", "decision", "reasoning", "evaluation"] as const) {
      element<HTMLInputElement>(`${purpose}-deduplicate`).checked = next.config.proxy[`${purpose}_message_deduplicate`] ?? next.config.proxy.message_deduplicate;
      element<HTMLInputElement>(`${purpose}-relevant-memory`).checked = next.config.proxy[`${purpose}_message_relevant_memory`] ?? next.config.proxy.message_relevant_memory;
      element<HTMLInputElement>(`${purpose}-aggregate-events`).checked = next.config.proxy[`${purpose}_message_aggregate_events`] ?? next.config.proxy.message_aggregate_events;
      element<HTMLInputElement>(`${purpose}-perception-delta`).checked = next.config.proxy[`${purpose}_message_perception_delta`] ?? next.config.proxy.message_perception_delta;
    }
    element<HTMLSelectElement>("message-format").value = next.config.proxy.message_format;
    element<HTMLSelectElement>("action-context-mode").value = next.config.proxy.action_context_mode;
    element<HTMLInputElement>("use-memory-tiers").checked = next.config.proxy.use_memory_tiers;
    element<HTMLInputElement>("message-deduplicate").checked = next.config.proxy.message_deduplicate;
    element<HTMLInputElement>("message-relevant-memory").checked = next.config.proxy.message_relevant_memory;
    element<HTMLInputElement>("message-aggregate-events").checked = next.config.proxy.message_aggregate_events;
    element<HTMLInputElement>("message-perception-delta").checked = next.config.proxy.message_perception_delta;
    element<HTMLSelectElement>("report-format").value = selectedReportFormat;
    configured = true;
  }
  element("episode-name").textContent = next.run ? (adminView ?
    ` / ${next.run.id.slice(0, 8)}${next.run.agents ? ` / ${Object.keys(next.run.agents).length} agents / active: ${next.run.actor_id}` : ""}` : "") :
    adminView ? " / Create an episode to begin" : " / Create an adventure to begin";
  element("world-summary-title").textContent = next.run?.title ?? "No active adventure";
  const statusPill = element("episode-status");
  statusPill.textContent = (next.run?.status ?? "no episode").replaceAll("_", " ").toUpperCase();
  statusPill.className = `tag ${next.run?.status === "running" ? "green" : ""}`;
  element<HTMLButtonElement>("run-command").textContent = adminView
    ? (next.run?.agents ? "▶ Run agents continuously" : "▶ Run continuously")
    : "▶ Play";
  renderMetrics();
  renderTriage();
  renderBakery();
  renderSelf();
  renderTeamPerspectives();
  renderWorld();
  renderObservation();
  renderCompletionAnalysis();
  renderNarrative();
  renderControls();
  renderDungeonMaster();
  renderInteractions();
  element("timeline-status").textContent = next.run?.completion_analysis?.status === "running" ? "Reviewing completed story…" :
    next.in_flight ? "Agent is deciding…" : (next.run?.status ?? "No active episode");
}

function renderNpcAgentMonitor(services: State["config"]["external_agents"]): void {
  if (!adminView) return;
  const entries = Object.entries(services ?? {});
  const tab = element<HTMLButtonElement>("tab-npc-agent");
  const panel = element<HTMLElement>("panel-npc-agent");
  tab.hidden = entries.length === 0;
  panel.hidden = entries.length === 0 || activeTab !== "npc-agent";
  if (!entries.length) return;
  const select = element<HTMLSelectElement>("npc-agent-monitor-select");
  const status = element<HTMLParagraphElement>("npc-agent-monitor-status");
  const frame = element<HTMLIFrameElement>("npc-agent-monitor-frame");
  const selected = select.value;
  select.innerHTML = entries.map(([actorId, service]) =>
    `<option value="${escape(actorId)}" data-url="${escape(new URL("/admin", service.service_url).toString())}">${escape(actorId)}</option>`
  ).join("");
  select.value = entries.some(([actorId]) => actorId === selected) ? selected : entries[0][0];
  const load = () => {
    const option = select.selectedOptions[0];
    const url = option?.dataset.url;
    status.textContent = url ? `Connected to ${option?.textContent ?? "NPC agent"} service.` : "NPC service unavailable.";
    frame.hidden = !url;
    if (url && frame.src !== url) frame.src = url;
  };
  select.onchange = load;
  load();
}

function renderTriage(): void {
  if (!adminView || !state) return;
  const run = state.run;
  const triage = adminTriage(state, events);
  element("admin-triage").hidden = !run;
  if (!run || !triage) return;
  const { lastFailure, pressure } = triage;
  const status = run.status.replaceAll("_", " ");
  const turn = state.in_flight ? (run.agent_profiles?.[run.actor_id]?.name ?? state.world?.entities[run.actor_id]?.name ?? slotLabel(run.actor_id)) : "No turn in progress";
  const failure = lastFailure && eventSummary(lastFailure);
  const percent = pressure ? Math.round(100 * pressure.used / pressure.limit) : 0;
  const reason = run.reason ? villageClockText(run.reason) : "No reason recorded";
  const tiles = [
    `<div><dt>Run status</dt><dd><strong>${escape(status)}</strong><small>${escape(reason)}</small></dd></div>`,
    `<div><dt>Current turn</dt><dd>${escape(turn)}${state.in_flight && run.agents ? ' · <a href="#team-overview" data-triage-team>Agent perspectives</a>' : ""}</dd></div>`,
    `<div${lastFailure ? ' class="triage-warning"' : ""}><dt>Latest rejected action</dt><dd>${failure && lastFailure ?
      `<strong>${escape(failure.title)}</strong><small>${escape(villageClockText(failure.text))}</small><button type="button" class="triage-event" data-triage-event="${escape(lastFailure.id)}">View event #${lastFailure.sequence}</button>` : "None in the loaded log"}</dd></div>`,
    `<div${percent >= 80 ? ' class="triage-warning"' : ""}><dt>Budget pressure</dt><dd>${pressure ?
      `${escape(pressure.label)}: ${percent}% used${canExtendBudget(run.status, Boolean(state.world)) ? ' · <a href="#budget-controls" data-triage-budget>Budget settings</a>' : ""}` : "No active limit"}</dd></div>`,
  ];
  const items = element("triage-items");
  const markup = tiles.join("");
  if (items.innerHTML !== markup) items.innerHTML = markup;
}

function renderMetrics(): void {
  if (!state) return;
  const clock = simulationClock(state.world ?? state.observation, state.observation);
  const display = element("simulation-clock");
    display.hidden = state.run === null;
    display.innerHTML = `${actionSpeedometerMarkup(state.run, state.world?.village?.minute ?? state.observation?.village?.minute)}<div class="monitor-clock" role="timer" aria-label="Current game time"><span class="eyebrow">CURRENT GAME TIME</span><strong>${clock?.time ?? "Untimed world"}</strong>${clock ? `<small>${clock.description}</small>` : ""}</div>`;
  display.prepend(playback.element);
  const run = state.run;
  const status = run?.status ?? "idle";
  if (!adminView) {
    element("metrics").innerHTML = `
      <div class="metric goal"><span class="eyebrow">${run?.goal.revealed === false ? "A TASK TO DISCOVER" : "THE QUEST"}</span><strong class="goal-objective">${escape(run?.goal.objective ?? "A new world is waiting.")}</strong><button class="goal-expand button subtle" type="button" aria-expanded="false" hidden>Read full objective</button><span class="muted">${escape(run?.goal.status ?? "Choose a scenario and your cast to get started.")}</span></div>
      <div class="metric"><span class="eyebrow">YOUR ADVENTURE</span><strong class="status ${escape(status)}">${escape(adventureStatus(status, run?.completion_analysis))}</strong><span class="muted">${run ? `${run.actions} actions · ${run.elapsed_seconds.toFixed(1)} seconds${state.in_flight ? " · A character is taking a turn" : ""}` : "Create an adventure, then press Play."}</span></div>`;
    updateGoalExpansion();
    return;
  }
  const budgets = run?.config ? record(record(run.config).budgets) : state.config.budgets;
  const actionLimit = run?.run_until_complete ? "No limit" : budgets.max_actions;
  const callLimit = run?.run_until_complete ? "No limit" : budgets.max_model_calls;
  const tokenBudget = run?.agency?.token_budget;
  const tokenLimit = run?.run_until_complete ? "No limit" : (tokenBudget ?? "No token cap");
  const agencyTokens = run?.decision_policy === "agency";
  element("metrics").innerHTML = `
    <div class="metric goal"><span class="eyebrow">${run?.goal.revealed === false ? "UNKNOWN TASK" : "ROOT GOAL"}</span><strong class="goal-objective">${escape(run?.goal.objective ?? "Leave the room.")}</strong><button class="goal-expand button subtle" type="button" aria-expanded="false" hidden>Read full objective</button><span class="muted">${escape(run?.goal.status ?? "Waiting to start")}</span></div>
    <div class="metric"><span class="eyebrow">ATTEMPT STATUS</span><strong class="status ${escape(status)}">${run?.completion_analysis ? "finished" : escape(status.replaceAll("_", " "))}</strong><span class="muted">${run?.completion_analysis ? `Execution: ${escape(status.replaceAll("_", " "))} · Grade: ${escape(run.completion_analysis.verdict ?? run.completion_analysis.status)}` : state.in_flight ? "One cycle in progress" : "Sequential action loop"}</span></div>
    <div class="metric"><span class="eyebrow">${agencyTokens ? "TOKENS / BUDGET" : "ACTIONS / BUDGET"}</span><strong>${agencyTokens ? (run?.tokens_used ?? 0) : (run?.actions ?? 0)}<small> / ${escape(agencyTokens ? tokenLimit : actionLimit)}</small></strong><span class="muted">${agencyTokens ? `${run?.actions ?? 0} actions · ` : ""}${run?.model_calls ?? 0} / ${escape(callLimit)} decision/interaction calls${run?.dungeon_master ? ` + ${run.dungeon_master.model_calls} supervisor` : ""}${run?.completion_analysis || run?.previous_review_model_calls ? ` + ${(run.previous_review_model_calls ?? 0) + (run.completion_analysis?.model_calls ?? 0)} review` : ""}</span></div>
    <div class="metric"><span class="eyebrow">ELAPSED</span><strong>${(run?.elapsed_seconds ?? 0).toFixed(1)}<small>s</small></strong><span class="muted">${run?.run_until_complete ? "No active-time limit" : `${escape(budgets.max_seconds)}s episode limit`}</span></div>`;
  updateGoalExpansion();
}

let goalExpanded = false;
function updateGoalExpansion(): void {
  const objective = document.querySelector<HTMLElement>(".goal-objective");
  const button = document.querySelector<HTMLButtonElement>(".goal-expand");
  if (!objective || !button) return;
  if (!goalExpanded) button.hidden = true;
  objective.classList.toggle("expanded", goalExpanded);
  button.setAttribute("aria-expanded", String(goalExpanded));
  button.textContent = goalExpanded ? "Show less" : "Read full objective";
  requestAnimationFrame(() => {
    if (objective.getBoundingClientRect().width) {
      button.hidden = !goalExpanded && objective.scrollHeight <= objective.clientHeight + 1;
    }
  });
}
element("metrics").addEventListener("click", event => {
  if (!(event.target instanceof Element) || !event.target.closest(".goal-expand")) return;
  goalExpanded = !goalExpanded;
  updateGoalExpansion();
});

function renderAssignments(): void {
  element<HTMLSelectElement>("skill-mode").value = skillMode;
  element<HTMLSelectElement>("turn-mode").value = turnMode;
  element<HTMLSelectElement>("decision-mode").value = decisionMode;
  element<HTMLSelectElement>("decision-policy").value = decisionPolicy;
  element("agency-settings").hidden = decisionPolicy === "directed";
  const strictAgency = decisionPolicy === "strict_agency";
  for (const id of [
    "agency-semantic-tags", "agency-destructive-confirmation",
    "agency-protect-required", "agency-prompt-guardrails",
  ]) {
    element<HTMLInputElement>(id).disabled = strictAgency;
  }
  element<HTMLInputElement>("agency-max-confirmations").disabled = strictAgency;
  element("decision-mode-help").textContent = decisionMode === "deterministic" ?
    "Use engine-validated plans and rules only. The run stops if no deterministic decision exists." :
    decisionMode === "llm" ?
      "Ask the configured decision model every turn. The world still validates and applies the chosen action." :
      "Use deterministic rules when they confidently cover the turn; ask the LLM otherwise.";
  element("decision-policy-help").textContent = decisionPolicy === "agency" ?
    "The NPC chooses from a seeded legal shortlist using only earned observations. Agency requires LLM decisions." :
    decisionPolicy === "strict_agency" ?
      "The engine publishes observed state and legal actions, but does not rank, filter for safety, confirm, veto, or substitute. The world rejects only impossible actions." :
    "The controller supplies a preferred next step and the NPC follows it when available.";
  element("turn-mode-help").textContent = turnMode === "shared_round" ?
    "Each Step or automatic cycle gives every active agent one action. Agents decide and act in a fixed order against the updated world state." :
    "Each Step or automatic cycle gives exactly one agent an action, rotating through the cast.";
  element("skill-mode-help").textContent = skillMode === "npc_only" ?
    "Only each NPC's base abilities and carrying capacity apply. Scenario ability overrides are ignored. Missing skills are allowed: the task may be impossible, and blocked actions stay blocked." :
    "Use each profile's scenario-specific body when configured. Teams missing required challenge skills are rejected before starting.";
  const scenario = scenarioChoices.find(choice => choice.id === selectedScenario);
  if (!scenario || !profiles.length) return;
  element("scenario-details").innerHTML = `<span class="eyebrow">PUBLIC SCENARIO DETAILS</span><p>${escape(scenario.public_details)}</p>${adminView && scenario.has_private_details ? '<p class="muted">NPC-only briefing is configured. Its contents are excluded from the dashboard and public transcripts.</p>' : ""}`;
  for (const slot of scenario.agent_slots) assignments[slot.id] ||= slot.profile_id;
  element("agent-assignments").innerHTML = scenario.agent_slots.map((slot, index) => {
    const profile = profiles.find(profile => profile.id === assignments[slot.id]);
    const body = profile ? effectiveBody(profile, scenario.id, skillMode) : null;
    return `<article class="agent-assignment">
      <label for="assignment-${index}">${escape(slotLabel(slot.id))}${adminView ? ` / starts at ${escape(slot.start_location)}` : " role"}</label>
      <select id="assignment-${index}" data-agent-slot="${escape(slot.id)}" aria-label="Agent for ${escape(slotLabel(slot.id))}">
        ${profiles.map(profile => `<option value="${escape(profile.id)}" ${profile.id === assignments[slot.id] ? "selected" : ""}>${escape(profile.name)}${adminView ? ` (${escape(profile.id)})` : ""}</option>`).join("")}
      </select>
      <p>${escape(profile ? profileText(profile, "SOUL.md") : "Profile not found. Select an available agent.")}</p>
      ${body ? `<p class="muted" data-admin-only>${escape(body.description)}</p><p><strong>Abilities:</strong> ${escape(body.capabilities.map(skill => adminView ? skill : skill.replaceAll("_", " ")).join(", ") || "None")} / ${adminView ? "capacity" : "carry limit"} ${body.capacity}</p><p><strong>Body size:</strong> ${escape(body.size)} / <strong>Grips:</strong> ${escape(body.grips.join(", ") || "None")}${body.max_held_items !== null ? ` / at most ${body.max_held_items} held objects` : ""}. Objects must support these grips.</p>` : ""}
      <details><summary>Identity, rules & constraints</summary><p>${escape(profile ? profileText(profile, "IDENTITY.md") : "")}</p>
        <p class="agent-guidance">${escape(profile ? profileText(profile, "AGENTS.md") : "")}</p></details>
    </article>`;
  }).join("");
}

function setAgencyControls(): void {
  element<HTMLInputElement>("agency-temperature").value = String(agencyConfig.temperature);
  element<HTMLInputElement>("agency-seed").value = String(agencyConfig.seed);
  element<HTMLInputElement>("agency-token-budget").value = String(agencyConfig.token_budget);
  element<HTMLInputElement>("agency-shortlist-min").value = String(agencyConfig.shortlist_min);
  element<HTMLInputElement>("agency-shortlist-max").value = String(agencyConfig.shortlist_max);
  element<HTMLInputElement>("agency-notebook-lines").value = String(agencyConfig.notebook_lines);
  element<HTMLInputElement>("agency-plan-steps-max").value = String(agencyConfig.plan_steps_max);
  element<HTMLInputElement>("agency-max-vetoes").value = String(agencyConfig.max_vetoes_per_turn);
  element<HTMLInputElement>("agency-semantic-tags").checked = agencyConfig.semantic_candidate_tags;
  element<HTMLInputElement>("agency-destructive-confirmation").checked = agencyConfig.destructive_action_confirmation;
  element<HTMLInputElement>("agency-protect-required").checked = agencyConfig.protect_required_items;
  element<HTMLInputElement>("agency-max-confirmations").value = String(agencyConfig.max_safety_confirmations);
  element<HTMLInputElement>("agency-prompt-guardrails").checked = agencyConfig.prompt_guardrails;
  element<HTMLInputElement>("agency-notebook-updates").checked = agencyConfig.notebook_updates;
  element<HTMLInputElement>("agency-plan-steps").checked = agencyConfig.plan_steps;
  element<HTMLInputElement>("agency-route-intents").checked = agencyConfig.route_intents;
  element<HTMLInputElement>("agency-action-reflection").checked = agencyConfig.action_reflection;
  element<HTMLInputElement>("agency-record-solver").checked = agencyConfig.record_solver_choice;
  element<HTMLInputElement>("agency-scenario-recoveries").checked = agencyConfig.scenario_recoveries;
}

function readAgencyControls(): AgencyConfig {
  return agencyConfigSchema.parse({
    temperature: element<HTMLInputElement>("agency-temperature").valueAsNumber,
    seed: element<HTMLInputElement>("agency-seed").valueAsNumber,
    token_budget: element<HTMLInputElement>("agency-token-budget").valueAsNumber,
    shortlist_min: element<HTMLInputElement>("agency-shortlist-min").valueAsNumber,
    shortlist_max: element<HTMLInputElement>("agency-shortlist-max").valueAsNumber,
    notebook_lines: element<HTMLInputElement>("agency-notebook-lines").valueAsNumber,
    plan_steps_max: element<HTMLInputElement>("agency-plan-steps-max").valueAsNumber,
    max_vetoes_per_turn: element<HTMLInputElement>("agency-max-vetoes").valueAsNumber,
    semantic_candidate_tags: element<HTMLInputElement>("agency-semantic-tags").checked,
    destructive_action_confirmation: element<HTMLInputElement>("agency-destructive-confirmation").checked,
    protect_required_items: element<HTMLInputElement>("agency-protect-required").checked,
    max_safety_confirmations: element<HTMLInputElement>("agency-max-confirmations").valueAsNumber,
    prompt_guardrails: element<HTMLInputElement>("agency-prompt-guardrails").checked,
    notebook_updates: element<HTMLInputElement>("agency-notebook-updates").checked,
    plan_steps: element<HTMLInputElement>("agency-plan-steps").checked,
    route_intents: element<HTMLInputElement>("agency-route-intents").checked,
    action_reflection: element<HTMLInputElement>("agency-action-reflection").checked,
    record_solver_choice: element<HTMLInputElement>("agency-record-solver").checked,
    scenario_recoveries: element<HTMLInputElement>("agency-scenario-recoveries").checked
  });
}

function renderProfileEditor(selectedId?: string): void {
  const select = element<HTMLSelectElement>("profile-select");
  const id = selectedId ?? select.value;
  select.innerHTML = profiles.map(profile => `<option value="${escape(profile.id)}">${escape(profile.name)} (${escape(profile.id)})</option>`).join("");
  select.value = profiles.some(profile => profile.id === id) ? id : profiles[0]?.id ?? "";
  const profile = profiles.find(profile => profile.id === select.value);
  element<HTMLTextAreaElement>("profile-json").value = profile ?
    pretty(Object.fromEntries(Object.entries(profile).filter(([key]) => key !== "documents"))) : "";
  renderDocumentEditor();
}

function renderDocumentEditor(): void {
  const profile = profiles.find(profile => profile.id === element<HTMLSelectElement>("profile-select").value);
  const select = element<HTMLSelectElement>("agent-document-select");
  const previous = select.value;
  const names = Object.keys(profile?.documents ?? {});
  select.innerHTML = names.map(name => `<option value="${escape(name)}">${escape(name)}</option>`).join("");
  select.value = names.includes(previous) ? previous : names[0] ?? "";
  element<HTMLTextAreaElement>("agent-document-text").value = profile?.documents[select.value] ?? "";
  element("agent-document-path").textContent = profile && select.value ?
    `data\\agents\\${profile.id}\\${select.value.replaceAll("/", "\\")}` : "No Markdown documents loaded.";
  element<HTMLButtonElement>("save-agent-document").disabled = !profile || !select.value;
  element("agent-document-message").textContent = "";
}

function dungeonMasterMarkup(source: readonly RunEvent[]): string {
  const rulings = source.filter(event => event.kind === "dungeon_master_ruling").slice(-20).reverse();
  const reviews = source.filter(event => event.kind === "dungeon_master_review");
  const adjudications = new Map(source.filter(event => event.kind === "adjudication_context").map(event => {
    const payload = record(event.payload);
    return [String(payload.ruling_event_id), payload] as const;
  }));
  if (!rulings.length) return '<p class="muted">No rulings yet. New episodes record action adjudications and round-by-round progress judgments here.</p>';
  return rulings.map(event => {
    const ruling = dungeonMasterRulingSchema.parse(event.payload);
    const adjudication = adjudications.get(event.id);
    const review = [...reviews].reverse().find(item => item.actor_id === event.actor_id
      && item.cycle === event.cycle && item.sequence < event.sequence);
    const reviewPayload = review ? record(review.payload) : undefined;
    const reviewFindings = Array.isArray(reviewPayload?.findings)
      ? reviewPayload.findings.flatMap(finding => {
          const parsed = z.object({ reason: z.string(), evidence_ids: z.array(z.string()) }).safeParse(finding);
          return parsed.success ? [parsed.data] : [];
        }) : undefined;
    const displayedReason = typeof adjudication?.description === "string" ? adjudication.description : ruling.reason;
    const title = { allowed: "Action allowed", rejected: "Action rejected", continue: "Continue", defeat: "Admit defeat" }[ruling.verdict];
    const compression = ruling.compression && typeof ruling.compression === "object"
      ? ruling.compression : undefined;
    const options = compression?.options && typeof compression.options === "object"
      ? Object.entries(compression.options).filter((entry): entry is [string, true] => entry[1] === true).map(([name]) => name)
      : [];
    const reasoningModel = ruling.model ?? "engine";
    const wordingModel = typeof adjudication?.model === "string" ? adjudication.model : null;
    const diagnostics = `<small>Reasoning: ${escape(reasoningModel)}${wordingModel ? ` · Wording: ${escape(wordingModel)}` : ""} · Prompt: ${escape(String(compression?.effective_mode ?? "deterministic"))} · Flags: ${escape(options.join(",") || "none")}</small>`;
    const findings = (ruling.findings ?? reviewFindings)?.map(finding => `<article class="evidence-explanation"><p>${escape(finding.reason)}</p>${evidenceMarkup(finding.evidence_ids, source)}</article>`).join("") ?? "";
    return `<article class="dm-ruling"><strong>${escape(ruling.name)}: ${title}</strong>
      <span class="tag ${ruling.verdict === "defeat" || ruling.verdict === "rejected" ? "amber" : "green"}">${ruling.source === "ai" ? "AI JUDGMENT" : "WORLD / VALIDATION"}</span>
      <p>${escape(displayedReason)}</p>${diagnostics}<details><summary>Reasoning and evidence / cycle ${event.cycle} / ${escape(event.actor_id)}</summary>${findings || `<p>${escape(ruling.reason)}</p>${evidenceMarkup(ruling.evidence_ids, source)}`}</details></article>`;
  }).join("");
}

function evidenceMarkup(ids: readonly string[], source: readonly RunEvent[],
  story: readonly { id: string; text: string }[] = []): string {
  return `<div class="evidence-explanations">${explainEvidence(ids, source, story).map(evidence =>
    `<article class="evidence-explanation"><strong>${escape(evidence.title)}</strong>
      ${evidence.actorId !== undefined ? `<span class="muted"> / ${escape(evidence.actorId)} / cycle ${evidence.cycle}</span>` : ""}
      <p>${escape(evidence.explanation)}</p>
      ${evidence.details.length ? `<ul>${evidence.details.map(detail => `<li>${escape(detail)}</li>`).join("")}</ul>` : ""}
    </article>`).join("")}</div>`;
}

function renderDungeonMaster(): void {
  const active = state?.run?.dungeon_master;
  const config = active?.config ?? dungeonMasterConfig;
  element("dungeon-master-name").textContent = config?.name ?? "Dungeon Master";
  element("dungeon-master-status").textContent = active ? (config?.enabled ?
    config.capabilities.includes("review_progress") ?
      config.agent ? "INDEPENDENT AGENT / AI + WORLD" : "HYBRID / AI + WORLD" : "WORLD RULES ONLY" : "DISABLED FOR EPISODE") :
    state?.run ? "LEGACY EPISODE / NO SUPERVISOR" : "NEXT EPISODE";
  updateReadingPane(element("dungeon-master-rulings"), dungeonMasterMarkup(events));
  renderDungeonAppeal(state, failure => notice(errorMessage(failure)));
}

function renderBakery(): void {
  const world = state?.world;
  const clock = world?.clock;
  element("bakery-panel").hidden = !clock;
  if (!clock || !world || !state) return;
  element("bakery-time").textContent = clockTime(clock.seconds);
  element("bakery-real-time").textContent = clockTime(clock.real_seconds);
  const status = clock.running ? (clock.mode === "decision_paused" ? "WAITING" : "RUNNING") :
    state.run?.status === "running" && clock.mode === "decision_paused" ? "DECISION TIME PAUSED" : "FROZEN";
  element("clock-status").textContent = `${status} / ${clock.rate}x`;
  const input = element<HTMLInputElement>("clock-rate");
  const mode = element<HTMLSelectElement>("clock-mode");
  if (document.activeElement !== input) input.value = String(clock.rate);
  if (document.activeElement !== mode) mode.value = clock.mode;
  const terminal = !["ready", "running", "paused"].includes(state.run?.status ?? "");
  input.disabled = terminal || busy;
  mode.disabled = terminal || busy;
  element<HTMLButtonElement>("save-clock").disabled = terminal || busy;
  element("clock-help").textContent = clockHelp(clock);
  const perspective = actorPerspective(state, selectedActor);
  const actor = perspective.observation?.self.actor_id;
  if (!actor) return;
  const known = discoveredEntities(world, actor, perspective.observation, perspective.memory);
  const batches = Object.entries(known).filter(([id]) => /^batch-[abc]$/.test(id));
  element("bread-batches").innerHTML = batches.length ? batches.map(([id, entity]) => {
    const batch = world.batches?.[id] ?? {
      stage: "measuring" as const, ingredients: [], equipment: null, ready_at: null, deadline: null, failure: null
    };
    return `<div class="batch-card ${batch.stage === "ruined" ? "batch-ruined" : ""}">
      <strong>${escape(entity.name)}</strong><span class="tag">${escape(batch.stage.toUpperCase())}</span>
      <p>${escape(batchTiming(batch, clock.seconds))}</p>
      <small>${escape(world.entities[batch.equipment ?? entity.location ?? ""]?.name ?? "In bowl")}</small>
    </div>`;
  }).join("") : '<p class="muted">Discover the bowls to track individual batches.</p>';
}

function renderSupplierPolicy(): void {
  const village = state?.world?.village;
  const config = village?.economy?.config;
  const products = Object.entries(config?.suppliers ?? {}).sort(([a], [b]) => a.localeCompare(b));
  const form = element<HTMLFormElement>("supplier-form");
  form.hidden = !config || products.length === 0;
  const running = state?.run?.status === "running";
  const purposeful = (village?.dashboard?.day_policy ?? village?.day_policy)?.purposeful_downtime;
  element("supplier-availability").textContent = form.hidden
    ? "Start a village episode with configured primary suppliers to use this option."
    : running ? "Pause the episode before editing this policy."
    : !purposeful || !village?.communication ? "Saved settings only take effect in villages with purposeful downtime and communication."
    : "Applies to food and production requests in this episode.";
  element("supplier-residents").textContent = `Resident IDs: ${Object.keys(village?.residents ?? {}).sort().join(", ")}`;
  const key = JSON.stringify([state?.run?.id, products, config?.supplier_alternatives]);
  const options = element("supplier-options");
  if (key !== supplierFormKey) {
    supplierFormKey = key;
    options.innerHTML = products.map(([good, primary]) => `<p><label>${escape(good)} (primary: ${escape(primary)})
      <input data-supplier-good="${escape(good)}" value="${escape(config?.supplier_alternatives[good]?.join(", ") ?? "")}" placeholder="Comma-separated resident IDs" /></label></p>`).join("");
  }
  const disabled = busy || interactionBusy || running || Boolean(state?.in_flight) || !state?.run || !state?.observation;
  options.querySelectorAll("input").forEach(input => { input.disabled = disabled; });
  element<HTMLButtonElement>("save-suppliers").disabled = disabled;
}

function renderControls(): void {
  renderSupplierPolicy();
  const status = state?.run?.status ?? "idle";
  const actors = Object.keys(state?.world?.actors ?? state?.run?.agents ?? {});
  const configuredActors = Object.keys(state?.config.external_agents ?? {});
  const matches = actors.length > 0 && actors.slice(0, 3).every((actor, index) =>
    configuredActors.includes(actor) && state?.config.external_agents[actor]?.service_url === `http://127.0.0.1:${9101 + index}`);
  element("agent-service-summary").textContent = actors.length
    ? `${actors.join(", ")} · ${matches ? "services match" : "service bindings need syncing"}${actors.length > 3 ? ` · ${actors.length - 3} actor(s) remain in-process` : ""}`
    : "Start a scenario to detect its actors.";
  element<HTMLButtonElement>("sync-agent-services").disabled = busy || interactionBusy || !state?.run ||
    !["ready", "paused", "succeeded", "failed", "blocked", "cancelled", "budget_exceeded", "error"].includes(status);
  const canReopen = canReopenAdventure(state?.run ?? null, Boolean(state?.world));
  const primary = adminView ? undefined : playerPrimaryCommand(status, canReopen);
  document.querySelectorAll<HTMLButtonElement>("[data-command]").forEach(button => {
    const command = button.dataset.command;
    if (command === "reopen") button.textContent = status === "error"
      ? "Recover interrupted day" : "Continue unfinished day";
    button.hidden = (!adminView && !playerCommandVisible(command, status)) ||
      (command === "reopen" && !canReopen);
    if (!adminView && button.closest("#controls")) button.classList.toggle("primary", command === primary);
    button.disabled = controlCommandDisabled(command, status, {
      playbackActive: playback.active,
      busy,
      interactionBusy,
      inFlight: Boolean(state?.in_flight),
    });
  });
  if (adminView) {
    const budgetPanel = element<HTMLDetailsElement>("budget-controls");
    budgetPanel.hidden = !canExtendBudget(status, Boolean(state?.world));
    if (focusBudget && !budgetPanel.hidden) {
      selectTab("live", true);
      budgetPanel.open = true;
      requestAnimationFrame(() => budgetPanel.scrollIntoView({ block: "start" }));
      focusBudget = false;
    }
    element("budget-usage").textContent = state ? budgetSummary(state) : "";
    const runMode = element<HTMLInputElement>("run-until-complete");
    runMode.checked = Boolean(state?.run?.run_until_complete);
    runMode.disabled = busy || interactionBusy;
    element<HTMLButtonElement>("extend-budget").disabled = busy || interactionBusy;
  }
  element<HTMLButtonElement>("save-episode").disabled = busy || interactionBusy || !state?.run || !state.world;
  element<HTMLButtonElement>("load-episode").disabled = busy || interactionBusy;
  element<HTMLButtonElement>("confirm-save-episode").disabled = busy || interactionBusy;
  document.querySelectorAll<HTMLButtonElement>("[data-load-save]").forEach(button => {
    button.disabled = busy || interactionBusy;
  });
  if (state?.run?.completion_analysis?.error) notice(state.run.completion_analysis.error);
  else if (state?.run?.reason) notice(state.run.reason);
}

function renderInteractions(): void {
  const run = state?.run;
  const enabled = Boolean(run && state?.world && ["ready", "paused", "running"].includes(run.status));
  const disabled = !enabled || busy || interactionBusy || Boolean(state?.in_flight);
  const chatEnabled = canAskQuestions(run?.status ?? "idle", Boolean(state?.observation ||
    Object.values(run?.agents ?? {}).some(agent => agent.observation)));
  const chatDisabled = !chatEnabled || busy || interactionBusy || Boolean(state?.in_flight);
  const selector = element<HTMLSelectElement>("chat-actor");
  const selected = selector.value || run?.actor_id || "";
  const residents = Object.keys(state?.world?.actors ?? run?.agents ??
    (run ? { [run.actor_id]: {} } : {})).map(id => {
    const name = run?.agent_profiles?.[id]?.name ?? slotLabel(id);
    return `<option value="${escape(id)}">${escape(name)}</option>`;
  }).join("");
  const travellers = (state?.world?.village?.dashboard?.visitors ?? []).filter(visitor =>
    (visitor.id.startsWith("visitor:") || visitor.id === "iron-trader") && (visitor.departure === null ||
      (run?.status && !["ready", "paused", "running"].includes(run.status)))).map(visitor =>
    `<option value="${escape(visitor.id)}">${escape(visitor.name)} (traveller)</option>`).join("");
  const options = residents + travellers;
  if (options !== chatOptions) {
    selector.innerHTML = options;
    chatOptions = options;
  }
  selector.value = selected;
  document.querySelectorAll<HTMLButtonElement | HTMLTextAreaElement | HTMLSelectElement>(
    "#npc-chat-form button, #npc-chat-form textarea, #npc-chat-form select"
  ).forEach(node => { node.disabled = chatDisabled; });
  document.querySelectorAll<HTMLButtonElement | HTMLTextAreaElement>(
    "#world-edit-form button, #world-edit-form textarea"
  ).forEach(node => { node.disabled = disabled; });
  const chats = events.filter(event => event.kind === "npc_chat" && event.actor_id === selector.value);
  const nextChat = chats.length ? chats.map(event => {
    const chat = npcChatSchema.parse(event.payload);
    return `<article><strong>You</strong><p>${escape(chat.question)}</p><strong>NPC · private</strong><p>${escape(chat.answer)}</p></article>`;
  }).join("") : `<p class="timeline-note">${chatEnabled ? "No private messages with this NPC yet. You can also ask questions after the adventure ends." : "Start an adventure to ask questions."}</p>`;
  if (nextChat !== chatMarkup) {
    updateReadingPane(element("npc-chat-history"), nextChat);
    chatMarkup = nextChat;
  }
  const proposals = Object.values(run?.world_edit_proposals ?? {}).filter(proposal => !dismissedProposals.has(proposal.id));
  const entityNames = state?.world?.entities ?? {};
  const actorNames = run?.agent_profiles ?? {};
  const actorName = (id: string): string => actorNames[id]?.name ?? slotLabel(id);
  const checksMarkup = (conditions: Parameters<typeof conditionText>[0][], checks?: boolean[],
    names: Parameters<typeof conditionText>[1] = entityNames): string =>
    `<ul>${conditions.map((condition, index) => `<li>${checks ? (checks[index] ? "Complete: " : "Pending: ") : ""}${escape(conditionText(condition, names, actorNames))}</li>`).join("")}</ul>`;
  const nextProposals = proposals.map(proposal => {
    const stale = proposal.revision !== state?.observation?.observation_revision;
    return `<article class="intervention-preview">
      <h3>${proposal.status === "applied" ? "Approved change" : "Proposed change"}</h3>
      <p>${escape(proposal.plan.summary)}</p>
      <ul>${Object.entries(proposal.plan.additions).map(([id, entity]) =>
        `<li><strong>${escape(entity.name)}</strong> (${escape(entity.kind)}): ${escape(entity.description)}
        <br>Place: ${escape(entity.location ?? "new location")}${entity.destination ? ` → ${escape(entity.destination)}` : ""}
        ${entity.hidden ? `<br>Concealed until an NPC searches ${escape(entity.discovery_target)}.` : ""}
        <span class="timeline-note"> [${escape(id)}]</span></li>`).join("")}</ul>
      ${Object.entries(proposal.plan.key_bindings).map(([lock, key]) =>
        `<p>Spare key ${escape(key)} will also unlock ${escape(lock)}; the original key still works.</p>`).join("")}
      ${Object.values(proposal.plan.secondary_goals).map(goal => `<section>
        <h4>Side goal: ${escape(goal.title)}</h4><p>${escape(goal.description)}</p>
        <p>Assigned to: ${escape(goal.assigned_actor_ids.map(actorName).join(", "))}</p>
        <p>Complete when all these conditions hold:</p>
        ${checksMarkup(goal.conditions, undefined, { ...entityNames, ...proposal.plan.additions })}
      </section>`).join("")}
      <details><summary>Full proposed configuration</summary><pre>${escape(pretty(proposal.plan))}</pre></details>
      ${proposal.status === "pending" ? `<p>${stale ? "World changed since preview. Dismiss this and request a fresh proposal." : "No change has been applied yet."}</p>
        <button class="button" data-approve-edit="${escape(proposal.id)}" ${disabled || stale ? "disabled" : ""}>Approve change</button>
        <button class="button subtle" data-dismiss-edit="${escape(proposal.id)}" ${interactionBusy ? "disabled" : ""}>Dismiss</button>` : ""}
    </article>`;
  }).join("");
  if (nextProposals !== proposalMarkup) {
    updateReadingPane(element("world-edit-preview"), nextProposals);
    proposalMarkup = nextProposals;
  }
  const goals = Object.values(state?.world?.secondary_goals ?? {});
  const nextGoals = goals.length ? goals.map(goal => `<article class="intervention-preview">
    <h4>${escape(goal.title)} <span class="tag ${goal.status === "achieved" ? "green" : ""}">${goal.status === "achieved" ? "ACHIEVED" : "ACTIVE"}</span></h4>
    <p>${escape(goal.description)}</p><p>Assigned to: ${escape(goal.assigned_actor_ids.map(actorName).join(", "))}</p>
    ${checksMarkup(goal.conditions, goal.condition_met)}
    ${goal.status === "achieved" ? "<p>The world verified every completion condition.</p>" : ""}
  </article>`).join("") : '<p class="timeline-note">No side goals approved yet. Describe one above to get started.</p>';
  if (nextGoals !== goalMarkup) {
    updateReadingPane(element("secondary-goals"), nextGoals);
    goalMarkup = nextGoals;
  }
}

async function interact(operation: "chat" | "propose" | "approve", payload: Record<string, string>): Promise<void> {
  const runId = state?.run?.id;
  if (!runId || interactionBusy) return;
  interactionBusy = true;
  notice("");
  renderControls();
  renderInteractions();
  try {
    applyState(stateSchema.parse(await api(`/interactions/${operation}`, "POST", { run_id: runId, ...payload })));
    const recorded = eventsSchema.parse(await api("/events?compact=true&limit=200"));
    if (activeRun === runId) {
      events = recorded.events;
      renderTimeline();
    }
    if (operation === "chat") element<HTMLTextAreaElement>("npc-question").value = "";
  } catch (error) { notice(errorMessage(error)); }
  finally {
    interactionBusy = false;
    renderControls();
    renderInteractions();
  }
}

element("chat-actor").addEventListener("change", renderInteractions);
element("npc-chat-form").addEventListener("submit", event => {
  event.preventDefault();
  void interact("chat", { actor_id: element<HTMLSelectElement>("chat-actor").value,
    question: element<HTMLTextAreaElement>("npc-question").value });
});
element("world-edit-form").addEventListener("submit", event => {
  event.preventDefault();
  void interact("propose", { instruction: element<HTMLTextAreaElement>("world-instruction").value });
});
element("world-edit-preview").addEventListener("click", event => {
  const button = event.target instanceof Element ? event.target.closest<HTMLButtonElement>("button") : null;
  if (button?.disabled) return;
  if (button?.dataset.approveEdit) void interact("approve", { proposal_id: button.dataset.approveEdit });
  if (button?.dataset.dismissEdit) {
    dismissedProposals.add(button.dataset.dismissEdit);
    renderInteractions();
  }
});

function renderWorld(): void {
  const snapshot = state;
  const world = snapshot?.world;
  const scene = element("world-scene");
  if (!snapshot || !world) {
    scene.innerHTML = '<div class="empty scene-empty"><span class="empty-icon">◈</span><h3>A world waiting to exist</h3><p>Create a new episode. The world starts with a locked door and a closed box.</p></div>';
    element("world-json").textContent = "No authoritative snapshot loaded.";
    return;
  }
  const actor = world.actors[selectedActor] ?? Object.values(world.actors)[0];
  if (!actor) throw new Error("World snapshot has no actor");
  const perspective = actorPerspective(snapshot, actor.actor_id);
  if (perspective.observation?.bbq) {
    const bbq = perspective.observation.bbq;
    const angle = Math.PI * (Math.max(0, Math.min(1, (bbq.temperature_f - 75) / 300)) - 1);
    const needleX = 120 + 78 * Math.cos(angle), needleY = 120 + 78 * Math.sin(angle);
    const targetAngle = Math.PI * ((bbq.target_f - 75) / 300 - 1);
    const low = Math.min(200, ...bbq.history.map(reading => reading.temperature_f)) - 10;
    const high = Math.max(250, ...bbq.history.map(reading => reading.temperature_f)) + 10;
    const y = (temperature: number) => 100 - 90 * (temperature - low) / (high - low);
    const points = bbq.history.map(reading =>
      `${10 + 280 * reading.seconds / bbq.duration_seconds},${y(reading.temperature_f)}`).join(" ");
    scene.innerHTML = `<section class="bbq-station" aria-label="BBQ temperature control">
      <div class="network-heading"><span class="eyebrow">BBQ / LOW AND SLOW</span><span class="tag ${bbq.flare_active || !bbq.in_band ? "amber" : "green"}">${bbq.flare_active ? "FLARE-UP" : bbq.in_band ? "IN TARGET BAND" : "ADJUSTING"}</span></div>
      <svg class="bbq-gauge" viewBox="0 0 240 175" role="img" aria-label="BBQ temperature ${bbq.temperature_f.toFixed(1)} degrees Fahrenheit; target ${bbq.target_f} degrees Fahrenheit">
        <path class="bbq-gauge-track" d="M30 120 A90 90 0 0 1 210 120"/>
        <path class="bbq-target" d="M${120 + 102 * Math.cos(targetAngle)} ${120 + 102 * Math.sin(targetAngle)} L${120 + 80 * Math.cos(targetAngle)} ${120 + 80 * Math.sin(targetAngle)}"/>
        <path class="bbq-needle" d="M120 120 L${needleX} ${needleY}"/>
        <circle cx="120" cy="120" r="5" fill="currentColor"/>
        <text x="120" y="156" text-anchor="middle">${bbq.temperature_f.toFixed(1)}&#176;F</text>
        <text class="bbq-scale" x="30" y="140" text-anchor="middle">75</text>
        <text class="bbq-scale" x="210" y="140" text-anchor="middle">375</text>
        <text class="bbq-scale" x="120" y="12" text-anchor="middle">TARGET ${bbq.target_f}&#176;F</text>
      </svg>
      <div class="bbq-readouts">
        <div><span class="eyebrow">HEAT DIAL</span><strong>${bbq.heat_percent.toFixed(1)}%</strong><meter min="0" max="100" value="${bbq.heat_percent}" aria-label="Heat dial percentage"></meter></div>
        <div><span class="eyebrow">SIMULATED TIME</span><strong>${clockTime(bbq.elapsed_seconds)}</strong><small>of ${clockTime(bbq.duration_seconds)}</small></div>
        <div><span class="eyebrow">TIME IN BAND</span><strong>${bbq.in_band_percent.toFixed(1)}%</strong><small>${bbq.minimum_in_band_percent}% required</small></div>
        <div><span class="eyebrow">FLARE-UPS</span><strong>${bbq.flare_count}</strong><small>${bbq.flare_active ? "Brief heat spike" : "No active flare-up"}</small></div>
      </div>
      <svg class="bbq-history" viewBox="0 0 300 110" role="img" aria-label="BBQ temperature history; dashed line is the target">
        <rect x="10" y="${y(bbq.target_f + bbq.tolerance_f)}" width="280" height="${y(bbq.target_f - bbq.tolerance_f) - y(bbq.target_f + bbq.tolerance_f)}" class="bbq-band"/>
        <path d="M10 ${y(bbq.target_f)} H290" class="bbq-target-line"/>
        <polyline points="${points}" class="bbq-temperature-line"/>
      </svg>
      <p class="muted">Target ${bbq.target_f}&#176;F &#177;${bbq.tolerance_f}&#176;F. Each NPC action advances 30 simulated seconds; thinking and pausing do not advance time. ${bbq.status === "tending" ? "The NPC adjusts the heat or watches the gauge." : `Session ${bbq.status}. Final temperature must also be in band.`}</p>
    </section>`;
    element("world-json").textContent = pretty(world);
    element("world-revision").textContent = `REV ${world.revision}`;
    return;
  }
  if (perspective.observation?.erp) {
    const terminal = perspective.observation.erp;
    scene.innerHTML = `<section class="erp-terminal" aria-label="ERP terminal">
      <div class="network-heading"><span class="eyebrow">ERP / ACCOUNTS PAYABLE</span><span class="tag">${escape(terminal.invoice_status.replaceAll("_", " ").toUpperCase())}</span></div>
      <p class="muted">Simulated business system / NPC-controlled session / no live ERP connection</p>
      <pre tabindex="0" aria-label="Latest ERP terminal output">${escape(terminal.prompt)} ${escape(terminal.command)}\n\n${escape(terminal.output)}</pre>
      <p class="muted">The NPC issues one ERP command per turn. Inspect the action log for previous commands and validation errors.</p>
    </section>`;
    element("world-json").textContent = pretty(world);
    element("world-revision").textContent = `REV ${world.revision}`;
    return;
  }
  const entities = discoveredEntities(world, actor.actor_id, perspective.observation, perspective.memory);
  const team = Object.keys(snapshot.run?.agents ?? {}).length > 1;
  const network = team ? teamLocationNetwork(snapshot, events) :
    locationNetwork(world, actor.actor_id, perspective.observation, perspective.memory);
  const mapNodes = new Map(network.nodes.map(node => [node.id, node]));
  const inspected = mapNodes.get(selectedMapLocation) ?? mapNodes.get(actor.location_id);
  const mapScroll = scene.querySelector(".network-scroll");
  const scrollTop = mapScroll?.scrollTop ?? 0;
  const scrollLeft = mapScroll?.scrollLeft ?? 0;
  const focusedLocation = document.activeElement instanceof HTMLElement ? document.activeElement.dataset.mapLocation : undefined;
  const routesOpen = scene.querySelector<HTMLDetailsElement>(".network-routes")?.open ?? false;
  const doors = Object.values(entities).filter(entity => entity.kind === "door");
  const nearbyDoors = doors.filter(door => door.location === actor?.location_id || door.destination === actor?.location_id);
  const boxEntry = Object.entries(entities).find(([, entity]) => entity.kind === "container");
  const [boxId, box] = boxEntry ?? ["", undefined];
  const nearbyBox = box && (box.location === actor?.location_id || actor?.inventory.includes(boxId)) ? box : undefined;
  const items = Object.entries(entities).filter(([, entity]) => entity.kind === "item");
  const { escaped, completed } = goalPresentation(world, actor.actor_id, snapshot.run?.goal);
  const doorStatus = (door: typeof doors[number]) => {
    const lock = door.lock_id ? entities[door.lock_id] : undefined;
    return door.health === 0 || (lock?.health === 0 && !door.open) ? "BROKEN" : door.locked ? "LOCKED" : door.open ? "OPEN" : "UNLOCKED";
  };
  scene.innerHTML = `
    ${perspective.observation?.village ? villageMarkup(perspective.observation.village) : ""}
    ${perspective.observation?.village?.warehouse ? `<section class="panel warehouse-manifest" aria-label="Warehouse cart and tasks">
      <div class="network-heading"><span class="eyebrow">WAREHOUSE CART</span><span>${perspective.observation.village.warehouse.cart_load} / ${perspective.observation.village.warehouse.cart_capacity} units · ${escape(perspective.observation.village.warehouse.cart_driver ?? "parked")}</span></div>
      <p class="muted">Cart at ${escape(perspective.observation.village.warehouse.cart_location ?? "unknown")}. ${perspective.observation.village.warehouse.loads.length ? `${perspective.observation.village.warehouse.loads.map(load => `${load.quantity} ${load.product} → ${load.destination}`).join("; ")}` : "No cargo aboard."}</p>
      <details><summary>Pick & putaway manifest</summary><div class="network-routes">${perspective.observation.village.warehouse.tasks.map(task => `<div><b>${escape(task.id)}</b><span>${escape(task.kind.toUpperCase())}</span><span>${task.moved} / ${task.quantity} ${escape(task.product)}</span><span>${escape(task.source)} → ${escape(task.destination)}</span></div>`).join("")}</div></details>
    </section>` : ""}
    <div class="network-heading"><span class="eyebrow">${network.scope === "storehouse" ? "GENERAL STOREHOUSE / SUBMAP" : team ? "CONSOLIDATED TEAM MAP" : "LOCATION NETWORK"}</span><span>${network.nodes.filter(node => !node.unexplored).length} discovered / ${network.edges.length} routes${team ? ` / ${Object.keys(snapshot.run?.agents ?? {}).length} agents` : ""}</span></div>
    <div class="network-scroll" tabindex="0" role="region" aria-label="${team ? "Consolidated team location network" : "Numbered location network"}">
      <div class="network-canvas" style="height:${network.height}px">
        <svg class="network-links" viewBox="0 0 ${network.width} ${network.height}" preserveAspectRatio="none" aria-label="Discovered routes">
          ${network.edges.map((edge, index) => {
            const from = mapNodes.get(edge.source);
            const to = mapNodes.get(edge.target);
            if (!from || !to) throw new Error(`Map route references a missing node: ${edge.id}`);
            const parallels = network.edges.filter(other =>
              (other.source === edge.source && other.target === edge.target) ||
              (other.source === edge.target && other.target === edge.source));
            const offset = (parallels.indexOf(edge) - (parallels.length - 1) / 2) * 55 *
              (edge.source < edge.target ? 1 : -1);
            const distance = Math.hypot(to.x - from.x, to.y - from.y) || 1;
            const cx = (from.x + to.x) / 2 - (to.y - from.y) / distance * offset;
            const cy = (from.y + to.y) / 2 + (to.x - from.x) / distance * offset;
            const labelX = (from.x + 2 * cx + to.x) / 4;
            const labelY = (from.y + 2 * cy + to.y) / 4;
            return `<g class="network-edge ${edge.status}"><title>D${index + 1}: ${escape(edge.name)} / ${edge.status}${edge.requirements.length ? ` / ${escape(edge.requirements.join(", "))}` : ""}</title>
              <path d="M ${from.x} ${from.y} Q ${cx} ${cy} ${to.x} ${to.y}" />
              <rect x="${labelX - 14}" y="${labelY - 9}" width="28" height="18" rx="5" />
              <text x="${labelX}" y="${labelY + 3}">D${index + 1}</text></g>`;
          }).join("")}
        </svg>
        ${network.nodes.map(node => `<button class="network-node ${node.current ? "current" : ""} ${node.unexplored ? "unexplored" : ""} ${node.id === inspected?.id ? "inspected" : ""}"
          style="left:${node.x / network.width * 100}%;top:${node.y}px" data-map-location="${escape(node.id)}"
          aria-label="${node.number ?? "Unknown"}: ${escape(node.name)}${node.current ? team ? `, ${escape(node.actors.join(", "))}` : ", your location" : ""}" aria-pressed="${node.id === inspected?.id}">
          <span class="network-number">${node.number ?? "?"}</span><strong>${escape(node.name)}</strong>
          ${node.actors.length ? `<small>${node.actors.map(id => `<span class="map-actor" data-map-actor="${escape(id)}">${escape(id)}</span>`).join(" + ")}${node.current && !team ? " / YOU" : ""}</small>` : ""}
        </button>`).join("")}
      </div>
    </div>
    <div class="network-legend"><span class="open">Open route</span><span class="closed">Closed / locked / skill-gated</span><span class="broken">Broken</span><span>? Unexplored</span></div>
    ${inspected ? `<div class="network-location"><strong>${inspected.number ? `${inspected.number}. ` : "? "}${escape(inspected.name)}</strong><p>${escape(inspected.description)}</p></div>` : ""}
    <details class="network-routes" ${routesOpen ? "open" : ""}><summary>Route details (${network.edges.length})</summary>${network.edges.map((edge, index) =>
      `<div><span class="route-number">D${index + 1}</span><strong>${escape(edge.name)}</strong><span>${mapNodes.get(edge.source)?.number ?? "?"} ↔ ${mapNodes.get(edge.target)?.number ?? "?"}</span><b class="${edge.status}">${edge.status.toUpperCase()}</b>${edge.requirements.length ? `<small>${escape(edge.requirements.join(" / "))}</small>` : ""}</div>`).join("") || '<p class="muted">No routes discovered yet.</p>'}</details>
    ${team ? "" : `<div class="room-caption"><span class="location-marker">⌖</span><strong>${escape(world.entities[actor?.location_id ?? "room"]?.name ?? actor?.location_id)}</strong><span>WORLD #${world.world_id.slice(0, 6)}</span></div>
    <div class="room-stage ${escaped ? "escaped" : ""}">
      <div class="room-grid"></div>
      ${nearbyDoors.map((door, index) => `<div class="door-object ${door.open ? "is-open" : ""} ${nearbyDoors.length > 1 && index === 0 ? "left-door" : ""}"><div class="door-frame"><div class="door-leaf"><span class="door-knob"></span></div></div><span class="object-label">${escape(door.name)} <b>${doorStatus(door)}</b></span></div>`).join("")}
      <div class="actor-object"><span class="actor-halo"></span><span class="actor-body">◉</span><span class="object-label">${escape(actor?.actor_id ?? "NPC")}<b>${escaped ? "ESCAPED" : completed ? "GOAL COMPLETE" : "IN ROOM"}</b></span></div>
      ${nearbyBox ? `<div class="box-object ${nearbyBox.open || nearbyBox.health === 0 ? "is-open" : ""}"><div class="box-lid"></div><div class="box-base">◇</div><span class="object-label">${escape(nearbyBox.name)} <b>${nearbyBox.health === 0 ? "BROKEN" : nearbyBox.open ? "OPEN" : "CLOSED"}</b></span></div>` : ""}
      ${completed ? `<div class="victory-label">${snapshot.run?.successful === false ? "ASSESSMENT FAILED" : escaped ? "EXIT REACHED ↗" : "GOAL ACHIEVED"}</div>` : ""}
    </div>
    <div class="entity-strip">${items.map(([id, entity]) => {
      const hidden = entity.location === boxId && !box?.open && box?.health !== 0;
      return `<div class="entity-pill"><span class="key-icon">${entity.name.toLowerCase().includes("key") ? "⚿" : "◇"}</span><div><strong>${escape(entity.name)}</strong><small>${escape(hidden ? "Hidden inside box" : entity.location ? `At ${entity.location}` : "Consumed / absent")}</small></div><span class="tag ${hidden ? "amber" : ""}">${hidden ? "HIDDEN" : escape(id)}</span></div>`;
    }).join("")}</div>
    <div class="object-stats">${Object.entries(entities).filter(([, entity]) => entity.kind !== "location").map(([, entity]) => `<div><strong>${escape(entity.name)}</strong><span>${entity.takable ? "Takable" : "Fixed"}</span>${entity.takable ? `<span>${escape(entity.inventory_units ?? 1)} inventory units</span>` : ""}<span>Damage ${escape(entity.damage ?? 0)}</span><span class="${entity.health === 0 ? "broken-stat" : ""}">${entity.health === 0 ? "BROKEN" : entity.health == null ? "Indestructible" : `Health ${escape(entity.health)} / ${escape(entity.max_health)}`}</span>${entity.food ? `<span>${escape(nutritionLabel(entity.nutrition))}</span>` : ""}</div>`).join("")}</div>`}`;
  element("world-json").textContent = pretty(world);
  element("world-revision").textContent = `REV ${world.revision}`;
  const nextScroll = scene.querySelector(".network-scroll");
  if (nextScroll) {
    nextScroll.scrollTop = scrollTop;
    nextScroll.scrollLeft = scrollLeft;
  }
  if (focusedLocation) {
    Array.from(scene.querySelectorAll<HTMLButtonElement>("[data-map-location]"))
      .find(button => button.dataset.mapLocation === focusedLocation)?.focus({ preventScroll: true });
  }
}

function renderSelf(): void {
  const world = state?.world;
  const select = element<HTMLSelectElement>("actor-select");
  if (!world) {
    element("self-content").innerHTML = '<p class="empty compact">No self object loaded.</p>';
    return;
  }
  const actors = Object.keys(world.actors);
  if (!actors.includes(selectedActor)) selectedActor = actors[0] ?? "";
  select.innerHTML = actors.map(id => `<option value="${escape(id)}" ${id === selectedActor ? "selected" : ""}>${escape(id)}</option>`).join("");
  const actor = world.actors[selectedActor];
  if (!actor) return;
  if (state && actorPerspective(state, selectedActor).observation?.bbq) {
    element("self-content").innerHTML = `<div class="self-identity"><div><strong>${escape(actor.actor_id)}</strong><p>${escape(actor.body.description)}</p></div></div>
      <div class="capabilities"><span class="capability">BBQ heat control</span></div>
      <p class="muted">Only temperature tending: adjust the heat dial or monitor the gauge. No inventory, movement or needs. Simulated BBQ only.</p>`;
    return;
  }
  if (state && actorPerspective(state, selectedActor).observation?.erp) {
    element("self-content").innerHTML = `<div class="self-identity"><div><strong>${escape(actor.actor_id)}</strong><p>${escape(actor.body.description)}</p></div></div>
      <div class="capabilities"><span class="capability">ERP terminal</span></div>
      <p class="muted">System role: receipt reconciliation and invoice matching. No physical inventory, movement or needs. Payments and control overrides are not permitted.</p>`;
    return;
  }
  element("self-content").innerHTML = `
    <div class="self-identity"><div class="avatar">◉</div><div><strong>${escape(actor.actor_id)}</strong><p>${escape(actor.body.description)}</p></div></div>
    <div class="capabilities">${actor.body.capabilities.map(cap => `<span class="capability">${escape(cap)}</span>`).join("")}<span class="capacity">${inventoryUnitsUsed(world, actor.actor_id)} / ${actor.body.capacity} units carried</span></div>
    <p class="handling-summary">Body size: ${escape(actor.body.size)} / Grips: ${escape(actor.body.grips.join(", ") || "None")}${actor.body.max_held_items !== null ? ` / ${actor.inventory.length} of ${actor.body.max_held_items} held objects` : ""}. Carrying space does not grant hand-like control.</p>
    <div class="inventory"><span class="eyebrow">INVENTORY</span><div>${actor.inventory.length ? actor.inventory.map(id => `<span class="inventory-item">${escape(world.entities[id]?.name ?? id)} · ${escape(world.entities[id]?.inventory_units ?? 1)} u</span>`).join("") : '<span class="muted">Empty — capacity available</span>'}</div></div>
    <div class="needs-heading"><span class="eyebrow">OPTIONAL NEEDS</span><span>World-enforced constraints</span></div>
    ${Object.entries(actor.needs).map(([name, need]) => `
      <div class="need-row ${need.enabled ? "" : "disabled"}">
        <div class="need-icon">${name === "food" ? "♧" : "☾"}</div>
        <div class="need-info"><strong>${escape(name)}</strong><span>${need.enabled ? (need.level >= need.threshold ? "Movement blocked — recovery needed" : `${need.level} / 100 · threshold ${need.threshold}`) : "Disabled · level retained"}</span><div class="need-track"><div style="width:${Math.max(0, Math.min(100, need.level))}%"></div></div></div>
        <button class="toggle ${need.enabled ? "on" : ""}" data-need="${escape(name)}" data-enabled="${!need.enabled}" role="switch" aria-checked="${need.enabled}" aria-label="Enable ${escape(name)} constraint" ${busy || state?.in_flight || !["ready", "paused", "running"].includes(state?.run?.status ?? "") ? "disabled" : ""}><span></span></button>
      </div>`).join("")}`;
}

function renderObservation(): void {
  const obs = state ? actorPerspective(state, selectedActor).observation : null;
  element("observation-content").innerHTML = observationMarkup(obs);
}

function observationMarkup(obs: State["observation"], identity = true): string {
  if (!obs) {
    return '<div class="empty compact"><p>Awaiting this agent’s own observation from the world MCP.</p></div>';
  }
  return `
    ${identity ? `<p class="muted">${escape(obs.self.actor_id)}${obs.role ? ` / ${escape(obs.role)}` : ""}</p>` : ""}
    <blockquote>${escape(obs.narrative)}</blockquote>
    ${obs.village ? villageMarkup(obs.village) : ""}
    ${obs.voyage ? `<div class="observed-facts"><span class="eyebrow">TIDE & VOYAGE</span><p>${escape(obs.voyage.tide)} tide / ${obs.voyage.turns_until_change} successful physical actions until the next change${obs.voyage.seaworthy !== undefined ? ` / cutter ${obs.voyage.seaworthy ? "seaworthy" : "unfinished"} / navigator ${obs.voyage.crew_aboard ? "aboard" : "not aboard"}` : ""}</p><p class="muted">${escape(obs.voyage.policy)}</p></div>` : ""}
    ${obs.visible_actors ? `<div class="observed-facts"><span class="eyebrow">NEARBY TEAMMATES</span><div>${obs.visible_actors.map(actor => `<span class="fact-chip">${escape(actor.actor_id)} / ${escape(actor.inventory.map(item => item.name).join(", ") || "empty hands")}${actor.capabilities ? ` / skills: ${escape(actor.capabilities.join(", "))}` : ""}</span>`).join("") || '<span class="muted">None here</span>'}</div></div>` : ""}
    ${obs.messages?.length ? `<div class="observed-facts"><span class="eyebrow">HEARD MESSAGES</span>${obs.messages.map(message => `<p><strong>${escape(message.actor_id)}:</strong> ${escape(message.text)}</p>`).join("")}</div>` : ""}
    <div class="observed-facts"><span class="eyebrow">VISIBLE ENTITIES</span><div>${obs.visible_entities.map(entity => `<span class="fact-chip" title="${escape(entity.id + (entity.carry_grips ? ` / carry grips: ${entity.carry_grips.join(", ") || "none"}` : "") + (entity.use_grips ? ` / control grips: ${entity.use_grips.join(", ") || "none"}` : ""))}">${escape(typeof entity.name === "string" ? entity.name : entity.id)}</span>`).join("") || '<span class="muted">None</span>'}</div></div>
    ${obs.skill_challenges?.length ? `<div class="observed-facts"><span class="eyebrow">LOCAL COOPERATIVE WORK</span>${obs.skill_challenges.map(challenge =>
      `<div class="skill-challenge"><strong>${escape(challenge.id.replaceAll("_", " "))}</strong><span class="tag ${challenge.completed_by ? "green" : "amber"}">${escape(challenge.capability)}</span><p>${escape(challenge.description)}</p><p class="muted">${escape(challenge.completed_by ? `Completed by ${challenge.completed_by}` : challenge.reason ?? "Your skills can do this work now.")}</p></div>`).join("")}</div>` : ""}
    <div class="observed-facts"><span class="eyebrow">AVAILABLE INTERACTIONS</span><div>${obs.actions.map(action => `<span class="action-chip ${action.availability === "blocked" ? "blocked" : ""}" title="${escape(action.description + (action.reason ? ` ${action.reason}` : "") + Object.entries(action.target_requirements ?? {}).filter(([, reason]) => reason).map(([id, reason]) => ` ${id}: ${reason}`).join(""))}">${escape(action.id)}${action.availability === "blocked" ? " · blocked" : ""}</span>`).join("")}</div></div>
    <details class="inspector"><summary>Actor-visible JSON <span>${escape(obs.observation_revision)}</span></summary><pre>${escape(pretty(obs))}</pre></details>`;
}

function updateReadingPane(node: HTMLElement, html: string): void {
  if (node.innerHTML === html) return;
  const scroll = node.scrollTop;
  const open = Array.from(node.querySelectorAll("details")).map(details => details.open);
  node.innerHTML = html;
  node.querySelectorAll("details").forEach((details, index) => { details.open = open[index] ?? false; });
  node.scrollTop = scroll;
}

function renderTeamPerspectives(): void {
  const villageOverview = element("village-overview");
  const villageContent = !state ? "" : adminView ? villageDashboardMarkup(state, events) : villageSummaryMarkup(state);
  villageOverview.hidden = !villageContent;
  updateReadingPane(villageOverview, villageContent);
  const agents = state ? agentPerspectives(state) : [];
  const team = agents.length > 1;
  const perspectivesVisible = !adminView || agents.length > 0;
  element("team-overview").hidden = !perspectivesVisible;
  element("observation-panel").hidden = perspectivesVisible;
  element("world-title").textContent = adminView ? (team ? "The whole team, one map" : "The world") : "Their world";
  element("map-scope").textContent = adminView && team ? "COMBINED DISCOVERIES" : "DISCOVERED MAP";
  element("narrative-note").textContent = team ?
    "One chronological adventure following every agent's discoveries, attempts and confirmed outcomes." :
    "A continuous account of what the NPC discovers, attempts and explains.";
  const grid = element("agent-perspectives");
  grid.style.setProperty("--agent-count", String(Math.max(1, Math.min(3, agents.length))));
  if (!perspectivesVisible) {
    grid.replaceChildren();
    delete grid.dataset.agents;
    return;
  }
  if (!agents.length) {
    grid.innerHTML = '<p class="player-empty">Your characters will appear here when you create an adventure.</p>';
    delete grid.dataset.agents;
    return;
  }
  const ids = agents.map(agent => agent.actorId).join(",");
  if (grid.dataset.agents !== ids) {
    grid.dataset.agents = ids;
    grid.innerHTML = agents.map(agent => `<article class="panel agent-perspective" data-agent-id="${escape(agent.actorId)}" aria-label="${escape(agent.actorId)} perspective">
      <div class="agent-heading"><h3>${escape(agent.actorId)}</h3><span class="tag" data-agent-status></span></div>
      <div class="agent-summary" data-agent-summary></div>
      <h4 class="agent-section-heading" data-admin-only>What this agent sees</h4>
      <div class="agent-observation" data-agent-observation data-admin-only tabindex="0" role="region" aria-label="${escape(agent.actorId)} observations"></div>
      <h4 class="agent-section-heading" data-admin-only>Observations & actions</h4>
      <div class="story-feed agent-story" data-agent-story data-admin-only tabindex="0" role="region" aria-label="${escape(agent.actorId)} actions"></div>
    </article>`).join("");
  }
  for (const agent of agents) {
    const card = Array.from(grid.querySelectorAll<HTMLElement>("[data-agent-id]"))
      .find(node => node.dataset.agentId === agent.actorId);
    if (!card) throw new Error(`Missing perspective card: ${agent.actorId}`);
    const status = card.querySelector<HTMLElement>("[data-agent-status]");
    const summary = card.querySelector<HTMLElement>("[data-agent-summary]");
    const observation = card.querySelector<HTMLElement>("[data-agent-observation]");
    const feed = card.querySelector<HTMLElement>("[data-agent-story]");
    if (!status || !summary || !observation || !feed) throw new Error("Incomplete perspective card");
    card.classList.toggle("taking-turn", agent.active);
    status.textContent = agent.status;
    status.className = `tag ${agent.active || agent.status === "At exit" ? "green" : ""}`;
    const self = agent.observation?.self;
    const profile = state?.run?.agent_profiles?.[agent.actorId];
    const heading = card.querySelector("h3");
    if (heading) heading.textContent = profile ? `${profile.name}${adminView ? ` / ${agent.actorId}` : ""}` : agent.actorId;
    updateReadingPane(summary, `<p class="agent-location">⌖ ${escape(agent.locationName)}</p>
      ${agent.observation?.erp ? `<p class="agent-inventory"><strong>ERP session:</strong> ${escape(agent.observation.erp.invoice_status.replaceAll("_", " "))} / terminal only</p>` : `<p class="agent-inventory"><strong>Carrying:</strong> ${escape(self?.inventory.map(item => item.name).join(", ") || "Empty hands")}${self ? ` · ${self.body.carrying.used} / ${self.body.carrying.limit} units` : ""}</p>`}
      <p class="agent-focus"><strong>Current focus:</strong> ${escape(agent.focus || "No task decision recorded yet.")}</p>
      ${self ? `<p><strong>Body size:</strong> ${escape(self.body.size)} / <strong>Grips:</strong> ${escape(self.body.grips.join(", ") || "None")}${self.body.max_held_items !== null ? ` / at most ${self.body.max_held_items} held objects` : ""}</p>` : ""}
      <details class="agent-role" data-admin-only><summary>Role & constraints</summary><p>${escape(agent.role)}</p>
      ${profile ? `<p>${escape(profileText(profile, "IDENTITY.md"))}</p><p>${escape(profileText(profile, "SOUL.md"))}</p><p class="agent-guidance">${escape(profileText(profile, "AGENTS.md"))}</p>` : ""}
        ${self ? `<p>${escape(self.body.description)}</p><p>${escape(self.body.capabilities.map(skill => skill.replace(/_/g, " ")).join(", "))}</p>
        ${self.needs.map(need => `<p>${escape(need.id)}: ${need.enabled ? `${need.level} / 100` : "disabled"}</p>`).join("")}` : ""}
      </details>`);
    updateReadingPane(observation, observationMarkup(agent.observation, false));
    const paragraphs = recordedPage?.paragraphs.filter(paragraph => paragraph.actor_id === agent.actorId) ?? [];
    updateReadingPane(feed, paragraphs.length ? paragraphs.map(paragraph =>
      `<article class="story-entry observation"><p>${escape(paragraph.text)}</p></article>`).join("") :
      '<p class="muted">The recorded perspective will appear here.</p>');
  }
}

function eventSummary(event: RunEvent): { title: string; text: string; tone: string } {
  const payload = record(event.payload);
  switch (event.kind) {
    case "decision": return { title: `${String(payload.action_id)} · ${String(payload.subgoal || "Goal-directed decision")}`, text: String(payload.justification ?? ""), tone: "teal" };
    case "action_request": return { title: `MCP → ${String(payload.action_id)}`, text: pretty(payload.arguments), tone: "amber" };
    case "action_result": return { title: `${String(payload.outcome)} · ${String(payload.code)}`, text: String(payload.explanation), tone: payload.outcome === "REJECTED" ? "red" : "teal" };
    case "error": return { title: "Execution error", text: String(payload.message), tone: "red" };
    case "finished": return { title: String(payload.status), text: String(payload.reason), tone: payload.status === "succeeded" ? "teal" : "red" };
    case "verification": return { title: "Authoritative goal check", text: String(payload.status), tone: payload.status === "achieved" ? "teal" : "neutral" };
    case "independent_progress_summary": return {
      title: "Independent progress summary",
      text: `${String(payload.summary ?? "")} ${String(payload.verdict ?? "").replaceAll("_", " ")}`,
      tone: payload.verdict === "objective_progress" ? "teal"
        : payload.verdict === "looping_or_blocked" ? "amber" : "neutral"
    };
    case "secondary_goal_achieved": return { title: `Side goal completed: ${String(payload.title)}`, text: String(payload.reason), tone: "teal" };
    case "completion_verification": return { title: "Post-run world recheck", text: String(payload.status), tone: payload.status === "achieved" ? "teal" : "red" };
    case "assessment_result": return { title: `Completion grade: ${String(payload.verdict).toUpperCase()}`, text: completionAnalysisSchema.shape.findings.parse(payload.findings).map(finding => finding.reason).join(" "), tone: payload.verdict === "pass" ? "teal" : "red" };
    case "dungeon_master_review": return { title: `Dungeon Master: ${String(payload.verdict)}`, text: z.array(z.object({ reason: z.string() })).parse(payload.findings).map(finding => finding.reason).join(" "), tone: payload.verdict === "defeat" ? "red" : "teal" };
    case "assessment_error": return { title: "Completion review failed", text: String(payload.message), tone: "red" };
    case "observation": return { title: "World observation", text: String(payload.narrative), tone: "neutral" };
    case "world_state_context": return {
      title: "World state snapshot",
      text: String(payload.description ?? "Authoritative world state captured."),
      tone: "neutral"
    };
    case "goal_discovered": return { title: "Task discovered", text: pretty(payload.goal), tone: "teal" };
    case "proxy_request": {
      const compression = payload.compression && typeof payload.compression === "object"
        ? record(payload.compression) : {};
      const normalBytes = Number(compression.normal_user_bytes ?? 0);
      const sentBytes = Number(compression.sent_user_bytes ?? 0);
      const saved = normalBytes > sentBytes ? ` · ${Math.round((1 - sentBytes / normalBytes) * 100)}% smaller` : "";
      return { title: "LLM proxy request", text: `Model: ${String(payload.model)} · ${String(compression.effective_mode ?? "normal")} · ${String(payload.memory_tier ?? compression.memory_tier ?? "current")}${saved}${payload.repair ? " · decision repair" : ""}`, tone: "neutral" };
    }
    case "validation": return { title: payload.valid ? "Decision validated" : "Invalid decision", text: String(payload.error ?? payload.action_id), tone: payload.valid ? "neutral" : "red" };
    case "objective_planning_brief": return {
      title: payload.action_id ? `Deterministic next step · ${String(payload.action_id)}` : "Deterministic planning brief",
      text: String(payload.focus ?? payload.instruction ?? ""), tone: "teal"
    };
    case "loop_recovery": return {
      title: `Replanned · ${String(payload.replacement_action_id)}`,
      text: `Replaced ${String(payload.rejected_action_id)} with ${String(payload.replacement_action_id)} ${pretty(payload.replacement_arguments)}`,
      tone: "amber"
    };
    case "need_toggle": return { title: `Need ${String(payload.need)} ${payload.enabled ? "enabled" : "disabled"}`, text: `Actor ${String(payload.actor_id)}`, tone: "amber" };
    default: return { title: event.kind.replaceAll("_", " "), text: String(payload.reason ?? payload.command ?? ""), tone: "neutral" };
  }
}

function renderStory(): void {
  const paragraphs = recordedPage?.paragraphs.filter(paragraph => !selectedActor || paragraph.actor_id === selectedActor) ?? [];
  updateReadingPane(element("story"), paragraphs.length ? paragraphs.map(paragraph =>
    `<article class="story-entry observation" data-story-id="${escape(paragraph.id)}"><p>${escape(paragraph.text)}</p></article>`).join("") :
    '<div class="empty compact"><p>The recorded story begins when an episode starts.</p></div>');
}

function completionMarkup(analysis?: CompletionAnalysis, source: readonly RunEvent[] = []): string {
  if (!analysis) return '<p class="muted">The story will be reviewed after this attempt ends.</p>';
  if (analysis.status === "pending" || analysis.status === "running") {
    return '<p class="muted">Attempt finished. Rechecking the world and reviewing the resulting story…</p>';
  }
  if (analysis.status === "error") return `<p class="assessment-fail">${adminView ? "NOT GRADED" : "Outcome review unavailable"}: ${escape(analysis.error)}</p><p class="muted">${adminView ? "No success or new failure lesson is assumed. Reassess after resolving the error." : "Open Admin view to resolve the review error. No successful outcome is assumed."}</p>`;
  return `<p class="assessment-${analysis.verdict}"><strong>${escape(adminView ? analysis.verdict?.toUpperCase() : analysis.verdict === "pass" ? "Adventure complete" : "Adventure ended")}</strong>${adminView ? ` · Attempt finished · ${analysis.verdict === "pass" ? "Successful" : "Not successful"}` : ""}</p>
    <ul>${analysis.findings.map(finding => `<li>${escape(finding.reason)}<details><summary>Evidence explained</summary>${evidenceMarkup(finding.evidence_ids, source, analysis.story)}</details></li>`).join("")}</ul>
    <p class="muted">${analysis.verdict === "fail" ? (adminView ? "Failure reasons saved to scenario memory for future attempts." : "Not every adventure succeeds. Try another cast or a different approach.") : "The story and final world state confirm completion."}</p>
    <p class="muted" data-admin-only>Review: ${escape(analysis.model)} · ${analysis.elapsed_seconds.toFixed(1)}s · ${analysis.model_calls} proxy call</p>`;
}

function worldStateDetailMarkup(payload: Record<string, unknown>): string {
  const recorded = payload.details && typeof payload.details === "object"
    ? record(payload.details) : null;
  const currentWorld = state?.world;
  const details = recorded ?? (currentWorld ? {
    revision: currentWorld.revision,
    actors: Object.entries(currentWorld.actors).map(([id, actor]) => ({
      id, location: actor.location_id, inventory: actor.inventory,
    })),
    entities: Object.entries(currentWorld.entities).map(([id, entity]) => ({
      id,
      name: entity.name,
      kind: entity.kind,
      location: entity.location,
      destination: entity.destination,
      open: entity.open,
      locked: entity.locked,
      broken: entity.broken,
      health: entity.health,
      max_health: entity.max_health,
      damage: entity.damage,
      inventory_units: entity.inventory_units,
    })),
  } : null);
  if (!details) {
    return '<p class="muted">This legacy world-state event stored only its summary.</p>';
  }
  const actors = z.array(z.object({
    id: z.string(), location: z.unknown().optional(), inventory: z.array(z.unknown()).default([])
  })).parse(details.actors ?? []);
  const entities = z.array(z.object({
    id: z.string(), name: z.string().optional(), kind: z.string().optional(),
    location: z.unknown().optional(), destination: z.unknown().optional(),
    open: z.boolean().nullable().optional(), locked: z.boolean().nullable().optional(),
    broken: z.boolean().optional(), health: z.number().nullable().optional(),
    max_health: z.number().nullable().optional(), damage: z.number().optional(),
    inventory_units: z.number().optional()
  }).passthrough()).parse(details.entities ?? []);
  return `<div class="world-state-detail">
    <div class="timeline-note">Authoritative revision ${escape(details.revision ?? "unknown")} · ${actors.length} actor(s) · ${entities.length} entities</div>
    <h4>Actors</h4>${actors.map(actor => `<p><strong>${escape(actor.id)}</strong> · ${escape(String(actor.location ?? "unknown location"))} · carrying ${escape(actor.inventory.map(String).join(", ") || "nothing")}</p>`).join("") || '<p class="muted">No actors.</p>'}
    <h4>Entities</h4>${entities.map(entity => {
      const state = [
        entity.location !== undefined ? `at ${String(entity.location)}` : "",
        entity.destination !== undefined ? `to ${String(entity.destination)}` : "",
        entity.open === true ? "open" : entity.open === false ? "closed" : "",
        entity.locked === true ? "locked" : entity.locked === false ? "unlocked" : "",
        entity.broken ? "broken" : "",
        entity.health !== undefined && entity.health !== null
          ? `health ${entity.health}${entity.max_health != null ? `/${entity.max_health}` : ""}` : "",
        entity.damage ? `damage ${entity.damage}` : "",
        entity.inventory_units ? `${entity.inventory_units} unit(s)` : "",
      ].filter(Boolean).join(" · ");
      return `<p><strong>${escape(entity.name ?? entity.id)}</strong>${entity.kind ? ` (${escape(entity.kind)})` : ""}<br><span class="muted">${escape(state || entity.id)}</span></p>`;
    }).join("") || '<p class="muted">No entities.</p>'}
  </div>`;
}

function renderCompletionAnalysis(): void {
  updateReadingPane(element("completion-analysis"), completionMarkup(state?.run?.completion_analysis, events));
}

function rawStoryMarkup(source: readonly RunEvent[]): string {
  const visible = source.filter(event => [
    "observation", "action_request", "action_result", "decision", "verification", "finished",
  ].includes(event.kind));
  if (!visible.length) return "<p>Waiting for the first recorded event…</p>";
  return `<p role="status" class="muted">Raw events are shown while the formatted story catches up.</p>` +
    visible.slice(-100).map(event => `<details class="inspector">
      <summary>Event ${event.sequence}: ${escape(event.kind)}${event.cycle ? ` · cycle ${event.cycle}` : ""}</summary>
      <pre>${escape(JSON.stringify(event, null, 2))}</pre>
    </details>`).join("");
}

function renderNarrative(): void {
  const run = state?.run;
  const days = recordedPage?.days ?? [];
  element("story-day-tools").hidden = !days.length;
  if (selectedStoryDay !== null && !days.includes(selectedStoryDay)) selectedStoryDay = null;
  const selector = element<HTMLSelectElement>("story-day");
  const options = storyDayOptions(days);
  if (selector.innerHTML !== options) selector.innerHTML = options;
  selector.value = selectedStoryDay === null ? "all" : String(selectedStoryDay);
  if (run && !recordedPage) {
    element<HTMLButtonElement>("copy-story").disabled = true;
    element("narrative").innerHTML = rawStoryMarkup(events);
    return;
  }
  element<HTMLButtonElement>("copy-story").disabled = copyingStory || !run || !recordedPage?.paragraphs.length ||
    Boolean(recordedPage.error) || Boolean(recordedPage.backfilling);
  const node = element("narrative");
  const page = recordedPage;
  const html = page?.error ? `<p role="alert">Story restoration failed: ${escape(page.error)}. Restart the server to retry.</p>` :
    (page?.paragraphs.map(paragraph => `<p data-narrative-id="${escape(paragraph.id)}">${escape(paragraph.text)}</p>`).join("") ||
     (page?.backfilling ? rawStoryMarkup(events) :
      selectedStoryDay === null ? "<p>The story will unfold here as the NPC discovers the world.</p>" :
      "<p>No adventure narrative is recorded for this day yet.</p>")) +
    (page?.backfilling && page.paragraphs.length ? `<p role="status">Restoring recorded story (${page.cursor} / ${page.total_events} events)…</p>` : "") +
    (page?.next !== null && page ? '<button class="button subtle" id="story-next" type="button">Next 100 paragraphs →</button>' : "");
  if (node.innerHTML === html) return;
  const hasStory = node.querySelector("[data-narrative-id]") !== null;
  const atEnd = node.scrollHeight - node.scrollTop - node.clientHeight < 36;
  const scroll = node.scrollTop;
  node.innerHTML = html;
  node.scrollTop = hasStory ? (atEnd ? node.scrollHeight : scroll) : 0;
}

async function loadRecordedStory(after = 0): Promise<void> {
  const run = state?.run;
  if (!run) return;
  const request = ++storyRequest;
  const day = selectedStoryDay;
  const query = new URLSearchParams({after: String(after)});
  query.set("format", selectedReportFormat);
  if (day !== null) query.set("day", String(day));
  if (!run.agents) query.set("actor", selectedActor || run.actor_id);
  storyPageRun = run.id;
  if (!after) recordedPage = null;
  renderNarrative();
  try {
    const page = recordedStorySchema.parse(await api(`/story/${run.id}?${query}`));
    if (request !== storyRequest || activeRun !== run.id || selectedStoryDay !== day) return;
    recordedPage = page;
    renderNarrative();
    renderStory();
    renderTeamPerspectives();
    if (page.backfilling && !page.error) window.setTimeout(() => {
      if (request === storyRequest && activeTab === "story") void loadRecordedStory(after);
    }, 1000);
  } catch (error) {
    if (request === storyRequest) {
      element("narrative").innerHTML = `<p role="alert">Could not load recorded story: ${escape(errorMessage(error))}</p>`;
    }
  }
}

element("narrative").addEventListener("click", event => {
  if ((event.target as Element).closest("#story-next") && recordedPage?.next !== null) {
    void loadRecordedStory(recordedPage!.next!);
  }
});

function storyDayOptions(days: readonly number[]): string {
  return '<option value="all">All days</option>' +
    days.map(day => `<option value="${day}">Day ${day}</option>`).join("");
}

element("story-day").addEventListener("change", () => {
  const value = element<HTMLSelectElement>("story-day").value;
  selectedStoryDay = value === "all" ? null : Number(value);
  void loadRecordedStory();
  element("narrative").scrollTop = 0;
});

element("report-format").addEventListener("change", () => {
  selectedReportFormat = reportFormatSchema.parse(element<HTMLSelectElement>("report-format").value);
  localStorage.setItem("npcsim.reportFormat", selectedReportFormat);
  void loadRecordedStory();
  if (archivedRun && element<HTMLDialogElement>("history-dialog").open) void loadArchiveStory();
});

async function copyAdventureStory(copy: () => Promise<void>): Promise<void> {
  try {
    await copy();
    notice("Story copied to the clipboard.");
  } catch (error) {
    notice(`Could not copy the story: ${errorMessage(error)}`);
  }
}

element("copy-story").addEventListener("click", () => {
  if (!state?.run || element<HTMLButtonElement>("copy-story").disabled) return;
  const run = state.run;
  const day = selectedStoryDay;
  const format = selectedReportFormat;
  copyingStory = true;
  renderNarrative();
  void copyAdventureStory(() => copyRecordedPages(
    async after => {
      const query = new URLSearchParams({after: String(after)});
      query.set("format", format);
      if (day !== null) query.set("day", String(day));
      if (!run.agents) query.set("actor", selectedActor || run.actor_id);
      return recordedStorySchema.parse(await api(`/story/${run.id}?${query}`));
    }, run.id, navigator.clipboard
  )).finally(() => {
    copyingStory = false;
    renderNarrative();
  });
});

function outcomeVerificationMarkup(source: readonly RunEvent[]): {
  html: string; finishedSequence: number | null
} {
  const finished = [...source].reverse().find(event => event.kind === "finished");
  const run = state?.run;
  if (!finished || !run) return {html: "", finishedSequence: null};
  const followup = source.filter(event => event.sequence > finished.sequence);
  if (!followup.length) return {html: "", finishedSequence: finished.sequence};
  const analysis = run.completion_analysis;
  const finishedPayload = record(finished.payload);
  const tokens = followup.reduce((sum, event) => {
    const payload = record(event.payload);
    const usage = record(payload.usage ?? {});
    return sum + (typeof usage.total_tokens === "number" ? usage.total_tokens : 0);
  }, 0);
  const verdict = analysis?.verdict?.toUpperCase() ?? analysis?.status.toUpperCase() ?? "PENDING";
  return {
    finishedSequence: finished.sequence,
    html: `<details class="event ${analysis?.verdict === "pass" ? "positive" : "warning"}">
      <summary><span class="event-marker"></span><div class="event-body">
        <div class="event-meta">OUTCOME VERIFICATION <span>${followup.length} internal events</span></div>
        <strong>${escape(verdict)} · ${escape(String(finishedPayload.status ?? run.status).replaceAll("_", " "))}</strong>
        <p>${escape(String(finishedPayload.reason ?? run.reason))} ${analysis?.model ? `Reviewed by ${escape(analysis.model)}` : ""}${tokens ? ` · ${tokens.toLocaleString()} reporting tokens` : ""}.</p>
      </div><span class="expand-icon">＋</span></summary>
      <div class="event-detail"><p>The NPC stopped acting before this reporting phase. These events verify the world, explain the final action, and grade the episode; they are not additional NPC steps.</p>
        <details><summary>View ${followup.length} verification and reporting events</summary>
          ${followup.map(event => `<p><strong>#${event.sequence} ${escape(event.kind)}</strong></p><pre>${escape(JSON.stringify(event, null, 2))}</pre>`).join("")}
        </details>
      </div>
    </details>`,
  };
}

function dependencyTracksMarkup(
  payload: Record<string, unknown>,
  events: readonly RunEvent[],
  sequence: number,
): string {
  let tracks: unknown = payload.dependency_tracks;
  if (!Array.isArray(tracks) || !tracks.length) {
    const update = [...events].reverse().find(event =>
      event.sequence < sequence
      && event.kind === "agency_dependency_tracks_updated");
    const updatePayload = update ? record(update.payload) : {};
    tracks = updatePayload.tracks;
  }
  if (!Array.isArray(tracks) || !tracks.length) return "";
  return `<section class="dependency-plans">
    <span class="eyebrow">ACTIVE DEPENDENCY PLANS</span>
    <div class="dependency-plan-list">${tracks.map(value => {
      if (!value || typeof value !== "object" || Array.isArray(value)) return "";
      const track = record(value);
      const plan = Array.isArray(track.plan)
        ? track.plan.filter(item => typeof item === "string").map(item =>
          `<li>${escape(String(item))}</li>`).join("")
        : "";
      return `<article class="dependency-plan">
        <strong>${escape(String(track.objective ?? track.id ?? "Objective"))}</strong>
        <small>${track.plan_source === "npc" ? "Plan authored by NPC" : "Earned constraints / plan pending"}</small>
        <p><b>Current blocker:</b> ${escape(String(track.blocker ?? "None recorded"))}</p>
        ${plan ? `<ol>${plan}</ol>` : ""}
        <p><b>Next dependency:</b> ${escape(String(track.next_dependency ?? "Re-evaluate from current evidence."))}</p>
        <small>Persist until: ${escape(String(track.persist_until ?? "world evidence changes"))}</small>
      </article>`;
    }).join("")}</div>
  </section>`;
}

function structuredNotebookMarkup(payload: Record<string, unknown>): string {
  const entries = payload.structured_notebook;
  if (!Array.isArray(entries) || !entries.length) return "";
  return `<section class="structured-notebook">
    <span class="eyebrow">NPC STRUCTURED NOTEBOOK</span>
    <div class="notebook-entry-list">${entries.map(value => {
      if (!value || typeof value !== "object" || Array.isArray(value)) return "";
      const entry = record(value);
      if (entry.status !== "active") return "";
      return `<article class="notebook-entry">
        <strong>${escape(String(entry.kind ?? "note"))}${entry.source_id ? ` · ${escape(String(entry.source_id))}` : ""}</strong>
        <p>${escape(String(entry.summary ?? ""))}</p>
        <small>${escape(String(entry.confidence ?? "confirmed"))}${entry.evidence_revision ? ` · ${escape(String(entry.evidence_revision))}` : ""}</small>
      </article>`;
    }).join("")}</div>
  </section>`;
}

function renderTimeline(updateStory = true): void {
  renderTriage();
  if (updateStory) {
    renderInteractions();
    renderDungeonMaster();
    renderCompletionAnalysis();
    renderTeamPerspectives();
    renderStory();
    renderNarrative();
  }
  const timelineEvents = events.filter(event => !playback.active || event.sequence <= (state?.event_count ?? 0));
  element("event-count").textContent = String(timelineEvents.length);
  const outcome = outcomeVerificationMarkup(timelineEvents);
  const shown = timelineEvents.filter(event =>
    filter === "all"
      ? outcome.finishedSequence === null || event.sequence <= outcome.finishedSequence
      : event.kind === filter || (filter === "error" && ["validation", "finished"].includes(event.kind)));
  if (!shown.length) {
    element("timeline").innerHTML = '<div class="empty"><span class="empty-icon">⌁</span><h3>Watch a goal become action</h3><p>Start an episode, connect the proxy, then step or run the agent.</p></div>';
    return;
  }

  element("timeline").innerHTML = (filter === "all" ? outcome.html : "") +
    (shown.length > timelineLimit
    ? `<button class="button subtle" data-more-events>Show 100 older events (${shown.length - timelineLimit} more)</button>` : "") +
    shown.slice(-timelineLimit).reverse().map(event => {
    const summary = eventSummary(event);
    if (event.village_minute !== undefined) {
      summary.text = villageClockText(summary.text);
    }
    const payload = record(event.payload);
    const evidence = evidenceReferences(event.payload);
    const story = event.kind === "assessment_result" ?
      completionAnalysisSchema.shape.story.optional().parse(payload.story) ?? [] : [];
    return `<details class="event ${summary.tone}" data-event-id="${escape(event.id)}" ${expanded.has(event.id) ? "open" : ""}>
      <summary><span class="event-marker"></span><div class="event-body"><div class="event-meta">CYCLE ${event.cycle.toString().padStart(2, "0")} <span>${escape(villageTimeline(event, state?.run?.agent_profiles) ?? event.actor_name ?? event.actor_id)}</span>      ${event.free_action ? "<span>FREE MILESTONE</span>" : ""}<span>${new Date(event.timestamp).toLocaleTimeString()}</span><span>#${event.sequence}</span></div><strong>${escape(summary.title)}</strong><p>${escape(summary.text)}</p></div><span class="expand-icon">＋</span></summary>
      <div class="event-detail">${event.kind === "world_state_context" ? worldStateDetailMarkup(payload) : ""}${event.kind === "decision" ? `<div class="expected"><span class="eyebrow">EXPECTED OUTCOME</span><p>${escape(payload.expected_outcome)}</p></div>${dependencyTracksMarkup(payload, timelineEvents, event.sequence)}${structuredNotebookMarkup(payload)}` : ""}${evidence.length ? `<h4>Evidence explained</h4>${evidenceMarkup(evidence, timelineEvents, story)}` : ""}<details data-technical-id="${escape(event.id)}"><summary>Original technical JSON</summary><pre></pre></details></div>
    </details>`;
  }).join("");
}

element("admin-triage").addEventListener("click", event => {
  if (!(event.target instanceof Element)) return;
  if (event.target.closest("[data-triage-team]")) {
    event.preventDefault();
    const team = element("team-overview");
    team.tabIndex = -1;
    team.focus({ preventScroll: true });
    team.scrollIntoView({ block: "start" });
    return;
  }
  if (event.target.closest("[data-triage-budget]")) {
    event.preventDefault();
    const budget = element<HTMLDetailsElement>("budget-controls");
    budget.open = true;
    budget.querySelector("summary")?.focus();
    budget.scrollIntoView({ block: "start" });
    return;
  }
  const id = event.target.closest<HTMLButtonElement>("[data-triage-event]")?.dataset.triageEvent;
  if (!id) return;
  const index = events.findIndex(item => item.id === id);
  if (index < 0) return;
  filter = "all";
  element<HTMLSelectElement>("event-filter").value = filter;
  timelineLimit = Math.max(timelineLimit, events.length - index);
  expanded.add(id);
  selectTab("technical", true);
  renderTimeline(false);
  const item = [...element("timeline").querySelectorAll<HTMLDetailsElement>("[data-event-id]")]
    .find(detail => detail.dataset.eventId === id);
  item?.querySelector("summary")?.focus({ preventScroll: true });
  item?.scrollIntoView({ block: "center" });
});

async function command(name: string): Promise<void> {
  if (busy) return;
  if ((name === "reset" || name === "start") && state?.run &&
      ["ready", "running", "paused"].includes(state.run.status) &&
      !confirm(adminView ? "Replace the active episode with a fresh world? Existing JSON history will be kept." :
        "Replace the current adventure with a fresh start? Its saved history will be kept.")) return;
  busy = true;
  notice("");
  renderControls();
  try {
    if (name === "start") {
      skillMode = skillModeSchema.parse(element<HTMLSelectElement>("skill-mode").value);
      turnMode = turnModeSchema.parse(element<HTMLSelectElement>("turn-mode").value);
      decisionMode = decisionModeSchema.parse(element<HTMLSelectElement>("decision-mode").value);
      decisionPolicy = decisionPolicySchema.parse(element<HTMLSelectElement>("decision-policy").value);
      if (decisionPolicy !== "directed") {
        if (decisionMode !== "llm") {
          throw new Error("Agency policy requires LLM decisions. Select LLM decisions only.");
        }
        agencyConfig = readAgencyControls();
      }
    }
    const scenario = name === "reset" ? state?.run?.scenario_id : selectedScenario;
    if (name === "start") {
      const choice = scenarioChoices.find(choice => choice.id === scenario);
      if (!choice) throw new Error("Choose a scenario before starting.");
      validateAssignments(choice.agent_slots.map(slot => slot.id), assignments, profiles);
    }
    const nextState = stateSchema.parse(await api(name === "reopen" ? "/adventure/reopen" : `/control/${name}`, "POST",
      name === "reopen" ? {run_id: state?.run?.id} : (name === "start" || name === "reset") && scenario ? {
        scenario_id: scenario, ...(name === "start" ? {
          agent_assignments: assignments, skill_mode: skillMode, turn_mode: turnMode,
          decision_mode: decisionMode, decision_policy: decisionPolicy,
          ...(decisionPolicy === "agency" ? { agency: agencyConfig } : {})
        } : {})
      } : {}));
    notice("");
    applyState(nextState);
  } catch (error) { notice(errorMessage(error)); }
  finally { busy = false; renderControls(); renderSelf(); }
}
element("controls").addEventListener("click", event => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest<HTMLButtonElement>("[data-command]");
  if (button?.dataset.command) void command(button.dataset.command);
});
if (adminView) element("run-until-complete").addEventListener("change", event => {
  if (!(event.target instanceof HTMLInputElement) || !state?.run || busy || interactionBusy) return;
  const request = runModeSchema.parse({run_id: state.run.id, run_until_complete: event.target.checked});
  if (request.run_until_complete && !confirm("Ignore all adventure budgets? Model charges can continue without a spending limit until the cycle ends or you pause.")) {
    renderControls();
    return;
  }
  busy = true;
  renderControls();
  void (async () => {
    try {
      applyState(stateSchema.parse(await api("/adventure/run-mode", "POST", request)));
      element("budget-message").textContent = request.run_until_complete ?
        (state?.run?.status === "running" ? "Run until complete enabled. The adventure is still running." :
          "Run until complete enabled. Press Resume when ready.") : "Budget limits restored.";
    } catch (error) {
      const message = errorMessage(error);
      element("budget-message").textContent = message;
      notice(message);
    } finally { busy = false; renderControls(); }
  })();
});
if (adminView) element("budget-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!state?.run || busy || interactionBusy) return;
  const runId = state.run.id;
  void (async () => {
    busy = true;
    renderControls();
    element("budget-message").textContent = "Updating budget after the current turn...";
    try {
      const request = budgetExtensionSchema.parse({
        run_id: runId,
        add_model_calls: element<HTMLInputElement>("budget-calls").valueAsNumber,
        add_tokens: element<HTMLInputElement>("budget-tokens").valueAsNumber,
        add_actions: element<HTMLInputElement>("budget-actions").valueAsNumber,
        add_seconds: element<HTMLInputElement>("budget-minutes").valueAsNumber * 60
      });
      applyState(stateSchema.parse(await api("/budget/extend", "POST", request)));
      element("budget-message").textContent = state?.run?.status === "running" ?
        "Budget extended. The adventure is still running." : "Budget extended. Press Resume when ready.";
    } catch (error) {
      const message = error instanceof z.ZodError ?
        error.issues.map(issue => issue.message).join(" ") : errorMessage(error);
      element("budget-message").textContent = message;
      notice(message);
    } finally { busy = false; renderControls(); }
  })();
});
element("supplier-form").addEventListener("submit", event => {
  event.preventDefault();
  const run = state?.run;
  const revision = state?.observation?.observation_revision;
  if (!adminView || !run || !revision || busy || interactionBusy || state?.in_flight ||
      run.status === "running" || element<HTMLFormElement>("supplier-form").hidden) return;
  const supplier_alternatives = Object.fromEntries(Array.from(
    element("supplier-options").querySelectorAll<HTMLInputElement>("[data-supplier-good]"), input =>
      [input.dataset.supplierGood!, input.value.split(",").map(id => id.trim()).filter(Boolean)] as const
  ).filter(([, ids]) => ids.length));
  const message = element("supplier-message");
  message.textContent = "Saving supplier policy…";
  busy = true;
  renderControls();
  void api("/village/configure", "POST", {
    run_id: run.id, request_id: `suppliers-${crypto.randomUUID?.() ?? `${Date.now()}-${Math.random()}`}`,
    expected_revision: revision, configuration: { supplier_alternatives }
  }).then(payload => {
    applyState(stateSchema.parse(payload));
    message.textContent = "Supplier policy saved for this episode.";
  }).catch(error => { message.textContent = errorMessage(error); }).finally(() => {
    busy = false;
    renderControls();
  });
});
element("self-content").addEventListener("click", event => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest<HTMLButtonElement>("[data-need]");
  if (!button?.dataset.need || !state || busy) return;
  busy = true;
  renderControls();
  void api(`/actors/${encodeURIComponent(selectedActor)}/needs/${encodeURIComponent(button.dataset.need)}`, "PUT", {
    enabled: button.dataset.enabled === "true"
  }).then(payload => applyState(stateSchema.parse(payload))).catch(error => notice(errorMessage(error))).finally(() => {
    busy = false; renderSelf(); renderControls();
  });
});
element("actor-select").addEventListener("change", () => {
  selectedActor = element<HTMLSelectElement>("actor-select").value;
  selectedMapLocation = "";
  renderSelf(); renderWorld(); renderObservation(); renderBakery(); renderStory();
  if (!state?.run?.agents) void loadRecordedStory();
});
element("world-scene").addEventListener("click", event => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest<HTMLButtonElement>("[data-map-location]");
  if (!button?.dataset.mapLocation) return;
  selectedMapLocation = button.dataset.mapLocation;
  renderWorld();
});
if (adminView) element("scenario-select").addEventListener("change", () => {
  selectedScenario = element<HTMLSelectElement>("scenario-select").value;
  assignments = {};
  renderAssignments();
});
element("skill-mode").addEventListener("change", () => {
  skillMode = skillModeSchema.parse(element<HTMLSelectElement>("skill-mode").value);
  renderAssignments();
});
element("turn-mode").addEventListener("change", () => {
  turnMode = turnModeSchema.parse(element<HTMLSelectElement>("turn-mode").value);
  renderAssignments();
});
element("decision-mode").addEventListener("change", () => {
  decisionMode = decisionModeSchema.parse(element<HTMLSelectElement>("decision-mode").value);
  renderAssignments();
});
element("decision-policy").addEventListener("change", () => {
  decisionPolicy = decisionPolicySchema.parse(element<HTMLSelectElement>("decision-policy").value);
  if (decisionPolicy !== "directed" && decisionMode !== "llm") {
    decisionMode = "llm";
  }
  renderAssignments();
});
element("agent-assignments").addEventListener("change", event => {
  if (!(event.target instanceof HTMLSelectElement) || !event.target.dataset.agentSlot) return;
  assignments[event.target.dataset.agentSlot] = event.target.value;
  renderAssignments();
});
element("profile-select").addEventListener("change", () => renderProfileEditor());
element("agent-document-select").addEventListener("change", () => renderDocumentEditor());
element("save-agent-document").addEventListener("click", () => {
  void (async () => {
    const button = element<HTMLButtonElement>("save-agent-document");
    button.disabled = true;
    element("agent-document-message").textContent = "";
    try {
      const profile = profiles.find(profile => profile.id === element<HTMLSelectElement>("profile-select").value);
      const name = element<HTMLSelectElement>("agent-document-select").value;
      if (!profile || !Object.hasOwn(profile.documents, name)) throw new Error("Choose an agent and a Markdown document.");
      const saved = agentProfileSchema.parse(await api(`/agents/${encodeURIComponent(profile.id)}`, "PUT", {
        ...profile, documents: { [name]: element<HTMLTextAreaElement>("agent-document-text").value }
      }));
      profiles = profiles.map(profile => profile.id === saved.id ? saved : profile);
      renderProfileEditor(saved.id);
      renderAssignments();
      element("agent-document-message").textContent = `${name} saved. Applies to new adventures.`;
    } catch (error) { notice(errorMessage(error)); }
    finally { button.disabled = false; }
  })();
});
element("save-agent").addEventListener("click", () => {
  void (async () => {
    const button = element<HTMLButtonElement>("save-agent");
    button.disabled = true;
    element("profile-message").textContent = "";
    try {
      const profile = agentProfileSchema.parse(JSON.parse(element<HTMLTextAreaElement>("profile-json").value));
      const saved = agentProfileSchema.parse(await api(`/agents/${encodeURIComponent(profile.id)}`, "PUT", profile));
      profiles = [...profiles.filter(profile => profile.id !== saved.id), saved].sort((a, b) => a.id.localeCompare(b.id));
      renderProfileEditor(saved.id);
      renderAssignments();
      element("profile-message").textContent = `${saved.name} saved. Applies to new episodes.`;
    } catch (error) { notice(errorMessage(error)); }
    finally { button.disabled = false; }
  })();
});
element("save-dungeon-master").addEventListener("click", () => {
  void (async () => {
    const button = element<HTMLButtonElement>("save-dungeon-master");
    button.disabled = true;
    element("dungeon-master-message").textContent = "";
    try {
      const config = dungeonMasterConfigSchema.parse(JSON.parse(element<HTMLTextAreaElement>("dungeon-master-json").value));
      dungeonMasterConfig = dungeonMasterConfigSchema.parse(await api("/dungeon-master", "PUT", config));
      element<HTMLTextAreaElement>("dungeon-master-json").value = pretty(dungeonMasterConfig);
      element("dungeon-master-message").textContent = "Supervisor saved. Applies to new episodes.";
      renderDungeonMaster();
    } catch (error) { notice(errorMessage(error)); }
    finally { button.disabled = false; }
  })();
});

element("save-clock").addEventListener("click", () => {
  const input = element<HTMLInputElement>("clock-rate");
  if (!input.reportValidity() || busy) return;
  const rate = input.valueAsNumber;
  const mode = element<HTMLSelectElement>("clock-mode").value;
  busy = true;
  renderBakery();
  void api("/clock", "PUT", { rate, mode })
    .then(payload => applyState(stateSchema.parse(payload)))
    .catch(error => notice(errorMessage(error)))
    .finally(() => { busy = false; renderBakery(); renderControls(); });
});
element("event-filter").addEventListener("change", () => {
  filter = element<HTMLSelectElement>("event-filter").value;
  timelineLimit = 100;
  renderTimeline(false);
});
element("timeline").addEventListener("click", event => {
  if (event.target instanceof Element && event.target.closest("[data-more-events]")) {
    timelineLimit += 100;
    renderTimeline(false);
  }
});
element("timeline").addEventListener("toggle", event => {
  if (!(event.target instanceof HTMLDetailsElement)) return;
  const details = event.target;
  const id = details.dataset.eventId;
  if (id) details.open ? expanded.add(id) : expanded.delete(id);
  const technicalId = details.dataset.technicalId;
  if (!technicalId || !details.open) return;
  const recorded = events.find(item => item.id === technicalId);
  const pre = details.querySelector("pre");
  if (!recorded || !pre) return;
  const cached = technicalEvents.get(technicalId);
  if (cached || !record(recorded.payload).technical_payload_omitted) {
    pre.textContent = pretty((cached ?? recorded).payload);
    return;
  }
  pre.textContent = "Loading original technical JSON...";
  void api(`/events/${recorded.sequence}?run_id=${encodeURIComponent(recorded.run_id)}`).then(payload => {
    const original = eventSchema.parse(payload);
    if (original.run_id !== activeRun) return;
    technicalEvents.set(original.id, original);
    pre.textContent = pretty(original.payload);
  }).catch(error => { pre.textContent = `Could not load event: ${errorMessage(error)}`; });
}, true);

element("discover").addEventListener("click", () => {
  const button = element<HTMLButtonElement>("discover");
  button.disabled = true;
  element("proxy-message").textContent = "Checking the configured proxy…";
  void api("/models").then(payload => {
    const models = modelsSchema.parse(payload).models;
    for (const id of ["default-model-select", "decision-model-select", "text-model-select", "reasoning-model-select", "evaluation-model-select"]) {
      const select = element<HTMLSelectElement>(id);
      const selected = select.value;
      select.innerHTML = `<option value="">Use default model</option>${models.map(model => `<option value="${escape(model)}">${escape(model)}</option>`).join("")}`;
      if (models.includes(selected)) select.value = selected;
    }
    element("proxy-status").textContent = "CONNECTED";
    element("proxy-status").className = "tag green";
    element("proxy-message").textContent = `${models.length} model(s) available. Save your selection before running.`;
  }).catch(error => {
    element("proxy-status").textContent = "UNREACHABLE";
    element("proxy-status").className = "tag amber";
    element("proxy-message").textContent = errorMessage(error);
  }).finally(() => { button.disabled = false; });
});
element("save-proxy").addEventListener("click", () => {
  if (!state) return;
  const config = structuredClone(state.config);
  config.proxy.base_url = element<HTMLInputElement>("proxy-url").value.trim();
  config.proxy.model = element<HTMLSelectElement>("default-model-select").value || state.config.proxy.model;
  config.proxy.decision_model = element<HTMLSelectElement>("decision-model-select").value || config.proxy.model;
  config.proxy.text_generation_model = element<HTMLSelectElement>("text-model-select").value || config.proxy.model;
  config.proxy.reasoning_model = element<HTMLSelectElement>("reasoning-model-select").value || config.proxy.model;
  config.proxy.evaluation_model = element<HTMLSelectElement>("evaluation-model-select").value || config.proxy.model;
  config.proxy.text_generation_message_format = element<HTMLSelectElement>("text-format-select").value as State["config"]["proxy"]["message_format"];
  config.proxy.decision_message_format = element<HTMLSelectElement>("decision-format-select").value as State["config"]["proxy"]["message_format"];
  config.proxy.reasoning_message_format = element<HTMLSelectElement>("reasoning-format-select").value as State["config"]["proxy"]["message_format"];
  config.proxy.evaluation_message_format = element<HTMLSelectElement>("evaluation-format-select").value as State["config"]["proxy"]["message_format"];
  for (const purpose of ["text_generation", "decision", "reasoning", "evaluation"] as const) {
    config.proxy[`${purpose}_message_deduplicate`] = element<HTMLInputElement>(`${purpose}-deduplicate`).checked;
    config.proxy[`${purpose}_message_relevant_memory`] = element<HTMLInputElement>(`${purpose}-relevant-memory`).checked;
    config.proxy[`${purpose}_message_aggregate_events`] = element<HTMLInputElement>(`${purpose}-aggregate-events`).checked;
    config.proxy[`${purpose}_message_perception_delta`] = element<HTMLInputElement>(`${purpose}-perception-delta`).checked;
  }
  config.proxy.message_format = element<HTMLSelectElement>("message-format").value as State["config"]["proxy"]["message_format"];
  config.proxy.action_context_mode = element<HTMLSelectElement>("action-context-mode").value as State["config"]["proxy"]["action_context_mode"];
  config.proxy.use_memory_tiers = element<HTMLInputElement>("use-memory-tiers").checked;
  config.proxy.message_deduplicate = element<HTMLInputElement>("message-deduplicate").checked;
  config.proxy.message_relevant_memory = element<HTMLInputElement>("message-relevant-memory").checked;
  config.proxy.message_aggregate_events = element<HTMLInputElement>("message-aggregate-events").checked;
  config.proxy.message_perception_delta = element<HTMLInputElement>("message-perception-delta").checked;
  void api("/config", "PUT", config).then(payload => {
    applyState(stateSchema.parse(payload));
    element("proxy-message").textContent = "Saved to data/config.json.";
  }).catch(error => notice(errorMessage(error)));
});
element("sync-agent-services").addEventListener("click", () => {
  busy = true;
  renderControls();
  element("agent-service-message").textContent = "Starting local model and NPC services…";
  void api("/agent-services/sync", "POST", {}).then(payload => {
    const result = z.object({
      services: z.array(z.object({
        actor_id: z.string(), port: z.number(), inference_port: z.number().nullable(),
        model: z.string().nullable()
      })),
      in_process_actors: z.array(z.string()), state: stateSchema,
    }).parse(payload);
    applyState(result.state);
    element("agent-service-message").textContent = result.services.map(service =>
      `${service.actor_id} on ${service.port}` +
      (service.inference_port ? ` · ${service.model} on ${service.inference_port}` : "")).join(", ") +
      (result.in_process_actors.length ? `; in-process: ${result.in_process_actors.join(", ")}` : "") + ".";
  }).catch(error => { element("agent-service-message").textContent = errorMessage(error); }).finally(() => {
    busy = false;
    renderControls();
  });
});
element("history-button").addEventListener("click", () => {
  element<HTMLDialogElement>("history-dialog").showModal();
  element("history-content").textContent = "Loading saved JSON episodes…";
  void api("/history").then(payload => {
    const runs = historySchema.parse(payload).runs;
    archivedRuns = new Map(runs.map(run => [run.id, run]));
    element("history-content").innerHTML = runs.length ? runs.map(run => `<button class="history-run" data-run-id="${escape(run.id)}"><strong>${escape(run.title)}</strong><span>${escape(run.status)} · Grade: ${escape(run.completion_analysis?.verdict ?? "not graded")} · ${run.actions} actions · ${escape(new Date(run.created_at).toLocaleString())}</span><small>${escape(run.id)}</small></button>`).join("") : '<p class="empty">No saved episodes.</p>';
  }).catch(error => { element("history-content").textContent = errorMessage(error); });
});
element("history-content").addEventListener("click", event => {
  if (!(event.target instanceof Element)) return;
  if (event.target.closest("[data-copy-archive]")) {
    if (!archivedRun) return;
    const run = archivedRun;
    const day = archivedDay;
    const format = selectedReportFormat;
    void copyAdventureStory(() => copyRecordedPages(async after => {
      const query = new URLSearchParams({after: String(after)});
      query.set("format", format);
      if (day !== null) query.set("day", String(day));
      return recordedStorySchema.parse(await api(`/story/${run.id}?${query}`));
    }, run.id, navigator.clipboard));
    return;
  }
  if (event.target.closest("[data-archive-next]")) {
    if (archivedPage?.next !== null) void loadArchiveStory(archivedPage!.next!);
    return;
  }
  if (event.target.closest("[data-archive-technical]")) {
    if (!archivedRun) return;
    const runId = archivedRun.id;
    const node = element("archive-technical");
    node.textContent = "Loading technical episode…";
    void api(`/history/${runId}`).then(payload => {
      const detail = historyDetailSchema.parse(payload);
      node.innerHTML = `<h3>Dungeon Master rulings</h3>${dungeonMasterMarkup(detail.events)}<h4>Evidence explained</h4>${evidenceMarkup(evidenceReferences(detail), detail.events, detail.run.completion_analysis?.story)}<pre>${escape(pretty(detail))}</pre>`;
    }).catch(error => { node.textContent = errorMessage(error); });
    return;
  }
  const button = event.target.closest<HTMLButtonElement>("[data-run-id]");
  if (!button?.dataset.runId) return;
  const run = archivedRuns.get(button.dataset.runId);
  if (!run) return;
  archivedRun = run;
  archivedDay = null;
  archivedPage = null;
  element("history-content").innerHTML = `<p class="muted">Archived episode — does not change the live world.</p><h3>Completion review</h3>${completionMarkup(run.completion_analysis)}<h3>The adventure</h3><button class="button subtle" data-copy-archive disabled>Copy story</button><div id="archive-story-tools"></div><div id="archive-narrative" class="narrative-prose" role="status">Loading recorded story…</div><details class="inspector"><summary>Full technical JSON</summary><button class="button subtle" data-archive-technical>Load technical episode</button><div id="archive-technical"></div></details>`;
  void loadArchiveStory();
});
element("history-content").addEventListener("change", event => {
  if (!(event.target instanceof HTMLSelectElement) || event.target.id !== "archive-story-day" || !archivedRun) return;
  archivedDay = event.target.value === "all" ? null : Number(event.target.value);
  void loadArchiveStory();
});
async function loadArchiveStory(after = 0): Promise<void> {
  const run = archivedRun;
  if (!run) return;
  const request = ++archiveRequest;
  const day = archivedDay;
  const query = new URLSearchParams({after: String(after)});
  query.set("format", selectedReportFormat);
  if (day !== null) query.set("day", String(day));
  const node = element("archive-narrative");
  node.textContent = "Loading recorded story…";
  try {
    const page = recordedStorySchema.parse(await api(`/story/${run.id}?${query}`));
    if (request !== archiveRequest || archivedRun?.id !== run.id || archivedDay !== day) return;
    archivedPage = page;
    const tools = element("archive-story-tools");
    const options = storyDayOptions(page.days);
    if (tools.innerHTML !== `<div class="timeline-tools"><label for="archive-story-day">Story by day</label><select id="archive-story-day" aria-label="Archived story by day">${options}</select></div>`) {
      tools.innerHTML = `<div class="timeline-tools"><label for="archive-story-day">Story by day</label><select id="archive-story-day" aria-label="Archived story by day">${options}</select></div>`;
    }
    element<HTMLSelectElement>("archive-story-day").value = day === null ? "all" : String(day);
    node.innerHTML = page.error ? `<p role="alert">Story restoration failed: ${escape(page.error)}</p>` :
      (page.paragraphs.map(paragraph => `<p>${escape(paragraph.text)}</p>`).join("") ||
       (page.backfilling ? `<p role="status">Restoring story (${page.cursor} / ${page.total_events})…</p>` : "<p>No narrative recorded for this day.</p>")) +
      (page.next !== null ? '<button class="button subtle" data-archive-next>Next 100 paragraphs →</button>' : "");
    const copy = element("history-content").querySelector<HTMLButtonElement>("[data-copy-archive]");
    if (copy) copy.disabled = Boolean(page.error || page.backfilling || !page.paragraphs.length);
    if (page.backfilling && !page.error) window.setTimeout(() => {
      if (request === archiveRequest && element<HTMLDialogElement>("history-dialog").open) void loadArchiveStory(after);
    }, 1000);
  } catch (error) {
    if (request === archiveRequest) node.innerHTML = `<p role="alert">Could not load story: ${escape(errorMessage(error))}</p>`;
  }
}
element("close-history").addEventListener("click", () => element<HTMLDialogElement>("history-dialog").close());

element("save-episode").addEventListener("click", () => {
  if (!state?.run || busy || interactionBusy) return;
  element<HTMLInputElement>("episode-save-name").value = state.run.title.slice(0, 120);
  element("episode-save-message").textContent = "";
  element<HTMLDialogElement>("save-episode-dialog").showModal();
});
element("close-save-episode").addEventListener("click", () => {
  element<HTMLDialogElement>("save-episode-dialog").close();
});
element("save-episode-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!state?.run || busy || interactionBusy) return;
  const runId = state.run.id;
  busy = true;
  renderControls();
  element("episode-save-message").textContent = "Saving after the current turn reaches a safe point...";
  void (async () => {
    try {
      const request = episodeSaveRequestSchema.parse({
        run_id: runId, name: element<HTMLInputElement>("episode-save-name").value
      });
      const result = episodeSaveResultSchema.parse(await api("/saves", "POST", request));
      applyState(result.state);
      element("episode-save-message").textContent = `Saved "${result.save.name}". The episode is paused.`;
    } catch (error) {
      const message = errorMessage(error);
      element("episode-save-message").textContent = message;
      notice(message);
    } finally { busy = false; renderControls(); }
  })();
});
element("load-episode").addEventListener("click", () => {
  if (busy || interactionBusy) return;
  element<HTMLDialogElement>("load-episode-dialog").showModal();
  element("episode-load-message").textContent = "";
  element("episode-saves-content").textContent = "Loading save points...";
  void api("/saves").then(payload => {
    element("episode-saves-content").innerHTML = savedEpisodesMarkup(episodeSavesSchema.parse(payload).saves);
    renderControls();
  }).catch(error => { element("episode-saves-content").textContent = errorMessage(error); });
});
element("close-load-episode").addEventListener("click", () => {
  element<HTMLDialogElement>("load-episode-dialog").close();
});
element("episode-saves-content").addEventListener("click", event => {
  if (!(event.target instanceof Element) || busy || interactionBusy) return;
  const button = event.target.closest<HTMLButtonElement>("[data-load-save]");
  if (!button?.dataset.loadSave) return;
  if (state?.run && !confirm("Pause the current episode and open a separate copy of this save point? Existing history and the save will be preserved.")) return;
  const request = episodeLoadRequestSchema.parse({
    save_id: button.dataset.loadSave, current_run_id: state?.run?.id ?? null
  });
  busy = true;
  renderControls();
  element("episode-load-message").textContent = "Restoring the saved world and NPC memories...";
  void (async () => {
    try {
      applyState(stateSchema.parse(await api("/saves/load", "POST", request)));
      const history = eventsSchema.parse(await api("/events?compact=true&limit=200"));
      if (history.run_id === activeRun) events = history.events;
      renderTimeline();
      renderNarrative();
      element<HTMLDialogElement>("load-episode-dialog").close();
      notice("Saved copy loaded. Ask the NPCs questions, or press Continue if the episode is resumable.");
    } catch (error) {
      const message = errorMessage(error);
      element("episode-load-message").textContent = message;
      notice(message);
    } finally { busy = false; renderControls(); }
  })();
});

async function initialize(): Promise<void> {
  try {
    applyState(stateSchema.parse(await api("/state")));
    await playback.refresh();
    const [scenarioPayload, agentPayload, supervisorPayload] = await Promise.all([
      api("/scenarios"), api("/agents"), api("/dungeon-master")]);
    const choices = scenariosSchema.parse(scenarioPayload).scenarios;
    scenarioChoices = choices;
    profiles = agentsSchema.parse(agentPayload).agents;
    dungeonMasterConfig = dungeonMasterConfigSchema.parse(supervisorPayload);
    element<HTMLTextAreaElement>("dungeon-master-json").value = pretty(dungeonMasterConfig);
    renderDungeonMaster();
    selectedScenario ||= state?.run?.scenario_id ?? state?.config.world.scenario ?? "";
    if (adminView) {
      const select = element<HTMLSelectElement>("scenario-select");
      select.innerHTML = choices.map(choice => `<option value="${escape(choice.id)}">${escape(choice.title)}</option>`).join("");
      select.value = selectedScenario;
    }
    renderAssignments();
    renderProfileEditor();
    const history = eventsSchema.parse(await api("/events?compact=true&limit=200"));
    if (history.run_id === activeRun) events = history.events;
    renderTimeline();
  } catch (error) {
    notice(`Could not load the simulation: ${errorMessage(error)}`);
  }
  connectLiveStream();
}

let liveStream: EventSource | undefined;
function connectLiveStream(): void {
  if (liveStream) return;
  const cursor = events.at(-1)?.sequence ?? 0;
  const stream = liveStream = new EventSource(`/api/stream?compact=true&run_id=${encodeURIComponent(activeRun ?? "")}&after=${cursor}`);
  stream.onopen = () => {
    element("connection").textContent = "Live connection";
    document.querySelector(".live-dot")?.classList.add("connected");
  };
  stream.onerror = () => {
    element("connection").textContent = "Disconnected · retrying";
    document.querySelector(".live-dot")?.classList.remove("connected");
  };
  stream.addEventListener("snapshot", (event: MessageEvent<string>) => {
    try {
      applyState(stateSchema.parse(JSON.parse(event.data)));
      void playback.refresh().catch(error => notice(`Could not refresh playback: ${errorMessage(error)}`));
    }
    catch (error) { notice(`Invalid state update: ${errorMessage(error)}`); }
  });
  stream.addEventListener("run-event", (message: MessageEvent<string>) => {
    try {
      const event = eventSchema.parse(JSON.parse(message.data));
      if (event.run_id !== activeRun || events.some(item => item.id === event.id)) return;
      events.push(event);
      if (events.length > 200) events.splice(0, events.length - 200);
      if (activeTab === "story" && ["observation", "action_result", "action_request", "finished", "started"].includes(event.kind)) {
        if (storyRefresh === null) storyRefresh = window.setTimeout(() => {
          storyRefresh = null;
          void loadRecordedStory();
        }, 300);
      }
      if (timelineFrame === null) timelineFrame = requestAnimationFrame(() => {
        timelineFrame = null;
        renderTimeline();
      });
    } catch (error) { notice(`Invalid event update: ${errorMessage(error)}`); }
  });
}
window.addEventListener("pagehide", () => {
  liveStream?.close();
  liveStream = undefined;
  playback.destroy();
});
window.addEventListener("pageshow", event => {
  if (event.persisted) connectLiveStream();
});
void initialize();
}
