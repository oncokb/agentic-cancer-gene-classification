// Re-run and self-update of the RNA sample report page (sample_report/). Run by
// tests/test_expression_context_sample_report_web.py.
"use strict";
const assert = require("assert");
const { createReportPage, rerunMessage } = require(
  "../../src/expression_context/sample_report/static/sample-report.js",
);

const ANALYSIS = "/v1/expression-context/samples/0123456789abcdef0123456789abcdef/analysis";

function env(responses, { state = "done", button = true } = {}) {
  const listeners = {};
  const nodes = {
    "sr-page": { getAttribute: (name) => ({ "data-analysis": ANALYSIS, "data-state": state })[name] },
    "sr-message": { textContent: "" },
    "sr-rerun": button ? { disabled: false, addEventListener: (name, fn) => { listeners[name] = fn; } } : null,
  };
  const timers = [];
  const calls = [];
  let reloads = 0;
  const page = createReportPage({
    document: { getElementById: (id) => nodes[id] },
    window: { location: { reload: () => { reloads += 1; } }, setTimeout: (fn, ms) => timers.push([fn, ms]) },
    fetch: async (url, options) => {
      calls.push([options.method || "GET", url]);
      const next = responses.shift();
      if (!next) throw new Error("offline");
      return { status: next[0], json: async () => next[1] };
    },
  });
  return { nodes, timers, calls, page, click: () => listeners.click(), reloads: () => reloads };
}

async function testRerunReloads() {
  const t = env([[202, {}]]);
  await t.click();
  assert.deepStrictEqual(t.calls, [["POST", ANALYSIS]]);
  assert.strictEqual(t.reloads(), 1);
}

async function testRerunFailureIsExplainedAndCanBeRetried() {
  const t = env([[503, { detail: { code: "reference_unavailable", message: "No reference." } }]]);
  await t.click();
  assert.strictEqual(t.nodes["sr-message"].textContent, "No reference.");
  assert.strictEqual(t.nodes["sr-rerun"].disabled, false);
  assert.strictEqual(t.reloads(), 0);
  await t.click();  // offline
  assert.ok(t.nodes["sr-message"].textContent.includes("Try again later"));
  for (const status of [401, 403, 404, 409, 500]) assert.ok(rerunMessage(status, null));
  assert.ok(rerunMessage(409, null).includes("already running"));
}

async function testWaitingPagePollsUntilTheAnalysisEnds() {
  const t = env([
    [200, { status: "uploaded", reason: { code: "queued" } }],
    null,  // a dropped connection
    [200, { status: "analyzing", reason: { code: "analyzing" } }],
    [200, { status: "done", reason: null }],
  ], { state: "queued", button: false });
  for (let i = 0; i < 4; i += 1) {
    assert.strictEqual(t.timers.length, i + 1);
    assert.strictEqual(t.timers[i][1], 5000);
    await t.timers[i][0]();
  }
  assert.strictEqual(t.timers.length, 4);
  assert.strictEqual(t.reloads(), 1);
}

async function testPollingStopsWhenRefused() {
  const t = env([[404, {}]], { state: "analyzing", button: false });
  await t.timers[0][0]();
  assert.strictEqual(t.timers.length, 1);
  assert.strictEqual(t.reloads(), 0);
  assert.ok(t.nodes["sr-message"].textContent);
}

function testFinishedPagesDoNotPoll() {
  for (const state of ["done", "stopped"]) assert.strictEqual(env([], { state }).timers.length, 0);
}

// Execute the browser entry point against a small DOM. Refuse HTML sinks so that
// replacing a text insertion with markup fails even without a browser parser.
class Element {
  constructor(tag) {
    this.localName = tag;
    this.dataset = {};
    this.children = [];
    this.attrs = {};
    this.value = "";
    this.content = "";
    this.classList = { add() {} };
  }
  set innerHTML(_) { throw new Error("Untrusted markup insertion"); }
  set textContent(text) { this.content = String(text); this.children = []; }
  get textContent() { return this.content + this.children.map(x => x.textContent ?? x).join(""); }
  get cells() { return this.children; }
  get options() { return this.children; }
  get valueAsNumber() { return Number(this.value); }
  add(node) { this.append(node); }
  append(node) { this.children.push(node); }
  replaceChildren() { this.textContent = ""; }
  remove() { this.parentElement.replaceChildren(); }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  removeAttribute(key) { delete this.attrs[key]; }
  querySelectorAll(selector) {
    return this.children.flatMap(child => {
      if (!(child instanceof Element)) return [];
      const match = selector === "[data-cohort]" ? child.dataset.cohort : child.localName === selector;
      return [...(match ? [child] : []), ...child.querySelectorAll(selector)];
    });
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}

const malicious = '<img src=x onerror="alert(1)">';
const settle = () => new Promise(resolve => setImmediate(resolve));
const defaults = {outlier:0.5, actionability:0.3, lineage:0.2, outlier_min_z:1, low_z:-1};

async function interactive() {
  const grid = new Element("div"), source = new Element("svg");
  grid.append(source);
  source.parentElement = grid;
  const table = new Element("g"), map = new Element("g");
  table.dataset = {kind:"targets", values:JSON.stringify([["TPM","Gene"],["10","ABC"],["2","XYZ"]])};
  map.dataset = {kind:"map", box:"0 0 500 500"};
  for (const label of [malicious, "BLCA"]) {
    const path = new Element("path");
    path.dataset.cohort = label;
    map.append(path);
  }
  source.append(map);
  source.append(table);
  const ids = "sr-page explorer comparison cohort symbol lookup weights ranking saved appendix rank-results rank-status";
  const nodes = Object.fromEntries(ids.split(" ").map(id => [id, new Element("div")]));
  nodes["sr-page"].dataset.analysis = ANALYSIS;
  nodes.ranking.append(new Element("summary"));
  nodes.cohort.append(new Element("option"));
  const document = {
    getElementById: id => nodes[id],
    createElement: tag => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    querySelector: selector => selector === ".sr-report > svg" ? source : null,
  };
  class Option extends Element {
    constructor(label, value) { super("option"); this.textContent = label; this.value = value; }
  }
  const requests = [], responses = [];
  function reply(revision, genes, gene = null) {
    responses.push({preferences:{revision, genes}, gene, cohorts:[malicious],
      controls:{defaults, cap:4}, comparison:[[malicious, 1, 2]]});
  }
  reply(5, []);
  async function fetch(url, options) {
    requests.push({url, ...JSON.parse(options.body)});
    const data = responses.shift();
    return {ok:!data.detail, status:data.detail ? 409 : 200, json:async () => data};
  }
  const path = require.resolve("../../src/expression_context/sample_report/static/sample-report.js");
  require("vm").runInNewContext(require("fs").readFileSync(path, "utf8"),
    {document, Option, fetch, module:{exports:{}}});
  await settle();
  return {nodes, grid, paths:map.children, requests, reply, responses};
}

async function testNumericAndTextSort() {
  const { grid } = await interactive();
  const [numeric, text] = grid.querySelector("thead").querySelectorAll("button");
  const first = () => grid.querySelector("tbody").children[0].children[1].textContent;
  numeric.onclick();
  assert.strictEqual(first(), "XYZ");
  numeric.onclick();
  assert.strictEqual(first(), "ABC");
  text.onclick();
  assert.strictEqual(first(), "ABC");
  text.onclick();
  assert.strictEqual(first(), "XYZ");
}

async function testCohortHighlightAndFilter() {
  const { grid, paths:[first, other] } = await interactive();
  const select = grid.querySelector("select"), hide = grid.querySelector("input");
  first.onpointerenter();
  assert.strictEqual(grid.querySelector("output").textContent, malicious);
  assert.strictEqual(select.options[1].textContent, malicious);
  assert.strictEqual(grid.querySelectorAll("img").length, 0);
  assert.strictEqual(other.attrs.opacity, "0.12");
  first.onpointerleave();
  assert.strictEqual(other.attrs.opacity, "1");
  select.value = "BLCA";
  select.onchange();
  hide.checked = true;
  hide.onchange();
  assert.strictEqual(first.attrs.opacity, "0");
  assert.strictEqual(first.attrs["pointer-events"], "none");
  assert.strictEqual(other.attrs.opacity, "1");
  hide.checked = false;
  hide.onchange();
  assert.strictEqual(first.attrs.opacity, "0.12");
}

async function testGeneRevisionAndConflict() {
  const {nodes, requests, reply, responses} = await interactive();
  const gene = {symbol:malicious, tpm:"12", rows:[], adc:"No ADC"};
  nodes.symbol.value = malicious;
  reply(5, [], gene);
  nodes.lookup.onsubmit({preventDefault() {}});
  await settle();
  const click = () => nodes.comparison.querySelector("button").onclick();
  reply(6, [malicious], {...gene, added:true});
  await click();
  assert.strictEqual(nodes.saved.textContent, malicious);
  assert.ok(nodes.comparison.textContent.includes(malicious + " · Curator-added"));
  for (const node of [nodes.saved, nodes.comparison]) assert.strictEqual(node.querySelectorAll("img").length, 0);
  assert.strictEqual(nodes.appendix.hidden, false);
  reply(7, [], gene);
  await click();
  assert.strictEqual(nodes.appendix.hidden, true);
  assert.ok(!nodes.comparison.textContent.includes("Curator-added"));
  responses.push({detail:"Preferences changed. Reload this page."});
  await click();
  assert.ok(nodes.comparison.textContent.includes("Reload this page"));
  assert.deepStrictEqual(requests.slice(2).map(r => [r.action, r.revision, r.gene]),
    [["add",5,malicious], ["remove",6,malicious], ["add",7,malicious]]);
}

async function testCustomLinksAndReset() {
  const {nodes, requests, reply} = await interactive();
  const inputs = nodes.weights.querySelectorAll("input");
  inputs[0].value = 0.6;
  inputs[1].value = 0.2;
  reply(6, ["ITGB1"]);
  nodes.weights.onsubmit({preventDefault() {}});
  await settle();
  const base = ANALYSIS.replace(/analysis$/, "");
  assert.strictEqual(requests[1].url, base + "ranking");
  assert.deepStrictEqual(requests[1].ranking, {...defaults, outlier:0.6, actionability:0.2});
  const results = nodes["rank-results"];
  assert.deepStrictEqual(results.querySelectorAll("a").map(link => link.href),
    [base + "report.pdf?custom=true", base + "report.pdf?custom=true&include_genes=true"]);
  assert.strictEqual(results.querySelectorAll("img").length, 0);
  reply(7, ["ITGB1"]);
  await nodes.weights.querySelectorAll("button")[1].onclick();
  assert.strictEqual(requests[2].revision, 6);
  assert.strictEqual(requests[2].ranking, null);
  assert.deepStrictEqual(inputs.map(input => input.valueAsNumber), Object.values(defaults));
  assert.strictEqual(results.children.length, 0);
  assert.ok(nodes["rank-status"].textContent.includes("Default ranking restored"));
}

(async () => {
  for (const test of [
    testRerunReloads, testRerunFailureIsExplainedAndCanBeRetried, testWaitingPagePollsUntilTheAnalysisEnds,
    testPollingStopsWhenRefused, testFinishedPagesDoNotPoll,
    testNumericAndTextSort, testCohortHighlightAndFilter, testGeneRevisionAndConflict, testCustomLinksAndReset,
  ]) {
    await test();
    console.log(`ok - ${test.name}`);
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
