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
      const saved = byId("saved"), genes = data.preferences.genes;
      saved.textContent = genes.length ? "" : "No genes saved yet.";
      for (const name of genes) button(saved, name, () => { symbol.value = name; lookup(name); });
      output.replaceChildren();
      const g = data.gene;
      if (!g) return;
      add(output, "h3", g.symbol + (g.added ? " · Curator-added" : "") + " · " + g.tpm + " TPM");
      add(output, "p", "ADC status · " + g.adc.replaceAll("_", " "));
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
  byId("lookup").onsubmit = event => { event.preventDefault(); lookup(symbol.value); };
  cohort.onchange = () => lookup(symbol.value);
  lookup();
}
