// Feedback on findings (Phase 12): correct / false positive / not useful / severity change on each finding, and
// "report a missed problem" for the selected review. Stored with the review for evaluation only; nothing here
// changes prompts, rules or models.
(() => {
  const C = window.CRA, $ = (s) => document.querySelector(s);
  const LABEL = { accept: "correct", false_positive: "false positive", reject: "not useful", severity_change: "severity changed", missed_vulnerability: "missed" };
  let current = [];

  function mark() {
    const latest = {};
    current.forEach((fb) => { if (fb.finding_id && !(fb.finding_id in latest)) latest[fb.finding_id] = fb; }); // newest first
    document.querySelectorAll("#cv .fbk").forEach((el) => {
      const fb = latest[el.dataset.fid], s = el.querySelector(".fbs");
      el.querySelectorAll("[data-fb]").forEach((b) => b.setAttribute("aria-pressed", String(!!fb && fb.verdict === b.dataset.fb)));
      if (s) s.textContent = fb ? `Recorded: ${LABEL[fb.verdict] || fb.verdict}${fb.severity ? " → " + fb.severity : ""}` : "";
    });
    const missed = current.filter((x) => x.verdict === "missed_vulnerability");
    $("#fbMeta").textContent = current.length ? `${current.length} recorded` : "";
    $("#fbList").innerHTML = missed.length
      ? missed.map((m) => `<li><b>${C.esc(m.severity)}</b> · lines ${C.esc(m.line)}–${C.esc(m.end_line)} · ${C.esc(m.title)}${m.note ? `<div class="note">${C.esc(m.note)}</div>` : ""}</li>`).join("")
      : `<li class="note">No missed problems reported for this review.</li>`;
  }

  async function load() {
    const st = C.state;
    $("#fbCard").hidden = !st.id;
    if (!st.id) return;
    try { current = await C.api(`/api/reviews/${encodeURIComponent(st.id)}/feedback`); } catch (e) { current = []; }
    mark();
  }

  async function send(fid, body) {
    const st = C.state;
    const res = await C.api(`/api/reviews/${encodeURIComponent(st.id)}/findings/${encodeURIComponent(fid)}/feedback`,
      { method: "POST", body: JSON.stringify(body) });
    current.unshift(res);
    mark();
    C.log("feedback", `${fid}: ${LABEL[res.verdict]}${res.severity ? " → " + res.severity : ""} (saved for evaluation only)`, "");
  }

  $("#cv").addEventListener("click", (e) => {
    const b = e.target.closest("[data-fb]"); if (!b) return;
    const fid = b.closest(".fbk").dataset.fid;
    send(fid, { verdict: b.dataset.fb }).catch((err) => C.log("error", err.message, "error"));
  });
  $("#cv").addEventListener("change", (e) => {
    const s = e.target.closest("[data-fbsev]"); if (!s || !s.value) return;
    const fid = s.closest(".fbk").dataset.fid;
    send(fid, { verdict: "severity_change", severity: s.value }).catch((err) => C.log("error", err.message, "error"));
  });
  $("#fbForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const st = C.state, note = $("#fbNote2");
    const body = { line: Number($("#fbLine").value), end_line: Number($("#fbEnd").value || $("#fbLine").value),
      title: $("#fbTitle").value.trim(), severity: $("#fbSev").value, category: $("#fbCat").value, note: $("#fbText").value.trim() };
    try {
      const res = await C.api(`/api/reviews/${encodeURIComponent(st.id)}/feedback/missed`, { method: "POST", body: JSON.stringify(body) });
      current.unshift(res); mark(); e.target.reset();
      note.textContent = "Saved. It will appear in the feedback export as a labelled problem.";
    } catch (err) { note.textContent = err.message; }
  });
  $("#fbExport").addEventListener("click", async () => {
    try {
      const st = C.state, res = await C.api(`/api/feedback/export?review_id=${encodeURIComponent(st.id)}`);
      const blob = new Blob([JSON.stringify(res, null, 2)], { type: "application/json" });
      const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `feedback-cases-${st.id}.json`;
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      $("#fbNote2").textContent = `${res.cases.length} candidate case(s) exported. Check them before adding to the benchmark.`;
    } catch (err) { $("#fbNote2").textContent = err.message; }
  });
  document.addEventListener("cra:review", load);
})();
