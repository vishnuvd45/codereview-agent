{
"use strict";
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const norm = (s) => s.replace(/\r\n/g, "\n").replace(/\s+$/, "") + "\n";

const SAMPLES = window.CRA_SAMPLES || {};

const NODES = [
  { id: "retrieve", name: "Context (RAG)", meta: "related code from the repo" },
  { id: "static", name: "Static analysis", meta: "ruff · bandit · mypy · semgrep · go vet · tsc · rules (no AI)" },
  { id: "quality", name: "Code quality", meta: "radon complexity · function size · dead code (no AI)" },
  { id: "planner", name: "Supervisor", meta: "picks the agents this file needs (planner model in deep mode)", role: "planner" },
  { id: "bug", name: "Bug hunter", meta: "logic errors, crashes, edge cases", role: "specialist", indent: true },
  { id: "security", name: "Security", meta: "secrets, injection, auth", role: "specialist", indent: true },
  { id: "performance", name: "Performance", meta: "wasted work at real sizes", role: "specialist", indent: true },
  { id: "slop", name: "Slop detector", meta: "code that says or does nothing", role: "specialist", indent: true },
  { id: "rules", name: "Project rules", meta: "custom_rules of .codereview.yml", role: "specialist", indent: true },
  { id: "tests", name: "Test writer", meta: "writes tests for intended behaviour", role: "tests", indent: true },
  { id: "sandbox", name: "Sandbox runner", meta: "runs the tests in isolation", indent: true },
  { id: "critic", name: "Critic", meta: "verifies, merges, removes noise", role: "critic" },
  { id: "fix", name: "Fix + regression check", meta: "patch in an isolated copy, re-run tests and tools (≤3 tries)", role: "fix" }
];

let health = null, es = null, runId = null, t0 = 0, clock = null, finished = true;
let state = { nodes: {}, code: "", name: "", review: null, id: null };

const code = $("#code"), fname = $("#fname"), repo = $("#repo");
code.value = SAMPLES.python ? SAMPLES.python.code : "";
try { const d = JSON.parse(localStorage.getItem("cra-draft") || "null"); if (d) { code.value = d.code; fname.value = d.name; repo.value = d.repo || ""; } } catch (e) {}
const saveDraft = () => { try { localStorage.setItem("cra-draft", JSON.stringify({ code: code.value, name: fname.value, repo: repo.value })); } catch (e) {} };
[code, fname, repo].forEach((el) => el.addEventListener("input", saveDraft));
code.addEventListener("keydown", (e) => {
  if (e.key === "Tab" && !e.shiftKey) { e.preventDefault(); code.setRangeText("    ", code.selectionStart, code.selectionEnd, "end"); saveDraft(); }
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); startReview(); }
});
const sampleSel = $("#sample");
sampleSel.innerHTML = `<option value="">Load a sample…</option>` +
  Object.entries(SAMPLES).map(([k, s]) => `<option value="${esc(k)}">${esc(s.label)} · ${esc(s.name)}</option>`).join("");
sampleSel.addEventListener("change", () => {
  const s = SAMPLES[sampleSel.value]; if (!s) return;
  code.value = s.code; fname.value = s.name; saveDraft(); sampleSel.value = "";
});
$("#clear").addEventListener("click", () => { code.value = ""; code.focus(); saveDraft(); });
$("#upload").addEventListener("change", async () => {
  const file = $("#upload").files[0]; if (!file) return;
  if (file.size > 60000 * 4) { $("#hint").textContent = `${file.name} is too large for one review.`; return; }
  code.value = await file.text(); fname.value = file.name; saveDraft(); queueEstimate();
  $("#hint").textContent = `Loaded ${file.name} (${code.value.split("\n").length} lines).`;
  $("#upload").value = "";
});

let estTimer = null;
async function updateEstimate() {
  const src = code.value;
  if (!src.trim()) { $("#estimate").textContent = ""; return; }
  try {
    const e = await api("/api/estimate", { method: "POST", body: JSON.stringify({ filename: fname.value.trim() || "file.py", code: src, mode: $("#mode").value }) });
    $("#estimate").textContent = `${e.complexity} file · ${e.lines} lines · agents: ${e.agents.join(", ")} · ~${e.model_calls} model calls · ${e.estimate}`;
  } catch (err) { $("#estimate").textContent = ""; }
}
const queueEstimate = () => { clearTimeout(estTimer); estTimer = setTimeout(updateEstimate, 400); };
[code, fname].forEach((el) => el.addEventListener("input", queueEstimate));
$("#mode").addEventListener("change", () => { try { localStorage.setItem("cra-mode", $("#mode").value); } catch (e) {} updateEstimate(); });
try { const m = localStorage.getItem("cra-mode"); if (m) $("#mode").value = m; } catch (e) {}

function setStatus(text, cls) { $("#statusText").textContent = text; $("#status").className = "pill " + (cls || ""); }

function renderNodes() {
  $("#nodes").innerHTML = NODES.map((n) => {
    const st = state.nodes[n.id] || { status: "wait" };
    const p = st.profile;
    // the model that actually answered (after any fallback), not the one the routing table planned
    const planned = n.role && health ? health.models[n.role] : "";
    const used = p && p.model_name ? p.model_name : "";
    const fell = p && p.fallbacks && p.fallbacks.length ? String(p.fallbacks[0]).split(" ")[0] : "";
    const model = used ? (fell && fell !== used ? `${used} (fallback from ${fell})` : used) : planned;
    // node time = waiting for its turn (one model call at a time) + Ollama queue + generating
    const waited = p && p.model != null && st.ms ? st.ms / 1000 - p.model - (p.queued || 0) : 0;
    const speed = p && p.cached ? " · cached answer (no model call)"
      : p && p.model != null ? ` · ${p.model}s generating${p.queued ? `, ${p.queued}s queued` : ""}`
        + (waited >= 1 ? `, ${waited.toFixed(1)}s waiting for its turn` : "") : "";
    const meta = (st.note || (model ? `${model} · ${n.meta}` : n.meta)) + speed;
    const res = st.status === "done" ? `${st.count ? esc(st.count) + " · " : ""}${(st.ms / 1000).toFixed(1)}s`
      : st.status === "start" ? "running…" : st.status === "error" ? "failed" : st.status === "skip" ? "skipped" : "waiting";
    return `<li class="node ${st.status}${n.indent ? " indent" : ""}"><span class="dot"></span><div><div class="nname">${esc(n.name)}</div><div class="nmeta">${esc(meta)}</div></div><span class="nres">${res}</span></li>`;
  }).join("");
}

function log(tag, msg, level) {
  const t = t0 ? ((performance.now() - t0) / 1000).toFixed(1) + "s" : "--";
  const el = document.createElement("div");
  el.className = "tl " + (level || "");
  el.innerHTML = `<span class="t">${t}</span><span class="g">${esc(tag)}</span><span class="m">${esc(msg)}</span>`;
  const tr = $("#trace"); tr.appendChild(el); tr.scrollTop = tr.scrollHeight;
}

function apiKey() { try { return localStorage.getItem("cra-api-key") || ""; } catch (e) { return ""; } }
async function api(path, opts) {
  const headers = { "Content-Type": "application/json" };
  const key = apiKey(); if (key) headers["X-API-Key"] = key;
  const r = await fetch(path, Object.assign({ headers }, opts));
  const body = await r.json().catch(() => ({}));
  if (r.status === 401) $("#keybox").hidden = false;
  if (!r.ok) throw new Error(body.detail || `HTTP ${r.status}`);
  return body;
}
$("#keybox").addEventListener("submit", (e) => {
  e.preventDefault();
  try { localStorage.setItem("cra-api-key", $("#apikey").value.trim()); } catch (err) {}
  $("#keybox").hidden = true; $("#apikey").value = "";
  loadHealth(); loadHistory();
});

let resTimer = null;
async function pollResources() {
  clearTimeout(resTimer);
  try {
    const r = await api("/api/resources"), parts = [];
    if (r.ram_used_gb != null) parts.push(`RAM ${r.ram_used_gb}/${r.ram_total_gb} GB`);
    if (r.cpu_pct != null) parts.push(`CPU ${Math.round(r.cpu_pct)}%`);
    if (r.gpu) parts.push(`GPU ${Math.round(r.gpu.util_pct)}% · VRAM ${Math.round(r.gpu.vram_used_mb)}/${Math.round(r.gpu.vram_total_mb)} MB`);
    if (r.ollama_loaded && r.ollama_loaded.length) parts.push(`loaded: ${r.ollama_loaded.map((m) => m.model).join(", ")}`);
    const el = $("#resChip");
    if (el) el.innerHTML = `Resources <b>${esc(parts.join(" · ") || "n/a")}</b>`;
  } catch (e) { /* keep the last value */ }
  resTimer = setTimeout(pollResources, finished ? 10000 : 2000);
}

async function loadHealth() {
  try {
    health = await api("/api/health");
    const h = health, chips = [];
    chips.push(`<span class="chip">Provider <b>${esc(h.provider)}</b></span>`);
    const models = [...new Set(Object.values(h.tiers || h.models))];
    chips.push(`<span class="chip">Models <b>${esc(models.join(", "))}</b></span>`);
    chips.push(`<span class="chip${h.sandbox === "off" ? " bad" : ""}">Sandbox <b>${esc(h.sandbox)}${h.sandbox === "local" ? " (not isolated)" : ""}</b></span>`);
    if (h.sandbox === "off" && h.sandbox_setting === "docker") chips.push(`<span class="chip bad">Tests off: <b>start Docker Desktop</b> (or SANDBOX_MODE=local for your own code)</span>`);
    const langs = Object.entries(h.test_languages || {});
    const on = langs.filter(([, m]) => m !== "off").map(([l]) => l), off = langs.filter(([, m]) => m === "off").map(([l]) => l);
    chips.push(`<span class="chip">Tests run for <b>${esc(on.join(", ") || "none")}</b></span>`);
    if (off.length) chips.push(`<span class="chip bad">No tests for <b>${esc(off.join(", "))}</b> · start Docker Desktop</span>`);
    const st = Object.entries(h.static_tools || {}).filter(([, ok]) => ok).map(([t]) => t);
    chips.push(`<span class="chip">Static tools <b>${esc(st.concat(["rules"]).join(", "))}</b></span>`);
    chips.push(`<span class="chip">RAG <b>${h.rag ? "on" : "off"}</b></span>`);
    chips.push(`<span class="chip">Model calls <b>${h.llm_max_concurrency} at a time</b></span>`);
    chips.push(`<span class="chip" id="resChip">Resources <b>…</b></span>`);
    chips.push(`<span class="chip">GitHub bot <b>${h.github_app ? "configured" : "not configured"}</b></span>`);
    let warn = "";
    if (h.provider === "ollama" && h.ollama) {
      if (!h.ollama.reachable) warn = `Ollama is not reachable. Start it (open the Ollama app, or run <code>ollama serve</code>), then refresh.`;
      else if (h.ollama.missing_models.length) warn = `Missing models. Run: ${h.ollama.missing_models.map((m) => `<code>ollama pull ${esc(m)}</code>`).join(" ")}`;
      else if (h.rag && !h.ollama.embed_model_ready) chips.push(`<span class="chip bad">Embeddings <b>run: ollama pull ${esc(h.embed_model)}</b></span>`);
    } else if (h.provider !== "ollama" && !h.ready) warn = h.blocked || `Set the API key for ${h.provider} in .env (OPENAI_API_KEY, ANTHROPIC_API_KEY or GEMINI_API_KEY).`;
    $("#health").innerHTML = chips.join("") + (warn ? `<div class="warnbox">${warn}</div>` : "");
    setStatus(h.ready ? "Ready" : "Setup needed", h.ready ? "" : "err");
    $("#foot").textContent = `CodeReview Agent · ${h.provider} · ${models.join(", ")} · sandbox: ${h.sandbox}`;
    pollResources();
  } catch (e) {
    setStatus("Server offline", "err");
    $("#health").innerHTML = `<div class="warnbox">Cannot reach the server: ${esc(e.message)}</div>`;
  }
  renderNodes();
}

function finish(status, label) {
  finished = true;
  if (es) { es.close(); es = null; }
  clearInterval(clock);
  if (t0) $("#clock").textContent = ((performance.now() - t0) / 1000).toFixed(1) + "s";
  $("#run").disabled = false; $("#run").textContent = "Run review"; $("#stop").hidden = true;
  setStatus(label, status === "done" ? "done" : "err");
  loadHistory();
}

function onEvent(ev) {
  if (ev.type === "node") {
    state.nodes[ev.node] = Object.assign(state.nodes[ev.node] || {}, ev);
    renderNodes();
  } else if (ev.type === "log") {
    log(ev.tag, ev.msg, ev.level === "info" ? "" : ev.level);
  } else if (ev.type === "result") {
    state.review = ev.review;
    renderResults();
    const n = ev.review.findings.length;
    finish("done", `Done · ${n} comment${n === 1 ? "" : "s"}`);
    $("#results").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  } else if (ev.type === "end") {
    log(ev.status, ev.msg, "error");
    finish(ev.status, ev.status === "cancelled" ? "Stopped" : "Failed");
  }
}

async function pollUntilDone(id) {
  for (let i = 0; i < 600 && !finished && id === runId; i++) {
    await new Promise((r) => setTimeout(r, 2000));
    try {
      const r = await api(`/api/reviews/${id}`);
      if (r.status === "done" && r.review) { onEvent({ type: "result", review: r.review }); return; }
      if (r.status !== "running" && r.status !== "queued") { onEvent({ type: "end", status: r.status, msg: "Review ended: " + r.status }); return; }
    } catch (e) { /* keep waiting */ }
  }
}

async function startReview() {
  if (!finished) return;
  const src = norm(code.value);
  if (!src.trim()) { $("#hint").textContent = "Paste some code first."; code.focus(); return; }
  const name = fname.value.trim() || "file.py";
  state = { nodes: {}, code: src, name, review: null, id: null };
  $("#trace").innerHTML = ""; renderNodes();
  $("#results").classList.remove("on");
  $("#run").disabled = true; $("#run").textContent = "Reviewing…"; $("#stop").hidden = false;
  setStatus("Reviewing " + name, "run");
  finished = false; t0 = performance.now();
  clearInterval(clock);
  clock = setInterval(() => { $("#clock").textContent = ((performance.now() - t0) / 1000).toFixed(1) + "s"; }, 100);
  try {
    const { id } = await api("/api/reviews", { method: "POST", body: JSON.stringify({ filename: name, code: src, repo_path: repo.value.trim() || null, mode: $("#mode").value }) });
    attach(id);
  } catch (e) {
    log("error", e.message, "error");
    finish("error", "Failed");
  }
}

function attach(id) {
  runId = id; state.id = id;
  es = new EventSource(`/api/reviews/${id}/events`);
  es.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error(e); } };
  es.onerror = () => { if (!finished && es) { es.close(); es = null; log("stream", "live stream interrupted, waiting for the result…", "warn"); pollUntilDone(id); } };
}

async function watch(id, name, src) {
  if (!finished) throw new Error("A review is already running in this tab.");
  state = { nodes: {}, code: norm(src), name, review: null, id };
  code.value = src; fname.value = name; saveDraft();
  $("#trace").innerHTML = ""; renderNodes();
  $("#results").classList.remove("on");
  $("#run").disabled = true; $("#run").textContent = "Reviewing…"; $("#stop").hidden = false;
  setStatus("Reviewing " + name, "run");
  finished = false; t0 = performance.now();
  clearInterval(clock);
  clock = setInterval(() => { $("#clock").textContent = ((performance.now() - t0) / 1000).toFixed(1) + "s"; }, 100);
  attach(id);
}

function renderResults() {
  const r = state.review; if (!r) return;
  $("#results").classList.add("on");
  const risk = $("#risk"); risk.className = "risk " + r.risk; risk.textContent = "Merge risk: " + r.risk;
  $("#sumtxt").textContent = r.summary;
  const high = r.findings.filter((f) => f.severity === "high" || f.severity === "critical").length;
  const c = r.counts || {};
  const passed = r.tests.filter((t) => t.ok).length;
  $("#stats").innerHTML = [
    [r.findings.length, `final (from ${c.total_raw ?? r.raw_count} raw: ${c.rejected_by_verifier || 0} rejected, ${c.removed_by_critic || 0} removed, ${c.merged_duplicates || 0} merged, ${c.restored || 0} restored)`], [high, "critical or high"],
    [r.tests.length ? `${passed}/${r.tests.length}` : "–", "tests passed"],
    [r.seconds.toFixed(1) + "s", r.cached ? "cached result (no model calls)" : "total time"],
    ...(r.resources && r.resources.vram_peak_mb != null ? [[`${Math.round(r.resources.vram_peak_mb)} MB`, "peak VRAM"]] : []),
    ...(r.resources && r.resources.ram_peak_gb != null ? [[`${r.resources.ram_peak_gb} GB`, "peak RAM"]] : []),
    ...(r.model_switches ? [[r.model_switches, "model switches"]] : [])
  ].map(([v, l]) => `<div class="stat"><b>${esc(v)}</b><span>${esc(l)}</span></div>`).join("");
  const ts = r.tool_status || {};
  $("#toolsLine").textContent = Object.keys(ts).length ? "Tools: " + Object.entries(ts).map(([k, v]) => `${k} ${v === "ran" ? "✓" : "– " + v}`).join(" · ") : "";
  $("#cvTitle").textContent = state.name;
  const fixedN = r.findings.filter((f) => f._fixed).length, fixable = r.findings.filter((f) => f.fix && (r.fixes || []).some((x) => x.finding_id === f.id && x.status === "verified")).length;
  $("#fixNote").textContent = fixable ? `${fixedN} of ${fixable} fixes applied` : "";

  const lines = state.code.replace(/\n$/, "").split("\n");
  const byEnd = {}, mark = {};
  const SEVS = ["critical", "high", "medium", "low", "info"], minSev = $("#fSev").value, conf = $("#fConf").value;
  const visible = (f) => (!minSev || SEVS.indexOf(f.severity) <= SEVS.indexOf(minSev)) && (!conf || f.confidence === conf);
  const shown = r.findings.filter(visible).length;
  $("#filterNote").textContent = shown === r.findings.length ? "" : `showing ${shown} of ${r.findings.length}`;
  r.findings.forEach((f, i) => {
    f._i = i;
    if (!visible(f)) return;
    (byEnd[f.end_line] = byEnd[f.end_line] || []).push(f);
    for (let n = f.line; n <= f.end_line; n++) mark[n] = f._fixed ? "fixed" : "hit " + f.severity;
  });
  let html = "";
  lines.forEach((l, i) => {
    const no = i + 1;
    html += `<div class="ln ${mark[no] || ""}"><span class="n">${no}</span><span class="c">${esc(l) || " "}</span></div>`;
    (byEnd[no] || []).forEach((f) => {
      const old = lines.slice(f.line - 1, f.end_line);
      const proven = f.fix && (r.fixes || []).some((x) => x.finding_id === f.id && x.status === "verified");
      const text = f.fix || f.idea;                      // reviews saved by older versions keep an unchecked idea in `fix`
      const fx = text && !f._fixed && !f._stale
        ? `<div class="fx"><div class="fxh">${proven ? "Verified fix" : "Idea (not proven, check it before use)"}</div>${old.map((o) => `<div class="o">- ${esc(o)}</div>`).join("")}${text.split("\n").map((a) => `<div class="a">+ ${esc(a)}</div>`).join("")}</div>${proven ? `<div><button class="btn" type="button" data-fix="${f._i}">Apply fix</button></div>` : ""}` : "";
      const where = f.line === f.end_line ? `line ${f.line}` : `lines ${f.line}–${f.end_line}`;
      const badges = [`<span class="badge ${esc(f.status)}" title="verification status">${esc(f.status)} · ${esc(f.confidence)} confidence</span>`]
        .concat(f.cwe ? [`<span class="badge" title="weakness id">${esc(f.cwe)}</span>`] : [])
        .concat(f.owasp ? [`<span class="badge" title="OWASP Top 10">${esc(f.owasp.split(" ")[0])}</span>`] : [])
        .concat(f.rule_id ? [`<span class="badge" title="rule">${esc(f.rule_id)}</span>`] : []).join("");
      html += `<div class="cm"><div class="cmh"><span class="sev ${esc(f.severity)}">${esc(f.severity)}</span><span class="cmt">${esc(f.title)}</span><span class="cmw">${esc(f.agent)} · ${where}${f.id ? " · " + esc(f.id) : ""}</span>${f._fixed ? '<span class="tag">Fixed</span>' : ""}</div><div class="cmh" style="padding-top:6px">${badges}</div><div class="cmb"><p>${esc(f.message)}</p>${f.evidence ? `<div class="ev"><b>Evidence</b><span>${esc(f.evidence)}</span></div>` : ""}${fx}${state.id && f.id ? feedbackBar(f) : ""}</div></div>`;
    });
  });
  $("#cv").innerHTML = html;

  const phases = ["load file", "load tests", "collect tests"];
  const ran = r.tests.filter((t) => !phases.includes(t.name)), ranPassed = ran.filter((t) => t.ok).length;
  const written = (state.nodes.tests && state.nodes.tests.count) || "";
  const ss = r.sandbox_stats || {};
  $("#testsMeta").textContent = r.tests.length ? `${written ? written + " written · " : ""}${ran.length} ran · ${ranPassed} passed${ss.skipped ? ` · ${ss.skipped} skipped` : ""}${ss.duration_s != null ? ` · ${ss.duration_s}s` : ""} · ${r.sandbox_mode}` : r.sandbox_mode;
  $("#testsMeta").title = ss.limits ? "limits: " + Object.entries(ss.limits).map(([k, v]) => `${k}=${v}`).join(", ") : "";
  $("#sandboxLog").textContent = r.sandbox_log || "No output.";
  $("#tests").innerHTML = r.tests.length
    ? r.tests.map((t) => `<li class="tp"><b class="${t.ok ? "pass" : "fail"}">${t.ok ? "PASS" : "FAIL"}</b><span class="tn">${esc(t.name)}${t.ok ? "" : `<span class="oc ${esc(t.outcome)}">${esc((t.outcome || "").replace("_", " "))}</span>`}</span>${t.ok ? "" : `<span class="te">${esc(t.error)}</span><span class="tr">${esc(t.reason || "")}</span>`}</li>`).join("")
    : `<li class="note">No tests ran for this file. See the Test writer line in the agent graph for the reason.</li>`;
  $("#testSrc").textContent = r.test_source || "No tests generated.";
  $("#rmMeta").textContent = r.removed.length ? `${r.removed.length} removed` : "";
  $("#removed").innerHTML = r.removed.length
    ? r.removed.map((x) => `<li${x.reason.startsWith("Verifier:") ? ' class="vr"' : ""}><s>${esc(x.title)}</s><div>${esc(x.agent)}${x.agent ? " · " : ""}${esc(x.reason)}</div></li>`).join("")
    : `<li class="note">Nothing removed.</li>`;
  const repo = r.repo || {};
  $("#ctxMeta").textContent = r.context.length ? `${r.context.length} chunks` : "";
  $("#ctxMeta").title = repo.files ? `${repo.files} files · ${repo.symbols} symbols · ${repo.edges} call edges · parsed ${repo.parsed}, cached ${repo.cached} · ${repo.denied} secret files skipped` : "";
  $("#context").innerHTML = r.context.length
    ? r.context.map((c) => `<li class="ctx"><b>${esc(c.path)}:${c.start}-${c.end}</b><div>${esc(c.name)}${c.reason ? " · " + esc(c.reason) : ` · score ${esc(c.score)}`}</div></li>`).join("")
    : `<li class="note">No repository context. Add a repo folder above, or review a GitHub PR, to give the agents related code.</li>`;
  renderFixes();
  if (r.errors && r.errors.length) r.errors.forEach((e) => log("warning", e, "warn"));
  document.dispatchEvent(new CustomEvent("cra:review"));
}
["#fSev", "#fConf"].forEach((id) => $(id).addEventListener("change", renderResults));

function feedbackBar(f) {
  const opts = ["critical", "high", "medium", "low", "info"].filter((x) => x !== f.severity)
    .map((x) => `<option value="${x}">${x}</option>`).join("");
  return `<div class="fbk" data-fid="${esc(f.id)}" role="group" aria-label="Feedback on ${esc(f.title)}">` +
    `<span class="note">Your verdict:</span>` +
    `<button class="btn sm ghost" type="button" data-fb="accept">Correct</button>` +
    `<button class="btn sm ghost" type="button" data-fb="false_positive">False positive</button>` +
    `<button class="btn sm ghost" type="button" data-fb="reject">Not useful</button>` +
    `<label class="sr" for="fbsev-${esc(f.id)}">Change severity</label>` +
    `<select class="field select sm" id="fbsev-${esc(f.id)}" data-fbsev><option value="">Change severity…</option>${opts}</select>` +
    `<span class="fbs note" role="status"></span></div>`;
}

function renderFixes() {
  const fx = (state.review && state.review.fixes) || [];
  const ok = fx.filter((f) => f.status === "verified").length;
  $("#fixMeta").textContent = fx.length ? `${ok}/${fx.length} verified` : "";
  $("#fixes").innerHTML = fx.length ? fx.map((f) => {
    const last = (f.checks || [])[f.checks.length - 1] || {};
    const ev = [f.verified_by, last.fixed_tests && last.fixed_tests.length ? "fixed tests: " + last.fixed_tests.join(", ") : "",
      ...(last.errors || [])].filter(Boolean).join(" · ");
    const diff = (f.diff || "").split("\n").filter((l) => l).map((l) => {
      const cls = l.startsWith("+++") || l.startsWith("---") || l.startsWith("@@") ? "h" : l[0] === "+" ? "a" : l[0] === "-" ? "o" : "";
      return `<div class="${cls}">${esc(l)}</div>`;
    }).join("");
    const can = state.id && f.status !== "failed" && f.status !== "abstained";
    return `<li class="fixi"><div class="fxt"><b>${esc(f.id)}</b><span class="badge ${esc(f.status)}">${esc(f.status)}</span>` +
      `<span class="badge">risk ${esc(f.regression_risk)}</span><span class="badge">${esc(f.iterations)} attempt${f.iterations === 1 ? "" : "s"}</span>` +
      `<span class="badge ${esc(f.approval)}">${esc(f.approval)}</span></div>` +
      `<div>${esc(f.finding_title)} · lines ${esc(f.line)}–${esc(f.end_line)}</div>` +
      (f.explanation ? `<div class="note">${esc(f.explanation)}</div>` : "") +
      (diff ? `<div class="fx">${diff}</div>` : "") +
      (ev ? `<div class="note">${esc(ev)}</div>` : "") +
      `<div class="fxt">${can ? `<button class="btn" type="button" data-approve="${esc(f.id)}">Approve</button>` : ""}` +
      `${state.id ? `<button class="btn ghost" type="button" data-reject="${esc(f.id)}">Reject</button>` : ""}</div></li>`;
  }).join("") : `<li class="note">No fixes: either no verified finding had a local fix, or this mode does not generate fixes.</li>`;
}

$("#fixes").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-approve],[data-reject]"); if (!b || !state.id) return;
  const id = b.dataset.approve || b.dataset.reject, action = b.dataset.approve ? "approve" : "reject";
  try {
    const res = await api(`/api/reviews/${state.id}/fixes/${encodeURIComponent(id)}/${action}`, { method: "POST", body: "{}" });
    const f = state.review.fixes.find((x) => x.id === id); if (f) f.approval = res.fix.approval;
    renderFixes();
    document.dispatchEvent(new CustomEvent("cra:review"));
    log("fix", `${id} ${res.fix.approval}. ${res.note}`, "");
  } catch (err) { log("error", err.message, "error"); }
});

$("#cv").addEventListener("click", (e) => {
  const b = e.target.closest("[data-fix]"); if (!b) return;
  const r = state.review, f = r.findings[Number(b.dataset.fix)]; if (!f || f._fixed) return;
  const lines = state.code.replace(/\n$/, "").split("\n");
  const add = f.fix.split("\n"), delta = add.length - (f.end_line - f.line + 1);
  lines.splice(f.line - 1, f.end_line - f.line + 1, ...add);
  r.findings.forEach((o) => {
    if (o === f) return;
    if (o.line > f.end_line) { o.line += delta; o.end_line += delta; }
    else if (o.end_line >= f.line) o._stale = true;
  });
  f.end_line = f.line + add.length - 1; f._fixed = true;
  state.code = lines.join("\n") + "\n"; code.value = state.code; saveDraft();
  renderResults();
});
$("#rerun").addEventListener("click", () => { window.scrollTo({ top: 0, behavior: "smooth" }); startReview(); });
$("#copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText(state.code); $("#copy").textContent = "Copied"; } catch (e) { $("#copy").textContent = "Copy failed"; }
  setTimeout(() => { $("#copy").textContent = "Copy code"; }, 1500);
});
$("#run").addEventListener("click", startReview);
$("#stop").addEventListener("click", () => { if (runId) api(`/api/reviews/${runId}/cancel`, { method: "POST" }).catch(() => {}); });

function loadHistory() { document.dispatchEvent(new CustomEvent("cra:history")); }

async function openReview(id) {
  const r = await api(`/api/reviews/${encodeURIComponent(id)}`);
  if (!r.review) throw new Error(`Review ${id} is ${r.status}; nothing to show yet.`);
  code.value = r.code; fname.value = r.filename; saveDraft();
  state = { nodes: {}, code: norm(r.code), name: r.filename, review: r.review, id: r.id };
  (r.review.timings && Object.entries(r.review.timings) || []).forEach(([node, ms]) => {
    state.nodes[node] = { status: (r.review.errors || []).some((e) => e.startsWith(node + ":")) ? "error" : "done", ms };
  });
  renderNodes(); renderResults();
  return r;
}

window.CRA = {
  api, esc, log, openReview, startReview, watch,
  get state() { return state; },
  get health() { return health; },
  decideFix: async (id, action, note) => {
    const res = await api(`/api/reviews/${state.id}/fixes/${encodeURIComponent(id)}/${action}`, { method: "POST", body: JSON.stringify({ note: note || "" }) });
    const f = state.review.fixes.find((x) => x.id === id); if (f) f.approval = res.fix.approval;
    renderFixes(); document.dispatchEvent(new CustomEvent("cra:review"));
    return res;
  }
};

loadHealth();
loadHistory();
updateEstimate();
}
