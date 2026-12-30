const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function fixture() {
  const prefs = { enabled: true, recentLimit: 10, minFreeBytes: String(3 * 1024 ** 3) };
  const items = new Map();
  const downloaded = [], errors = [];
  let free = 5 * 1024 ** 3, active = 0, peak = 0;
  const Zotero = {
    Prefs: { get: name => prefs[name.split(".").at(-1)] },
    Libraries: { userLibraryID: 1 }, DataDirectory: { dir: "/fixture" },
    Items: { getAsync: async ids => Array.isArray(ids) ? ids.map(id => items.get(id)) : items.get(ids) },
    DB: { columnQueryAsync: async (query, params) => { assert.equal(params[3], 10); return [...items.keys()].slice(0, params[3]); } },
    Sync: { Runner: { downloadFile: async item => {
      active++; peak = Math.max(peak, active);
      await new Promise(resolve => setTimeout(resolve, 1));
      downloaded.push(item.id); item.local = true; active--;
    } } },
    logError: error => errors.push(error.message)
  };
  const scope = { Zotero, Components: { classes: { "@mozilla.org/file/local;1": {
    createInstance: () => ({ initWithPath() {}, get diskSpaceAvailable() { return free; } })
  } }, interfaces: { nsIFile: {} } } };
  vm.runInNewContext(fs.readFileSync(__dirname + "/plugin/prefetch.js", "utf8"), scope);
  function item(id, extra = {}) {
    const value = { id, libraryID: 1, attachmentContentType: "application/pdf", deleted: false,
      isAttachment: () => true, getTags: () => [{tag: "paper-auto:fixture"}],
      local: false, async fileExists() { return this.local; }, ...extra };
    items.set(id, value); return value;
  }
  return { prefetch: new scope.TranslationPrefetch(), item, prefs, downloaded, errors, Zotero,
    setFree: value => { free = value; }, peak: () => peak };
}

test("only missing personal translations download, serially and deduplicated", async () => {
  const f = fixture();
  const a = f.item(1), b = f.item(2);
  const original = f.item(3, {getTags: () => []});
  const local = f.item(4, {local: true});
  const deleted = f.item(5, {deleted: true});
  const group = f.item(6, {libraryID: 2});
  const running = f.prefetch.enqueue([a, original, local, deleted, group]);
  f.prefetch.enqueue([a, b]);
  await running;
  assert.deepEqual(f.downloaded, [1, 2]);
  assert.equal(f.peak(), 1);
});

test("low disk stops before downloading and reports a visible error", async () => {
  const f = fixture(); f.setFree(2 * 1024 ** 3);
  await f.prefetch.enqueue([f.item(1)]);
  assert.equal(f.downloaded.length, 0);
  assert.match(f.prefetch.error, /磁盘/);
  assert.equal(f.errors.length, 1);
});

test("download failures are reported once without replay", async () => {
  const f = fixture(); let calls = 0;
  f.Zotero.Sync.Runner.downloadFile = async () => { calls++; throw new Error("download failed"); };
  await f.prefetch.enqueue([f.item(1), f.item(2)]);
  assert.equal(calls, 1);
  assert.equal(f.prefetch.pending.size, 0);
  assert.equal(f.prefetch.error, "download failed");
});

test("startup uses the explicit recent limit and disabled mode downloads nothing", async () => {
  const f = fixture(); f.item(1);
  await f.prefetch.recent();
  assert.deepEqual(f.downloaded, [1]);
  f.prefs.enabled = false;
  await f.prefetch.enqueue([f.item(2)]);
  assert.deepEqual(f.downloaded, [1]);
});

test("missing enabled preference downloads nothing", async () => {
  const f = fixture(); delete f.prefs.enabled; f.item(1);
  await f.prefetch.enqueue([f.item(2)]);
  assert.deepEqual(f.downloaded, []);
  assert.equal(f.errors.length, 0);
});

test("missing enabled-mode budget is rejected, not replaced silently", async () => {
  const f = fixture(); delete f.prefs.minFreeBytes;
  await f.prefetch.enqueue([f.item(1)]);
  assert.equal(f.downloaded.length, 0);
  assert.match(f.prefetch.error, /minFreeBytes/);
});

test("a truncated signed 32-bit budget stops before downloading", async () => {
  const f = fixture(); f.prefs.minFreeBytes = -1073741824;
  await f.prefetch.enqueue([f.item(1)]);
  assert.equal(f.downloaded.length, 0);
  assert.match(f.prefetch.error, /minFreeBytes/);
});

test("shutdown while checking the local file does not start a download", async () => {
  const f = fixture();
  let beginCheck;
  let finishCheck;
  const checking = new Promise(resolve => { beginCheck = resolve; });
  const fileExists = new Promise(resolve => { finishCheck = resolve; });
  const item = f.item(1, { fileExists: () => { beginCheck(); return fileExists; } });

  const running = f.prefetch.enqueue([item]);
  await checking;
  f.prefetch.stop();
  finishCheck(false);

  await running;
  assert.deepEqual(f.downloaded, []);
  assert.deepEqual(f.errors, []);
});

function element(tag = "") {
  return {
    tag, id: "", label: "", value: "", type: "", placeholder: "", disabled: false, children: [], attributes: {}, handlers: {},
    textContent: "",
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    setAttribute(name, value) { this.attributes[name] = value; if (name === "label") this.label = value; },
    addEventListener(name, handler) { this.handlers[name] = handler; },
    querySelector(selector) { return this.id === selector.slice(1) ? this : this.children.map(child => child.querySelector?.(selector)).find(Boolean) || null; },
    remove() {},
    click() { return this.onclick?.({preventDefault() {}}); }
  };
}

function queueScope() {
  const scope = { URL, Zotero: { DataDirectory: { dir: "/tmp" }, launchFile: async () => {} }, Services: { prompt: {} }, Components: {} };
  vm.runInNewContext(fs.readFileSync(__dirname + "/plugin/queue.js", "utf8"), scope);
  return scope;
}

test("V5 menus preserve the Tools menu and submit explicit request shapes", async () => {
  const calls = [], alerts = [];
  const prefs = { "extensions.zotero.paper-auto.url": "https://translation.example.ts.net", "extensions.zotero.paper-auto.outbox": "[]" };
  const tools = element("menupopup"), itemMenu = element("menupopup");
  const document = {
    createXULElement: tag => element(tag),
    getElementById: id => id === "menu_ToolsPopup" ? tools : id === "zotero-itemmenu" ? itemMenu : null
  };
  const selected = [{ key: "ABCDEFGH", isRegularItem: () => false, isAttachment: () => true, libraryID: 1, attachmentContentType: "application/pdf", deleted: false,
    attachmentFilename: "paper.pdf", getTags: () => [] }];
  const win = { document, openDialog() {}, ZoteroPane: { getSelectedItems: () => selected } };
  const Zotero = {
    initializationPromise: Promise.resolve(), uiReadyPromise: Promise.resolve(), Libraries: { userLibraryID: 1 },
    Prefs: { get: (name, global) => { if (!global) throw new Error("unexpected branch pref"); return prefs[name]; }, set: (name, value) => { prefs[name] = value; } },
    HTTP: { request: async (method, url, options) => { calls.push({ method, path: new URL(url).pathname, body: options.body && JSON.parse(options.body) }); return { response: { state: "queued", job_id: "a".repeat(64) } }; } },
    Notifier: { registerObserver: () => ({}), unregisterObserver() {} },
    getMainWindows: () => [win], getMainWindow: () => win, Items: { getAsync: async () => selected },
    logError() {}, prefetch: { recent: async () => {}, stop() {}, error: "" }
  };
  const Services = {
    io: { newURI: value => value }, prefs: { prefHasUserValue: () => true, savePrefFile() {} },
    scriptloader: { loadSubScript(path, scope) {
      if (path.endsWith("prefetch.js")) scope.TranslationPrefetch = class { recent() {} stop() {} error = ""; };
      else vm.runInNewContext(fs.readFileSync(__dirname + "/plugin/queue.js", "utf8"), scope);
    } },
    logins: { searchLoginsAsync: async () => [{ password: "fixture-token" }], removeLogin() {}, addLoginAsync() {} },
    prompt: { alert: (...args) => alerts.push(args), confirm: () => true, prompt() {}, promptPassword() {} },
    wm: { getEnumerator: () => [] }
  };
  const scope = { URL, Zotero, Services, Components: { classes: {
    "@mozilla.org/addons/addon-manager-startup;1": { getService: () => ({ registerChrome: () => ({ destruct() {} }) }) },
    "@mozilla.org/login-manager/loginInfo;1": { createInstance: () => ({ init() {} }) }
  }, interfaces: {} }, ChromeUtils: { importESModule: () => ({ setInterval: () => 1, clearInterval() {} }) }, APP_SHUTDOWN: 5 };
  vm.runInNewContext(fs.readFileSync(__dirname + "/plugin/bootstrap.js", "utf8"), scope);
  await scope.startup({ rootURI: "chrome://paper-auto/content/" });
  const expected = [
    ["paper-auto-context-translate", "/enqueue", { keys: ["ABCDEFGH"] }],
    ["paper-auto-context-dual", "/api/v1/jobs", { source_key: "ABCDEFGH", mode: "translate", engine: "auto", model_policy: "quality", force: false, outputs: ["mono", "dual"] }],
    ["paper-auto-context-relayout", "/api/v1/jobs", { source_key: "ABCDEFGH", mode: "redo-layout", engine: "auto", model_policy: "quality", force: false }],
    ["paper-auto-context-retranslate", "/api/v1/jobs", { source_key: "ABCDEFGH", mode: "redo-translation", engine: "auto", model_policy: "primary", force: false }]
  ];
  for (const [id, path, body] of expected) {
    const nodes = [];
    const visit = node => { nodes.push(node); for (const child of node.children || []) visit(child); };
    visit(itemMenu);
    const item = nodes.find(node => node.id === id);
    assert.ok(item, id);
    item.handlers.command();
    await new Promise(resolve => setImmediate(resolve));
    if (!calls.length) throw new Error(alerts.at(-1)?.[2] || Zotero.Prefs.get("extensions.zotero.paper-auto.lastError", true) || "no call");
    const call = calls.at(-1);
    assert.equal(call.method, "POST");
    assert.equal(call.path, path);
    const { idempotency_key, ...actual } = call.body;
    if (path === "/api/v1/jobs") {
      assert.equal(typeof idempotency_key, "string");
      assert.ok(idempotency_key.length > 0 && idempotency_key.length <= 200);
    } else {
      assert.equal(idempotency_key, undefined);
    }
    assert.deepEqual(JSON.parse(JSON.stringify(actual)), body);
  }
  const nodes = [];
  const visit = node => { nodes.push(node); for (const child of node.children || []) visit(child); };
  visit(tools);
  for (const label of ["翻译论文", "生成左右双语 PDF", "使用最新引擎重新排版", "使用更强模型重新翻译", "查看翻译质量报告", "查看任务队列", "论文翻译设置", "将当前分类加入队列"]) {
    assert.ok(nodes.some(node => node.label === label), label);
  }
  const answers = [false, true];
  Services.prompt.confirm = () => answers.shift();
  await scope.PaperAuto.settings(selected);
  const preview = calls.at(-1);
  assert.equal(preview.path, "/api/v1/jobs");
  assert.equal(preview.body.source_key, "ABCDEFGH");
  assert.equal(preview.body.mode, "preview");
  assert.equal(preview.body.model_policy, "preview");
  assert.equal(typeof preview.body.idempotency_key, "string");
  scope.shutdown({}, 1);
});

test("V5 requests generate unique nonempty idempotency keys", () => {
  const scope = queueScope();
  const client = new scope.PaperAutoV5({ call: async () => ({}) }, { prompt: {} });
  const first = client.requestBody("translate", "ABCDEFGH");
  const second = client.requestBody("translate", "ABCDEFGH");
  assert.equal(typeof first.idempotency_key, "string");
  assert.ok(first.idempotency_key.length > 0 && first.idempotency_key.length <= 200);
  assert.notEqual(first.idempotency_key, second.idempotency_key);
  assert.equal(client.requestBody("redo-layout", "ABCDEFGH", { idempotencyKey: "stable-key" }).idempotency_key, "stable-key");
});

test("V5 approval binds the displayed report SHA and requires a reviewer", async () => {
  const scope = queueScope();
  const calls = [];
  const api = { call: async (...args) => { calls.push(args); return { state: "translated" }; } };
  const client = new scope.PaperAutoV5(api, { prompt: () => false });
  const job = { id: "a".repeat(64), qa: { status: "manual_review", report_sha256: "b".repeat(64) } };
  await client.approval(job, "approve", "  Reviewer One  ");
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [["/api/v1/jobs/" + job.id + "/qa/approve", {
    report_sha256: job.qa.report_sha256, reviewed_by: "Reviewer One", decision: "approve", notes: ""
  }]]);
  calls.length = 0;
  await assert.rejects(client.approval(job, "reject", "  "), /复核者/);
  assert.equal(calls.length, 0);
  await assert.rejects(client.approval({ ...job, qa: {} }, "approve", "Reviewer"), /SHA/);
  await assert.rejects(client.approval(job, "accept", "Reviewer"), /决定/);
  await client.approval(job, "reject", "Reviewer");
  assert.equal(calls[0][1].decision, "reject");
});

test("V5 request validation and output subset are explicit", async () => {
  const scope = queueScope();
  const calls = [];
  const client = new scope.PaperAutoV5({ call: async (...args) => { calls.push(args); } }, { prompt: {} });
  await client.create("preview", "ABCDEFGH", { outputs: ["dual"], idempotencyKey: "request-1" });
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0])), ["/api/v1/jobs", {
    source_key: "ABCDEFGH", mode: "preview", engine: "auto", model_policy: "quality", force: false,
    idempotency_key: "request-1", outputs: ["dual"]
  }]);
  for (const outputs of [[], ["mono", "mono"], ["other"], "dual"]) {
    await assert.rejects(client.create("translate", "ABCDEFGH", { outputs }), /输出/);
  }
  assert.equal(calls.length, 1);
});

test("queue prefers full job evidence and renders model arrays", () => {
  const scope = queueScope();
  const document = { createElementNS: () => element(), createTextNode: value => ({ textContent: value }) };
  const queue = new scope.PaperAutoQueue({}, document, {}, { prompt: {} });
  const id = "a".repeat(64);
  const full = { id, ocr: { requested_layout_model: "PaddleOCR-VL-1.8", evidence: "requested_only" },
    preview: true, requested_models: ["Index-Translate-35B-A3B", "Index-Translate-35B-A3B"],
    actual_models: ["Index-Translate-9B"] };
  queue.jobs.set(id, full);
  const reduced = { job_id: id, stage: "qa", source: "ABCDEFGH" };
  assert.equal(queue.jobFor(reduced), full);
  assert.equal(queue.modelText(full), "Index-Translate-35B-A3B / Index-Translate-9B");
  const row = queue.renderJob({ ...full, title: "Preview", state: "translated",
    qa: { status: "manual_review", report_sha256: "c".repeat(64) } });
  assert.match(row.children[5].textContent, /PaddleOCR-VL-1.8/);
  assert.equal(row.children[9].children.filter(child => child.tag === "input").length, 0);
  assert.equal(row.children[9].children.filter(child => child.tag === "button").length, 0);
});

test("queue omits artifact links before a job exists", () => {
  const scope = queueScope();
  const document = { createElementNS: () => element(), createTextNode: value => ({ textContent: value }) };
  const queue = new scope.PaperAutoQueue({}, document, {}, { prompt: {} });
  const row = queue.renderJob({ title: "Waiting", state: "waiting" });
  assert.equal(row.children.length, 10);
  assert.equal(row.children[8].children.length, 0);
  assert.equal(row.children[9].children.length, 0);
});

test("queue renders V5 evidence and keeps 15-second legacy polling", async () => {
  const scope = queueScope();
  const ids = ["title", "hint", "pause", "refresh", "paper", "state", "stage", "engine", "model", "ocr", "qa", "quality", "artifacts", "review", "summary", "error", "jobs"];
  const elements = new Map(ids.map(id => [id, element()]));
  const document = { getElementById: id => elements.get(id), createElementNS: () => element(), createTextNode: value => ({ textContent: value }) };
  const timers = [];
  const window = { setInterval: (fn, delay) => { timers.push({ fn, delay }); return 1; }, clearInterval() {}, addEventListener() {} };
  const job = { id: "a".repeat(64), title: "Fixture", state: "running", stage: "qa", engine: "paperlocale",
    requested_model: "preferred-35B", actual_model: "fallback-9B", ocr: { requested_layout_model: "PaddleOCR-VL-1.8", actual_model: null, evidence: "requested_only" },
    qa: { status: "manual_review", report_sha256: "c".repeat(64) }, quality_flags: ["degraded_model"],
    artifacts: [{ name: "outputs/bilingual.pdf", url: "/api/v1/jobs/" + "a".repeat(64) + "/artifacts/outputs/bilingual.pdf" }] };
  const calls = [];
  const queue = new scope.PaperAutoQueue({ call: async (...args) => { calls.push(args); return { paused: false, requests: [{ source: "ABCDEFGH", job: job.id, ...job }], counts: [], queue_wait: "disk_space" }; },
    pending: () => ["ABCDEFGH"], prefetch: { error: "" } }, document, window, { prompt: {} });
  queue.bind();
  await new Promise(resolve => setImmediate(resolve));
  const row = elements.get("jobs").children[0];
  if (!row) throw new Error(elements.get("error").textContent);
  assert.equal(row.children.length, 10);
  assert.equal(row.children[2].textContent, "qa");
  assert.equal(row.children[3].textContent, "paperlocale");
  assert.equal(row.children[4].textContent, "preferred-35B / fallback-9B");
  assert.match(row.children[5].textContent, /PaddleOCR-VL-1.8/);
  assert.match(row.children[5].textContent, /requested_only/);
  assert.match(row.children[6].textContent, /人工复核/);
  assert.equal(row.children[7].textContent, "degraded_model");
  assert.ok(row.children[8].children.some(child => child.textContent === "双语 PDF"));
  assert.match(elements.get("error").textContent, /磁盘空间/);
  assert.deepEqual(timers.map(timer => timer.delay), [15000]);
  const review = row.children[9];
  const input = review.children.find(child => child.attributes?.["aria-label"] === "复核者姓名");
  const approve = review.children.find(child => child.textContent === "批准");
  input.value = "   ";
  approve.click();
  assert.equal(calls.filter(call => call[0].endsWith("/qa/approve")).length, 0);
  assert.match(elements.get("error").textContent, /复核者/);
  input.value = " Reviewer Two ";
  approve.click();
  await new Promise(resolve => setImmediate(resolve));
  const approval = calls.find(call => call[0].endsWith("/qa/approve"));
  assert.ok(approval);
  assert.deepEqual(JSON.parse(JSON.stringify(approval[1])), { report_sha256: job.qa.report_sha256, reviewed_by: "Reviewer Two", decision: "approve", notes: "" });
  const reject = review.children.find(child => child.textContent === "拒绝");
  reject.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.filter(call => call[0].endsWith("/qa/approve")).at(-1)[1].decision, "reject");
});
