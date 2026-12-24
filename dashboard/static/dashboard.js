// Draws the charts of a page. The data stands next to each canvas as JSON; colours come from the style sheet, so light and dark follow the system.
"use strict";
(() => {
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const drawn = [];
  const slots = ["--series-1", "--series-2", "--series-3", "--series-4", "--series-5", "--rest"];
  const day = (s) => new Date(s + "T00:00:00Z").toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" });

  // the value at the end of a horizontal bar
  const ends = {
    id: "ends",
    afterDatasetsDraw(chart, _args, options) {
      if (!options.on) return;
      const { ctx } = chart;
      ctx.save();
      ctx.fillStyle = css("--ink");
      ctx.font = "13px system-ui, sans-serif";
      ctx.textBaseline = "middle";
      chart.getDatasetMeta(0).data.forEach((bar, i) => ctx.fillText(chart.data.datasets[0].data[i].toLocaleString(), bar.x + 6, bar.y));
      ctx.restore();
    },
  };

  function options(d) {
    const grid = { color: css("--line"), drawTicks: false }, ticks = { color: css("--mute"), font: { size: 12.5 }, padding: 6 };
    const base = { responsive: true, maintainAspectRatio: false, animation: false, plugins: { legend: { display: false }, ends: { on: false }, tooltip: { displayColors: d.type === "stacked" } } };
    if (d.type === "bars") {
      return { ...base, indexAxis: "y", layout: { padding: { right: 44 } }, plugins: { ...base.plugins, ends: { on: true } },
        scales: { x: { display: false, beginAtZero: true }, y: { grid: { display: false }, border: { color: css("--line") }, ticks: { ...ticks, color: css("--ink"), autoSkip: false } } } };
    }
    const x = { stacked: d.type === "stacked", grid: { display: false }, border: { color: css("--line") }, ticks: { ...ticks, maxRotation: 0, autoSkipPadding: 16 } };
    const y = { stacked: d.type === "stacked", beginAtZero: true, grid, border: { display: false }, ticks: { ...ticks, precision: 0, maxTicksLimit: 6 } };
    if (d.percent) Object.assign(y, { max: 1, ticks: { ...y.ticks, stepSize: 0.25, precision: undefined, callback: (v) => Math.round(v * 100) + "%" } });
    const legend = { display: d.type === "stacked", position: "top", align: "start", labels: { color: css("--ink"), boxWidth: 12, boxHeight: 12, padding: 14 } };
    const tooltip = { mode: "index", intersect: false, ...(d.percent ? { displayColors: false, callbacks: { label: (c) => Math.round(c.parsed.y * 100) + "% fixed" } } : { filter: (c) => c.parsed.y > 0 }) };
    return { ...base, interaction: { mode: "index", intersect: false }, plugins: { ...base.plugins, legend, tooltip }, scales: { x, y } };
  }

  function sets(d) {
    const surface = css("--card");
    if (d.type === "bars") {
      const colours = d.colours ? d.colours.map((c) => css("--" + c)) : css("--series-1");
      return [{ data: d.values, backgroundColor: colours, borderRadius: { topRight: 4, bottomRight: 4 }, borderSkipped: false, maxBarThickness: 20 }];
    }
    if (d.type === "stacked") {
      return d.sets.map((s, i) => ({ label: s.name, data: s.values, backgroundColor: css(d.colours === "severity" ? "--" + s.name : s.name === "all others" ? "--rest" : slots[i]),
        borderColor: surface, borderWidth: { top: 2 }, maxBarThickness: 24 }));
    }
    const line = css("--series-1");
    return [{ data: d.values, borderColor: line, backgroundColor: line, borderWidth: 2, pointRadius: 4, pointHoverRadius: 6, pointBorderColor: surface, pointBorderWidth: 2, spanGaps: true, tension: 0, clip: false }];
  }

  function draw(root) {
    root.querySelectorAll("canvas[data-chart]").forEach((canvas) => {
      const d = JSON.parse(document.getElementById(canvas.dataset.chart).textContent);
      const labels = d.type === "bars" ? d.labels : d.labels.map(day);
      drawn.push(new Chart(canvas, { type: d.type === "line" ? "line" : "bar", data: { labels, datasets: sets(d) }, options: options(d), plugins: [ends] }));
    });
  }

  function again() {
    drawn.splice(0).forEach((c) => c.destroy());
    draw(document);
  }
  document.addEventListener("DOMContentLoaded", () => draw(document));
  document.addEventListener("htmx:beforeSwap", () => drawn.splice(0).forEach((c) => c.destroy()));
  document.addEventListener("htmx:afterSettle", (e) => { if (e.detail.target.id === "view") again(); });
  // the pages keep the chosen filters
  document.addEventListener("htmx:pushedIntoHistory", () => document.querySelectorAll("nav a").forEach((a) => { a.search = location.search; }));
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", again);
})();
