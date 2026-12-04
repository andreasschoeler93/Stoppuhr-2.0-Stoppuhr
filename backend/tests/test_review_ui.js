const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

function element() {
  const classes = new Set();
  return {
    children: [],
    classList: {
      toggle(name, force) {
        const enabled = force === undefined ? !classes.has(name) : force;
        if (enabled) classes.add(name); else classes.delete(name);
        return enabled;
      },
      contains(name) { return classes.has(name); },
    },
    style: {},
    value: "",
    handlers: {},
    append(...children) { this.children.push(...children); },
    replaceChildren() { this.children = []; },
    addEventListener(name, handler) { this.handlers[name] = handler; },
    get selectedOptions() { return this.children.filter(option => option.value === this.value); },
  };
}

function setup() {
  const elements = {
    unresolvedLaneAlerts: element(), unresolvedFinishAlerts: element(), deferredPressNotice: element(),
    pressReviewBadge: element(), pressReviewSummary: element(),
    parkedPressSection: element(), parkedPressSummary: element(), parkedPresses: element(),
  };
  const document = {
    createElement: element,
    getElementById: id => elements[id] || { addEventListener() {} },
    addEventListener() {},
  };
  const context = vm.createContext({
    document, confirm: () => true, prompt: () => "", alert() {}, localStorage: { getItem: () => null },
  });
  const source = fs.readFileSync(path.join(__dirname, "..", "static", "app.js"), "utf8");
  vm.runInContext(source, context);
  vm.runInContext(
    "apiPost = async (path, body) => { globalThis.posted = { path, body }; }; loadRunStatus = async () => {};",
    context
  );
  return { elements, context };
}

test("review page shows counts while critical warnings remain outside", () => {
  const { elements, context } = setup();
  vm.runInContext("renderPressReviewOverview(0, 0, 0)", context);
  assert.equal(elements.pressReviewBadge.classList.contains("d-none"), true);
  assert.match(elements.pressReviewSummary.textContent, /Keine vorgemerkten/);
  vm.runInContext("renderPressReviewOverview(5, 2, 1)", context);
  assert.equal(elements.pressReviewBadge.classList.contains("d-none"), false);
  assert.equal(elements.pressReviewBadge.textContent, "8");
  assert.equal(elements.pressReviewSummary.textContent, "Tastendrücke prüfen: 5 vorgemerkt, 3 ungeklärt");
  vm.runInContext("renderPressReviewOverview(0, 0, 0)", context);
  assert.equal(elements.pressReviewBadge.classList.contains("d-none"), true);

  const html = fs.readFileSync(path.join(__dirname, "..", "templates", "index.html"), "utf8");
  const overview = html.slice(html.indexOf('id="pressReview"'), html.indexOf("<!-- TAB: Stoppuhr -->"));
  assert.match(html, /id="press-review-tab"[^>]*data-bs-target="#pressReview"/);
  for (const id of ["unresolvedLaneAlerts", "unresolvedFinishAlerts", "deferredPressNotice"]) {
    assert.match(overview, new RegExp(`id="${id}"`));
  }
  for (const id of ["deferredBufferAlert", "replayPendingAlert", "rejectedTasterAlert"]) {
    assert.doesNotMatch(overview, new RegExp(`id="${id}"`));
    assert.match(html, new RegExp(`id="${id}"`));
  }
});

test("deferred presses show context and require explicit transfer to review", async () => {
  const { elements, context } = setup();
  context.testPresses = [{ item: { mac: "L1", ts: 15000, recv: 16000, lane: "1" },
    start_context: { before: [{ run_key: "5", ts: 10000 }], after: [] } }];
  vm.runInContext('renderDeferredPresses(testPresses, null, "revision")', context);
  const row = elements.deferredPressNotice.children[1];
  assert.match(row.children[0].textContent, /Bahn 1/);
  assert.match(row.children[0].textContent, /Vorheriger Start: Lauf 5/);
  await row.children[1].handlers.click();
  assert.equal(context.posted.path, "/api/deferred/review");
  assert.equal(context.posted.body.index, 0);
  assert.equal(context.posted.body.revision, "revision");
  vm.runInContext('renderDeferredPresses(testPresses, "5", "revision")', context);
  assert.equal(elements.deferredPressNotice.children[1].children[1].disabled, true);
});

test("manual lane choices show durations and survive unchanged polling", async () => {
  const { elements, context } = setup();
  context.testPresses = [{
    id: "p", mac: "L1", ts: 15000, reason: "role_changed", original_lane: "1",
    candidates: [{ run_key: "5", time_ms: 5000, lanes: ["1"] }],
  }];
  vm.runInContext("renderUnresolvedLanes(testPresses)", context);
  const row = elements.unresolvedLaneAlerts.children[2];
  const select = row.children[1];
  assert.equal(select.children[1].textContent, "Lauf 5, Bahn 1: 5.00 s");
  select.value = select.children[1].value;
  row.children[2].value = "Startliste geprüft";
  vm.runInContext("renderUnresolvedLanes(testPresses)", context);
  assert.equal(elements.unresolvedLaneAlerts.children[2].children[1].value, select.value);
  assert.equal(elements.unresolvedLaneAlerts.children[2].children[2].value, "Startliste geprüft");
  await row.children[3].handlers.click();
  assert.equal(context.posted.path, "/api/lane-review/resolve");
  assert.equal(context.posted.body.action, "assign");
  assert.equal(context.posted.body.run_key, "5");
  assert.equal(context.posted.body.lane, "1");
});

test("unvalued lane decision allows an empty reason", async () => {
  const { elements, context } = setup();
  context.testPresses = [{ id: "p", mac: "L1", ts: 15000, reason: "role_changed", candidates: [] }];
  vm.runInContext("renderUnresolvedLanes(testPresses)", context);
  const row = elements.unresolvedLaneAlerts.children[2];
  await row.children[4].handlers.click();
  assert.equal(context.posted.body.action, "park");
  assert.equal(context.posted.body.note, "");
  row.children[2].value = "Kampfrichterprotokoll";
  await row.children[4].handlers.click();
  assert.equal(context.posted.body.action, "park");
  assert.equal(context.posted.body.run_key, null);
});

test("finish can be parked without a reason", async () => {
  const { elements, context } = setup();
  context.testPresses = [{ id: "p", mac: "FIN", ts: 15000, candidates: [] }];
  vm.runInContext("renderUnresolvedFinish(testPresses)", context);
  await elements.unresolvedFinishAlerts.children[2].children[5].handlers.click();
  assert.equal(context.posted.body.action, "park");
  assert.equal(context.posted.body.note, "");
  const row = elements.unresolvedFinishAlerts.children[2];
  row.children[2].value = "Noch prüfen";
  context.testPresses[0].ts = 16000;
  vm.runInContext("renderUnresolvedFinish(testPresses)", context);
  assert.equal(elements.unresolvedFinishAlerts.children[2].children[2].value, "Noch prüfen");
});

test("parked presses stay accessible without adding to the open count", async () => {
  const { elements, context } = setup();
  context.lanes = [{ id: "l", mac: "L1", ts: 15000, original_lane: "1", note: "", park_token: "lane" }];
  context.finishes = [{ id: "f", mac: "FIN", ts: 18000, note: "Prüfen", park_token: "finish" }];
  vm.runInContext("renderParkedPresses(lanes, finishes); renderPressReviewOverview(0, 0, 0)", context);
  assert.equal(elements.parkedPressSection.classList.contains("d-none"), false);
  assert.equal(elements.parkedPressSummary.textContent, "Unbewertet dokumentiert (2)");
  assert.equal(elements.pressReviewBadge.classList.contains("d-none"), true);
  assert.match(elements.parkedPresses.children[0].children[0].textContent, /Bahn 1.*Begründung: keine/);
  assert.match(elements.parkedPresses.children[1].children[0].textContent, /Zieleinlauf.*Prüfen/);
  await elements.parkedPresses.children[1].children[1].handlers.click();
  assert.equal(context.posted.path, "/api/press-review/reopen");
  assert.equal(context.posted.body.kind, "finish");
  assert.equal(context.posted.body.park_token, "finish");
});

test("review explains lane and surrounding starts without claiming a run", () => {
  const { elements, context } = setup();
  context.testPresses = [{
    id: "p", mac: "L1", ts: 15000, reason: "before_current_start", original_lane: "1",
    review_run_key: "6/2",
    start_context: { before: [{ run_key: "5", ts: 10000 }], after: [{ run_key: "6/2", ts: 40000 }] },
    candidates: [{ run_key: "5", time_ms: 5000, lanes: ["1"] }],
  }];
  vm.runInContext("renderUnresolvedLanes(testPresses)", context);
  let row = elements.unresolvedLaneAlerts.children[2];
  assert.match(row.children[0].textContent, /bisherige Zuordnung: Bahn 1/);
  assert.match(row.children[0].textContent, /Bei der Prüfung aktuell: Lauf 6\/2/);
  assert.match(row.children[0].textContent, /Vorheriger Start: Lauf 5 um .* 5\.00 s vor dem Druck/);
  assert.match(row.children[0].textContent, /Nächster Start: Lauf 6\/2 um .* 25\.00 s nach dem Druck/);
  assert.match(row.children[0].textContent, /nur Orientierung/);
  row.children[1].value = row.children[1].children[1].value;
  row.children[2].value = "Prüfung läuft";
  context.testPresses[0].start_context.after = [{ run_key: "7", ts: 50000 }];
  vm.runInContext("renderUnresolvedLanes(testPresses)", context);
  row = elements.unresolvedLaneAlerts.children[2];
  assert.equal(row.children[1].value, row.children[1].children[1].value);
  assert.equal(row.children[2].value, "Prüfung läuft");
});

test("older reviews and missing starts are clearly marked unknown", () => {
  const { elements, context } = setup();
  context.testPresses = [{ id: "p", mac: "L1", ts: 15000, reason: "role_changed",
    start_context: { before: [], after: [] }, candidates: [] }];
  vm.runInContext("renderUnresolvedLanes(testPresses)", context);
  const text = elements.unresolvedLaneAlerts.children[2].children[0].textContent;
  assert.match(text, /bisherige Zuordnung: unbekannt/);
  assert.match(text, /für diesen älteren Fall nicht gespeichert/);
  assert.match(text, /Keine aufgezeichneten Startzeiten/);
});

test("finish duplicate is available only for identical recorded events", async () => {
  const { elements, context } = setup();
  context.testPresses = [{
    id: "p", mac: "FIN", ts: 15000,
    candidates: [{ run_key: "5", time_ms: 5000, duplicate: true },
                 { run_key: "6", time_ms: 3000, duplicate: false }],
  }];
  vm.runInContext("renderUnresolvedFinish(testPresses)", context);
  const row = elements.unresolvedFinishAlerts.children[2];
  const select = row.children[1];
  const duplicate = row.children[4];
  assert.equal(duplicate.disabled, true);
  select.value = "5";
  select.handlers.change();
  assert.equal(duplicate.disabled, false);
  await duplicate.handlers.click();
  assert.equal(context.posted.body.action, "duplicate");
  select.value = "6";
  select.handlers.change();
  assert.equal(duplicate.disabled, true);
});
