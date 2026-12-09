"use strict";

// VICC GFO fusion oncogenicity UI: class badge, criteria table, C5/C7 detail,
// model_claim, warnings, and the fusion-evidence CSV gfo_* columns. Fixtures in
// fixtures/gfo_classifications.json are validated against the Pydantic model by
// tests/test_frontend_fusion_gfo_ui.py, so they carry only real schema fields.
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const { loadApp } = require("./openevidence_gate_harness");

const FIXTURES = JSON.parse(fs.readFileSync(path.join(__dirname, "fixtures", "gfo_classifications.json"), "utf8"));
const XSS = '<img src=x onerror="bad()">';
const NOTE = "Adjacency cutoff is provisional — the VICC panel has not defined 'adjacent'.";

const walk = (root) => [root, ...root.children.flatMap(walk)];
const hasClass = (node, name) => String(node.className).split(" ").includes(name);
const allText = (node) => node.textContent + " " + node.children.map(allText).join(" ");
const byClass = (root, name) => walk(root).filter((node) => hasClass(node, name));
const clone = (value) => JSON.parse(JSON.stringify(value));
const shape = (node) => ({
  tag: node.tagName, cls: node.className, text: node.textContent, children: node.children.map(shape),
});

function item(oncogenicity) {
  const base = {
    fusion: "ZNF708::RB1", tumor_type: "Retinoblastoma", literature_scope: "requested_tumor",
    pmids: ["11111111"], requested_tumor_pmids: ["11111111"], interpretation: "Exploratory.",
  };
  if (oncogenicity !== undefined) base.oncogenicity = clone(oncogenicity);
  return base;
}

function card(oncogenicity) {
  const sandbox = loadApp({ fetchImpl: async () => ({ ok: false }) });
  return { sandbox, card: sandbox.renderFusionEvidenceCard(item(oncogenicity)) };
}

function rows(root) {
  return byClass(root, "fusion-gfo-criterion").map((row) => ({
    name: allText(row.children[0]).replace(/\s+/g, " ").trim(),
    outcome: row.children[1].textContent,
    points: row.children[2].textContent,
    row,
  }));
}

function testScoredZnf708Rb1() {
  const { card: root } = card(FIXTURES.scored);
  const [badge] = byClass(root, "fusion-gfo-badge");
  assert.strictEqual(badge.textContent, "Likely oncogenic · 6 pts");
  assert.ok(hasClass(badge, "gfo-class-likely-oncogenic"));
  const [version] = byClass(root, "fusion-gfo-rubric");
  assert.ok(version.textContent.includes("vicc-gfo-draft-2026-12-04"));
  assert.ok(version.title.includes("vicc-gfo-draft-2026-12-04"));
  assert.ok(!allText(root).toLowerCase().includes("confidence"), "the GFO rubric defines no confidence");
  const table = rows(root);
  assert.deepStrictEqual(table.map((r) => r.name.slice(0, 3).trim()), ["C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8"]);
  assert.deepStrictEqual(table.map((r) => r.points), ["+1", "+1", "+1", "+1", "+1", "+1", "0", "0"]);
  assert.strictEqual(table[0].name, "C1 Genes previously described in fusions");
  assert.strictEqual(table[0].outcome, "partner multiple publications");
  // Reuses the "Score derivation" <details> pattern.
  const [details] = byClass(root, "clinical-actionability-breakdown");
  assert.strictEqual(details.tagName, "details");
  assert.ok(details.children[0].textContent.startsWith("Score derivation"));
  // Evidence with source type, PMIDs as PubMed links, CIViC IDs.
  const c1 = table[0].row;
  assert.ok(allText(c1).includes("peer-reviewed"));
  const links = walk(c1).filter((node) => node.tagName === "a");
  assert.deepStrictEqual(links.map((a) => a.textContent), ["11111111", "22222222"]);
  assert.strictEqual(links[0].href, "https://pubmed.ncbi.nlm.nih.gov/11111111/");
  assert.ok(allText(c1).includes("CIViC: civic:123"));
  assert.ok(allText(table[1].row).includes("case report"));
  assert.ok(allText(table[2].row).includes("database"));
  assert.ok(byClass(table[3].row, "preprint").length, "preprint source type uses the preprint badge");
  // C5: observed frame vs previously reported frames.
  const frame = allText(table[4].row);
  assert.ok(frame.includes("Observed frame: in-frame"));
  assert.ok(frame.includes("Compared against previously reported frame(s): RB1: in-frame"));
  // Warnings listed under the table.
  const [warnings] = byClass(root, "fusion-gfo-warnings");
  assert.ok(allText(warnings).includes("PubMed responses accepted as incomplete after retries."));
  const section = byClass(root, "fusion-gfo")[0];
  assert.ok(section.children.indexOf(warnings) > section.children.indexOf(details));
}

function testReadThroughProvisionalNote() {
  for (const [name, distance, decayed, strict] of [
    ["scored", "unavailable", null, null],
    ["readthrough_decay", "300,000 bp", "−2.83", "0"],
  ]) {
    const { card: root } = card(FIXTURES[name]);
    const c7 = rows(root)[6];
    const text = allText(c7.row);
    assert.ok(text.includes(NOTE), name);
    assert.strictEqual(byClass(c7.row, "fusion-gfo-provisional-note")[0].textContent, NOTE);
    assert.ok(text.includes(`Distance between genes: ${distance}`), name);
    assert.ok(text.includes("Adjacency cutoff used: 200,000 bp"), name);
    if (decayed) {
      assert.strictEqual(c7.points, "−2.83");
      assert.ok(text.includes(`Decayed points: ${decayed} · strict-rubric value: ${strict}`));
      assert.strictEqual(byClass(root, "fusion-gfo-badge")[0].textContent, "VUS · 3.17 pts");
      assert.ok(hasClass(byClass(root, "fusion-gfo-badge")[0], "gfo-class-vus"));
    }
  }
}

function testQualitativeOnly() {
  const { card: root } = card(FIXTURES.qualitative);
  const [badge] = byClass(root, "fusion-gfo-badge");
  assert.strictEqual(badge.textContent,
    "Qualitative assessment — no class (neither partner previously described in fusions)");
  const text = allText(root);
  assert.ok(text.includes(FIXTURES.qualitative.qualitative_assessment));
  for (const cls of ["Oncogenic", "Likely oncogenic", "VUS", "Likely benign", "Benign"]) {
    assert.ok(!byClass(root, `gfo-class-${cls.toLowerCase().replace(/ /g, "-")}`).length);
  }
  assert.ok(!/\d+ pts?\b/.test(text), "no total is shown");
  assert.ok(rows(root).every((r) => r.points === "—"), "points are not shown as scored");
}

function testUnscoredWithReason() {
  const { card: root } = card(FIXTURES.unscored);
  assert.strictEqual(byClass(root, "fusion-gfo-badge")[0].textContent, "Not scored");
  assert.strictEqual(byClass(root, "fusion-gfo-unscored-reason")[0].textContent,
    `Reason: ${FIXTURES.unscored.unscored_reason}`);
  assert.ok(!/\d+ pts?\b/.test(allText(root)));
  assert.ok(allText(byClass(root, "fusion-gfo-warnings")[0]).includes("Evidence gaps: Genes previously described in fusions"));
}

function testModelClaimNotScored() {
  const { card: root } = card(FIXTURES.model_claim);
  const c1 = rows(root)[0];
  assert.strictEqual(c1.outcome, "unknown");
  assert.strictEqual(c1.points, "0");
  const [claim] = byClass(c1.row, "fusion-gfo-model-claim");
  assert.ok(claim, "model claim is rendered in its de-emphasised box");
  assert.strictEqual(claim.children[0].textContent,
    "Model suggested: pair multiple publications (not scored — evidence lookup failed)");
  assert.ok(allText(claim).includes("Model thinks the pair is well described."));
  // Never looks like scored points: no points styling and no link pills inside the claim.
  assert.ok(!walk(claim).some((node) => hasClass(node, "fusion-gfo-points") || node.tagName === "a"));
  assert.ok(!allText(claim).includes("+2"));
  assert.strictEqual(byClass(root, "fusion-gfo-badge")[0].textContent, "VUS · 5 pts");
}

function testAbsentResultLeavesDomUnchanged() {
  const plain = shape(card(undefined).card);
  assert.deepStrictEqual(shape(card(null).card), plain);
  assert.ok(!walk(card(undefined).card).some((node) => String(node.className).includes("fusion-gfo")));
  // With a result, the only difference is the one added GFO section.
  const scored = card(FIXTURES.scored).card;
  const withoutGfo = { ...shape(scored), children: shape(scored).children.filter((c) => c.cls !== "fusion-gfo") };
  assert.deepStrictEqual(withoutGfo, plain);
  assert.strictEqual(scored.children.length, plain.children.length + 1);
}

function testXssRenderedInertly() {
  const { card: root } = card(FIXTURES.xss);
  const text = allText(root);
  assert.ok(text.includes(XSS), "the hostile string is shown as text");
  assert.ok(walk(root).every((node) => node.innerHTML === ""), "no innerHTML anywhere in the card");
  assert.ok(!walk(root).some((node) => node.tagName === "img"));
}

function parseCsv(text) {
  return text.split("\n").map((line) => line.split(/,(?=(?:[^"]*"[^"]*")*[^"]*$)/)
    .map((cell) => cell.replace(/^"|"$/g, "").replace(/""/g, '"')));
}

function testExportColumns() {
  const sandbox = loadApp({ fetchImpl: async () => ({ ok: false }) });
  const items = [item(FIXTURES.scored), item(undefined), item(FIXTURES.unscored), item(FIXTURES.qualitative),
    item(FIXTURES.readthrough_decay)];
  const [header, scored, absent, unscored, qualitative, decay] = parseCsv(sandbox.fusionEvidenceToCsv(items));
  const gfo = ["gfo_status", "gfo_class", "gfo_total_points", "gfo_rubric_version", "gfo_criteria", "gfo_warnings"];
  assert.deepStrictEqual(header.slice(-6), gfo);
  assert.deepStrictEqual(header.slice(0, 3), ["fusion", "input", "tumor_type"]);
  const col = (row, name) => row[header.indexOf(name)];
  assert.strictEqual(col(scored, "gfo_status"), "scored");
  assert.strictEqual(col(scored, "gfo_class"), "Likely oncogenic");
  assert.strictEqual(col(scored, "gfo_total_points"), "6");
  assert.strictEqual(col(scored, "gfo_rubric_version"), FIXTURES.scored.rubric_version);
  assert.strictEqual(col(scored, "gfo_criteria"), "C1:+1;C2:+1;C3:+1;C4:+1;C5:+1;C6:+1;C7:0;C8:0");
  assert.strictEqual(col(scored, "gfo_warnings"), "PubMed responses accepted as incomplete after retries.");
  assert.strictEqual(col(decay, "gfo_criteria"), "C1:+1;C2:+1;C3:+1;C4:+1;C5:+1;C6:+1;C7:-2.83;C8:0");
  assert.strictEqual(col(decay, "gfo_total_points"), "3.17");
  gfo.forEach((name) => assert.strictEqual(col(absent, name), "", `${name} is empty when absent`));
  assert.strictEqual(col(absent, "fusion"), "ZNF708::RB1");
  assert.strictEqual(col(unscored, "gfo_status"), "unscored");
  assert.strictEqual(col(unscored, "gfo_class"), "");
  assert.strictEqual(col(unscored, "gfo_total_points"), "");
  assert.ok(col(unscored, "gfo_warnings").startsWith("Not scored: Germline"));
  assert.strictEqual(col(qualitative, "gfo_status"), "qualitative");
  assert.strictEqual(col(qualitative, "gfo_class"), "");
  assert.strictEqual(col(qualitative, "gfo_criteria"), "");
  // The gene-level annotation CSV keeps its existing columns.
  assert.ok(!sandbox.annotationResultToCsv({ annotations: [] }).includes("gfo_"));
}

async function testCsvExportUsesFusionTab() {
  const sandbox = loadApp({ fetchImpl: async () => ({ ok: false }) });
  const downloads = [];
  sandbox.downloadBlob = (blob, name) => downloads.push(name);
  sandbox.Blob = class { constructor(parts) { this.text = parts.join(""); } };
  sandbox.state.currentResult = { annotations: [{ gene: "RB1" }], fusion_evidence: [item(FIXTURES.scored)] };
  sandbox.state.resultsViewMode = "fusion";
  await sandbox.exportCsv();
  sandbox.state.resultsViewMode = "results";
  await sandbox.exportCsv();
  assert.deepStrictEqual(downloads, ["fusion_evidence.csv", "annotation_results.csv"]);
}

function testCsvFormulaInjectionNeutralized() {
  const sandbox = loadApp({ fetchImpl: async () => ({ ok: false }) });
  const prefixes = ["=", "+", "-", "@", "\t", "\r"];
  const items = prefixes.map((prefix) => {
    const oncogenicity = clone(FIXTURES.scored);
    oncogenicity.warnings = [`${prefix}HYPERLINK("http://evil")`];
    return { ...item(oncogenicity), fusion: `${prefix}cmd|' /C calc'!A0`, interpretation: `${prefix}1+1` };
  });
  const negative = clone(FIXTURES.scored);
  negative.total_points = -4;
  negative.classification = "Likely benign";
  negative.criteria[6] = { ...negative.criteria[6], outcome: "yes", points: -4 };
  items.push({ ...item(negative), interpretation: "-4" });
  const csv = sandbox.fusionEvidenceToCsv(items);
  // Parse quoted cells directly: tabs/CRs inside quotes must survive.
  const newline = csv.indexOf("\n");
  const header = csv.slice(0, newline).split(",");
  const cells = [...csv.slice(newline + 1).matchAll(/"((?:[^"]|"")*)"/g)].map((m) => m[1].replace(/""/g, '"'));
  const width = header.length;
  const row = (i) => cells.slice(width * i, width * (i + 1));
  assert.strictEqual(cells.length, width * items.length);
  const col = (r, name) => r[header.indexOf(name)];
  prefixes.forEach((prefix, i) => {
    const r = row(i);
    assert.strictEqual(col(r, "fusion"), `'${prefix}cmd|' /C calc'!A0`, JSON.stringify(prefix));
    assert.strictEqual(col(r, "interpretation"), `'${prefix}1+1`);
    assert.strictEqual(col(r, "gfo_warnings"), `'${prefix}HYPERLINK("http://evil")`);
    r.forEach((cell) => assert.ok(!/^[=+\-@\t\r]/.test(cell) || /^[-+]?\d+(\.\d+)?$/.test(cell), cell));
  });
  // Leading whitespace must not hide a formula character.
  const whitespace = [" =1+1", " \t=1+1", "\n=1+1", "\r\n@SUM(A1)", "\u00a0\u2003+1", "  -cmd"];
  const guarded = sandbox.fusionEvidenceToCsv(whitespace.map((text) => ({ ...item(undefined), fusion: text })));
  const fusionCells = [...guarded.slice(guarded.indexOf("\n") + 1).matchAll(/"((?:[^"]|"")*)"/g)]
    .map((m) => m[1]).filter((_, i) => i % width === 0);
  assert.deepStrictEqual(fusionCells, whitespace.map((text) => `'${text}`));
  const plain = sandbox.fusionEvidenceToCsv([{ ...item(undefined), fusion: " ABC::DEF", interpretation: "-4" }]);
  assert.ok(plain.includes('" ABC::DEF"') && plain.includes('"-4"'), "ordinary text and plain numbers are untouched");
  const last = row(prefixes.length);
  assert.strictEqual(col(last, "gfo_total_points"), "-4", "a negative total stays numeric");
  assert.strictEqual(col(last, "interpretation"), "-4", "a plain numeric string is left alone");
  assert.strictEqual(col(last, "gfo_criteria"), "C1:+1;C2:+1;C3:+1;C4:+1;C5:+1;C6:+1;C7:-4;C8:0");
  assert.strictEqual(col(last, "gfo_class"), "Likely benign");
}

function testExportButtonForFusionOnlyResults() {
  const sandbox = loadApp({ fetchImpl: async () => ({ ok: false }) });
  const { elements, state } = sandbox;
  elements.exportFormat.value = "csv";
  const fusionOnly = {
    run_id: "fusion-only", annotations: [], genes_annotated: 0, fusions_processed: 1,
    fusion_evidence: [item(FIXTURES.scored)],
  };
  state.currentResult = fusionOnly;
  sandbox.renderAnnotationResult(fusionOnly);
  assert.strictEqual(state.resultsViewMode, "results");
  assert.strictEqual(elements.exportButton.disabled, true, "gene CSV still needs annotations");
  sandbox.switchResultsView("fusion");
  assert.strictEqual(elements.exportButton.disabled, false, "fusion-only CSV export is enabled on the Fusion tab");
  // Re-rendering (e.g. polling) on the Fusion tab keeps it enabled.
  sandbox.renderAnnotationResult(fusionOnly);
  assert.strictEqual(elements.exportButton.disabled, false);
  sandbox.switchResultsView("results");
  assert.strictEqual(elements.exportButton.disabled, true);
  sandbox.switchResultsView("fusion");
  assert.strictEqual(elements.exportButton.disabled, false);
  elements.exportFormat.value = "pdf";
  sandbox.updateExportState();
  assert.strictEqual(elements.exportButton.disabled, true, "PDF has nothing to print for fusion-only results");
  elements.exportFormat.value = "csv";
  sandbox.updateExportState({ annotationExportDisabled: true });
  assert.strictEqual(elements.exportButton.disabled, true, "a running job still locks export");
  // Tab switches during a run keep export locked.
  state.isRunning = true;
  sandbox.switchResultsView("results");
  sandbox.switchResultsView("fusion");
  assert.strictEqual(elements.exportButton.disabled, true);
  state.isRunning = false;
  sandbox.updateExportState();
  // With gene annotations, the Results tab keeps the gene CSV enabled.
  const withGenes = { ...fusionOnly, run_id: "with-genes", annotations: [{ gene: "RB1" }], genes_annotated: 1 };
  state.currentResult = withGenes;
  sandbox.switchResultsView("results");
  assert.strictEqual(elements.exportButton.disabled, false);
}

async function testExportButtonDownloadsFusionCsv() {
  const sandbox = loadApp({ fetchImpl: async () => ({ ok: false }) });
  const downloads = [];
  sandbox.downloadBlob = (blob, name) => downloads.push([name, blob.text]);
  sandbox.Blob = class { constructor(parts) { this.text = parts.join(""); } };
  const fusionOnly = { run_id: "fusion-only", annotations: [], fusion_evidence: [item(FIXTURES.scored)] };
  sandbox.state.currentResult = fusionOnly;
  sandbox.elements.exportFormat.value = "csv";
  sandbox.renderAnnotationResult(fusionOnly);
  sandbox.switchResultsView("fusion");
  assert.strictEqual(sandbox.elements.exportButton.disabled, false);
  await sandbox.exportSelectedFormat();
  assert.strictEqual(downloads.length, 1);
  assert.strictEqual(downloads[0][0], "fusion_evidence.csv");
  assert.ok(downloads[0][1].includes('"Likely oncogenic"'));
}

function testGfoPmidLinksValidated() {
  const oncogenicity = clone(FIXTURES.scored);
  oncogenicity.criteria[0].pmids = ["12345", "abc", "javascript:alert(1)"];
  oncogenicity.criteria[0].evidence_sources = [];
  const { card: root } = card(oncogenicity);
  const c1 = rows(root)[0].row;
  const links = walk(c1).filter((node) => node.tagName === "a");
  assert.deepStrictEqual(links.map((a) => [a.textContent, a.href]),
    [["12345", "https://pubmed.ncbi.nlm.nih.gov/12345/"]]);
  const invalid = byClass(c1, "fusion-gfo-invalid-pmid");
  assert.deepStrictEqual(invalid.map((node) => node.textContent),
    ["Invalid PMID: abc", "Invalid PMID: javascript:alert(1)"]);
  assert.ok(invalid.every((node) => node.tagName === "span" && !node.href && node.innerHTML === ""));
  assert.ok(!walk(root).some((node) => String(node.href || "").includes("javascript")));
}

function fusionOnlySandbox(fetchImpl) {
  const sandbox = loadApp({ fetchImpl });
  const fusionOnly = {
    run_id: "fusion-only", annotations: [], genes_annotated: 0, fusions_processed: 1,
    fusion_evidence: [item(FIXTURES.scored)],
  };
  sandbox.state.currentResult = fusionOnly;
  sandbox.state.resultsViewMode = "fusion";
  sandbox.elements.exportFormat.value = "csv";
  sandbox.renderAnnotationResult(fusionOnly);
  assert.strictEqual(sandbox.elements.exportButton.disabled, false, "precondition: export enabled");
  return sandbox;
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

async function testFormatChangeDuringPendingRerunKeepsExportLocked() {
  const sandbox = fusionOnlySandbox(() => new Promise(() => {})); // the rerun request never answers
  const { elements } = sandbox;
  sandbox.bindEvents(); // registers the real Export-format change handler
  const changeFormat = (value) => {
    elements.exportFormat.value = value;
    (elements.exportFormat._listeners.get("change") || []).forEach((handler) => handler({ type: "change" }));
  };
  changeFormat("pdf");
  assert.strictEqual(elements.exportButton.disabled, true);
  sandbox.rerunSavedRun("fusion-only");
  await flush();
  assert.strictEqual(sandbox.state.isRunning, true, "the rerun is pending");
  assert.strictEqual(elements.exportButton.disabled, true);
  changeFormat("csv");
  assert.strictEqual(elements.exportButton.disabled, true, "PDF->CSV during a pending rerun stays locked");
  changeFormat("json");
  assert.strictEqual(elements.exportButton.disabled, true);
  sandbox.switchResultsView("results");
  sandbox.switchResultsView("fusion");
  assert.strictEqual(elements.exportButton.disabled, true, "tab switches during a rerun stay locked");
  sandbox.setRunning(false);
  assert.strictEqual(elements.exportButton.disabled, false, "export unlocks once the run ends");
}

async function testFusionEvidencePollWhileRunningKeepsExportLocked() {
  const responses = [];
  const fetchImpl = () => new Promise((resolve) => responses.push(resolve));
  const sandbox = fusionOnlySandbox(fetchImpl);
  const { elements } = sandbox;
  let wake;
  sandbox.sleep = () => new Promise((resolve) => { wake = resolve; });
  const json = (body) => ({ ok: true, json: async () => body });
  const done = sandbox.startFusionEvidenceJob([{ fusion: "ZNF708::RB1" }], "fusion-only");
  await flush();
  assert.strictEqual(sandbox.state.fusionEvidenceStatus, "running");
  assert.strictEqual(elements.exportButton.disabled, true, "a starting fusion-evidence job locks export");
  responses.shift()(json({ status_url: "/v1/fusion-evidence/jobs/1" }));
  await flush();
  // Poll render while the job is still running, returning one row.
  responses.shift()(json({ status: "running", fusions_completed: 1, fusions_total: 2,
    fusion_evidence: [item(FIXTURES.scored)] }));
  await flush();
  assert.strictEqual(sandbox.state.currentResult.fusion_evidence.length, 1);
  assert.strictEqual(elements.exportButton.disabled, true, "a running poll render keeps export locked");
  sandbox.updateExportState();
  assert.strictEqual(elements.exportButton.disabled, true, "every caller sees the pending job");
  wake();
  await flush();
  responses.shift()(json({ status: "complete", fusion_evidence: [item(FIXTURES.scored)] }));
  await done;
  assert.strictEqual(sandbox.state.fusionEvidenceStatus, "complete");
  assert.strictEqual(elements.exportButton.disabled, false, "export unlocks when the job completes");
}

async function testStalledBackgroundJobsNeverLockGeneExports() {
  const POLLS = 120;
  let polls = 0;
  let stalled;
  const reachedStall = new Promise((resolve) => { stalled = resolve; });
  const json = (body) => Promise.resolve({ ok: true, json: async () => body });
  const fetchImpl = (url, options) => {
    if (options?.method === "POST") return json({ status_url: "/v1/fusion-evidence/jobs/1" });
    polls += 1;
    if (polls > POLLS) {
      stalled();
      return new Promise(() => {}); // then the status request never resolves
    }
    return json({ status: "running", fusions_completed: 0, fusions_total: 1,
      fusion_evidence: [item(FIXTURES.scored)] });
  };
  const sandbox = loadApp({ fetchImpl });
  const { elements, state } = sandbox;
  sandbox.sleep = () => Promise.resolve();
  sandbox.bindEvents();
  const changeFormat = (value) => {
    elements.exportFormat.value = value;
    (elements.exportFormat._listeners.get("change") || []).forEach((handler) => handler({ type: "change" }));
  };
  const result = { run_id: "with-genes", annotations: [{ gene: "RB1" }], genes_annotated: 1, fusion_evidence: [] };
  state.currentResult = result;
  state.canModifyRun = true;
  sandbox.renderAnnotationResult(result);
  assert.strictEqual(state.resultsViewMode, "results");
  sandbox.startFusionEvidenceJob([{ fusion: "ZNF708::RB1" }], "with-genes");
  await reachedStall;
  assert.ok(polls > 100, `polled ${polls} times`);
  assert.strictEqual(state.fusionEvidenceStatus, "running", "the fusion-evidence job is stalled");
  for (const format of ["csv", "json", "pdf"]) {
    changeFormat(format);
    assert.strictEqual(elements.exportButton.disabled, false, `gene ${format} stays enabled on the Results tab`);
  }
  // Only the fusion-evidence CSV/JSON export on the Fusion tab is locked.
  sandbox.switchResultsView("fusion");
  for (const [format, disabled] of [["csv", true], ["json", true], ["pdf", false]]) {
    changeFormat(format);
    assert.strictEqual(elements.exportButton.disabled, disabled, `fusion tab ${format}`);
  }
  sandbox.switchResultsView("results");
  changeFormat("csv");
  assert.strictEqual(elements.exportButton.disabled, false);
  // A running annotation retry locks no export either.
  state.annotationRetryStatus = "running";
  sandbox.updateExportState();
  assert.strictEqual(elements.exportButton.disabled, false, "annotation retry does not lock the gene export");
}

async function testLockFollowsTheFileActuallyWritten() {
  const responses = [];
  const sandbox = loadApp({ fetchImpl: () => new Promise((resolve) => responses.push(resolve)) });
  const { elements, state } = sandbox;
  let wake;
  sandbox.sleep = () => new Promise((resolve) => { wake = resolve; });
  const downloads = [];
  sandbox.downloadBlob = (blob, name) => downloads.push(name);
  sandbox.Blob = class { constructor(parts) { this.text = parts.join(""); } };
  sandbox.bindEvents();
  const changeFormat = (value) => {
    elements.exportFormat.value = value;
    (elements.exportFormat._listeners.get("change") || []).forEach((handler) => handler({ type: "change" }));
  };
  const json = (body) => ({ ok: true, json: async () => body });
  const result = { run_id: "genes", annotations: [{ gene: "RB1" }], genes_annotated: 1, fusion_evidence: [] };
  state.currentResult = result;
  sandbox.renderAnnotationResult(result);
  sandbox.startFusionEvidenceJob([{ fusion: "ZNF708::RB1" }], "genes");
  await flush();
  assert.strictEqual(state.fusionEvidenceStatus, "running", "the fusion job is pending");
  sandbox.switchResultsView("fusion");
  assert.strictEqual(state.resultsViewMode, "fusion");
  assert.strictEqual(state.currentResult.fusion_evidence.length, 0);
  // Zero fusion rows: CSV on the Fusion tab writes the gene CSV, which no background job locks.
  changeFormat("csv");
  assert.strictEqual(sandbox.exportTarget("csv"), "gene-csv");
  assert.strictEqual(elements.exportButton.disabled, false);
  await sandbox.exportSelectedFormat();
  assert.deepStrictEqual(downloads, ["annotation_results.csv"]);
  changeFormat("json");
  assert.strictEqual(sandbox.exportTarget("json"), "gene-json");
  assert.strictEqual(elements.exportButton.disabled, false);
  // A fusion row arrives while the job is still running: CSV/JSON now write
  // partial fusion data, so both lock, and the handler writes nothing.
  responses.shift()(json({ status_url: "/v1/fusion-evidence/jobs/1" }));
  await flush();
  responses.shift()(json({ status: "running", fusions_completed: 1, fusions_total: 2,
    fusion_evidence: [item(FIXTURES.scored)] }));
  await flush();
  assert.strictEqual(state.currentResult.fusion_evidence.length, 1);
  assert.strictEqual(sandbox.exportTarget("json"), "fusion-json");
  assert.strictEqual(elements.exportButton.disabled, true, "fusion JSON locked while running");
  changeFormat("csv");
  assert.strictEqual(sandbox.exportTarget("csv"), "fusion-csv");
  assert.strictEqual(elements.exportButton.disabled, true, "fusion CSV locked while running");
  await sandbox.exportSelectedFormat();
  assert.deepStrictEqual(downloads, ["annotation_results.csv"], "a locked target is never written");
  changeFormat("pdf");
  assert.strictEqual(elements.exportButton.disabled, false, "the gene PDF stays available");
  // Completion unlocks the fusion export.
  wake();
  await flush();
  responses.shift()(json({ status: "complete", fusion_evidence: [item(FIXTURES.scored)] }));
  await flush();
  await flush();
  changeFormat("csv");
  assert.strictEqual(elements.exportButton.disabled, false);
  await sandbox.exportSelectedFormat();
  assert.deepStrictEqual(downloads, ["annotation_results.csv", "fusion_evidence.csv"]);
}

const tests = [testScoredZnf708Rb1, testReadThroughProvisionalNote, testQualitativeOnly, testUnscoredWithReason,
  testModelClaimNotScored, testAbsentResultLeavesDomUnchanged, testXssRenderedInertly, testExportColumns,
  testCsvExportUsesFusionTab, testCsvFormulaInjectionNeutralized, testExportButtonForFusionOnlyResults,
  testExportButtonDownloadsFusionCsv, testGfoPmidLinksValidated, testFormatChangeDuringPendingRerunKeepsExportLocked,
  testFusionEvidencePollWhileRunningKeepsExportLocked, testStalledBackgroundJobsNeverLockGeneExports,
  testLockFollowsTheFileActuallyWritten];
(async () => {
  for (const test of tests) {
    await test();
    console.log(`PASS ${test.name}`);
  }
  console.log(`${tests.length} GFO frontend test functions passed`);
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
