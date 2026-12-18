// RNA sample report page (sample_report/): re-run button, and a page that
// reloads itself once a waiting analysis ends. The report itself needs no script.
"use strict";
(function (root) {
  const POLL_MS = 5000;
  const PENDING = ["queued", "analyzing"];

  function rerunMessage(status, body) {
    const detail = body && body.detail;
    if (status === 409) return "The analysis is already running.";
    if (status === 404) return "This sample no longer exists.";
    if (status === 401) return "You are signed out. Reload the page to sign in again.";
    if (status === 403) return "You don't have permission to re-run this analysis.";
    if (detail && typeof detail.message === "string") return detail.message;
    return "The analysis couldn't be started. Try again later.";
  }

  function createReportPage({ document: doc, window: win, fetch: fetchFn }) {
    const page = doc.getElementById("sr-page");
    const message = doc.getElementById("sr-message");
    const button = doc.getElementById("sr-rerun");
    const url = page.getAttribute("data-analysis");
    const initial = page.getAttribute("data-state");

    function say(text) { if (message) message.textContent = text; }

    async function request(options) {
      try {
        const response = await fetchFn(url, {
          credentials: "same-origin", headers: { Accept: "application/json" }, ...options,
        });
        let body = null;
        try { body = await response.json(); } catch (_) { body = null; }
        return { status: response.status, body };
      } catch (_) {
        return { status: 0, body: null };
      }
    }

    async function rerun() {
      button.disabled = true;
      say("Starting the analysis…");
      const { status, body } = await request({ method: "POST" });
      if (status === 202) { win.location.reload(); return; }
      button.disabled = false;
      say(rerunMessage(status, body));
    }

    async function poll() {
      const { status, body } = await request({});
      if (status === 200 && body) {
        const code = body.reason ? body.reason.code : null;
        if (!PENDING.includes(code)) { win.location.reload(); return; }
      } else if ([401, 403, 404].includes(status)) {
        say("This page can't check the analysis any more. Reload it to see why.");
        return;
      }
      win.setTimeout(poll, POLL_MS);
    }

    if (button) button.addEventListener("click", rerun);
    if (PENDING.includes(initial)) win.setTimeout(poll, POLL_MS);
    return { rerun, poll };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { createReportPage, rerunMessage };
  } else {
    createReportPage({ document: root.document, window: root, fetch: root.fetch.bind(root) });
  }
})(typeof window !== "undefined" ? window : globalThis);

if (typeof document !== "undefined" && document.getElementById("explorer")) {
  const byId = id => document.getElementById(id);
  const base = byId("sr-page").dataset.analysis.replace(/\/analysis$/, "");
  const output = byId("comparison"), cohort = byId("cohort"), symbol = byId("symbol");
  let revision = 0, sequence = 0;
  function add(parent, tag, text) {
    const item = document.createElement(tag);
    item.textContent = text;
    parent.append(item);
    return item;
  }
  function button(parent, text, click) {
    const item = add(parent, "button", text);
    item.className = "sr-button";
    item.onclick = click;
    return item;
  }
  function distribution(row, gene) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 500 52");
    svg.setAttribute("aria-hidden", "true");
    const max = Math.max(1, gene.x, ...row.box, ...row.dots);
    const x = v => 8 + 484 * v / max;
    function shape(tag, attrs) {
      const element = document.createElementNS(ns, tag);
      for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
      svg.append(element);
      return element;
    }
    row.dots.forEach((v,i) => {
      const dot = shape("circle", {cx:x(v), cy:6 + (i * 17 % 40), r:2, fill:"#819bad"});
      const title = document.createElementNS(ns, "title");
      title.textContent = (2 ** v - 1).toFixed(2) + " TPM";
      dot.append(title);
    });
    const [low, q1, median, q3, high] = row.box.map(x);
    shape("line", {x1:low, x2:high, y1:26, y2:26, stroke:"#27374a"});
    shape("rect", {x:q1, y:15, width:Math.max(1,q3-q1), height:22, fill:"#aacbda", opacity:0.7});
    shape("path", {d:`M${median} 15v22`, stroke:"#27374a"});
    shape("path", {d:`M${x(gene.x)} 2v48`, stroke:"#c23a23", "stroke-width":3});
    output.append(svg);
    add(output, "small", "5th · 25th · median · 75th · 95th (TPM)  " +
      row.box.map(v => (2 ** v - 1).toFixed(2)).join(" · ") + "  |  Red line = sample");
  }
  async function lookup(gene = "", action = "lookup") {
    const ticket = ++sequence;
    output.textContent = "Loading…";
    try {
      const response = await fetch(base + "/genes", {method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({gene, cohort:cohort.value, revision, action})});
      const data = await response.json();
      if (ticket !== sequence) return;
      if (!response.ok) {
        output.textContent = typeof data.detail === "string" ? data.detail : "Gene lookup unavailable.";
        return;
      }
      if (cohort.options.length === 1) for (const code of data.cohorts) cohort.add(new Option(code, code));
      revision = data.preferences.revision;
      if (data.controls && !byId("weights").children.length) rankingForm(data);
      const saved = byId("saved"), genes = data.preferences.genes;
      byId("appendix").hidden = !genes.length;
      const customAppendix = byId("custom-appendix");
      if (customAppendix) customAppendix.hidden = !genes.length;
      saved.textContent = genes.length ? "" : "No genes saved yet.";
      for (const name of genes) button(saved, name, () => { symbol.value = name; lookup(name); });
      output.replaceChildren();
      const g = data.gene;
      if (!g) return;
      add(output, "h3", g.symbol + (g.added ? " · Curator-added" : "") + " · " + g.tpm + " TPM");
      add(output, "p", "ADC status · " + g.adc);
      const has = genes.includes(g.symbol);
      button(output, has ? "Remove from My genes" : "Add to My genes",
        () => lookup(g.symbol, has ? "remove" : "add"));
      if (!g.rows.length) add(output, "p", "Uploaded TPM only. No reference distribution available.");
      for (const row of g.rows) {
        add(output, "p", `${row.label} (n = ${row.n}) · Percentile ${row.percentile} · z ${row.z}`);
        if (row.box) distribution(row, g);
      }
    } catch {
      if (ticket === sequence) output.textContent = "Could not load genes. Try again.";
    }
  }
  function rankingForm({controls, preferences}) {
    const form = byId("weights"), results = byId("rank-results"), status = byId("rank-status");
    const fields = {};
    const names = {outlier:"Outlier weight", actionability:"Actionability weight",
      lineage:"Lineage weight", outlier_min_z:"Minimum outlier z", low_z:"Low expression z (< 0)"};
    const values = preferences.ranking || controls.defaults;
    for (const [key, name] of Object.entries(names)) {
      const input = add(add(form, "label", name), "input", "");
      input.type = "number";
      input.required = true;
      input.step = "any";
      input.min = key === "low_z" ? -controls.cap : 0;
      input.max = key === "low_z" ? 0 : key === "outlier_min_z" ? controls.cap : 1;
      input.value = values[key];
      fields[key] = input;
    }
    const submit = add(form, "button", "Preview custom ranking");
    submit.className = "sr-button";
    const reset = button(form, "Reset to default", () => save(null));
    reset.type = "button";
    async function save(ranking) {
      submit.disabled = reset.disabled = true;
      status.textContent = "Loading…";
      results.replaceChildren();
      try {
        const response = await fetch(base + "/ranking", {method:"POST",
          headers:{"Content-Type":"application/json"}, body:JSON.stringify({revision, ranking})});
        const data = await response.json();
        if (!response.ok) {
          status.textContent = typeof data.detail === "string" ? data.detail : "Check ranking values.";
          return;
        }
        revision = data.preferences.revision;
        byId("ranking").querySelector("summary").textContent = ranking
          ? "Saved custom ranking · Default report below" : "Ranking preview · Default report below";
        if (!ranking) {
          for (const key in fields) fields[key].value = controls.defaults[key];
          status.textContent = "Default ranking restored.";
          return;
        }
        status.textContent = "Custom ranking saved. A dash indicates a gene outside the selected list.";
        for (const include of [false, true]) {
          const link = add(results, "a", "Custom PDF" + (include ? " with My genes" : ""));
          link.className = "sr-button";
          link.href = base + "/report.pdf?custom=true" + (include ? "&include_genes=true" : "");
          link.download = "";
          if (include) {
            link.id = "custom-appendix";
            link.hidden = !data.preferences.genes.length;
          }
        }
        const table = add(results, "table", "");
        add(table, "caption", "Default and custom ranking");
        const header = add(table, "tr", "");
        for (const text of ["Gene","Default rank","Custom rank","Default S","Custom S","Custom reason","Custom flags"]) {
          add(header, "th", text).scope = "col";
        }
        for (const row of data.comparison) {
          const tr = add(table, "tr", "");
          for (const value of row) add(tr, "td", value ?? "—");
        }
      } catch {
        status.textContent = "Preview unavailable. Reload and try again.";
      } finally {
        submit.disabled = reset.disabled = false;
      }
    }
    form.onsubmit = event => {
      event.preventDefault();
      save(Object.fromEntries(Object.entries(fields).map(([key, input]) => [key, input.valueAsNumber])));
    };
    if (preferences.ranking) {
      byId("ranking").querySelector("summary").textContent = "Saved custom ranking · Default report below";
      save(preferences.ranking);
    }
  }
  byId("lookup").onsubmit = event => { event.preventDefault(); lookup(symbol.value); };
  cohort.onchange = () => lookup(symbol.value);
  lookup();
}

function sortValue(text) {
  const first = text.split(" | ")[0].replaceAll(",", "").replace(/^[<>]/, "");
  return first && Number.isFinite(Number(first)) ? Number(first) : text;
}

function enhanceReport(source) {
  const grid = source.parentElement;
  const ns = source.namespaceURI;
  function item(parent, tag, text, cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    parent.append(node);
    return node;
  }
  function action(parent, text, callback) {
    const button = item(parent, "button", text, "sr-button");
    button.onclick = callback;
    return button;
  }
  function targets(panel) {
    const [columns, ...rows] = JSON.parse(panel.dataset.values);
    const wrap = item(grid, "div", "", "sr-wide sr-scroll");
    wrap.tabIndex = 0;
    const table = item(wrap, "table");
    item(table, "caption", "Select a column to sort targets");
    const header = item(item(table, "thead"), "tr");
    const body = item(table, "tbody");
    function draw() {
      body.replaceChildren();
      for (const row of rows) {
        const tr = item(body, "tr");
        row.forEach((value, index) => item(tr, index === 1 ? "th" : "td", value));
      }
    }
    columns.forEach((name, index) => {
      const th = item(header, "th");
      th.scope = "col";
      action(th, name, () => {
        const asc = th.getAttribute("aria-sort") !== "ascending";
        for (const cell of header.cells) cell.removeAttribute("aria-sort");
        th.setAttribute("aria-sort", asc ? "ascending" : "descending");
        rows.sort((a,b) => {
          const left = sortValue(a[index]), right = sortValue(b[index]);
          if (typeof left !== typeof right) return typeof left === "number" ? -1 : 1;
          return (asc ? 1 : -1) * (typeof left === "number" ? left-right : left.localeCompare(right));
        });
        draw();
      });
    });
    draw();
  }
  function mapControls(panel, box, svg) {
    const controls = item(box, "div", "", "sr-map");
    const select = item(controls, "select");
    select.setAttribute("aria-label", "Highlight cohort");
    select.add(new Option("All cohorts", ""));
    const label = item(controls, "label");
    const filter = item(label, "input");
    filter.type = "checkbox";
    label.append(" Hide others");
    const paths = [...panel.querySelectorAll("[data-cohort]")];
    const status = item(controls, "output", "All cohorts");
    function highlight(active) {
      status.textContent = active || "All cohorts";
      for (const path of paths) {
        const muted = active && active !== path.dataset.cohort;
        path.setAttribute("opacity", muted ? (filter.checked ? "0" : "0.12") : "1");
        path.setAttribute("pointer-events", muted && filter.checked ? "none" : "stroke");
      }
    }
    for (const path of paths) {
      select.add(new Option(path.dataset.cohort, path.dataset.cohort));
      path.onpointerenter = () => highlight(path.dataset.cohort);
      path.onpointerleave = () => highlight(select.value);
      path.onclick = () => { select.value = path.dataset.cohort; highlight(select.value); };
    }
    filter.onchange = select.onchange = () => highlight(select.value);
    let scale = 1;
    function zoom(delta) {
      scale = Math.min(4, Math.max(1, scale + delta));
      svg.setAttribute("width", scale * 100 + "%");
    }
    action(controls, "Zoom in", () => zoom(0.5));
    action(controls, "Zoom out", () => zoom(-0.5));
    controls.append(status);
  }
  const children = [...source.children];
  grid.classList.add("sr-grid");
  source.remove();
  let paragraph, facts, fact;
  for (const node of children) {
    const tag = node.localName;
    if (tag === "style") { document.head.append(node); continue; }
    if (tag === "text") {
      const size = Number(node.getAttribute("font-size"));
      if (!facts && node.textContent === "Sample ID") facts = item(grid, "dl", "", "sr-wide sr-facts");
      if (facts && !grid.querySelector("section")) {
        if (size === 11) {
          const field = item(facts, "div");
          item(field, "dt", node.textContent);
          fact = item(field, "dd");
        } else fact.append(node.textContent + " ");
        continue;
      }
      const heading = size >= 15;
      if (heading || size === 11 || !paragraph) {
        paragraph = item(grid, heading ? "h2" : "p", "", "sr-wide");
        if (size === 11) paragraph.classList.add("sr-label");
      }
      if (size !== 11 && paragraph.classList.contains("sr-label")) {
        paragraph = item(grid, "p", "", "sr-wide");
      }
      paragraph.append(node.textContent + " ");
      if (heading) paragraph = null;
      continue;
    }
    if (tag !== "g") continue;
    paragraph = null;
    const kind = node.dataset.kind;
    if (kind === "targets") { targets(node); continue; }
    const [, , width] = node.dataset.box.split(" ").map(Number);
    const box = item(grid, "section", "", width > 650 ? "sr-wide" : "sr-panel");
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", node.dataset.box);
    svg.setAttribute("width", "100%");
    svg.setAttribute("font-family", source.getAttribute("font-family"));
    svg.append(node);
    if (kind === "map") mapControls(node, box, svg);
    const viewport = item(box, "div", "", "sr-scroll");
    viewport.tabIndex = 0;
    viewport.append(svg);
    if (kind === "gene") {
      const hint = item(box, "p", node.dataset.values, "sr-hint");
      viewport.setAttribute("aria-label", node.querySelector("desc").textContent + " " + hint.textContent);
    }
  }
}

if (typeof document !== "undefined") {
  const source = document.querySelector(".sr-report > svg");
  if (source) enhanceReport(source);
}
