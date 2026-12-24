// The list of findings. Everything is put in as text, never as markup.
(function () {
  const vscode = acquireVsCodeApi();
  const main = document.getElementById("main");
  const open = new Set();
  let state;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined) { e.textContent = text; }
    return e;
  }
  function button(text, what, key, cls) {
    const b = el("button", cls, text);
    b.type = "button";
    b.addEventListener("click", (e) => { e.stopPropagation(); vscode.postMessage({ do: what, key }); });
    return b;
  }
  function row(r) {
    const li = el("li", "row" + (r.changed ? " changed" : ""));
    const head = el("button", "head");
    head.type = "button";
    head.setAttribute("aria-expanded", String(open.has(r.key)));
    const icon = el("span", "icon " + r.severity, r.severity[0].toUpperCase());
    icon.setAttribute("role", "img");
    icon.setAttribute("aria-label", r.severity);
    icon.title = r.severity;
    head.append(icon, el("span", "title", r.title), el("span", "line", String(r.line)));
    head.addEventListener("click", () => {
      open.has(r.key) ? open.delete(r.key) : open.add(r.key);
      vscode.postMessage({ do: "open", key: r.key });
      draw();
    });
    li.append(head);
    if (open.has(r.key)) {
      const body = el("div", "body");
      const facts = [r.severity, r.verified ? "proven" : "", r.facts].filter(Boolean).join(" · ");
      body.append(el("p", "facts", facts), el("p", "", r.message));
      if (r.changed) { body.append(el("p", "facts", "These lines were edited after the review. Review again to check them.")); }
      const bar = el("div", "bar");
      if (r.fix) { bar.append(button("Apply verified fix", "fix", r.key)); }
      bar.append(button("Ask", "ask", r.key, "plain"), button("Dismiss", "dismiss", r.key, "plain"));
      body.append(bar);
      li.append(body);
    }
    return li;
  }
  function draw() {
    if (!state) { return; }
    const focus = document.activeElement && document.activeElement.className === "head" ? [...document.querySelectorAll(".head")].indexOf(document.activeElement) : -1;
    main.replaceChildren();
    if (state.state === "running") { main.append(el("div", "progress"), el("p", "note", state.note)); }
    if (state.state === "error") {
      main.append(el("p", "error", state.note));
      const bar = el("div", "bar");
      bar.append(button("Start the server", "start"));
      main.append(bar);
    }
    if (state.state === "empty") {
      main.append(el("p", "", "Nothing reviewed yet."));
      const bar = el("div", "bar column");
      bar.append(button("Review this file", "file"), button("Review staged changes", "staged", undefined, "plain"), button("Review this branch", "branch", undefined, "plain"));
      main.append(bar);
      return;
    }
    if (state.label) { main.append(el("p", "label", state.label)); }
    if (state.state === "done" && !state.rows.length) { main.append(el("p", "", state.hidden ? "No findings of the chosen severities." : "No findings.")); }
    const files = new Map();
    for (const r of state.rows) { files.set(r.file, [...(files.get(r.file) || []), r]); }
    for (const [file, found] of files) {
      main.append(el("h2", "", file + " (" + found.length + ")"));
      const ul = el("ul");
      for (const r of found) { ul.append(row(r)); }
      main.append(ul);
    }
    if (state.hidden) { main.append(el("p", "facts", state.hidden + " more with other severities (setting codereview.severityFilter).")); }
    for (const n of state.notes) { main.append(el("p", "facts", n)); }
    if (focus >= 0) { document.querySelectorAll(".head")[focus]?.focus(); }
  }
  window.addEventListener("message", (e) => { state = e.data; draw(); });
  vscode.postMessage({ do: "ready" });
})();
