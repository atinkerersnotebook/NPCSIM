import { benchmarkOverviewSchema } from "./contracts.ts";
import type { BenchmarkOverview } from "./contracts.ts";
import { escape } from "./html.ts";
import { dashboardHeader, trackDashboardHeader } from "./view-mode.ts";

async function fetchOverview(): Promise<BenchmarkOverview> {
  const response = await fetch("/api/benchmarks/overview", { cache: "no-store" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return benchmarkOverviewSchema.parse(await response.json());
}

function duration(seconds: number): string {
  if (!seconds) return "—";
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}m ${(seconds % 60).toFixed(0).padStart(2, "0")}s`;
}

function llmCalls(calls: number, averageSeconds: number | null): string {
  return `${calls} · ${averageSeconds === null ? "— avg" : `${duration(averageSeconds)} avg`}`;
}

function statusLabel(status: string): string {
  return ({
    pass: "Pass", fail: "Failed", incomplete: "Incomplete",
    review: "Needs review", unknown: "Unknown", not_run: "Not run"
  } as Record<string, string>)[status] ?? status;
}

function scenarioTable(data: BenchmarkOverview): string {
  return data.scenarios.map(scenario => {
    const latest = scenario.latest;
    return `<tr>
      <td><span class="benchmark-number">${scenario.number}</span></td>
      <td class="benchmark-scenario">
        <strong>${escape(scenario.scenario_id)}</strong>
        <small>${escape(scenario.grade)} · ${escape(scenario.gate)}</small>
        ${scenario.description ? `<p>${escape(scenario.description)}</p>` : ""}
        <div class="benchmark-stats">
          <span>${scenario.stats.npcs} NPC${scenario.stats.npcs === 1 ? "" : "s"}</span>
          <span>${scenario.stats.playable} playable</span>
          <span>${scenario.stats.locations} locations</span>
          <span>${scenario.stats.items} items</span>
          <span>${scenario.stats.doors} doors</span>
          <span>${scenario.stats.containers} containers</span>
          <span>${scenario.stats.recipes} recipes</span>
          <span>${scenario.stats.entities} entities</span>
        </div>
      </td>
      <td><span class="benchmark-status ${escape(scenario.status)}">${escape(statusLabel(scenario.status))}</span></td>
      <td>${scenario.attempt_count ? scenario.attempt_count : "—"}</td>
      <td>${latest ? latest.actions : "—"}</td>
      <td>${latest ? llmCalls(latest.general_llm_calls, latest.general_llm_avg_seconds) : "—"}</td>
      <td>${latest ? llmCalls(latest.reasoning_llm_calls, latest.reasoning_llm_avg_seconds) : "—"}</td>
      <td>${latest ? duration(latest.elapsed_seconds) : "—"}</td>
      <td class="benchmark-run">${latest ? `<code>${escape(latest.run_id.slice(0, 8))}</code>` : "No run found"}</td>
    </tr>`;
  }).join("");
}

function render(data: BenchmarkOverview, root: HTMLElement): void {
  root.innerHTML = `
    <main class="dashboard-page benchmark-view">
      <div class="command-shell">
        ${dashboardHeader("benchmarks", "ENGINE TEST STANDARD", "Scenario benchmarks",
          '<button class="button subtle" id="benchmark-refresh" type="button">Refresh</button>')}
      </div>
      <section class="benchmark-summary" aria-label="Scenario progress summary">
        <div><strong>${data.kpis.passed}</strong><span>Passed</span></div>
        <div><strong>${data.kpis.failed}</strong><span>Failed</span></div>
        <div><strong>${data.kpis.incomplete}</strong><span>Incomplete</span></div>
        <div><strong>${data.kpis.not_run}</strong><span>Not run</span></div>
        <div><strong>${data.kpis.total}</strong><span>Total scenarios</span></div>
      </section>
      <section class="panel benchmark-agency-summary">
        <div class="panel-heading"><div><span class="eyebrow">AGENCY BATCH</span><h2>Observation-only decision metrics</h2></div><span class="tag">ALL RECORDED RUNS</span></div>
        <div class="benchmark-summary">
          <div><strong>${data.agency.runs}</strong><span>Agency runs</span></div>
          <div><strong>${data.agency.successes}</strong><span>Verified successes</span></div>
          <div><strong>${data.agency.autonomous_runs}</strong><span>Autonomous labels</span></div>
          <div><strong>${data.agency.mean_solver_agreement === null ? "—" : `${Math.round(data.agency.mean_solver_agreement * 100)}%`}</strong><span>Solver agreement</span></div>
          <div><strong>${data.agency.mean_prompt_tokens === null ? "—" : Math.round(data.agency.mean_prompt_tokens).toLocaleString()}</strong><span>Mean prompt tokens</span></div>
          <div><strong>${data.agency.controller_issued_actions}</strong><span>Controller actions</span></div>
        </div>
      </section>
      <section class="panel benchmark-table-panel">
        <div class="panel-heading">
          <div><span class="eyebrow">ORDERED ENGINE PROGRESSION</span><h2>Scenario status</h2></div>
          <span class="tag">LOCAL EVIDENCE</span>
        </div>
        <div class="benchmark-table-wrap">
          <table class="benchmark-table">
            <thead><tr><th>#</th><th>Scenario</th><th>Status</th><th>Runs</th><th>Actions</th><th>General LLM</th><th>Reasoning LLM</th><th>Duration</th><th>Latest evidence</th></tr></thead>
            <tbody>${scenarioTable(data)}</tbody>
          </table>
        </div>
        ${data.warnings.length ? `<details class="benchmark-warnings"><summary>${data.warnings.length} evidence warnings</summary><ul>${data.warnings.map(item => `<li>${escape(item)}</li>`).join("")}</ul></details>` : ""}
      </section>
    </main>`;
  trackDashboardHeader(root);
  root.querySelector<HTMLButtonElement>("#benchmark-refresh")!.addEventListener("click", () => {
    root.querySelector<HTMLButtonElement>("#benchmark-refresh")!.disabled = true;
    void startBenchmarkDashboard(root);
  });
}

export async function startBenchmarkDashboard(root: HTMLElement): Promise<void> {
  root.className = "benchmark-view";
  document.title = "NPCSIM · Scenario benchmarks";
  try {
    render(await fetchOverview(), root);
  } catch (error) {
    root.innerHTML = `${dashboardHeader("benchmarks", "ENGINE TEST STANDARD", "Scenario benchmarks")}
      <section class="panel"><p role="alert">Could not load scenario benchmarks: ${escape(error instanceof Error ? error.message : error)}</p></section>`;
  }
}
