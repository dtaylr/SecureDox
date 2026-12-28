// Line charts for the run dashboard, from reports/metrics.json
// (export-metrics.py). Returns HTML and needs no library or network request.

type Series = { name: string; points: [number, number][] };
type Panel = { title: string; unit: string; series: Series[] };
export type Metrics = {
  start: number;
  end: number;
  step: number;
  window: string;
  panels: Panel[];
  alerts: string[];
};

// More lines than this cannot be told apart; the table lists every series.
const MAX_LINES = 5;
const WIDTH = 460;
const HEIGHT = 190;
const LEFT = 52;
const RIGHT = 10;
const TOP = 10;
const BOTTOM = 24;

const escapeHtml = (text: string) =>
  text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");

function format(value: number, unit: string): string {
  if (unit === "s")
    return value < 1
      ? `${Math.round(value * 1000)} ms`
      : `${value.toFixed(1)} s`;
  const text =
    value === 0
      ? "0"
      : value < 0.01
        ? "<0.01"
        : value >= 100
          ? String(Math.round(value))
          : String(Number(value.toFixed(2)));
  return unit === "reqps" || unit === "ops" ? `${text}/s` : text;
}

const elapsed = (seconds: number) =>
  `${Math.floor(seconds / 60)}:${String(Math.round(seconds % 60)).padStart(2, "0")}`;

const peak = (series: Series) =>
  Math.max(...series.points.map(([, value]) => value));

/** The next 1, 2 or 5 times a power of ten, so the axis labels are round. */
function roundUp(value: number): number {
  if (value <= 0) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  return ([1, 2, 5, 10].find((n) => n * power >= value) ?? 10) * power;
}

function chart(panel: Panel, metrics: Metrics): string {
  const shown = [...panel.series]
    .sort((a, b) => peak(b) - peak(a))
    .slice(0, MAX_LINES)
    .sort((a, b) => a.name.localeCompare(b.name));
  const top = roundUp(Math.max(...shown.map(peak)));
  const span = Math.max(metrics.end - metrics.start, 1);
  const x = (time: number) =>
    LEFT + ((time - metrics.start) / span) * (WIDTH - LEFT - RIGHT);
  const y = (value: number) =>
    HEIGHT - BOTTOM - (value / top) * (HEIGHT - TOP - BOTTOM);
  const label = (name: string) => escapeHtml(name || panel.title);

  const grid = [0, 0.5, 1]
    .map((part) => {
      const at = y(top * part).toFixed(1);
      return `<line class="grid" x1="${LEFT}" x2="${WIDTH - RIGHT}" y1="${at}" y2="${at}"/><text x="${LEFT - 6}" y="${at}" dy=".32em" text-anchor="end">${format(top * part, panel.unit)}</text>`;
    })
    .join("");
  const times = [0, 0.5, 1]
    .map(
      (part) =>
        `<text x="${(LEFT + part * (WIDTH - LEFT - RIGHT)).toFixed(1)}" y="${HEIGHT - 6}" text-anchor="${["start", "middle", "end"][part * 2]}">${elapsed(span * part)}</text>`,
    )
    .join("");
  const lines = shown
    .map((series, index) => {
      // A missing sample breaks the line instead of being drawn through.
      let last = -Infinity;
      const path = series.points
        .map(([time, value]) => {
          const command = time - last > metrics.step * 1.5 ? "M" : "L";
          last = time;
          return `${command}${x(time).toFixed(1)} ${y(value).toFixed(1)}`;
        })
        .join("");
      // The zero-length segment makes a lone sample show as a dot.
      return `<path class="s${index + 1}" d="${path}h0"/>`;
    })
    .join("");
  const hover = escapeHtml(
    JSON.stringify(
      shown.map((series, index) => ({
        name: series.name || panel.title,
        slot: index + 1,
        points: series.points.map(([time, value]) => [
          Number(x(time).toFixed(1)),
          elapsed(time - metrics.start),
          format(value, panel.unit),
        ]),
      })),
    ),
  );
  const legend =
    shown.length > 1
      ? `<div class="legend">${shown.map((series, index) => `<span><i class="s${index + 1}"></i>${label(series.name)}</span>`).join("")}</div>`
      : "";
  const hidden = panel.series.length - shown.length;
  const rows = panel.series
    .map(
      (series) =>
        `<tr><td>${label(series.name)}</td><td class="n">${format(peak(series), panel.unit)}</td><td class="n">${format(series.points.at(-1)?.[1] ?? 0, panel.unit)}</td></tr>`,
    )
    .join("");
  return `<figure class="chart"><figcaption>${escapeHtml(panel.title)}</figcaption>
<svg viewBox="0 0 ${WIDTH} ${HEIGHT}" role="img" aria-label="${escapeHtml(panel.title)}, peak ${format(Math.max(...shown.map(peak)), panel.unit)}" data-series="${hover}">${grid}${times}${lines}<line class="cross" y1="${TOP}" y2="${HEIGHT - BOTTOM}" visibility="hidden"/></svg>
<div class="tip" hidden></div>${legend}
<details><summary>${hidden > 0 ? `Table (${hidden} more not drawn)` : "Table"}</summary><table><tr><th>Series</th><th class="n">Peak</th><th class="n">Last</th></tr>${rows}</table></details></figure>`;
}

/** Worth a chart: it has samples and went above zero at some point. */
const isActive = (panel: Panel) =>
  panel.series.some((series) => peak(series) > 0);

export function renderMetrics(metrics: Metrics): string {
  const active = metrics.panels.filter(isActive);
  const quiet = metrics.panels.filter((panel) => !isActive(panel));
  const titles = (panels: Panel[]) =>
    panels.map((panel) => escapeHtml(panel.title)).join(", ");
  const zero = quiet.filter((panel) => panel.series.length > 0);
  const empty = quiet.filter((panel) => panel.series.length === 0);
  return `<p>Recorded by Prometheus while the tests ran, with the Grafana dashboards' queries. Time is minutes from the start of recording; rates are over ${escapeHtml(metrics.window)}.</p>
<p>Alerts that fired: ${metrics.alerts.length > 0 ? `<b>${metrics.alerts.map(escapeHtml).join(", ")}</b>. Tests cause some on purpose, such as cross-tenant requests.` : "none."}</p>
<div class="charts">${active.map((panel) => chart(panel, metrics)).join("\n")}</div>
${zero.length > 0 ? `<p>Zero throughout: ${titles(zero)}.</p>` : ""}${empty.length > 0 ? `<p>No samples: ${titles(empty)}.</p>` : ""}`;
}

export const METRICS_STYLE = `
:root{--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac}
@media (prefers-color-scheme:dark){:root{--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b}}
.charts{margin-bottom:16px;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,400px),1fr));gap:24px}
.chart{position:relative;margin:0;min-width:0}.chart figcaption{font-weight:600;margin-bottom:4px}.chart svg{display:block;width:100%;height:auto}
.chart text{fill:var(--ink2);font-size:11px}.chart line{stroke:var(--line)}.chart .cross{stroke:var(--ink2)}
.chart path{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
${[1, 2, 3, 4, 5].map((n) => `path.s${n}{stroke:var(--s${n})}i.s${n}{background:var(--s${n})}`).join("")}
.legend{display:flex;flex-wrap:wrap;gap:2px 14px;font-size:13px;color:var(--ink2)}.legend i,.tip i{display:inline-block;width:12px;height:2px;margin-right:6px;vertical-align:middle}
.tip{position:absolute;top:28px;z-index:1;pointer-events:none;background:var(--surface);border:1px solid var(--line);border-radius:4px;padding:4px 8px;font-size:13px;max-width:60%}
.chart summary{cursor:pointer;color:var(--ink2);font-size:13px}.chart td{overflow-wrap:anywhere;font-size:13px}
`;

// Crosshair and one tooltip per chart. Names go in as text, never as HTML.
export const METRICS_SCRIPT = `
for (const svg of document.querySelectorAll("svg[data-series]")) {
  const series = JSON.parse(svg.dataset.series);
  const cross = svg.querySelector(".cross");
  const tip = svg.parentElement.querySelector(".tip");
  const xs = [...new Set(series.flatMap((s) => s.points.map((p) => p[0])))];
  svg.addEventListener("pointermove", (event) => {
    const box = svg.getBoundingClientRect();
    const at = ((event.clientX - box.left) / box.width) * ${WIDTH};
    const x = xs.reduce((a, b) => (Math.abs(b - at) < Math.abs(a - at) ? b : a));
    cross.setAttribute("x1", x);
    cross.setAttribute("x2", x);
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren();
    for (const one of series) {
      const point = one.points.find((p) => p[0] === x);
      if (!point) continue;
      if (!tip.firstChild) tip.append(point[1]);
      const row = document.createElement("div");
      const key = document.createElement("i");
      key.className = "s" + one.slot;
      const value = document.createElement("b");
      value.textContent = point[2];
      row.append(key, value, " " + one.name);
      tip.append(row);
    }
    tip.hidden = false;
    const left = x < ${WIDTH / 2};
    tip.style.left = left ? (x / ${WIDTH}) * 100 + 3 + "%" : "auto";
    tip.style.right = left ? "auto" : 100 - (x / ${WIDTH}) * 100 + 3 + "%";
  });
  svg.addEventListener("pointerleave", () => {
    cross.setAttribute("visibility", "hidden");
    tip.hidden = true;
  });
}
`;
