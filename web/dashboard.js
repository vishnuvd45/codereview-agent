/* Dashboard tabs: Overview, Security Center, Test Center, Fix Center, Agent Monitoring, History.
   Plain JS, no build step. Talks to app.js through window.CRA (state of the selected review, api, openReview). */
{
"use strict";
const $ = (s) => document.querySelector(s);
const C = window.CRA;
const esc = C.esc;
const SEVS = ["critical", "high", "medium", "low", "info"];
const SEC_CATS = ["sql", "command", "eval", "xss", "path", "deserialize", "secret", "hash", "sensitive"];
const VERIFIED = ["confirmed", "supported"];
const na = (v, unit) => (v === null || v === undefined || v === "" ? "n/a" : `${v}${unit || ""}`);
const pct = (v) => (v === null || v === undefined ? "n/a" : `${Math.round(v * 1000) / 10}%`);
const when = (t) => (t ? new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "");
const isSecurity = (f) => SEC_CATS.includes(f.category) || ((f.rule_id || "").startsWith("bandit:") && f.category !== "process");
const sevBadge = (s) => `<span class="sev ${esc(s)}">${esc(s)}</span>`;
const empty = (cols, text) => `<tbody><tr><td colspan="${cols}" class="note">${esc(text)}</td></tr></tbody>`;
const NO_REVIEW = "No review selected. Run one in Code Review, or open one from History.";

/* ---------------- tabs ---------------- */
const tabs = [...document.querySelectorAll('[role="tab"]')];
let active = "review";

function setTab(name, focus) {
  if (!document.getElementById("tab-" + name)) name = "review";
  active = name;
  tabs.forEach((t) => {
    const on = t.dataset.tab === name;
    t.setAttribute("aria-selected", on ? "true" : "false");
    t.tabIndex = on ? 0 : -1;
    document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
    if (on && focus) t.focus();
  });
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
  render();
}
tabs.forEach((t, i) => {
  t.addEventListener("click", () => setTab(t.dataset.tab));
  t.addEventListener("keydown", (e) => {
    const k = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
    if (k === undefined) return;
    e.preventDefault();
    setTab(tabs[(k + tabs.length) % tabs.length].dataset.tab, true);
  });
});
window.addEventListener("hashchange", () => setTab(location.hash.slice(1)));

function render() {
  updateCurrent();
  ({ overview: renderOverview, security: renderSecurity, tests: renderTests, fixes: renderFixCenter,
     agents: renderAgents, history: loadHistory }[active] || (() => {}))();
  if (active === "overview") pollLive(); else clearTimeout(liveTimer);
}

function updateCurrent() {
  const s = C.state, r = s.review;
  $("#current").textContent = r
    ? `Selected: ${s.name}${s.id ? " · " + s.id : ""} · risk ${r.risk} · ${r.findings.length} finding${r.findings.length === 1 ? "" : "s"} (${r.findings.filter((f) => VERIFIED.includes(f.status)).length} verified) · ${r.mode} mode${r.cached ? " · cached" : ""}`
    : NO_REVIEW;
}
document.addEventListener("cra:review", () => { if (active !== "review") render(); else updateCurrent(); });
document.addEventListener("cra:history", () => { if (active === "history") loadHistory(); });

function kpi(value, label, title) {
  return `<div class="stat"${title ? ` title="${esc(title)}"` : ""}><b>${esc(value)}</b><span>${esc(label)}</span></div>`;
}
function kv(rows) { return rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join(""); }

/* ---------------- overview ---------------- */
async function renderOverview() {
  let m;
  try { m = await C.api("/api/metrics"); } catch (e) { $("#ovNote").textContent = e.message; return; }
  const d = m.duration_seconds || {}, f = m.findings, t = m.tests, fx = m.fixes, rv = m.reviews;
  $("#ovNote").textContent = `${rv.done} finished review${rv.done === 1 ? "" : "s"} · counted from the database`;
  $("#kpis").innerHTML = [
    kpi(rv.total, "total reviews", Object.entries(rv.by_status || {}).map(([k, v]) => `${k}: ${v}`).join(", ")),
    kpi(f.verified, "verified findings", "confirmed (tool or test) + supported (pattern in code)"),
    kpi(f.verified_security, "verified security findings"),
    kpi(na(d.p50, "s"), "median review time", `avg ${na(d.avg, "s")} · p95 ${na(d.p95, "s")} · ${d.n} reviews, cached excluded`),
    kpi(pct(t.pass_rate), "test pass rate", `${t.passed}/${t.total} tests passed`),
    kpi(m.tokens_total.toLocaleString(), "tokens used"),
    kpi(pct(fx.verification_rate), "fix verification rate", `${(fx.by_status || {}).verified || 0}/${fx.total} patches verified`),
    kpi(na(m.queue_seconds_avg, "s"), "avg queue wait"),
  ].join("");
  const sev = f.by_severity, max = Math.max(1, ...Object.values(sev));
  $("#sevBars").innerHTML = SEVS.map((s) => `<div class="bar"><span class="bl">${s}</span><span class="bt"><span class="bf ${s}" style="width:${(sev[s] / max) * 100}%"></span></span><span class="bv">${sev[s]}</span></div>`).join("")
    + `<p class="note pad">Total shown: ${f.shown}. Rejected by the verifier or critic: ${f.by_status.rejected} (not counted above).</p>`;
  const fb = m.feedback || {};
  $("#ovStatus").innerHTML = kv([
    ["Confirmed / supported / unverified", `${f.by_status.confirmed} / ${f.by_status.supported} / ${f.by_status.unverified}`],
    ["Tests by outcome", Object.entries(t.by_outcome || {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "none yet"],
    ["Fix approvals", Object.entries(fx.by_approval || {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "none yet"],
    ["False-positive feedback", fb.false_positive || 0],
    ["Cached reviews", rv.cached],
    ["Reviews with a model fallback", rv.with_fallbacks],
    ["Review time (avg / p95)", `${na(d.avg, "s")} / ${na(d.p95, "s")}`],
    ["Estimated API cost", "n/a (local models; hosted pricing is not tracked)"],
  ]);
  const models = m.models || [];
  $("#ovModels").innerHTML = models.length
    ? `<thead><tr><th scope="col">Agent</th><th scope="col">Model</th><th class="num" scope="col">Runs</th><th class="num" scope="col">Avg time</th></tr></thead><tbody>`
      + models.map((x) => `<tr><td>${esc(x.node)}</td><td class="mono">${esc(x.model)}</td><td class="num">${x.runs}</td><td class="num">${(x.avg_ms / 1000).toFixed(1)}s</td></tr>`).join("") + "</tbody>"
    : empty(4, "No model calls recorded yet.");
}
$("#ovRefresh").addEventListener("click", renderOverview);

let liveTimer = null;
async function pollLive() {
  clearTimeout(liveTimer);
  try {
    const r = await C.api("/api/resources"), g = r.gpu;
    $("#liveRes").innerHTML = kv([
      ["CPU", na(r.cpu_pct != null ? Math.round(r.cpu_pct) : null, "%")],
      ["RAM", r.ram_used_gb != null ? `${r.ram_used_gb} / ${r.ram_total_gb} GB (${r.ram_free_gb} GB free)` : "n/a"],
      ["GPU", g ? `${g.name} · ${Math.round(g.util_pct)}%` : "n/a (no NVIDIA GPU or nvidia-smi)"],
      ["VRAM", g ? `${Math.round(g.vram_used_mb)} / ${Math.round(g.vram_total_mb)} MB` : "n/a"],
      ["Models loaded in Ollama", r.ollama_loaded == null ? "n/a (Ollama not reachable)" : (r.ollama_loaded.map((x) => x.model).join(", ") || "none")],
    ]);
    $("#resWhen").textContent = "updated " + new Date().toLocaleTimeString();
  } catch (e) { $("#resWhen").textContent = e.message; }
  if (active === "overview") liveTimer = setTimeout(pollLive, 5000);
}

/* ---------------- security ---------------- */
function secRow(f, file) {
  return `<tr><td>${sevBadge(f.severity)}</td><td>${esc(f.title)}</td>${file !== undefined ? `<td>${file}</td>` : ""}<td class="num">${esc(f.line)}</td>`
    + `<td><span class="badge ${esc(f.status)}">${esc(f.status)}</span></td><td>${esc(f.confidence)}</td><td class="mono">${esc(f.cwe || "–")}</td><td>${esc(f.owasp || "–")}</td><td class="mono">${esc(f.rule_id || "AI")}</td></tr>`;
}
const SEC_HEAD = (file) => `<thead><tr><th scope="col">Severity</th><th scope="col">Finding</th>${file ? '<th scope="col">File</th>' : ""}<th class="num" scope="col">Line</th><th scope="col">Status</th><th scope="col">Confidence</th><th scope="col">CWE</th><th scope="col">OWASP 2021</th><th scope="col">Rule</th></tr></thead>`;

let secTimer = null;
async function renderSecurity() {
  const r = C.state.review;
  if (!r) { $("#secCur").innerHTML = empty(8, NO_REVIEW); $("#secCurMeta").textContent = ""; }
  else {
    const sec = r.findings.filter(isSecurity);
    $("#secCurMeta").textContent = `${sec.length} security finding${sec.length === 1 ? "" : "s"}, ${sec.filter((f) => VERIFIED.includes(f.status)).length} verified`;
    $("#secCur").innerHTML = sec.length ? SEC_HEAD(false) + "<tbody>" + sec.map((f) => secRow(f)).join("") + "</tbody>" : empty(8, "No security findings in this review.");
  }
  const qs = new URLSearchParams({ category: "security", status: "verified", min_severity: $("#secSev").value, q: $("#secQ").value.trim(), limit: "200" });
  try {
    const rows = await C.api("/api/findings?" + qs);
    $("#secAll").innerHTML = rows.length ? SEC_HEAD(true) + "<tbody>" + rows.map((f) => secRow(f, `<button type="button" class="link" data-open="${esc(f.review_id)}">${esc(f.filename)}</button> <span class="note">${esc(when(f.created))}</span>`)).join("") + "</tbody>"
      : empty(9, "No verified security findings stored yet.");
  } catch (e) { $("#secAll").innerHTML = empty(9, e.message); }
}
["#secQ", "#secSev"].forEach((id) => $(id).addEventListener("input", () => { clearTimeout(secTimer); secTimer = setTimeout(renderSecurity, 300); }));

/* ---------------- tests ---------------- */
function renderTests() {
  const r = C.state.review;
  if (!r) { $("#tcStats").innerHTML = ""; $("#tcTable").innerHTML = empty(5, NO_REVIEW); $("#tcOut").textContent = ""; $("#tcSrc").textContent = ""; $("#tcMeta").textContent = ""; return; }
  const st = r.sandbox_stats || {}, phases = ["load file", "load tests", "collect tests"];
  const ran = r.tests.filter((t) => !phases.includes(t.name));
  $("#tcStats").innerHTML = [
    kpi(r.sandbox_mode, "sandbox"), kpi(na(st.collected), "tests collected"), kpi(na(st.executed ?? (ran.length || null)), "executed"),
    kpi(`${ran.filter((t) => t.ok).length}/${ran.length}`, "passed"), kpi(na(st.skipped), "skipped"),
    kpi(na(st.exit_code), "exit code"), kpi(na(st.duration_s, "s"), "run duration"), kpi(na(st.repairs), "repairs"),
  ].join("");
  $("#tcMeta").textContent = st.output_truncated ? "output truncated (SANDBOX_MAX_OUTPUT_KB)" : (st.failed_phase ? `failed phase: ${st.failed_phase}` : "");
  $("#tcTable").innerHTML = r.tests.length
    ? `<thead><tr><th scope="col">Test</th><th scope="col">Result</th><th scope="col">Outcome</th><th scope="col">Why</th><th scope="col">Error</th></tr></thead><tbody>`
      + r.tests.map((t) => `<tr><td class="mono">${esc(t.name)}</td><td><b class="${t.ok ? "pass" : "fail"}">${t.ok ? "PASS" : "FAIL"}</b></td><td><span class="oc ${esc(t.outcome)}">${esc((t.outcome || (t.ok ? "passed" : "")).replace("_", " "))}</span></td><td class="wrapc">${esc(t.reason || "")}</td><td class="wrapc mono err">${esc(t.error || "")}</td></tr>`).join("") + "</tbody>"
    : empty(5, "No tests ran for this review (see the Test writer step in the agent graph for the reason).");
  $("#tcOut").textContent = r.sandbox_log || "No sandbox output.";
  $("#tcSrc").textContent = r.test_source || "No tests generated.";
}

/* ---------------- fixes ---------------- */
function sideBySide(f) {
  const a = (f.original || "").replace(/\n$/, "").split("\n"), b = (f.replacement || "").replace(/\n$/, "").split("\n");
  const n = Math.max(a.length, b.length), rows = [];
  for (let i = 0; i < n; i++) {
    const l = a[i], rr = b[i], changed = l !== rr;
    rows.push(`<tr><td class="ln2">${l !== undefined ? f.line + i : ""}</td><td class="code ${changed && l !== undefined ? "o" : ""}">${esc(l ?? "")}</td><td class="ln2">${rr !== undefined ? f.line + i : ""}</td><td class="code ${changed && rr !== undefined ? "a" : ""}">${esc(rr ?? "")}</td></tr>`);
  }
  return `<div class="scroll"><table class="sbs"><thead><tr><th scope="col" colspan="2">Original</th><th scope="col" colspan="2">Proposed</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
}
function diffBlock(d) {
  return `<div class="fx">${(d || "").split("\n").filter((l) => l).map((l) => {
    const cls = l.startsWith("+++") || l.startsWith("---") || l.startsWith("@@") ? "h" : l[0] === "+" ? "a" : l[0] === "-" ? "o" : "";
    return `<div class="${cls}">${esc(l)}</div>`;
  }).join("")}</div>`;
}
const counts = (o) => (o && Object.keys(o).length ? Object.entries(o).map(([k, v]) => `${k} ${v}`).join(" · ") : "n/a");

function renderFixCenter() {
  const r = C.state.review;
  if (!r) { $("#fcList").innerHTML = `<p class="note">${esc(NO_REVIEW)}</p>`; return; }
  const fx = r.fixes || [];
  if (!fx.length) { $("#fcList").innerHTML = `<p class="note">No fixes for this review: no verified finding had a small local fix, or the mode does not generate fixes (fast mode).</p>`; return; }
  $("#fcList").innerHTML = fx.map((f) => {
    const last = (f.checks || [])[f.checks.length - 1] || {};
    const attempts = (f.checks || []).map((c) => `<li>Attempt ${esc(c.iteration)} (${esc(c.source || "?")}): <b>${esc(c.verdict || "?")}</b>${c.errors && c.errors.length ? " · " + esc(c.errors.join("; ")) : ""}</li>`).join("");
    return `<article class="card fcard" aria-labelledby="fc-${esc(f.id)}">
      <div class="cardh"><h2 id="fc-${esc(f.id)}">${esc(f.id)} · ${esc(f.finding_title)}</h2>
        <div class="tools"><span class="badge ${esc(f.status)}">${esc(f.status)}</span><span class="badge">regression risk ${esc(f.regression_risk)}</span><span class="badge">${esc(f.iterations)} attempt${f.iterations === 1 ? "" : "s"}</span>${f.model ? `<span class="badge mono">${esc(f.model)}</span>` : ""}<span class="badge ${esc(f.approval)}">${esc(f.approval)}</span></div></div>
      <div class="pad2">
        <p>${esc(f.explanation || "")} <span class="note">Lines ${esc(f.line)}–${esc(f.end_line)}.${f.verified_by ? " Verified by: " + esc(f.verified_by) : ""}</span></p>
        ${sideBySide(f)}
        <details class="src"><summary>Unified diff</summary>${diffBlock(f.diff)}</details>
        <dl class="kv">${kv([
          ["Tests before → after", `${counts(last.tests_before)} → ${counts(last.tests_after)}`],
          ["Tests fixed by the patch", (last.fixed_tests || []).join(", ") || "none"],
          ["Tests broken by the patch", (last.broken_tests || []).join(", ") || "none"],
          ["Tool rule behind the finding", last.target_resolved === true ? "no longer fires" : last.target_resolved === false ? "still fires" : "n/a (not a tool finding)"],
          ["New static findings after the patch", (last.new_findings || []).join(", ") || "none"],
          ["Patch applies / parses", `${last.patch_applies === false ? "no" : "yes"} / ${last.syntax_ok === false ? "no" : "yes"}`],
        ])}</dl>
        ${attempts ? `<ol class="attempts">${attempts}</ol>` : ""}
        <div class="tools">
          <label class="sr" for="note-${esc(f.id)}">Note for ${esc(f.id)}</label>
          <input class="field" id="note-${esc(f.id)}" placeholder="Optional note" maxlength="500">
          <button class="btn" type="button" data-fapprove="${esc(f.id)}" ${f.status === "failed" || f.status === "abstained" || !C.state.id ? "disabled" : ""}>Approve</button>
          <button class="btn ghost" type="button" data-freject="${esc(f.id)}" ${!C.state.id ? "disabled" : ""}>Reject</button>
          <span class="note" role="status" id="fmsg-${esc(f.id)}">${f.status === "failed" ? "Failed fixes cannot be approved." : ""}</span>
        </div>
      </div></article>`;
  }).join("");
}
$("#fcList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-fapprove],[data-freject]"); if (!b) return;
  const id = b.dataset.fapprove || b.dataset.freject, action = b.dataset.fapprove ? "approve" : "reject";
  const note = (document.getElementById("note-" + id) || {}).value || "";
  try { await C.decideFix(id, action, note); }
  catch (err) { const m = document.getElementById("fmsg-" + id); if (m) m.textContent = err.message; }
});

/* ---------------- agents ---------------- */
const STAGES = [["retrieve", "static", "quality"], ["planner"], ["bug", "security", "performance", "slop", "rules", "tests", "sandbox"], ["critic"], ["fix"]];
const LABEL = { retrieve: "Context", static: "Static analysis", quality: "Code quality", planner: "Supervisor", bug: "Bug hunter", security: "Security", performance: "Performance", slop: "Slop detector", rules: "Project rules", tests: "Test writer", sandbox: "Sandbox + judge", critic: "Critic + verifier", fix: "Fix + regression" };
const ROLE = { sandbox: "judge" };

async function renderAgents() {
  const s = C.state, r = s.review;
  const nodes = s.nodes || {};
  const ran = new Set(r ? Object.keys(r.timings || {}) : Object.keys(nodes));
  $("#agFlow").innerHTML = STAGES.map((stage) => `<li class="stage"><ul>${stage.map((n) => {
    const st = (nodes[n] && nodes[n].status) || (ran.has(n) ? "done" : "skip");
    const ms = (nodes[n] && nodes[n].ms) ?? (r && r.timings ? r.timings[n] : null);
    const model = r ? (r.models[ROLE[n] || n] || "") : "";
    return `<li class="anode ${esc(st)}"><b>${esc(LABEL[n] || n)}</b><span>${st === "skip" ? "not run" : st === "start" ? "running…" : ms != null ? (ms / 1000).toFixed(1) + "s" : st}</span>${model ? `<span class="mono">${esc(model)}</span>` : ""}</li>`;
  }).join("")}</ul></li>`).join("");
  if (!r) { $("#agTable").innerHTML = empty(10, s.id ? "Review in progress: the table fills in when it finishes." : NO_REVIEW); $("#agRes").innerHTML = ""; $("#agMeta").textContent = ""; renderQueue(); return; }
  let data = null;
  if (s.id) { try { data = await C.api(`/api/reviews/${encodeURIComponent(s.id)}/agents`); } catch (e) { /* not stored (e.g. cached) */ } }
  const agents = data ? data.agents : [];
  const fallbacks = (r.errors || []).filter((e) => e.startsWith("fallback"));
  $("#agMeta").textContent = `${(r.agents_run || []).length} agents selected by the supervisor · ${r.model_switches || 0} model switch${r.model_switches === 1 ? "" : "es"} · ${fallbacks.length} fallback${fallbacks.length === 1 ? "" : "s"}`;
  $("#agTable").innerHTML = agents.length
    ? `<thead><tr><th scope="col">Agent</th><th scope="col">Status</th><th scope="col">Model</th><th scope="col">Route</th><th class="num" scope="col">Time</th><th class="num" scope="col">Queue wait</th><th class="num" scope="col">Calls</th><th class="num" scope="col">Tokens in / out</th><th class="num" scope="col">Retries</th><th scope="col">Fallbacks / errors</th></tr></thead><tbody>`
      + agents.map((a) => `<tr><td>${esc(LABEL[a.node] || a.node)}</td><td><span class="badge ${a.status === "error" ? "failed" : ""}">${esc(a.status)}</span></td><td class="mono">${esc(a.model || "–")}${((r.profile || {})[a.node] || {}).tier ? ` <span class="badge">${esc(r.profile[a.node].tier)}</span>` : ""}</td><td class="mono">${esc((r.routing || {})[ROLE[a.node] || a.node] || "–")}</td><td class="num">${(a.ms / 1000).toFixed(1)}s</td><td class="num">${a.queued_s != null ? a.queued_s + "s" : "n/a"}</td><td class="num">${a.calls}</td><td class="num">${a.prompt_tokens} / ${a.output_tokens}</td><td class="num">${a.retries}</td><td class="wrapc">${esc([a.fallbacks, a.error].filter(Boolean).join(" · ") || "–")}</td></tr>`).join("") + "</tbody>"
    : empty(10, "Agent details are not stored for this review (cached or older review).");
  const res = r.resources || {};
  $("#agRes").innerHTML = kv([
    ["Total time", `${r.seconds}s${r.cached ? " (cached result, no model calls)" : ""}`],
    ["Queue wait before start", na(r.queue_seconds, "s")],
    ["Tokens", (r.tokens || 0).toLocaleString()],
    ["Cost", r.cost_usd === null ? "unknown (no price for this model)" : r.cost_usd ? `$${r.cost_usd.toFixed(4)} (estimate)` : "$0"],
    ["CPU avg / peak", `${na(res.cpu_avg_pct, "%")} / ${na(res.cpu_peak_pct, "%")}`],
    ["Peak RAM", res.ram_peak_gb != null ? `${res.ram_peak_gb} / ${res.ram_total_gb} GB` : "n/a"],
    ["Peak VRAM", res.vram_peak_mb != null ? `${Math.round(res.vram_peak_mb)} / ${Math.round(res.vram_total_mb)} MB` : "n/a (not measured)"],
    ["GPU", res.gpu_name ? `${res.gpu_name} · avg ${na(res.gpu_avg_pct, "%")}` : "n/a"],
    ["Model fallbacks", fallbacks.join("; ") || "none"],
  ]);
  renderQueue();
}
async function renderQueue() {
  try {
    const q = await C.api("/api/queue");
    $("#agQueue").innerHTML = kv([["Backend", q.backend], ["Reviews at a time", q.workers], ["Waiting", q.waiting], ["Running", q.running],
      ["Processed since start", q.processed], ["Jobs", (q.jobs || []).map((j) => `${j.filename} (${j.status}${j.position ? " #" + j.position : ""})`).join(", ") || "none"]]);
  } catch (e) { $("#agQueue").innerHTML = kv([["Queue", e.message]]); }
}
$("#agQRefresh").addEventListener("click", renderQueue);

/* ---------------- history ---------------- */
let rows = [], selected = new Set(), hTimer = null;
async function loadHistory() {
  const qs = new URLSearchParams({ q: $("#hQ").value.trim(), risk: $("#hRisk").value, status: $("#hStatus").value, mode: $("#hMode").value, limit: "100" });
  try { rows = await C.api("/api/reviews?" + qs); } catch (e) { $("#hNote").textContent = e.message; return; }
  selected = new Set([...selected].filter((id) => rows.some((r) => r.id === id)));
  $("#hNote").textContent = `${rows.length} review${rows.length === 1 ? "" : "s"}`;
  $("#hist").innerHTML = rows.length ? rows.map((r) => `<tr>
    <td><input type="checkbox" data-sel="${esc(r.id)}" aria-label="Select ${esc(r.filename)} for comparison" ${selected.has(r.id) ? "checked" : ""}></td>
    <td>${esc(when(r.created))}</td><td><button type="button" class="link" data-open="${esc(r.id)}" ${r.status === "done" ? "" : "disabled"}>${esc(r.filename)}</button></td>
    <td>${esc(r.source)}</td><td>${esc(r.mode || "")}</td><td>${r.status === "done" ? sevBadge(r.risk || "low") : `<span class="badge">${esc(r.status)}</span>`}${r.cached ? ' <span class="badge">cached</span>' : ""}</td>
    <td class="num">${esc(r.comments ?? 0)}</td><td class="num">${esc(r.verified ?? 0)}</td><td class="num">${esc((r.seconds || 0).toFixed(1))}s</td>
    <td class="acts"><button type="button" class="btn sm" data-rerun="${esc(r.id)}">Re-run</button>${r.status === "done" ? `<label class="sr" for="rf-${esc(r.id)}">Report format for ${esc(r.filename)}</label><select class="field select sm" id="rf-${esc(r.id)}"><option value="md">MD</option><option value="html">HTML</option><option value="pdf">PDF</option><option value="sarif">SARIF</option><option value="json">JSON</option></select><button type="button" class="btn ghost sm" data-report="${esc(r.id)}">Report</button>` : ""}<button type="button" class="btn ghost sm" data-del="${esc(r.id)}">Delete</button></td></tr>`).join("")
    : `<tr><td colspan="10" class="note">No reviews match.</td></tr>`;
  $("#hCompare").disabled = selected.size !== 2;
}
["#hQ", "#hRisk", "#hStatus", "#hMode"].forEach((id) => $(id).addEventListener("input", () => { clearTimeout(hTimer); hTimer = setTimeout(loadHistory, 250); }));
$("#refreshHist").addEventListener("click", loadHistory);

document.body.addEventListener("click", async (e) => {
  const open = e.target.closest("[data-open]");
  if (open) {
    try { await C.openReview(open.dataset.open); setTab("review"); }
    catch (err) { C.log("error", err.message, "error"); }
  }
});
$("#hist").addEventListener("change", (e) => {
  const c = e.target.closest("[data-sel]"); if (!c) return;
  if (c.checked) selected.add(c.dataset.sel); else selected.delete(c.dataset.sel);
  if (selected.size > 2) { const first = [...selected][0]; selected.delete(first); const el = document.querySelector(`[data-sel="${CSS.escape(first)}"]`); if (el) el.checked = false; }
  $("#hCompare").disabled = selected.size !== 2;
});
$("#hist").addEventListener("click", async (e) => {
  const rr = e.target.closest("[data-rerun]"), del = e.target.closest("[data-del]"), rep = e.target.closest("[data-report]");
  try {
    if (rep) {
      await downloadReport(rep.dataset.report, document.getElementById("rf-" + rep.dataset.report).value);
    } else if (rr) {
      const src = await C.api(`/api/reviews/${encodeURIComponent(rr.dataset.rerun)}`);
      const created = await C.api(`/api/reviews/${encodeURIComponent(rr.dataset.rerun)}/rerun`, { method: "POST", body: "{}" });
      setTab("review");
      await C.watch(created.id, src.filename, src.code);
    } else if (del) {
      if (!window.confirm("Delete this review and everything stored with it?")) return;
      await C.api(`/api/reviews/${encodeURIComponent(del.dataset.del)}`, { method: "DELETE" });
      selected.delete(del.dataset.del);
      loadHistory();
    }
  } catch (err) { $("#hNote").textContent = err.message; }
});

async function downloadReport(id, fmt) {
  const headers = {}; try { const k = localStorage.getItem("cra-api-key"); if (k) headers["X-API-Key"] = k; } catch (e) {}
  const r = await fetch(`/api/reviews/${encodeURIComponent(id)}/report?format=${encodeURIComponent(fmt)}`, { headers });
  if (!r.ok) { const b = await r.json().catch(() => ({})); throw new Error(b.detail || `HTTP ${r.status}`); }
  const name = ((r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/) || [])[1] || `review-${id}.${fmt}`;
  download(name, await r.blob());
}
$("#repBtn").addEventListener("click", async () => {
  const id = C.state.id;
  if (!id) { $("#repNote").textContent = "Run or open a saved review first."; return; }
  try { $("#repNote").textContent = ""; await downloadReport(id, $("#repFmt").value); $("#repNote").textContent = "Downloaded."; }
  catch (err) { $("#repNote").textContent = err.message; }
});

function download(name, text, type) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(text instanceof Blob ? text : new Blob([text], { type }));
  a.download = name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
$("#hExportJson").addEventListener("click", () => download("reviews.json", JSON.stringify(rows, null, 2), "application/json"));
$("#hExportCsv").addEventListener("click", () => {
  const cols = ["id", "created", "filename", "source", "mode", "status", "risk", "comments", "verified", "tokens", "seconds", "queue_seconds", "cached"];
  const q = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  download("reviews.csv", [cols.join(","), ...rows.map((r) => cols.map((c) => q(c === "created" ? new Date(r.created * 1000).toISOString() : r[c])).join(","))].join("\n"), "text/csv");
});

$("#hCompare").addEventListener("click", async () => {
  const [a, b] = [...selected];
  try {
    const [ra, rb] = await Promise.all([a, b].map((id) => C.api(`/api/reviews/${encodeURIComponent(id)}`)));
    const A = ra.review, B = rb.review;
    if (!A || !B) throw new Error("Both reviews must be finished.");
    const key = (f) => `${f.category}|${f.title.toLowerCase()}`;
    const ka = new Set(A.findings.map(key)), kb = new Set(B.findings.map(key));
    const onlyA = A.findings.filter((f) => !kb.has(key(f))), onlyB = B.findings.filter((f) => !ka.has(key(f)));
    const bySev = (r) => SEVS.map((s) => r.findings.filter((f) => f.severity === s).length).join(" / ");
    const tests = (r) => r.tests.length ? `${r.tests.filter((t) => t.ok).length}/${r.tests.length}` : "none";
    const row = (label, fa, fb) => `<tr><th scope="row">${esc(label)}</th><td>${esc(fa)}</td><td>${esc(fb)}</td></tr>`;
    const list = (fs) => fs.length ? `<ul class="list">${fs.map((f) => `<li>${sevBadge(f.severity)} ${esc(f.title)} <span class="note">line ${esc(f.line)} · ${esc(f.status)}</span></li>`).join("")}</ul>` : `<p class="note pad">none</p>`;
    $("#cmp").innerHTML = `<div class="scroll"><table class="hist"><thead><tr><th scope="col"></th><th scope="col">${esc(ra.filename)} · ${esc(a)}</th><th scope="col">${esc(rb.filename)} · ${esc(b)}</th></tr></thead><tbody>
      ${row("Mode", A.mode, B.mode)}${row("Risk", A.risk, B.risk)}${row("Findings (critical / high / medium / low / info)", bySev(A), bySev(B))}
      ${row("Verified findings", A.findings.filter((f) => VERIFIED.includes(f.status)).length, B.findings.filter((f) => VERIFIED.includes(f.status)).length)}
      ${row("Rejected / removed", A.removed.length, B.removed.length)}${row("Tests passed", tests(A), tests(B))}
      ${row("Fixes verified", `${(A.fixes || []).filter((f) => f.status === "verified").length}/${(A.fixes || []).length}`, `${(B.fixes || []).filter((f) => f.status === "verified").length}/${(B.fixes || []).length}`)}
      ${row("Time", A.seconds + "s", B.seconds + "s")}${row("Tokens", A.tokens || 0, B.tokens || 0)}</tbody></table></div>
      <div class="grid2"><div><h3 class="pad">Only in ${esc(a)}</h3>${list(onlyA)}</div><div><h3 class="pad">Only in ${esc(b)}</h3>${list(onlyB)}</div></div>`;
    $("#cmpCard").hidden = false;
    $("#cmpCard").scrollIntoView({ block: "nearest" });
  } catch (err) { $("#hNote").textContent = err.message; }
});

setTab((location.hash || "#review").slice(1));
}
