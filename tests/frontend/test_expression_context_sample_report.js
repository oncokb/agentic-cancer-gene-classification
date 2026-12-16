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

(async () => {
  for (const test of [
    testRerunReloads, testRerunFailureIsExplainedAndCanBeRetried, testWaitingPagePollsUntilTheAnalysisEnds,
    testPollingStopsWhenRefused, testFinishedPagesDoNotPoll,
  ]) {
    await test();
    console.log(`ok - ${test.name}`);
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
