// Offline only. Run node --test tests/test_web.cjs from the repository root.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const web = path.resolve(__dirname, "../VISION/web");
const source = fs.readFileSync(path.join(web, "app.js"), "utf8").split("\ninitTheme();")[0];
const html = fs.readFileSync(path.join(web, "index.html"), "utf8");
const ids = new Set([...html.matchAll(/ id="([^"]+)"/g)].map((m) => m[1]));
const turn = () => new Promise((resolve) => setImmediate(resolve));

function element(id) {
  return {
    id, value: "", style: {}, dataset: {}, options: [], textContent: "",
    showModal() { this.open = true; },
    close() { this.open = false; this.onclose?.(); },
    hidden: true, checked: false, disabled: false,
    classList: { toggle() {}, add() {}, remove() {} },
    removeAttribute(key) { delete this[key]; },
    addEventListener(name, fn) { this["on" + name] = fn; },
    appendChild(node) { this.options.push(node); },
    set innerHTML(value) { this.options = []; this.html = value; },
    get innerHTML() { return this.html || ""; },
  };
}

function page() {
  const elements = new Map(), requests = [], answers = [], prompts = [];
  const $ = (id) => {
    if (!ids.has(id) && !source.includes('id="' + id + '"')) throw Error("Missing element " + id);
    if (!elements.has(id)) elements.set(id, element(id));
    return elements.get(id);
  };
  const document = {
    getElementById: $, createElement: element, querySelectorAll: () => [], querySelector: () => null,
  };
  // The mocked transport deliberately allows late responses even after abort().
  const app = vm.createContext({
    document, console, AbortController, URL, clearTimeout() {}, setTimeout() {},
    window: { setInterval: () => 1, clearInterval() {} },
    confirm(message) { prompts.push(message); return true; },
    async fetch(url, options) {
      requests.push({ url, body: options.body && JSON.parse(options.body), signal: options.signal });
      if (!answers.length) throw Error("Unexpected request " + url);
      const data = await answers.shift();
      return { ok: data.ok, status: data.ok ? 200 : 409, json: async () => data };
    },
  });
  vm.runInContext(source, app);
  const state = vm.runInContext("state", app);
  app.attachHandlers();
  state.controlsHydrated = true;
  state.instanceId = "demo";
  state.homeboxOptionsKey = app.homeboxOptionsKey();
  return { app, state, $, requests, answers, prompts };
}

const code = "2607060017";
const hex = Buffer.from(code, "ascii").toString("hex").toUpperCase();
function item(id = "A", committed = false) {
  return {
    id, revision: 1, operation_id: "op-" + id, capture_id: "capture-" + id,
    image_name: id + ".jpg", aux_image_name: id + "-aux.jpg", result_name: id + ".json",
    editable: { name: "物品" + id, quantity: 1, asset_code: committed ? code : "" },
    committed_item: committed ? { id: "record-" + id, assetId: code } : undefined,
  };
}

function task(pending) {
  return {
    id: pending.id, capture_id: pending.capture_id,
    latest_image: pending.image_name, latest_result: pending.result_name, pending_item: pending,
  };
}

function inventory(epc = "AABB") {
  return { ok: true, port: "COM8", tags: [{ epc }], target_payload: { epc_code: code, epc_hex_candidate: hex } };
}

test("CLI recovery sends only the server manifest name", async () => {
  const { app, $, requests, answers } = page();
  app.acceptTask({});
  answers.push({ ok: true, task: task(item()) });
  await $("recordFile").onchange({ target: { files: [{ name: "orbit_scan_1a.json" }] } });
  assert.equal(requests.at(-1).url, "/api/load_pending");
  assert.deepEqual(requests.at(-1).body, { result_name: "orbit_scan_1a.json" });
});

test("unverified lookups cannot track a tag and committed photos cannot be resubmitted", () => {
  const { app, $ } = page();
  for (const status of ["duplicate", "unavailable", "partial", "mismatch"]) {
    assert.equal(app.itemRfidCandidates({ rfid_code: code, binding_status: status }).length, 0);
  }
  app.acceptTask(task(item("registered", true)));
  $("preview").onload();
  assert.equal($("identifySelection").disabled, true);
});

test("A → B clears all old evidence and uses only B's capture ID", async () => {
  const { app, state, $, requests, answers } = page();
  app.acceptTask(task(item("A")));
  const started = { action: "capture", id: "B", running: true, capture_id: "B1" };
  answers.push({ ok: true, task: started });
  await $("capture").onclick();
  assert.equal(state.lastImage, null);
  assert.equal(state.lastAuxImage, null);
  assert.equal(state.lastResult, null);
  assert.equal($("fieldName").value, "");
  assert.equal($("scanWrite").disabled, true);
  assert.equal($("auxPreview").src, undefined);
  app.acceptTask({ ...started, running: false, latest_image: "B.jpg", latest_result: "B.json" });
  assert.equal(state.lastImage, "B.jpg");
  assert.equal($("identifySelection").disabled, true);
  $("preview").onload();
  state.selection = { x: 0.999, y: 0.999, w: 0.03, h: 0.03 };
  answers.push({ ok: true, task: { id: "C", capture_id: "C1", running: true } });
  await $("identifySelection").onclick();
  const body = requests.at(-1).body;
  assert.equal(body.capture_id, "B1");
  for (const key of ["weight_g", "image_name", "aux_image_name", "result_name"]) assert.ok(!(key in body));
  assert.ok(body.bbox.x + body.bbox.w <= 1 && body.bbox.y + body.bbox.h <= 1);
  app.acceptTask({ id: "C", capture_id: "C1", action: "identify_selection", label: "识别", returncode: 0 });
  assert.match($("taskTitle").textContent, /失败/);
});

test("polling cannot change a pending confirmation to another item or revision", async () => {
  for (const next of [item("B", true), { ...item("A", true), revision: 2 }]) {
    const { app, $, state, requests } = page();
    app.acceptTask(task(item("A", true)));
    $("writeRfidTags").checked = true;
    const action = $("labelWrite").onclick();
    await turn();
    assert.equal($("labelOptionsModal").hidden, false);
    app.acceptTask(task(next));
    await action;
    assert.equal(state.stale, true);
    assert.equal($("labelOptionsModal").hidden, true);
    assert.equal($("labelWrite").disabled, true);
    assert.equal($("fieldName").value, "物品A");
    assert.equal(requests.length, 0);
  }
});

test("409 for another item blocks stale actions without overwriting the form", async () => {
  const { app, $, state, answers, requests } = page();
  app.acceptTask(task(item()));
  $("fieldName").value = "人工修改";
  app.acceptTask(task(item()));
  answers.push({ ok: false, task: task(item("B")) });
  await $("scanWrite").onclick();
  assert.equal(state.stale, true);
  assert.equal($("fieldName").value, "人工修改");
  await $("scanWrite").onclick();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].body.pending_id, "A");
});

test("two shelves stay distinct by ID, refresh follows rename, offline never offers to create", async () => {
  const { app, $, state, answers, requests, prompts } = page();
  app.acceptTask(task(item()));
  const rows = ["A", "B"].map((id) => ({ id, name: "第二层", path: id + " / 第二层" }));
  answers.push({ ok: true, instance_id: "demo", locations: rows });
  await app.loadHomeboxOptions(true);
  $("fieldLocation").value = "第二层";
  await $("scanWrite").onclick();
  assert.match($("workflowText").textContent, /同名/);
  assert.equal(prompts.length, 0);
  $("fieldLocationSelect").value = "B";
  $("fieldLocationSelect").onchange();
  answers.push({ ok: true, instance_id: "demo", locations: [{ ...rows[1], path: "新架 / 第二层" }, rows[0]] });
  await app.loadHomeboxOptions(true);
  assert.equal(state.locationId, "B");
  assert.equal($("fieldLocation").value, "新架 / 第二层");
  answers.push({ ok: false, task: task(item()) });
  await $("scanWrite").onclick();
  const fields = requests.at(-1).body;
  assert.equal(fields.location_id, "B");
  assert.equal(fields.instance_id, "demo");
  assert.equal(fields.suggested_location, "新架 / 第二层");
  answers.push({ ok: false });
  await app.loadHomeboxOptions(true);
  $("fieldLocation").value = "无记录";
  $("fieldLocation").oninput();
  await $("scanWrite").onclick();
  assert.equal(prompts.length, 1);
  assert.equal(requests.at(-1).url, "/api/homebox/options");
});

test("unreliable dimensions, explicit null and manual measurements survive save", async () => {
  const { app, $, requests, answers } = page();
  const p = item();
  p.raw_measurement = { width_mm: 100, height_mm: 20, weight_g: 12, measurement_reliable: false };
  Object.assign(p.editable, p.raw_measurement, { size: "模型建议" });
  app.acceptTask(task(p));
  assert.equal($("fieldWidth").value, "");
  $("fieldWeight").value = "";
  $("fieldWidth").value = "80";
  $("fieldHeight").value = "15";
  const edited = { ...p.editable, width_mm: 80, height_mm: 15, weight_g: null };
  answers.push({ ok: true, task: task({ ...p, revision: 2, editable: edited, measurement: { dimensions_confirmed: true } }) });
  await $("savePending").onclick();
  const saved = requests[0].body;
  assert.equal(saved.editable.weight_g, null);
  assert.equal(saved.editable.width_mm, 80);
  assert.equal(saved.editable.height_mm, 15);
  assert.ok(!("size" in saved.editable));
  assert.equal(saved.operation_id, p.operation_id);
  assert.equal(saved.revision, 1);
  assert.equal($("fieldWidth").value, 80);
  assert.equal($("fieldSize").value, "模型建议");
  assert.equal($("fieldWeight").value, "");
});

test("partial commit locks fields, ignores double click and resumes with only the new guard", async () => {
  const { app, $, requests, answers, prompts, state } = page();
  const pending = item();
  pending.ai = { suggested_new_tags: ["AI 新标签"] };
  app.acceptTask(task(pending));
  state.homeboxTags = [{ name: "已有" }];
  $("fieldTags").value = "已有, 手动";
  const partial = { ...pending, revision: 2, commit_operation: { item_id: "remote-item" } };
  answers.push({ ok: false, item: partial.commit_operation, task: task(partial) });
  await Promise.all([$("scanWrite").onclick(), $("scanWrite").onclick()]);
  assert.equal(requests.length, 1);
  assert.deepEqual(requests[0].body.confirmed_new_tags, ["手动"]);
  assert.match(prompts[0], /手动/);
  assert.equal($("fieldTags").disabled, true);
  assert.match($("commitStatus").textContent, /已建档/);
  answers.push({ ok: true, task: task({ ...item("A", true), revision: 3 }) });
  await $("scanWrite").onclick();
  assert.deepEqual(requests[1].body, { pending_id: "A", revision: 2, operation_id: "op-A", committed_item_id: "" });
  assert.equal($("labelWrite").disabled, false);
});

test("write requires isolated tag, clears stale checks during rescan, and carries both EPCs", async () => {
  const { app, $, requests, answers } = page();
  const pending = item("A", true);
  app.acceptTask(task(pending));
  $("writeRfidTags").checked = true;
  answers.push({ ...inventory(), tags: [{ epc: "CCDD" }, { epc: "AABB" }] });
  const action = $("labelWrite").onclick();
  await turn();
  assert.equal($("labelPrintPet").checked, false);
  $("labelOptionsContinue").onclick();
  await turn();
  assert.equal($("rfidIsolated").disabled, true);
  assert.equal($("rfidConfirmWrite").disabled, true);
  assert.match($("rfidTagList").textContent, /多个/);
  answers.push(inventory());
  await $("rfidConfirmRefresh").onclick();
  assert.equal($("rfidIsolated").disabled, false);
  $("rfidIsolated").checked = true;
  $("rfidIsolated").onchange();
  assert.equal($("rfidConfirmWrite").disabled, false);
  answers.push(inventory("CCDD"));
  const refresh = $("rfidConfirmRefresh").onclick();
  assert.equal($("rfidConfirmWrite").disabled, true);
  assert.equal($("rfidIsolated").checked, false);
  await refresh;
  $("rfidIsolated").checked = true;
  $("rfidIsolated").onchange();
  const result = { rfid: { written: true, verified: false } };
  answers.push({ ok: false, result, task: task({ ...pending, revision: 2, rfid_result: result.rfid }) });
  $("rfidConfirmWrite").onclick();
  await action;
  assert.ok(requests.slice(0, -1).every(({ url }) => url === "/api/rfid/inventory"));
  assert.deepEqual(requests.at(-1).body, {
    pending_id: "A", revision: 1, operation_id: "op-A", committed_item_id: "record-A",
    asset_code: code, print_human: false, print_code: false, print_pet_labels: false, write_rfid_tags: true,
    rfid_port: "COM8", rfid_target_epc: "CCDD", rfid_new_epc: hex,
  });
  assert.match($("labelStatus").textContent, /待复核/);
});

test("queued jobs default off across retries, PET-only confirms the bound item", async () => {
  const { app, $, requests, answers } = page();
  const p = item("A", true);
  p.label_steps = { asset_code: code, human: { status: "queued" } };
  p.rfid_result = { verified: true };
  app.acceptTask(task(p));
  $("printPetLabels").checked = $("writeRfidTags").checked = true;
  const action = $("labelWrite").onclick();
  await turn();
  assert.equal($("labelPrintPet").checked, false);
  assert.equal($("labelPrintCode").checked, true);
  assert.equal($("labelWriteRfid").checked, false);
  answers.push({ ok: true, preview: { code }, task: task(p) }, { ok: true, task: task({ ...p, revision: 2 }) });
  $("labelOptionsContinue").onclick();
  await action;
  assert.deepEqual(requests.map((r) => r.url), ["/api/label_preview", "/api/write_labels"]);
  assert.equal(requests[0].body.committed_item_id, p.committed_item.id);
  assert.equal(requests[1].body.print_human, false);
  assert.equal(requests[1].body.print_code, true);
  assert.equal($("writeRfidTags").checked, true);
  assert.equal(app.canonicalRfidText(code + "0"), "");
  assert.equal(app.canonicalRfidText("260-7060017"), code);
  assert.equal(app.canonicalRfidText("ORB-" + code), code);
  assert.equal(app.tagMatchesItem({ epc: hex }, { id: code }), false);
  app.renderRfidConfirm(inventory(hex), code);
  assert.match($("rfidTagList").textContent, /补验/);
});

test("RFID tracking rejects late reads and distinguishes offline from no signal", async () => {
  const { app, state, $, requests, answers } = page();
  const a = { id: "A", rfid_code: code };
  const b = { id: "B", rfid_code: "2607060018" };
  app.renderFindDetail(a);
  let finish;
  answers.push(new Promise((resolve) => { finish = resolve; }));
  app.startFindRfidTracking();
  await turn();
  app.stopFindRfidTracking();
  app.renderFindDetail(b);
  finish(inventory(hex));
  await turn();
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(state.findTrackLastTag, null);
  assert.equal(state.findSelectedItem.id, "B");
  answers.push(inventory(Buffer.from(b.rfid_code).toString("hex")));
  app.startFindRfidTracking();
  await turn();
  assert.ok(state.findTrackSeenAt);
  answers.push({ ok: false, message: "offline" });
  await app.tickFindRfidTracking();
  assert.match($("findTrackState").textContent, /异常/);
  assert.ok(state.findTrackSeenAt);
  answers.push({ ok: true, tags: [] });
  await app.tickFindRfidTracking();
  assert.match($("findTrackState").textContent, /未读到/);
  assert.ok(requests.every(({ url }) => url === "/api/rfid/inventory"));
});

test("partial RFID inventory keeps all observed tags and shows coverage", async () => {
  const { app, $, state, answers } = page();
  answers.push({
    ok: false, tags: [{ status: "partial" }, { status: "duplicate" }, { status: "unavailable" }],
    inventory: { state: "partial", count: 200, total: 501 },
  });
  await app.runFindRfidScan();
  assert.equal(state.findRfidRows.length, 3);
  assert.match($("findRfidResults").innerHTML, /未查全/);
  assert.match($("findRfidResults").innerHTML, /重复编码/);
  assert.match($("findRfidResults").innerHTML, /库存不可用/);
  assert.match($("inventoryStatus").textContent, /200 \/ 501/);
});

test("same row in replaced search results cannot accept the old detail", async () => {
  const { app, state, answers } = page();
  let finish;
  answers.push(new Promise((resolve) => { finish = resolve; }), { ok: true, item: { id: "B" } });
  state.findDbRows = [{ id: "A" }];
  const old = app.selectFindRow("db", 0);
  state.findDbRows = [{ id: "B" }];
  await app.selectFindRow("db", 0);
  finish({ ok: true, item: { id: "A" } });
  await old;
  assert.equal(state.findSelectedItem.id, "B");
});

test("SSE render with offline scale suppresses old weight and older status snapshots", () => {
  const { app, state, $ } = page();
  app.render({ time: 200, task: task(item()), scale: { weight_g: 123.4, connected: false, stable: true } });
  assert.equal($("stable").textContent, "未连接");
  assert.equal($("weight").textContent, "--.- g");
  app.render({ time: 100, task: task(item("B")) });
  assert.equal(state.stale, false);
  assert.equal($("fieldName").value, "物品A");
  app.render({ time: 300, task: task(item("B")) });
  assert.equal(state.stale, true);
  assert.equal($("scanWrite").disabled, true);
  assert.equal($("fieldName").value, "物品A");
});

test("invalid target, missing reader port or conflicting identifiers never enable a write", () => {
  const { app, $ } = page();
  const p = item("A", true);
  p.committed_item.asset_id = "2607060018";
  app.acceptTask(task(p));
  assert.equal($("labelWrite").disabled, true);
  assert.equal(app.renderRfidConfirm(inventory(), "2607060018"), null);
  assert.equal(app.renderRfidConfirm({ ...inventory(), port: "" }, code), null);
  assert.equal(app.renderRfidConfirm(inventory("ZZ"), code), null);
  assert.equal(app.renderRfidConfirm({ ...inventory(), tags: [] }, code), null);
});

test("an old RFID inventory cannot revive a closed dialog", async () => {
  const { app, $, answers, requests } = page();
  let finish;
  const pending = item("A", true);
  app.acceptTask(task(pending));
  $("writeRfidTags").checked = true;
  answers.push(new Promise((resolve) => { finish = resolve; }));
  const action = $("labelWrite").onclick();
  await turn();
  $("labelOptionsContinue").onclick();
  await turn();
  app.acceptTask(task(item("B", true)));
  finish(inventory());
  await action;
  await turn();
  assert.equal($("rfidConfirmModal").hidden, true);
  assert.equal($("rfidConfirmWrite").disabled, true);
  assert.equal(requests.length, 1);
});

test("readers wait for the selected port to save, then send no credential or config payload", async () => {
  const { $, requests, answers } = page();
  $("rfidPort").value = "COM8";
  $("rfidPort").onchange();
  answers.push({ ok: true, config: { rfid_port: "COM8" } }, inventory());
  await $("rfidProbe").onclick();
  assert.equal(requests[0].url, "/api/config");
  assert.equal(requests[0].body.rfid_port, "COM8");
  assert.equal(requests[1].url, "/api/rfid/inventory");
  assert.deepEqual(requests[1].body, {});
});

test("no default LAN request, endpoint change clears secrets, capture echoes server URLs verbatim", async () => {
  const { app, $, state, requests } = page();
  app.document.querySelector = () => ({ value: "lan" });
  await app.refreshModels();
  assert.equal(requests.length, 0);
  assert.throws(() => app.modePayload(), /局域网/);
  $("homeboxToken").value = $("homeboxPassword").value = $("cloudApiKey").value = "mock";
  $("homeboxConfigUrl").oninput();
  $("cloudApiBase").oninput();
  assert.equal($("homeboxPassword").value + $("homeboxToken").value + $("cloudApiKey").value, "");
  app.document.querySelector = () => ({ value: "local" });
  state.savedConfig = { ollama_url: "http://localhost:11434/api/chat", homebox_url: "http://localhost:3100" };
  const payload = app.modePayload({ action: "capture" });
  assert.equal(payload.ollama_url, state.savedConfig.ollama_url);
  assert.equal(payload.homebox_url, state.savedConfig.homebox_url);
  assert.ok(!("homebox_password" in payload) && !("ai_api_key" in payload));
});

test("cancel and discard bind the viewed task and pending revision", async () => {
  const { app, $, requests, answers } = page();
  app.acceptTask({ id: "job", running: true });
  answers.push({ ok: true, task: { id: "job", running: false } });
  await $("cancel").onclick();
  assert.deepEqual(requests[0].body, { task_id: "job" });
  app.acceptTask(task(item("A", true)), true);
  answers.push({ ok: true, task: { running: false } });
  await $("discardPending").onclick();
  assert.deepEqual(requests[1].body, {
    pending_id: "A", operation_id: "op-A", revision: 1, committed_item_id: "record-A",
  });
  assert.equal($("fieldName").value, "");
  assert.equal($("labelWrite").disabled, true);
});

test("unsaved input survives a cancelled reshoot and does not follow another tab", async () => {
  const { app, $, requests } = page();
  app.acceptTask(task(item()));
  $("fieldName").value = "更正后的物品";
  $("editor").oninput();
  let prompt;
  app.confirm = (text) => { prompt = text; return false; };
  await $("capture").onclick();
  assert.match(prompt, /存档/);
  assert.equal(requests.length, 0);
  assert.equal($("fieldName").value, "更正后的物品");
  assert.equal($("savePending").disabled, false);
  app.acceptTask(task(item("B")));
  assert.equal($("savePending").disabled, true);
});

test("cancelled or superseded search cannot hijack the current results", async () => {
  const { app, state, $, answers } = page();
  let finish;
  answers.push(new Promise((resolve) => { finish = resolve; }), { ok: true, items: [{ name: "new" }] });
  const late = app.runFindSearch();
  await turn();
  await app.runFindSearch();
  finish({ ok: true, items: [{ name: "old" }] });
  await late;
  assert.equal(state.findDbRows[0].name, "new");
  assert.doesNotMatch($("findResults").innerHTML, /old/);
  answers.push(new Promise((resolve) => { finish = resolve; }));
  const cancelled = app.runFindSearch();
  await turn();
  app.resetFindRequests();
  finish({ ok: true, items: [{ name: "old" }] });
  await cancelled;
  assert.match($("findCount").textContent, /取消/);
  assert.equal(state.findDbRows.length, 0);
});

const access = {
  ok: true, mode: "lan", can_edit: true, revision: "r1", client_ip: "127.0.0.1",
  local_url: "http://127.0.0.1:8765", allowed_ips: [],
  networks: [{ address: "192.0.2.2", cidr: "192.0.2.0/24", url: "http://192.0.2.2:8765" }],
};

test("access is read on demand; copy uses the exact server URL with a manual fallback", async () => {
  const { app, $, requests, answers } = page();
  assert.equal(requests.length, 0);
  answers.push(access);
  await $("accessOpen").onclick();
  assert.equal(requests[0].url, "/api/access");
  assert.equal(requests[0].body, undefined);
  const [local, lan] = $("accessAddresses").options;
  assert.equal(local.options[0].options[1].textContent, access.local_url);
  assert.match(lan.options[0].options[0].textContent, /192\.0\.2\.0\/24/);
  await lan.options[1].onclick();
  assert.match($("accessStatus").textContent, /长按/);
  let copied;
  app.navigator = { clipboard: { writeText(text) { copied = text; } } };
  await lan.options[1].onclick();
  assert.equal(copied, access.networks[0].url);
  assert.equal($("accessStatus").dataset.state, "success");
});

test("access editor validates IPv4 lines and sends only mode, IPs and saved revision", async () => {
  const { app, $, requests, answers } = page();
  const ips = ["192.0.2.9", "192.0.2.10"];
  answers.push(access, { ...access, mode: "allowlist", allowed_ips: ips, revision: "r2" });
  await $("accessOpen").onclick();
  $("accessMode").value = "allowlist";
  $("accessMode").onchange();
  assert.equal($("accessList").hidden, false);
  for (const invalid of ["", "192.0.2.0/24", "192.0.2.009", "192.0.2.300", "192.0.2.9,192.0.2.10"]) {
    $("accessIPs").value = invalid;
    await $("accessSave").onclick();
    assert.equal($("accessStatus").dataset.state, "error");
  }
  assert.equal(requests.length, 1);
  $("accessIPs").value = "192.0.2.9\r\n 192.0.2.10\n\n 192.0.2.9";
  app.render({ task: {} });
  assert.equal($("accessMode").value, "allowlist");
  await Promise.all([$("accessSave").onclick(), $("accessSave").onclick()]);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1].body, { mode: "allowlist", allowed_ips: ips, revision: "r1" });
  assert.match($("accessStatus").textContent, /已保存/);
  $("accessMode").value = "local";
  $("accessMode").onchange();
  assert.equal($("accessList").hidden, true);
  answers.push({ ...access, mode: "local", revision: "r3" });
  await $("accessSave").onclick();
  assert.deepEqual(requests[2].body, { mode: "local", allowed_ips: [], revision: "r2" });
  assert.equal($("accessAddresses").options.length, 1);
  assert.match($("accessCurrent").textContent, /仅本机/);
  assert.ok(requests.every((r) => r.url === "/api/access"));
});

test("remote access never renders allowlisted addresses and cannot submit", async () => {
  const { $, answers, requests } = page();
  answers.push({ ...access, mode: "allowlist", can_edit: false, allowed_ips: ["192.0.2.9"] });
  await $("accessOpen").onclick();
  assert.equal($("accessEditor").hidden, true);
  assert.equal($("accessSave").hidden, true);
  assert.equal($("accessIPs").value, "");
  assert.match($("accessReadOnly").textContent, /127\.0\.0\.1/);
  assert.equal($("accessAddresses").options.length, 1);
  assert.equal($("accessAddresses").options[0].options[0].options[1].textContent, access.networks[0].url);
  await $("accessSave").onclick();
  assert.equal(requests.length, 1);
  answers.push({ ...access, can_edit: false, local_url: null, message: "单地址绑定" });
  await $("accessRefresh").onclick();
  assert.match($("accessReadOnly").textContent, /绑定/);
  assert.match($("accessStatus").textContent, /单地址/);
});

test("access conflict preserves the unsaved selection; closing drops pending responses and IPs", async () => {
  const { $, answers } = page();
  answers.push(access, { ok: false, message: "设置已过期，请重新读取" });
  await $("accessOpen").onclick();
  $("accessMode").value = "allowlist";
  $("accessIPs").value = "192.0.2.9";
  await $("accessSave").onclick();
  assert.equal($("accessIPs").value, "192.0.2.9");
  assert.match($("accessStatus").textContent, /过期/);
  assert.match($("accessCurrent").textContent, /同网段/);
  let finish;
  answers.push(new Promise((resolve) => { finish = resolve; }));
  const late = $("accessRefresh").onclick();
  $("accessClose").onclick();
  finish({ ...access, mode: "allowlist", allowed_ips: ["192.0.2.9"] });
  await late;
  assert.equal($("accessIPs").value, "");
  assert.equal($("accessContent").hidden, true);
  answers.push({ ok: false, message: "读取失败" });
  await $("accessOpen").onclick();
  assert.equal($("accessEditor").hidden, true);
  assert.equal($("accessRefresh").disabled, false);
  assert.match($("accessStatus").textContent, /失败/);
});
