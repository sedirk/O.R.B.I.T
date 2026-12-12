const $ = (id) => document.getElementById(id);

const state = {
  lastImage: null,
  lastAuxImage: null,
  lastResult: null,
  lastLogs: "",
  eventReady: false,
  task: null,
  pending: null,
  stale: false,
  dirty: false,
  lastStatusAt: 0,
  busy: false,
  sending: false,
  imageReady: false,
  closeDialog: null,
  hasPending: false,
  hasCommitted: false,
  autoSelection: null,
  autoSelectionKey: null,
  userSelectionDirty: false,
  selection: null,
  pointer: null,
  modelEndpoint: null,
  selectedOllama: null,
  activeModule: "overview",
  controlsHydrated: false,
  savedConfig: {},
  homeboxOptionsKey: "",
  optionsRequest: 0,
  instanceId: "",
  locationId: "",
  locationInstance: "",
  homeboxTags: [],
  homeboxLocations: [],
  homeboxConfigDirty: false,
  appMode: "intake",
  findDbRows: [],
  findRfidRows: [],
  findDbLoaded: false,
  findActiveTab: "db",
  findSelected: null,
  findSelectedItem: null,
  findSelectedUrl: "",
  findTracking: false,
  findTrackTimer: null,
  findTrackTarget: null,
  findTrackLastTag: null,
  findTrackUpdatedAt: null,
  findTrackSeenAt: null,
};

// A late response must not update another selection, including the same row
// number in a replacement result set. Some readers finish even after abort().
const findRequests = new Map();
function cancelFindRequest(kind) {
  const request = findRequests.get(kind);
  findRequests.delete(kind);
  request?.abort();
  if (request && kind === "search") {
    state.findDbLoaded = false;
    $("findCount").textContent = "已取消";
    renderFindList("findResults", [], "db", "搜索已取消");
  } else if (request && kind === "scan") {
    $("findRfidCount").textContent = "已取消";
    renderFindList("findRfidResults", [], "rfid", "盘点已取消");
  }
}

function beginFindRequest(kind) {
  cancelFindRequest(kind);
  const request = new AbortController();
  findRequests.set(kind, request);
  return request;
}

function resetFindRequests() {
  for (const kind of findRequests.keys()) cancelFindRequest(kind);
  stopFindRfidTracking();
}

let configSaveTimer = null;
let configSave = Promise.resolve(true);
let pendingConfig = false;
const THEME_STORAGE_KEY = "orbitTheme.v2";

function applyTheme(theme) {
  const selected = theme === "dark" ? "dark" : "light";
  document.body.dataset.theme = selected;
  const button = $("themeToggle");
  if (button) {
    button.textContent = selected === "dark" ? "深色" : "明亮";
    button.setAttribute("aria-label", selected === "dark" ? "切换到明亮主题" : "切换到深色主题");
  }
}

function initTheme() {
  let saved = "light";
  try {
    saved = localStorage.getItem(THEME_STORAGE_KEY) || "light";
  } catch {
    saved = "light";
  }
  applyTheme(saved);
}

function toggleTheme() {
  const next = document.body.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(next);
  try {
    localStorage.setItem(THEME_STORAGE_KEY, next);
  } catch {
    // localStorage may be disabled in private or restricted contexts.
  }
}

function fmtTime(ms) {
  if (!ms) return "--";
  return new Date(ms).toLocaleString("zh-CN", { hour12: false });
}

function fmtDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "0s";
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return `${minutes}m ${rest}s`;
}

function fmtWeight(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "--.- g";
  return `${Number(value).toFixed(1)} g`;
}

function setChip(id, ok, warn = false, text = null) {
  const el = $(id);
  el.classList.remove("ok", "warn", "bad");
  el.classList.add(ok ? "ok" : warn ? "warn" : "bad");
  if (text) el.textContent = text;
}

function setDot(id, ok, warn = false) {
  const el = $(id);
  if (!el) return;
  el.classList.remove("ok", "warn", "bad");
  el.classList.add(ok ? "ok" : warn ? "warn" : "bad");
}

function setText(id, text) {
  const el = $(id);
  if (el) el.textContent = text || "--";
}

function fieldValue(id, fallback = "") {
  const el = $(id);
  return el ? el.value : fallback;
}

function fieldNumber(id, fallback = 0) {
  const value = fieldValue(id, String(fallback));
  if (value === "") return fallback;
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}

function fieldChecked(id, fallback = false) {
  const el = $(id);
  return el ? !!el.checked : fallback;
}

function setChecked(id, value) {
  const el = $(id);
  if (el) el.checked = value === true || value === "1" || value === 1 || value === "true";
}

function guardFor(pending) {
  if (!pending?.id || !pending.operation_id || !Number.isInteger(pending.revision)) return null;
  return {
    pending_id: pending.id,
    operation_id: pending.operation_id,
    revision: pending.revision,
    committed_item_id: pending.committed_item?.id || "",
  };
}

function sameVersion(a, b) {
  return a?.id === b?.id && a?.operation_id === b?.operation_id &&
    a?.revision === b?.revision && a?.committed_item?.id === b?.committed_item?.id;
}

function workflowNotice(text) {
  $("workflowNotice").hidden = !text;
  $("workflowText").textContent = text;
  $("reloadTask").hidden = !state.stale;
  if (text) appendLog(text);
}

function staleTask(message = "其他页面已更换物品或修改记录。请载入最新任务后重新核对。") {
  state.stale = true;
  state.closeDialog?.(null);
  workflowNotice(message);
  setBusy();
}

function acceptTask(task, owned = false) {
  const prior = state.task;
  const pending = task.pending_item || null;
  if (state.stale && !owned) return;
  // A capture started on this page can finish via SSE. Once there is evidence
  // or a draft on screen, only our own API response may change its identity.
  if (!owned && prior && (state.pending || prior.capture_id || prior.running)) {
    const finishing = prior.running && !state.pending && prior.id && prior.id === task.id;
    if (!finishing && (!sameVersion(state.pending, pending) || prior.capture_id !== task.capture_id)) {
      staleTask();
      return;
    }
    if (prior.running && prior.id !== task.id) return staleTask();
  }
  if (pending && (!guardFor(pending) ||
      (pending.capture_id && task.capture_id && pending.capture_id !== task.capture_id) ||
      (pending.source_image_name && task.latest_image && pending.source_image_name !== task.latest_image) ||
      (pending.result_name && task.latest_result && pending.result_name !== task.latest_result))) {
    staleTask("记录与采集信息不一致，请载入最新任务或重新拍照。");
    return;
  }
  const newVersion = !sameVersion(state.pending, pending);
  state.stale = false;
  state.task = task;
  state.pending = pending;
  state.hasPending = !!pending;
  state.hasCommitted = !!pending?.committed_item?.id;
  renderTask(task, pending);
  if (newVersion || !prior) renderPending(pending);
  setBusy();
}

function canEdit() {
  return state.hasPending && !state.hasCommitted && !state.pending.commit_operation &&
    !state.busy && !state.stale && !state.task?.running;
}

function setBusy() {
  const running = !!state.task?.running;
  const locked = !state.task || state.busy || running || state.stale;
  const valid = !locked && !!guardFor(state.pending);
  const canLabel = valid && state.hasCommitted && !!pendingCode(state.pending);
  ["capture", "importRecord", "diagnose", "restartOllama"].forEach((id) => {
    $(id).disabled = locked;
  });
  $("identifySelection").disabled = locked || !state.imageReady || !state.task?.capture_id ||
    state.hasCommitted || !!state.pending?.commit_operation;
  $("resetSelection").disabled = locked || !state.imageReady;
  $("scanWrite").disabled = !valid || state.hasCommitted;
  $("savePending").disabled = !valid;
  $("discardPending").disabled = !valid;
  $("labelPreviewButton").disabled = !canLabel;
  $("labelPreviewRefresh").disabled = !canLabel;
  $("labelWrite").disabled = !canLabel;
  $("cancel").disabled = state.busy || state.stale || !running;
  $("reloadTask").disabled = state.busy;
  setEditorEnabled(canEdit());
}

async function runIntake(action, needsConfig = true) {
  if (state.busy || state.stale || !state.task) return;
  const snapshot = state.pending;
  state.busy = true;
  workflowNotice("");
  setBusy();
  try {
    if (needsConfig && !await configReady()) throw new Error("配置未保存，请先核对设备与服务设置。");
    if (!state.stale) await action(snapshot);
  } catch (err) {
    if (!state.stale) workflowNotice(err.message || String(err));
  } finally {
    state.busy = false;
    setBusy();
  }
}

async function submitTask(path, fields, snapshot = null) {
  if (state.stale || (snapshot && (!sameVersion(snapshot, state.pending) || !guardFor(snapshot)))) {
    staleTask();
    return null;
  }
  state.sending = true;
  try {
    const data = await post(path, { ...fields, ...guardFor(snapshot) });
    const task = data.task;
    const pending = task?.pending_item;
    if (!task) {
      staleTask(data.message || "任务状态未知，请刷新后核对。");
      return null;
    }
    if (snapshot) {
      const discarded = path === "/api/discard_pending" && data.ok && !pending;
      const sameItem = pending?.id === snapshot.id && pending?.operation_id === snapshot.operation_id;
      const partial = (path === "/api/commit" && data.item && pending?.commit_operation && !pending.committed_item) ||
        (path === "/api/write_labels" && data.result);
      const increments = path === "/api/commit" || path === "/api/write_labels" ||
        (path === "/api/save_intake_record" && !!fields.editable);
      const revision = snapshot.revision + Number(increments && !!(data.ok || partial));
      const targetChanged = path !== "/api/commit" &&
        pending?.committed_item?.id !== snapshot.committed_item?.id;
      if (!discarded && (!sameItem || pending?.revision !== revision || targetChanged)) {
        staleTask(data.message || undefined);
        return null;
      }
    }
    acceptTask(task, !!snapshot || !!data.ok);
    if (state.stale) return null;
    workflowNotice(data.message || (data.ok ? "请求已处理" : "操作失败，请核对当前记录。"));
    return data;
  } catch (err) {
    staleTask("连接中断，操作结果未知。请先载入最新任务，核对后再决定是否重试。");
    return null;
  } finally {
    state.sending = false;
  }
}

function setAppMode(mode) {
  state.appMode = mode === "find" ? "find" : "intake";
  if (state.appMode !== "find") resetFindRequests();
  $("intakePanel").hidden = state.appMode !== "intake";
  $("finderPanel").hidden = state.appMode !== "find";
  document.querySelectorAll("[data-app-mode]").forEach((button) => {
    button.classList.toggle("active", button.dataset.appMode === state.appMode);
  });
  if (state.appMode === "find" && !state.findDbLoaded) {
    runFindSearch();
  }
}

function render(payload) {
  if (!payload) return;
  if (payload.time && payload.time < state.lastStatusAt) return;
  state.lastStatusAt = payload.time || state.lastStatusAt;

  const config = payload.config || {};
  applyConfigToControls(config);
  $("clock").textContent = fmtTime(payload.time);
  setText("modelName", `${selectedModelName() || config.ollama_model || "--"} @ ${aiEndpointLabel()}`);
  setText("ollamaEndpoint", aiEndpointLabel());
  setText("homeboxUrl", config.homebox_url || "--");
  setText("findProfile", `${config.homebox_url || "Homebox"} · ${systemLabel(payload.system?.rfid?.available ? "RFID 可用" : "RFID 未就绪")}`);

  const scale = payload.scale || {};
  $("weight").textContent = fmtWeight(scale.connected && scale.stable ? scale.weight_g : null);
  const stable = $("stable");
  stable.classList.remove("ok", "warn", "bad");
  if (!scale.connected) {
    stable.textContent = "未连接";
    stable.classList.add("bad");
  } else if (scale.stable && scale.weight_g != null) {
    stable.textContent = "稳定";
    stable.classList.add("ok");
  } else {
    stable.textContent = "变化中";
    stable.classList.add("warn");
  }

  const system = payload.system || {};
  setChip("chip-scale", !!scale.connected, false, scale.connected ? "Scale OK" : "Scale");
  setChip("chip-realsense", !!system.realsense?.connected, false, "主相机");
  const selectedOllama = state.selectedOllama || system.ollama || {};
  setChip("chip-ollama", !!selectedOllama.connected, false, "AI");
  setChip("chip-homebox", !!system.homebox?.connected, false, "Homebox");
  setChip("chip-rfid", !!system.rfid?.available, system.rfid?.state === "driver_error", "RFID");

  const serialPorts = system.serial_ports || [];
  setText("ports", serialPorts.map((p) => p.device).join(", ") || "--");
  $("ollamaPs").textContent = selectedOllama.ps || system.ollama?.ps || "AI 未返回运行模型";
  renderModuleStatus(system, scale, config, payload.task || {});
  renderDevices(system, scale);
  if (payload.task && !state.sending) acceptTask(payload.task);
}

function systemLabel(text) {
  return text || "--";
}

function modeLabel(value) {
  return {
    auto: "自动",
    scale: "称重台",
    macro: "微距",
    full: "全图",
    furniture: "大件",
  }[value] || value || "--";
}

function renderDevices(system, scale) {
  const rows = [];
  const selectedOllama = state.selectedOllama || system.ollama || {};
  rows.push(deviceRow("主相机", system.realsense?.connected, deviceText(system.realsense)));
  const cameras = system.cameras || {};
  rows.push(deviceRow("辅助相机", !!cameras.aux_detected, cameras.message || "未检测"));
  rows.push(deviceRow("电子秤", !!scale.connected, scale.connected ? `${scale.port} · ${fmtWeight(scale.weight_g)} · ${scale.raw || ""}` : scale.error || "未连接"));
  rows.push(deviceRow("AI", !!selectedOllama.connected, selectedOllama.connected ? `${aiEndpointLabel()} · ${selectedModelName() || selectedOllama.model || ""}` : selectedOllama.error || "未连接"));
  rows.push(deviceRow("Homebox", system.homebox?.connected, system.homebox?.connected ? `${system.homebox.title || "Homebox"} ${system.homebox.version || ""}` : system.homebox?.error || "未连接"));
  const rfid = system.rfid || {};
  rows.push(deviceRow("RFID", !!rfid.available, rfid.message || "未检测", rfid.state === "driver_error"));
  $("deviceList").innerHTML = rows.join("");
}

function renderModuleStatus(system, scale, config, task) {
  const selectedOllama = state.selectedOllama || system.ollama || {};
  const rfid = system.rfid || {};
  const homebox = system.homebox || {};
  const cameras = system.cameras || {};
  const serialPorts = system.serial_ports || [];
  const realsenseOk = !!system.realsense?.connected;
  const auxOk = !!cameras.aux_detected || config.aux_camera_enabled === "0";
  const scaleOk = !!scale.connected;
  const aiOk = !!selectedOllama.connected;
  const homeboxOk = !!homebox.connected;
  const rfidWarn = rfid.state === "driver_error";
  const rfidOk = !!rfid.available;
  const chainOk = realsenseOk && scaleOk && aiOk && homeboxOk;

  setDot("tab-overview-dot", chainOk, !chainOk);
  setDot("tab-camera-dot", realsenseOk && auxOk, !(realsenseOk && auxOk));
  setDot("tab-ai-dot", aiOk);
  setDot("tab-scale-dot", scaleOk);
  setDot("tab-rfid-dot", rfidOk, rfidWarn);
  setDot("tab-homebox-dot", homeboxOk);

  setText("tab-overview-state", chainOk ? "就绪" : "检查中");
  setText("tab-camera-state", cameras.aux_enabled === false ? "辅助关" : cameras.aux_detected ? "在线" : "检查");
  setText("tab-ai-state", aiOk ? "在线" : "离线");
  setText("tab-scale-state", scaleOk ? fmtWeight(scale.weight_g) : "离线");
  setText("tab-rfid-state", rfidOk ? "可用" : rfidWarn ? "驱动" : "未检出");
  setText("tab-homebox-state", homeboxOk ? (homebox.version || "在线") : "离线");
  setText("moduleChainState", chainOk ? "主相机 · 电子秤 · AI · Homebox" : "部分模块未就绪");
  setText("moduleTaskState", task.running ? `${task.label || task.action || "任务"} · 运行中` : "空闲");
  setText("cameraD435State", realsenseOk ? deviceText(system.realsense) : system.realsense?.error || "未连接");
  setText("cameraAuxState", `${cameras.message || "未检测"} · index ${config.aux_camera_index || "0"} · ${config.aux_camera_backend || "dshow"}`);

  setText("scaleConfigState", scaleOk ? `${fmtWeight(scale.weight_g)} · ${scale.stable ? "稳定" : "变化中"}` : scale.error || "未连接");
  setText("rfidConfigState", rfid.message || "未检测");
  setText("ollamaEndpoint", aiEndpointLabel());
  setText("modelName", `${selectedModelName() || config.ollama_model || "--"} @ ${aiEndpointLabel()}`);
  const imageSize = Number(fieldValue("imageSize", config.image_max_size ?? 0));
  const imageText = imageSize > 0 ? `${imageSize}px` : "原图";
  setText("intakeProfile", `${modeLabel(fieldValue("mode", config.mode || "auto"))} · ${selectedModelName() || config.ollama_model || "--"} · ${imageText}`);

  populatePortSelect("scalePort", serialPorts, scale.port || config.scale_port || "auto", true);
  const configuredRfid = config.rfid_port || (rfid.ports || [])[0]?.device || "";
  populatePortSelect("rfidPort", rfid.ports && rfid.ports.length ? rfid.ports : serialPorts, configuredRfid, false);
  setText("homeboxAuthState", config.homebox_has_token || config.homebox_has_password ? "已配置" : "未配置");
}

function populatePortSelect(id, ports, preferred = "", includeAuto = false) {
  const select = $(id);
  if (!select) return;
  const items = [];
  if (includeAuto) items.push({ value: "auto", text: "auto" });
  (ports || []).forEach((port) => {
    if (!port?.device) return;
    items.push({ value: port.device, text: serialPortText(port) });
  });
  if (!items.length) items.push({ value: "", text: "--" });
  const signature = JSON.stringify(items);
  const current = select.value || preferred || "";
  if (select.dataset.signature !== signature) {
    select.innerHTML = "";
    items.forEach((item) => {
      const option = document.createElement("option");
      option.value = item.value;
      option.textContent = item.text;
      select.appendChild(option);
    });
    select.dataset.signature = signature;
  }
  const values = items.map((item) => item.value);
  if (values.includes(current)) {
    select.value = current;
  } else if (values.includes(preferred)) {
    select.value = preferred;
  } else {
    select.value = values[0] || "";
  }
}

function serialPortText(port) {
  const desc = port.description && port.description !== port.device ? ` · ${port.description}` : "";
  return `${port.device}${desc}`;
}

function setValueIfIdle(id, value) {
  const el = $(id);
  if (!el || document.activeElement === el || value === undefined || value === null) return;
  el.value = String(value);
}

function cameraCropOptionValue(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "1";
  if (number >= 0.995) return "1";
  if (Math.abs(number - 0.75) < 0.01) return "0.75";
  if (Math.abs(number - 0.66) < 0.01) return "0.66";
  if (Math.abs(number - 0.5) < 0.01) return "0.5";
  return "1";
}

function setCameraControls(config) {
  setChecked("auxCameraEnabled", config.aux_camera_enabled ?? "1");
  setValueIfIdle("auxCameraIndex", config.aux_camera_index || "0");
  setValueIfIdle("auxCameraBackend", config.aux_camera_backend || "dshow");
  setValueIfIdle("auxCameraWidth", config.aux_camera_width || "1280");
  setValueIfIdle("auxCameraHeight", config.aux_camera_height || "720");
  setValueIfIdle("auxCameraCenterCrop", cameraCropOptionValue(config.aux_camera_center_crop || "1"));
  setValueIfIdle("auxCameraWarmup", config.aux_camera_warmup_seconds || "1.2");
  setChecked("auxCameraAutoExposure", config.aux_camera_auto_exposure ?? "1");
}

function deviceText(realsense) {
  if (!realsense?.connected) return realsense?.error || "未连接";
  return (realsense.devices || []).map((d) => `${d.name} ${d.serial}`).join(" · ");
}

function deviceRow(name, ok, text, warn = false) {
  const dot = ok ? "ok" : warn ? "warn" : "bad";
  return `
    <div class="device-row">
      <strong><i class="dot ${dot}"></i>${escapeHtml(name)}</strong>
      <span title="${escapeHtml(text || "")}">${escapeHtml(text || "--")}</span>
    </div>
  `;
}

function renderTask(task, pending = null) {
  const running = !!task.running;
  const incomplete = (task.action === "capture" && (!task.capture_id || !task.latest_image)) ||
    (task.action === "identify_selection" && !pending);
  const success = task.returncode === 0 && !incomplete && !task.error;
  const timeoutMs = Number(task.timeout_seconds || 0) * 1000;
  const elapsedMs = task.started_at ? Math.max(0, Date.now() - Number(task.started_at)) : 0;
  const limitText = timeoutMs ? ` / 上限 ${fmtDuration(timeoutMs)}` : "";

  $("taskTitle").textContent = running
    ? `${task.label || task.action || "任务"} · 运行中`
    : task.label
      ? `${task.label} · ${task.timed_out ? "超时终止" : success ? "完成" : "失败或已取消"}`
      : "空闲";

  $("taskState").textContent = running
    ? `已运行 ${fmtDuration(elapsedMs)}${limitText} · 开始于 ${fmtTime(task.started_at)}`
    : task.finished_at
      ? `结束于 ${fmtTime(task.finished_at)} · code ${task.returncode}${task.error ? ` · ${task.error}` : ""}`
      : "--";

  const logs = (task.logs || []).join("\n");
  if (logs && logs !== state.lastLogs) {
    state.lastLogs = logs;
    $("logBox").textContent = logs;
    $("logBox").scrollTop = $("logBox").scrollHeight;
  }

  const preview = pending ? pending.source_image_name || pending.image_name : task.latest_image;
  if ((preview || null) !== state.lastImage) {
    state.selection = task.request_selection ? clampSelection(task.request_selection) : null;
    state.autoSelection = null;
    state.autoSelectionKey = null;
    state.userSelectionDirty = !!state.selection;
    state.pointer = null;
    state.imageReady = false;
    $("selectionBox").style.display = "none";
    showLogImage("preview", "emptyPreview", preview, "lastImage");
  }
  showLogImage("auxPreview", "emptyAuxPreview",
    pending ? pending.aux_image_name : task.latest_aux_image, "lastAuxImage");
  state.lastResult = (pending ? pending.result_name : task.latest_result) || null;
  if (task.latest_selection && preview) {
    const key = JSON.stringify(task.latest_selection);
    state.autoSelection = clampSelection(task.latest_selection);
    if (!state.userSelectionDirty && key !== state.autoSelectionKey) {
      state.autoSelectionKey = key;
      state.selection = { ...state.autoSelection };
      renderSelectionBox();
    }
  }
}

function renderPending(pending) {
  state.dirty = false;
  const operation = pending?.commit_operation;
  const retry = operation && !state.hasCommitted;
  $("commitLabel").textContent = retry ? "继续入库" : "入库";
  $("commitStatus").hidden = !retry;
  $("commitStatus").textContent = retry ? [
    operation.item_id ? "已建档，继续处理未完成步骤" : "入库待核对，请继续原操作",
    operation.asset_code, operation.item_id, operation.error,
  ].filter(Boolean).join(" · ") : "";
  $("labelStatus").hidden = !state.hasCommitted;
  $("labelStatus").textContent = !state.hasCommitted ? "" : pendingCode(pending)
    ? labelOutcome(pending)
    : "没有一致的正式资产编号，已暂停写签。请核对 Homebox。";
  renderLabelPreview(pending?.label_preview || pending?.label_result || null);
  $("measurements").hidden = !pending;
  $("tagSuggestions").hidden = true;
  $("locationSuggestions").hidden = true;
  state.locationId = "";
  state.locationInstance = "";
  setEditorEnabled(false, true);
  if (!pending) {
    $("editorStatus").textContent = "识别后可编辑";
    return;
  }
  const editable = pending.editable || {};
  const raw = pending.raw_measurement || pending.measurement || {};
  const measured = sizeFromMeasurement(raw);
  const ai = pending.ai || {};
  const status = state.hasCommitted ? "已入库" : retry ? "待续办" : "待确认";
  $("editorStatus").textContent = (editable.name || "未命名物品") + " · " + status;
  $("measurements").textContent = "采集读数 · " + fmtWeight(raw.weight_g) + " · " +
    (measured || "无尺寸") + (raw.measurement_reliable === false ? " · 深度不可靠，请手工核对尺寸" : "");
  $("fieldName").value = editable.name || "";
  $("fieldCategory").value = editable.category || "";
  $("fieldManufacturer").value = editable.manufacturer || "";
  $("fieldModel").value = editable.model || "";
  $("fieldQuantity").value = editable.quantity ?? 1;
  $("fieldWeight").value = editable.weight_g ?? "";
  const unreliable = raw.measurement_reliable === false && !pending.measurement?.dimensions_confirmed;
  $("fieldWidth").value = unreliable ? "" : editable.width_mm ?? "";
  $("fieldHeight").value = unreliable ? "" : editable.height_mm ?? "";
  $("fieldSize").value = editable.size || ai.size || "";
  $("fieldAssetCode").value = editable.asset_code || operation?.asset_code || pendingCode(pending);
  $("fieldTags").value = Array.isArray(editable.tags) ? editable.tags.join(", ") : editable.tags || "";
  $("fieldLocation").value = editable.suggested_location || "";
  state.locationId = editable.location_id || "";
  state.locationInstance = editable.instance_id || pending.instance_id || "";
  restoreLocation();
  const suggestions = ai.suggested_new_tags;
  const tags = ai.context_candidates?.tags;
  const tagHints = [];
  if (Array.isArray(tags) && tags.length) tagHints.push("已有候选 · " + tags.slice(0, 5).join("、"));
  if (Array.isArray(suggestions) && suggestions.length) {
    tagHints.push("AI 建议新增 · " + suggestions.join("、") + "（按需手工加入，入库前另行确认）");
  }
  if (tagHints.length && !state.hasCommitted && !retry) {
    $("tagSuggestions").hidden = false;
    $("tagSuggestions").textContent = tagHints.join("　");
  }
  const locations = ai.context_candidates?.locations;
  if (Array.isArray(locations) && locations.length && !state.hasCommitted && !retry) {
    $("locationSuggestions").hidden = false;
    $("locationSuggestions").textContent = "候选位置 · " +
      locations.slice(0, 3).map((row) => row?.path || row?.name || row).join("、");
  }
  $("fieldDescription").value = editable.description || "";
  $("fieldReasoning").value = editable.reasoning || "";
}

function showLogImage(imageId, emptyId, imageName, stateKey) {
  const name = imageName || null;
  if (name === state[stateKey]) return;
  state[stateKey] = name;
  const img = $(imageId);
  const empty = $(emptyId);
  img.style.display = "none";
  img.removeAttribute("src");
  empty.style.display = "";
  empty.textContent = name ? "正在载入…" : imageId === "preview" ? "暂无图像" : "暂无辅助图";
  if (!name) return;
  img.onload = () => {
    if (state[stateKey] !== name) return;
    img.style.display = "block";
    empty.style.display = "none";
    if (imageId === "preview") {
      state.imageReady = true;
      ensureDefaultSelection();
      renderSelectionBox();
      setBusy();
    }
  };
  img.onerror = () => {
    if (state[stateKey] === name) empty.textContent = "图片读取失败，请核对记录";
  };
  img.src = logImageUrl(name);
}

function imageRect() {
  const img = $("preview");
  const wrap = img.parentElement;
  if (!img.naturalWidth || !img.naturalHeight) return null;
  const box = wrap.getBoundingClientRect();
  const imgRatio = img.naturalWidth / img.naturalHeight;
  const boxRatio = box.width / box.height;
  let width;
  let height;
  let left;
  let top;
  if (boxRatio > imgRatio) {
    height = box.height;
    width = height * imgRatio;
    left = box.left + (box.width - width) / 2;
    top = box.top;
  } else {
    width = box.width;
    height = width / imgRatio;
    left = box.left;
    top = box.top + (box.height - height) / 2;
  }
  return { left, top, width, height };
}

function clampSelection(sel) {
  const x = Math.max(0, Math.min(0.97, sel.x));
  const y = Math.max(0, Math.min(0.97, sel.y));
  const w = Math.max(0.03, Math.min(1 - x, sel.w));
  const h = Math.max(0.03, Math.min(1 - y, sel.h));
  return { x, y, w, h };
}

function ensureDefaultSelection() {
  if (state.selection) return;
  state.selection = state.autoSelection ? { ...state.autoSelection } : { x: 0.34, y: 0.28, w: 0.32, h: 0.34 };
}

function resetSelection() {
  state.userSelectionDirty = false;
  state.selection = state.autoSelection ? { ...state.autoSelection } : null;
  ensureDefaultSelection();
  renderSelectionBox();
}

function renderSelectionBox() {
  const rect = imageRect();
  const box = $("selectionBox");
  if (!rect || !state.selection) {
    box.style.display = "none";
    return;
  }
  const wrapRect = $("preview").parentElement.getBoundingClientRect();
  const sel = clampSelection(state.selection);
  state.selection = sel;
  box.style.display = "block";
  box.style.left = `${rect.left - wrapRect.left + sel.x * rect.width}px`;
  box.style.top = `${rect.top - wrapRect.top + sel.y * rect.height}px`;
  box.style.width = `${sel.w * rect.width}px`;
  box.style.height = `${sel.h * rect.height}px`;
}

function pointToSelection(event) {
  const rect = imageRect();
  if (!rect) return null;
  return {
    x: Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
    y: Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)),
  };
}

function selectionContains(point, sel) {
  return point.x >= sel.x && point.x <= sel.x + sel.w && point.y >= sel.y && point.y <= sel.y + sel.h;
}

function selectionMode(point, sel) {
  const rect = imageRect();
  const px = rect ? Math.max(0.01, 14 / Math.max(rect.width, rect.height)) : 0.025;
  const nearRight = Math.abs(point.x - (sel.x + sel.w)) <= px;
  const nearBottom = Math.abs(point.y - (sel.y + sel.h)) <= px;
  if (selectionContains(point, sel) && nearRight && nearBottom) return "resize";
  if (selectionContains(point, sel)) return "move";
  return "draw";
}

function attachSelectionHandlers() {
  const wrap = $("preview").parentElement;
  wrap.addEventListener("pointerdown", (event) => {
    if (!state.imageReady || state.stale || state.busy) return;
    const point = pointToSelection(event);
    if (!point) return;
    event.preventDefault();
    wrap.setPointerCapture(event.pointerId);
    ensureDefaultSelection();
    const sel = state.selection;
    const mode = selectionMode(point, sel);
    state.pointer = {
      id: event.pointerId,
      mode,
      start: point,
      original: { ...sel },
    };
    if (mode === "draw") {
      state.userSelectionDirty = true;
      state.selection = { x: point.x, y: point.y, w: 0.03, h: 0.03 };
      renderSelectionBox();
    }
  });

  wrap.addEventListener("pointermove", (event) => {
    const active = state.pointer;
    if (!active || active.id !== event.pointerId) return;
    const point = pointToSelection(event);
    if (!point) return;
    event.preventDefault();
    if (active.mode === "move") {
      state.userSelectionDirty = true;
      const dx = point.x - active.start.x;
      const dy = point.y - active.start.y;
      state.selection = clampSelection({
        x: Math.min(1 - active.original.w, active.original.x + dx),
        y: Math.min(1 - active.original.h, active.original.y + dy),
        w: active.original.w,
        h: active.original.h,
      });
    } else if (active.mode === "resize") {
      state.userSelectionDirty = true;
      const x2 = Math.max(active.original.x + 0.03, point.x);
      const y2 = Math.max(active.original.y + 0.03, point.y);
      state.selection = clampSelection({
        x: active.original.x,
        y: active.original.y,
        w: x2 - active.original.x,
        h: y2 - active.original.y,
      });
    } else {
      state.userSelectionDirty = true;
      const x1 = Math.min(active.start.x, point.x);
      const y1 = Math.min(active.start.y, point.y);
      const x2 = Math.max(active.start.x, point.x);
      const y2 = Math.max(active.start.y, point.y);
      state.selection = clampSelection({ x: x1, y: y1, w: x2 - x1, h: y2 - y1 });
    }
    renderSelectionBox();
  });

  wrap.addEventListener("pointerup", (event) => {
    if (state.pointer?.id === event.pointerId) state.pointer = null;
  });
  wrap.addEventListener("pointercancel", () => {
    state.pointer = null;
  });
  window.addEventListener("resize", renderSelectionBox);
}

function sizeFromMeasurement(editable) {
  if (editable.width_mm === null || editable.width_mm === undefined || editable.height_mm === null || editable.height_mm === undefined) return "";
  const w = Number(editable.width_mm);
  const h = Number(editable.height_mm);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return "";
  return `${w.toFixed(1)}mm x ${h.toFixed(1)}mm`;
}

function setEditorEnabled(enabled, clearValues = false) {
  [
    "fieldName",
    "fieldCategory",
    "fieldManufacturer",
    "fieldModel",
    "fieldQuantity",
    "fieldWeight",
    "fieldWidth",
    "fieldHeight",
    "fieldSize",
    "fieldAssetCode",
    "fieldTags",
    "fieldLocation",
    "fieldDescription",
    "fieldReasoning",
  ].forEach((id) => {
    $(id).disabled = !enabled;
    if (clearValues) $(id).value = "";
  });
  syncEditorOptionControls(enabled, clearValues);
}

function syncEditorOptionControls(enabled = canEdit(), clearValues = false) {
  [
    ["fieldTagSelect", state.homeboxTags.length],
    ["fieldLocationSelect", state.homeboxLocations.length],
  ].forEach(([id, count]) => {
    const el = $(id);
    if (el) {
      el.disabled = !enabled || Number(count) <= 0;
      if (clearValues) el.value = "";
    }
  });
}

function homeboxOptionsKey() {
  return JSON.stringify({
    url: fieldValue("homeboxConfigUrl", ""),
    username: fieldValue("homeboxUsername", ""),
    token: fieldValue("homeboxToken", "") ? "token" : "",
    password: fieldValue("homeboxPassword", "") ? "password" : "",
  });
}

function setNamedOptions(selectId, rows, placeholder) {
  const select = $(selectId);
  if (!select) return;
  const current = select.value;
  select.innerHTML = "";
  const first = document.createElement("option");
  first.value = "";
  first.textContent = placeholder;
  select.appendChild(first);
  const paths = new Map();
  if (selectId === "fieldLocationSelect") {
    for (const row of rows) {
      const path = row.path || row.name;
      paths.set(path, (paths.get(path) || 0) + 1);
    }
  }
  (rows || []).forEach((row) => {
    const name = typeof row === "string" ? row : row?.name;
    if (!name) return;
    const option = document.createElement("option");
    const location = selectId === "fieldLocationSelect";
    if (location && !row.id) return;
    option.value = location ? row.id : name;
    option.textContent = location ? row.path || name : name;
    if (location && paths.get(option.textContent) > 1) option.textContent += " · " + row.id;
    if (row?.description) option.title = row.description;
    select.appendChild(option);
  });
  select.value = Array.from(select.options).some((option) => option.value === current) ? current : "";
  syncEditorOptionControls();
}

async function loadHomeboxOptions(force = false) {
  const key = homeboxOptionsKey();
  if (state.homeboxConfigDirty || (!force && key === state.homeboxOptionsKey)) return;
  const request = ++state.optionsRequest;
  state.homeboxOptionsKey = "";
  state.homeboxTags = [];
  state.homeboxLocations = [];
  state.instanceId = "";
  setNamedOptions("fieldTagSelect", [], "读取标签中…");
  setNamedOptions("fieldLocationSelect", [], "读取位置中…");
  try {
    const data = await fetch("/api/homebox/options", { cache: "no-store" }).then((r) => r.json());
    if (request !== state.optionsRequest || key !== homeboxOptionsKey()) return;
    if (!data.ok || !data.instance_id) throw new Error(data.message || "未取得 Homebox 实例");
    state.homeboxOptionsKey = key;
    state.instanceId = data.instance_id;
    state.homeboxTags = data.tags || [];
    state.homeboxLocations = data.locations || [];
    setNamedOptions("fieldTagSelect", state.homeboxTags, state.homeboxTags.length ? "添加已有标签" : "无已有标签");
    setNamedOptions("fieldLocationSelect", state.homeboxLocations, state.homeboxLocations.length ? "选择已有位置" : "无已有位置");
    restoreLocation();
  } catch (err) {
    if (request !== state.optionsRequest) return;
    setNamedOptions("fieldTagSelect", [], "标签读取失败");
    setNamedOptions("fieldLocationSelect", [], "位置读取失败");
    appendLog("Homebox 选项读取失败 · " + err);
  }
}

function restoreLocation() {
  if (!state.locationId || state.locationInstance !== state.instanceId) return;
  const row = state.homeboxLocations.find((location) => location.id === state.locationId);
  if (!row) return;
  $("fieldLocationSelect").value = row.id;
  $("fieldLocation").value = row.path || row.name;
}

function clearLocationId() {
  $("fieldLocationSelect").value = "";
  state.locationId = "";
  state.locationInstance = "";
}

function addSelectedHomeboxTag() {
  const select = $("fieldTagSelect");
  const value = select?.value || "";
  if (!value) return;
  const input = $("fieldTags");
  const parts = input.value
    .split(new RegExp("[,，、/;；\\n]+"))
    .map((item) => item.trim())
    .filter(Boolean);
  if (!parts.includes(value)) parts.push(value);
  input.value = parts.join(", ");
  select.value = "";
}

function applySelectedHomeboxLocation() {
  const id = fieldValue("fieldLocationSelect");
  if (!id) {
    clearLocationId();
    $("fieldLocation").value = "";
    return;
  }
  state.locationId = id;
  state.locationInstance = state.instanceId;
  restoreLocation();
}

function resolveLocation(fields) {
  const name = fields.suggested_location;
  if (!name && !state.locationId) return;
  if (state.locationId && state.locationInstance !== state.instanceId) {
    throw new Error("Homebox 实例已变更，请重新选择位置。");
  }
  const matches = state.homeboxLocations.filter((row) => state.locationId
    ? row.id === state.locationId
    : row.path === name || row.name === name);
  if (matches.length > 1) throw new Error("存在同名位置，请从列表选择完整路径。");
  const row = matches[0];
  if (row) {
    fields.location_id = row.id;
    fields.suggested_location = row.path || row.name;
  } else if (state.locationId || name.includes(" / ")) {
    throw new Error("该位置不存在或已变更，请刷新并重新选择。");
  } else if (confirm("未找到该位置，确认新建位置「" + name + "」？")) {
    fields.create_missing_location = true;
  } else {
    throw new Error("已取消新建位置，未提交入库。");
  }
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

async function post(path, payload = {}, signal) {
  const res = await fetch(path, {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok && !signal?.aborted) appendLog(data.message || `请求失败 ${res.status}`);
  if (!res.ok) data.ok = false;
  return data;
}

function selectedOllamaTarget() {
  return document.querySelector('input[name="ollamaTarget"]:checked')?.value || "local";
}

function selectedAiProvider() {
  return selectedOllamaTarget() === "cloud" ? fieldValue("cloudProvider", "openai") : "ollama";
}

function defaultCloudBase(provider = "openai") {
  return provider === "gemini"
    ? "https://generativelanguage.googleapis.com/v1beta/openai"
    : "https://api.openai.com/v1";
}

function normalizeOllamaHost(value) {
  let text = String(value || "").trim();
  if (!text) return "";
  if (!/^https?:\/\//i.test(text)) text = `http://${text}`;
  try {
    const url = new URL(text);
    if (!url.port) url.port = "11434";
    url.pathname = "";
    url.search = "";
    url.hash = "";
    return url.toString().replace(/\/$/, "");
  } catch {
    return "";
  }
}

function ollamaBaseUrl() {
  if (selectedOllamaTarget() !== "lan") return "http://127.0.0.1:11434";
  return normalizeOllamaHost($("ollamaLanHost").value);
}

function ollamaChatUrl() {
  const base = ollamaBaseUrl();
  if (!base) throw new Error("请设置局域网 Ollama 主机。");
  return `${base}/api/chat`;
}

function normalizeCloudBase(value, provider = "openai") {
  let text = String(value || "").trim() || defaultCloudBase(provider);
  if (!/^https?:\/\//i.test(text)) text = `https://${text}`;
  try {
    const url = new URL(text);
    url.hash = "";
    url.search = "";
    let path = url.pathname.replace(/\/+$/, "");
    path = path.replace(/\/chat\/completions$/i, "");
    url.pathname = path || "/";
    return url.toString().replace(/\/$/, "");
  } catch {
    return defaultCloudBase(provider);
  }
}

function selectedModelName() {
  return fieldValue("modelManual", "") || fieldValue("model", "gemma3:4b");
}

function aiEndpointLabel() {
  if (selectedAiProvider() === "ollama") return ollamaBaseUrl() || "未配置局域网主机";
  const provider = fieldValue("cloudProvider", "openai");
  return `${provider} @ ${normalizeCloudBase(fieldValue("cloudApiBase", ""), provider)}`;
}

function applyConfigToControls(config) {
  if (!config || state.controlsHydrated) return;
  state.controlsHydrated = true;
  state.savedConfig = config;
  if (config.mode && $("mode")) $("mode").value = config.mode;
  if (config.num_predict && $("tokens")) $("tokens").value = String(config.num_predict);
  if (config.image_max_size !== undefined && $("imageSize")) $("imageSize").value = String(config.image_max_size);
  if (config.homebox_url && $("homeboxConfigUrl")) $("homeboxConfigUrl").value = config.homebox_url;
  if (config.homebox_username && $("homeboxUsername")) $("homeboxUsername").value = config.homebox_username;
  if (config.scale_baud && $("scaleBaud")) $("scaleBaud").value = String(config.scale_baud);
  setCameraControls(config);
  setChecked("printPetLabels", config.print_pet_labels ?? "1");
  setChecked("writeRfidTags", config.write_rfid_tags ?? "1");

  const base = normalizeOllamaHost(config.ollama_url || "");
  const localBases = new Set(["http://127.0.0.1:11434", "http://localhost:11434"]);
  const target = config.ai_target || (!base || localBases.has(base) ? "local" : "lan");
  const radio = document.querySelector(`input[name="ollamaTarget"][value="${target}"]`);
  if (radio) radio.checked = true;
  if (target === "lan" && $("ollamaLanHost")) $("ollamaLanHost").value = base;
  if ($("cloudProvider")) $("cloudProvider").value = config.cloud_provider || "openai";
  if ($("cloudApiBase")) $("cloudApiBase").value = config.ai_api_base || defaultCloudBase(fieldValue("cloudProvider", "openai"));
  if ($("cloudApiKey")) {
    $("cloudApiKey").placeholder = config.ai_has_api_key ? "已配置，留空则继续使用" : "新密钥仅在服务运行期间使用";
  }
  if ($("modelManual")) $("modelManual").value = config.ollama_model || "gemma3:4b";
  updateOllamaControls(false);
  loadHomeboxOptions();
}

function setModelOptions(models, preferred = null) {
  const modelSelect = $("model");
  const current = preferred || selectedModelName();
  const list = Array.isArray(models) && models.length ? models : [current || "gemma3:4b"];
  modelSelect.innerHTML = "";
  list.forEach((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    modelSelect.appendChild(option);
  });
  if (list.includes(current)) modelSelect.value = current;
  if ($("modelManual") && preferred) $("modelManual").value = preferred;
}

async function refreshModels(preferred = null) {
  const provider = selectedAiProvider();
  const endpoint = provider === "ollama"
    ? ollamaBaseUrl()
    : normalizeCloudBase(fieldValue("cloudApiBase", ""), fieldValue("cloudProvider", "openai"));
  const endpointKey = `${provider}:${endpoint}`;
  state.modelEndpoint = endpointKey;
  const modelSelect = $("model");
  if (!endpoint) {
    state.selectedOllama = { connected: false, error: "请填写局域网主机" };
    modelSelect.disabled = false;
    return;
  }
  const previous = preferred || selectedModelName();
  modelSelect.disabled = true;
  try {
    const data = await post("/api/ai/models", {
      provider,
      base_url: endpoint,
      api_key: provider === "ollama" ? "" : fieldValue("cloudApiKey", ""),
    });
    if (state.modelEndpoint !== endpointKey) return;
    if (data.ok) {
      state.selectedOllama = { connected: true, models: data.models || [], ps: data.ps || "", error: null };
      setModelOptions(data.models || [], previous);
      $("ollamaPs").textContent = data.ps || (provider === "ollama" ? "Ollama 未返回运行模型" : "云端模型列表已读取");
      setChip("chip-ollama", true, false, "AI");
    } else {
      state.selectedOllama = { connected: false, models: [], ps: "", error: data.message || "未连接" };
      appendLog(data.message || "模型列表读取失败");
      setModelOptions([previous || "gemma3:4b"], previous);
      setChip("chip-ollama", false, false, "AI");
    }
  } catch (err) {
    if (state.modelEndpoint !== endpointKey) return;
    state.selectedOllama = { connected: false, models: [], ps: "", error: String(err) };
    appendLog(`模型列表读取失败: ${err}`);
    setModelOptions([previous || "gemma3:4b"], previous);
    setChip("chip-ollama", false, false, "AI");
  } finally {
    if (state.modelEndpoint === endpointKey) modelSelect.disabled = false;
  }
}

function updateOllamaControls(save = true) {
  const target = selectedOllamaTarget();
  const lan = target === "lan";
  const cloud = target === "cloud";
  $("ollamaLanHost").disabled = !lan;
  ["cloudProvider", "cloudApiBase", "cloudApiKey"].forEach((id) => {
    const el = $(id);
    if (el) el.disabled = !cloud;
  });
  if (cloud && $("cloudApiBase") && !$("cloudApiBase").value.trim()) {
    $("cloudApiBase").value = defaultCloudBase(fieldValue("cloudProvider", "openai"));
  }
  refreshModels();
  if (save && (!lan || ollamaBaseUrl())) scheduleSaveRuntimeConfig();
}

function modePayload(extra = {}) {
  // Echo the exact endpoint strings acknowledged by the server. Client URL
  // normalization can change aliases and default ports on a round trip.
  const config = state.savedConfig;
  if (selectedOllamaTarget() === "lan" && !ollamaBaseUrl()) throw new Error("请先设置局域网主机。");
  return {
    mode: fieldValue("mode", "auto"),
    model: selectedModelName(),
    homebox_url: config.homebox_url,
    ai_target: selectedOllamaTarget(),
    ollama_url: config.ollama_url,
    cloud_provider: config.cloud_provider,
    ai_api_base: config.ai_api_base,
    ...extra,
  };
}

function runtimeConfigPayload() {
  return {
    mode: fieldValue("mode", "auto"),
    homebox_url: fieldValue("homeboxConfigUrl", ""),
    homebox_username: fieldValue("homeboxUsername", ""),
    homebox_password: fieldValue("homeboxPassword", ""),
    homebox_token: fieldValue("homeboxToken", ""),
    ai_target: selectedOllamaTarget(),
    cloud_provider: fieldValue("cloudProvider", "openai"),
    ai_api_base: normalizeCloudBase(fieldValue("cloudApiBase", ""), fieldValue("cloudProvider", "openai")),
    ai_api_key: fieldValue("cloudApiKey", ""),
    ollama_url: ollamaChatUrl(),
    ollama_model: selectedModelName(),
    num_predict: Number(fieldValue("tokens", "192")),
    image_max_size: Number(fieldValue("imageSize", "0")),
    scale_port: fieldValue("scalePort", "auto"),
    scale_baud: Number(fieldValue("scaleBaud", "9600")),
    rfid_port: fieldValue("rfidPort", ""),
    aux_camera_enabled: fieldChecked("auxCameraEnabled", true),
    aux_camera_index: fieldValue("auxCameraIndex", "0"),
    aux_camera_backend: fieldValue("auxCameraBackend", "dshow"),
    aux_camera_width: Number(fieldValue("auxCameraWidth", "1280")),
    aux_camera_height: Number(fieldValue("auxCameraHeight", "720")),
    aux_camera_center_crop: fieldNumber("auxCameraCenterCrop", 1),
    aux_camera_auto_exposure: fieldChecked("auxCameraAutoExposure", true),
    aux_camera_warmup_seconds: Number(fieldValue("auxCameraWarmup", "1.2")),
    print_pet_labels: fieldChecked("printPetLabels", true),
    write_rfid_tags: fieldChecked("writeRfidTags", true),
  };
}

function scheduleSaveRuntimeConfig() {
  pendingConfig = true;
  clearTimeout(configSaveTimer);
  configSaveTimer = setTimeout(saveRuntimeConfig, 250);
}

function configReady() {
  return pendingConfig ? saveRuntimeConfig() : configSave;
}

function saveRuntimeConfig() {
  clearTimeout(configSaveTimer);
  pendingConfig = false;
  const generation = state.optionsRequest;
  configSave = configSave.then(async () => {
    try {
      const data = await post("/api/config", runtimeConfigPayload());
      if (!data.ok) throw new Error(data.message || "配置未应用");
      state.savedConfig = data.config || state.savedConfig;
      if (generation === state.optionsRequest &&
          (state.homeboxConfigDirty || homeboxOptionsKey() !== state.homeboxOptionsKey)) {
        state.homeboxConfigDirty = false;
        await loadHomeboxOptions(true);
      }
      return true;
    } catch (err) {
      appendLog("配置保存失败 · " + err);
      return false;
    }
  });
  return configSave;
}

async function readerRequest(path, signal) {
  if (!await configReady()) throw new Error("请先保存 RFID 串口配置。");
  if (signal?.aborted) return { ok: false };
  return post(path, {}, signal);
}

function setActiveModule(module) {
  state.activeModule = module;
  document.querySelectorAll(".module-tab").forEach((tab) => {
    tab.classList.toggle("active", tab.dataset.module === module);
  });
  document.querySelectorAll(".module-page").forEach((page) => {
    page.classList.toggle("active", page.dataset.modulePage === module);
  });
}

function appendLog(line) {
  const box = $("logBox");
  box.textContent += `${box.textContent ? "\n" : ""}${line}`;
  box.scrollTop = box.scrollHeight;
}

function itemSubtitle(item) {
  const parts = [];
  if (item.location) parts.push(item.location);
  if (item.manufacturer) parts.push(item.manufacturer);
  if (item.model) parts.push(item.model);
  if (item.tags?.length) parts.push(item.tags.slice(0, 3).join(", "));
  return parts.join(" · ") || item.description || "--";
}

function canonicalRfidText(value) {
  const text = String(value || "").trim();
  const formal = text.match(/^(?:ORB-)?(\d{10})$/i);
  if (formal) return formal[1];
  const native = text.match(/^(\d{3})-(\d{7})$/);
  return native ? native[1] + native[2] : "";
}

function pendingCode(pending) {
  const item = pending?.committed_item;
  if (!item?.id) return "";
  const code = canonicalRfidText(item.assetId || item.asset_id);
  if (item.asset_id && canonicalRfidText(item.asset_id) !== code) return "";
  const editable = pending.editable?.asset_code;
  if (canonicalRfidText(editable) !== code) return "";
  return code;
}

function asciiFromHex(value) {
  const hex = String(value || "").trim();
  if (!/^[0-9A-Fa-f]+$/.test(hex) || hex.length % 2) return "";
  try {
    let out = "";
    for (let i = 0; i < hex.length; i += 2) {
      const code = parseInt(hex.slice(i, i + 2), 16);
      if (code < 32 || code > 126) return "";
      out += String.fromCharCode(code);
    }
    return out;
  } catch {
    return "";
  }
}

function itemRfidCandidates(item) {
  if (item?.binding_status && item.binding_status !== "matched") return [];
  return [item?.rfid_code, item?.code, item?.assetId, item?.asset_id].map(canonicalRfidText).filter(Boolean);
}

function tagMatchesItem(tag, item) {
  if (!tag || !item) return false;
  const epc = canonicalRfidText(tag.epc ? asciiFromHex(tag.epc) : tag.epc_ascii);
  return !!epc && itemRfidCandidates(item).includes(epc);
}

const inventoryStatusText = {
  matched: "已匹配",
  duplicate: "重复编码，需核对",
  unregistered: "未登记",
  partial: "库存未查全",
  unavailable: "库存不可用",
  invalid: "编码不符合规则",
};

function showInventoryStatus(inventory) {
  const status = $("inventoryStatus");
  status.hidden = !inventory;
  if (!inventory) return;
  const seen = inventory.last_success_ms ? fmtTime(inventory.last_success_ms) : "暂无";
  status.textContent = [
    inventory.state === "complete" ? "库存已查全" : inventoryStatusText[inventory.state] || "状态未知",
    "已查 " + (inventory.count ?? 0) + " / " + (inventory.total ?? "未知"),
    "上次同步成功 " + seen,
    inventory.error,
  ].filter(Boolean).join(" · ");
}

function findTrackedTag(rows, item) {
  return (rows || []).find((tag) => tagMatchesItem(tag, item)) || null;
}

function formatRfidSeen(tag) {
  if (!tag) return "未读到";
  const rssi = tag.rssi_dbm === null || tag.rssi_dbm === undefined ? "--" : `${tag.rssi_dbm} dBm`;
  return `${rssi} · 天线 ${tag.antenna ?? "--"}`;
}

function updateFindTrackButton() {
  const button = $("findTrackRfid");
  if (!button) return;
  const canTrack = Boolean(state.findSelectedItem && itemRfidCandidates(state.findSelectedItem).length);
  button.disabled = !canTrack && !state.findTracking;
  button.classList.toggle("active", state.findTracking);
  button.textContent = state.findTracking ? "停止搜索" : "搜索 RFID";
}

function clearFindDetail(message = "选择一个物品查看位置、标签和识别信息") {
  cancelFindRequest("detail");
  stopFindRfidTracking(false);
  state.findSelected = null;
  state.findSelectedItem = null;
  state.findSelectedUrl = "";
  $("findOpenHomebox").disabled = true;
  $("findDetail").innerHTML = `<div class="empty-state">${escapeHtml(message)}</div>`;
  document.querySelectorAll(".find-item").forEach((button) => button.classList.remove("active"));
  updateFindTrackButton();
}

function rfidStrength(row) {
  const value = Number(row?.rssi_dbm);
  return Number.isFinite(value) ? value : -999;
}

function normalizedRfidRows(rows) {
  return (rows || [])
    .map((row) => ({ ...row, kind: "rfid" }))
    .sort((a, b) => {
      const matchedDelta = Number(Boolean(b.item || b.matched)) - Number(Boolean(a.item || a.matched));
      if (matchedDelta) return matchedDelta;
      return rfidStrength(b) - rfidStrength(a);
    });
}

function setFindTab(source, selectFirst = false) {
  const tab = source === "rfid" ? "rfid" : "db";
  state.findActiveTab = tab;
  document.querySelectorAll("[data-find-tab]").forEach((button) => {
    button.classList.toggle("active", button.dataset.findTab === tab);
  });
  document.querySelectorAll("[data-find-panel]").forEach((panel) => {
    const active = panel.dataset.findPanel === tab;
    panel.hidden = !active;
    panel.classList.toggle("active", active);
  });
  if (!selectFirst) return;
  const rows = tab === "rfid" ? state.findRfidRows : state.findDbRows;
  if (rows.length) {
    selectFindRow(tab, 0);
  } else {
    clearFindDetail(tab === "rfid" ? "尚未盘点 RFID 标签" : "没有选中的 Homebox 物品");
  }
}

function renderFindList(targetId, rows, source, emptyText) {
  const target = $(targetId);
  if (!rows.length) {
    target.innerHTML = `<div class="empty-state">${escapeHtml(emptyText)}</div>`;
    return;
  }
  target.innerHTML = rows
    .map((row, index) => {
      const item = source === "rfid" ? row.item : row;
      if (!item) {
        const rssi = row.rssi_dbm === null || row.rssi_dbm === undefined ? "--" : `${row.rssi_dbm} dBm`;
        const epcText = row.epc_ascii || row.epc || "--";
        return `
          <button class="find-item" data-find-source="${source}" data-find-index="${index}">
            <strong>${escapeHtml(inventoryStatusText[row.status] || "匹配状态未知")}</strong>
            <span>${escapeHtml(epcText)}</span>
            <small>RSSI ${escapeHtml(rssi)} · 天线 ${escapeHtml(row.antenna ?? "--")}</small>
          </button>
        `;
      }
      const rfidText = source === "rfid" ? ` · RSSI ${row.rssi_dbm ?? "--"} dBm` : "";
      return `
        <button class="find-item" data-find-source="${source}" data-find-index="${index}">
          <strong>${escapeHtml(item.name || "未命名物品")}</strong>
          <span>${escapeHtml(itemSubtitle(item))}</span>
          <small class="${source === "rfid" ? "rfid-hit" : ""}">${escapeHtml(item.code || item.rfid_code || item.id || "--")}${escapeHtml(rfidText)}</small>
        </button>
      `;
    })
    .join("");
}

function renderFindDbResults(rows, message = "", emptyText = "没有 Homebox 结果") {
  state.findDbRows = rows || [];
  state.findDbLoaded = true;
  setFindTab("db");
  $("findCount").textContent = message || `${state.findDbRows.length} 项`;
  renderFindList("findResults", state.findDbRows, "db", emptyText);
  if (state.findDbRows.length) {
    selectFindRow("db", 0);
  } else {
    clearFindDetail("没有选中的 Homebox 物品");
  }
}

function renderFindRfidResults(rows, message = "", emptyText = "未读到 RFID 标签", activateTab = true, selectFirst = true) {
  state.findRfidRows = normalizedRfidRows(rows);
  if (activateTab) setFindTab("rfid");
  $("findRfidCount").textContent = message || `${state.findRfidRows.length} 个标签`;
  renderFindList("findRfidResults", state.findRfidRows, "rfid", emptyText);
  if (selectFirst && state.findRfidRows.length) {
    selectFindRow("rfid", 0);
  } else if (selectFirst) {
    clearFindDetail();
  }
}

async function selectFindRow(source, index) {
  clearFindDetail("正在读取详情…");
  const normalizedSource = source === "rfid" ? "rfid" : "db";
  const rows = normalizedSource === "rfid" ? state.findRfidRows : state.findDbRows;
  const row = rows[index];
  if (!row) return;
  const item = normalizedSource === "rfid" ? row.item : row;
  const selection = { source: normalizedSource, index, itemId: item?.id };
  state.findSelected = selection;
  document.querySelectorAll(".find-item").forEach((button) => {
    button.classList.toggle(
      "active",
      button.dataset.findSource === normalizedSource && Number(button.dataset.findIndex) === index,
    );
  });
  if (!item) {
    renderFindRfidOnly(row);
    return;
  }
  const tag = normalizedSource === "rfid" ? row : null;
  if (!item.id) return renderFindDetail(item, tag);
  const request = beginFindRequest("detail");
  try {
    const data = await post("/api/find/item", { id: item.id }, request.signal);
    if (request.signal.aborted || state.findSelected !== selection) return;
    if (!data.ok || data.item?.id !== selection.itemId ||
        (item.instance_id && item.instance_id !== data.item?.instance_id)) {
      throw new Error(data.message || "物品详情不可用");
    }
    renderFindDetail(data.item, tag);
  } catch (err) {
    if (request.signal.aborted || state.findSelected !== selection) return;
    appendLog(String(err));
    renderFindDetail({ ...item, binding_status: "unavailable" }, tag, "详情暂时不可用，当前显示上次查询的摘要，已停用追踪。");
  } finally {
    if (findRequests.get("detail") === request) findRequests.delete("detail");
  }
}

function updateFindTrackDisplay(tag = null, statusText = null) {
  const stateText = statusText || (tag ? "读到目标标签" : "搜索中");
  const signalText = tag ? formatRfidSeen(tag) : (statusText === "未读到目标标签" ? "未读到" : "等待下一次盘点");
  setText("findTrackState", stateText);
  setText("findTrackSignal", signalText);
  setText("findTrackUpdated", state.findTrackUpdatedAt ? fmtTime(state.findTrackUpdatedAt) : "--");
  setText("findTrackSeen", state.findTrackSeenAt ? fmtTime(state.findTrackSeenAt) : "尚未读到");
}

function stopFindRfidTracking(updateDisplay = true) {
  cancelFindRequest("tracking");
  if (state.findTrackTimer) {
    window.clearInterval(state.findTrackTimer);
    state.findTrackTimer = null;
  }
  state.findTracking = false;
  state.findTrackTarget = null;
  state.findTrackLastTag = null;
  state.findTrackUpdatedAt = null;
  state.findTrackSeenAt = null;
  updateFindTrackButton();
  if (updateDisplay) updateFindTrackDisplay(null, "未开启");
}

async function tickFindRfidTracking() {
  if (!state.findTracking || findRequests.has("tracking")) return;
  const item = state.findSelectedItem;
  if (!item || !itemRfidCandidates(item).length) {
    stopFindRfidTracking();
    return;
  }
  const request = beginFindRequest("tracking");
  const isCurrent = () => findRequests.get("tracking") === request &&
    state.findTracking && item.id === state.findSelectedItem?.id && state.findTrackTarget?.id === item.id;
  try {
    const data = await readerRequest("/api/rfid/inventory", request.signal);
    if (!isCurrent()) return;
    if (!data.ok) throw new Error(data.message || "读头不可用");
    const rows = data.tags || [];
    const tag = findTrackedTag(rows, item);
    state.findTrackLastTag = tag;
    state.findTrackUpdatedAt = Date.now();
    if (tag) state.findTrackSeenAt = state.findTrackUpdatedAt;
    updateFindTrackDisplay(tag, tag ? "读到目标标签" : "未读到目标标签");
  } catch (err) {
    if (!isCurrent()) return;
    state.findTrackUpdatedAt = Date.now();
    state.findTrackLastTag = null;
    updateFindTrackDisplay(null, "读头或连接异常");
    appendLog(`RFID 搜索失败: ${err}`);
  } finally {
    if (findRequests.get("tracking") === request) findRequests.delete("tracking");
  }
}

function startFindRfidTracking() {
  const item = state.findSelectedItem;
  if (!item || !itemRfidCandidates(item).length) {
    appendLog("当前物品没有可用于 RFID 搜索的编号。");
    updateFindTrackButton();
    return;
  }
  cancelFindRequest("scan");
  state.findTracking = true;
  state.findTrackTarget = {
    id: item.id || "",
    code: item.rfid_code || item.code || "",
    candidates: itemRfidCandidates(item),
  };
  state.findTrackLastTag = null;
  state.findTrackUpdatedAt = null;
  updateFindTrackButton();
  updateFindTrackDisplay(null, "搜索中");
  tickFindRfidTracking();
  state.findTrackTimer = window.setInterval(tickFindRfidTracking, 1500);
}

function toggleFindRfidTracking() {
  if (state.findTracking) {
    stopFindRfidTracking();
  } else {
    startFindRfidTracking();
  }
}

function renderFindRfidOnly(tag) {
  stopFindRfidTracking(false);
  state.findSelectedItem = null;
  state.findSelectedUrl = "";
  $("findOpenHomebox").disabled = true;
  $("findDetail").innerHTML = `
    <div class="detail-title">
      <h3>${escapeHtml(inventoryStatusText[tag.status] || "匹配状态未知")}</h3>
      <span class="detail-code">${escapeHtml(tag.epc_ascii || tag.epc || "--")}</span>
    </div>
    <div class="detail-grid">
      <span>EPC HEX</span><strong>${escapeHtml(tag.epc || "--")}</strong>
      <span>RSSI</span><strong>${escapeHtml(tag.rssi_dbm ?? "--")} dBm</strong>
      <span>天线</span><strong>${escapeHtml(tag.antenna ?? "--")}</strong>
    </div>
  `;
  updateFindTrackButton();
}

function renderFindDetail(item, rfidTag = null, warning = "") {
  if (!warning && item.binding_status && item.binding_status !== "matched") {
    warning = item.binding_status === "duplicate" ? "多件物品使用同一编号，已停用追踪。" : "未能核实唯一的 RFID 编号，已停用追踪。";
  }
  state.findSelectedItem = item;
  state.findSelectedUrl = /^https?:\/\//i.test(item.url || "") ? item.url : "";
  $("findOpenHomebox").disabled = !state.findSelectedUrl;
  updateFindTrackButton();
  const tags = (item.tags || []).map((tag) => `<span class="tag-pill">${escapeHtml(tag)}</span>`).join("");
  const fields = (item.fields || []).map((field) => `
    <span>${escapeHtml(field.name || "--")}</span><strong>${escapeHtml(field.value || "--")}</strong>
  `).join("");
  const rfidRows = rfidTag ? `
    <span>当前 RFID</span><strong>${escapeHtml(rfidTag.epc_ascii || rfidTag.epc || "--")}</strong>
    <span>信号</span><strong>${escapeHtml(rfidTag.rssi_dbm ?? "--")} dBm</strong>
  ` : "";
  const trackingTag = state.findTracking && tagMatchesItem(state.findTrackLastTag, item) ? state.findTrackLastTag : null;
  const trackState = state.findTracking ? (trackingTag ? "读到目标标签" : "搜索中") : "未开启";
  const trackStatus = state.findTracking ? formatRfidSeen(trackingTag) : "点击搜索 RFID 后持续刷新";
  const trackUpdated = state.findTracking && state.findTrackUpdatedAt ? fmtTime(state.findTrackUpdatedAt) : "--";
  $("findDetail").innerHTML = `
    ${warning ? `<div class="notice">${escapeHtml(warning)}</div>` : ""}
    <div class="detail-title">
      <h3>${escapeHtml(item.name || "未命名物品")}</h3>
      <span class="detail-code">${escapeHtml(item.code || item.rfid_code || item.id || "--")}</span>
    </div>
    <div class="detail-grid">
      <span>位置</span><strong>${escapeHtml(item.location || "--")}</strong>
      <span>RFID</span><strong>${escapeHtml(item.rfid_code || "--")}</strong>
      <span>制造商</span><strong>${escapeHtml(item.manufacturer || "--")}</strong>
      <span>型号</span><strong>${escapeHtml(item.model || "--")}</strong>
      <span>数量</span><strong>${escapeHtml(item.quantity ?? "--")}</strong>
      ${rfidRows}
      ${fields}
    </div>
    <div class="rfid-track-card ${state.findTracking ? "active" : ""}">
      <span>RFID 搜索</span><strong id="findTrackState">${escapeHtml(trackState)}</strong>
      <span>目标编号</span><strong>${escapeHtml(item.rfid_code || item.code || "--")}</strong>
      <span>信号强度</span><strong id="findTrackSignal">${escapeHtml(trackStatus)}</strong>
      <span>最近盘点</span><strong id="findTrackUpdated">${escapeHtml(trackUpdated)}</strong>
      <span>最后读到</span><strong id="findTrackSeen">尚未读到</strong>
    </div>
    <div>
      <span class="label">标签</span>
      <div class="tag-line">${tags || '<span class="empty-state">无标签</span>'}</div>
    </div>
    <div>
      <span class="label">描述</span>
      <p>${escapeHtml(item.description || item.notes || "--")}</p>
    </div>
  `;
}

async function runFindSearch() {
  const request = beginFindRequest("search");
  cancelFindRequest("scan");
  clearFindDetail("正在搜索库存…");
  setFindTab("db");
  const query = fieldValue("findQuery", "").trim();
  const limit = fieldNumber("findLimit", 50);
  $("findCount").textContent = "搜索中...";
  state.findDbRows = [];
  renderFindList("findResults", [], "db", "正在搜索库存…");
  try {
    if (!await configReady()) throw new Error("请先保存 Homebox 配置。");
    if (request.signal.aborted) return;
    const data = await post("/api/find/search", { q: query, limit }, request.signal);
    if (request.signal.aborted) return;
    if (!data.ok) throw new Error(data.message || "库存不可用");
    renderFindDbResults(data.items || [], data.message || "");
  } catch (err) {
    if (request.signal.aborted) return;
    renderFindDbResults([], "查询失败", String(err));
    state.findDbLoaded = false;
  } finally {
    if (findRequests.get("search") === request) findRequests.delete("search");
  }
}

async function runFindRfidScan() {
  const request = beginFindRequest("scan");
  cancelFindRequest("search");
  clearFindDetail("正在盘点…");
  setFindTab("rfid");
  $("findRfidCount").textContent = "盘点中...";
  state.findRfidRows = [];
  showInventoryStatus(null);
  renderFindList("findRfidResults", [], "rfid", "正在盘点…");
  try {
    const data = await readerRequest("/api/find/rfid", request.signal);
    if (request.signal.aborted) return;
    showInventoryStatus(data.inventory);
    if (!data.ok && !data.tags?.length) throw new Error(data.message || "读头不可用");
    renderFindRfidResults(data.tags || [], data.message || "");
  } catch (err) {
    if (request.signal.aborted) return;
    renderFindRfidResults([], "盘点失败", String(err));
  } finally {
    if (findRequests.get("scan") === request) findRequests.delete("scan");
  }
}

function logImageUrl(nameOrPath) {
  const text = String(nameOrPath || "").trim();
  if (!text) return "";
  const name = text.split(/[\\/]/).pop();
  return name ? `/logs/${encodeURIComponent(name)}?t=${Date.now()}` : "";
}

function renderLabelPreview(preview) {
  const panel = $("labelPreviewPanel");
  if (!preview) {
    panel.hidden = true;
    $("humanLabelPreview").removeAttribute("src");
    $("codeLabelPreview").removeAttribute("src");
    setText("labelPreviewEpc", "--");
    setText("labelPreviewUrl", "--");
    return;
  }
  panel.hidden = false;
  const human = logImageUrl(preview.human_preview_name || preview.human_preview);
  const code = logImageUrl(preview.code_preview_name || preview.code_preview);
  if (human) $("humanLabelPreview").src = human;
  else $("humanLabelPreview").removeAttribute("src");
  if (code) $("codeLabelPreview").src = code;
  else $("codeLabelPreview").removeAttribute("src");
  const payload = preview.rfid_payload || {};
  setText("labelPreviewTitle", preview.code ? `${preview.code} · 打印预览` : "打印预览");
  setText("labelPreviewEpc", payload.epc_code || payload.epc_hex_candidate || "--");
  setText("labelPreviewUrl", payload.url || "--");
}

async function fetchLabelPreview(pending) {
  if (!pendingCode(pending)) throw new Error("请先核对入库物品的正式资产编号。");
  const data = await submitTask("/api/label_preview", {}, pending);
  if (!data?.ok || !data.preview) return null;
  renderLabelPreview(data.preview);
  return data.preview;
}

function nullableMeasurement(id, label, allowZero = false) {
  const field = $(id);
  if (field.validity?.badInput) throw new Error(label + "必须是数字。");
  if (field.value === "") return null;
  const value = Number(field.value);
  if (!Number.isFinite(value) || value < 0 || (!allowZero && !value)) {
    throw new Error(label + (allowZero ? "不能为负数。" : "应大于零。"));
  }
  return value;
}

function collectPendingFields() {
  const fields = {
    name: $("fieldName").value.trim(),
    category: $("fieldCategory").value.trim(),
    manufacturer: $("fieldManufacturer").value.trim(),
    model: $("fieldModel").value.trim(),
    quantity: Number($("fieldQuantity").value),
    weight_g: nullableMeasurement("fieldWeight", "重量", true),
    width_mm: nullableMeasurement("fieldWidth", "宽度"),
    height_mm: nullableMeasurement("fieldHeight", "高度"),
    asset_code: $("fieldAssetCode").value.trim(),
    tags: $("fieldTags").value.trim(),
    confirmed_new_tags: [],
    suggested_location: $("fieldLocation").value.trim(),
    location_id: state.locationId,
    instance_id: state.locationInstance || state.instanceId,
    description: $("fieldDescription").value.trim(),
    reasoning: $("fieldReasoning").value.trim(),
  };
  if (fields.asset_code && !canonicalRfidText(fields.asset_code)) throw new Error("请使用十位资产编号，或留空自动分配。");
  if (!Number.isInteger(fields.quantity) || fields.quantity < 1) throw new Error("数量应为正整数。");
  if ((fields.width_mm === null) !== (fields.height_mm === null)) throw new Error("请同时填写宽度和高度，或同时留空。");
  return fields;
}

async function commitPending(pending) {
  if (!pending || state.hasCommitted) return;
  if (pending.commit_operation) {
    if (confirm("继续处理「" + pending.editable.name + "」的原入库操作？")) {
      await submitTask("/api/commit", {}, pending);
    }
    return;
  }
  const fields = collectPendingFields();
  if (!fields.name) throw new Error("请先填写物品名称。");
  if (!state.instanceId || state.homeboxConfigDirty || state.homeboxOptionsKey !== homeboxOptionsKey()) {
    throw new Error("Homebox 位置与标签尚未核实，请在 Homebox 面板刷新后再入库。");
  }
  resolveLocation(fields);
  const known = new Set(state.homeboxTags.map((row) => row.name || row));
  const tags = fields.tags.split(/[,，、/;；\n]+/).map((v) => v.trim()).filter(Boolean);
  const newTags = [...new Set(tags.filter((name) => !known.has(name)))];
  if (newTags.length) {
    if (!confirm("确认在 Homebox 新增以下标签？\n" + newTags.join("、") + "\n取消后可先编辑标签。")) return;
    fields.confirmed_new_tags = newTags;
  }
  const summary = [fields.name, fields.suggested_location || "未指定位置", fields.asset_code || "自动编号"];
  if (!confirm("确认写入 Homebox？\n" + summary.join(" · "))) return;
  const result = await submitTask("/api/commit", fields, pending);
  if (result?.ok && (fields.create_missing_location || newTags.length)) await loadHomeboxOptions(true);
}

function labelOutcome(pending) {
  const label = pending.label_result || {};
  const rfid = pending.rfid_result || {};
  const status = rfid.verified ? "回读通过" : rfid.written || rfid.error ? "待复核" : "未验证";
  return [
    alreadyQueued(pending, "human") ? "人读已排队" : "人读未排队",
    alreadyQueued(pending, "code") ? "编码已排队" : "编码未排队",
    "RFID " + status, label.error, rfid.error,
  ].filter(Boolean).join(" · ");
}

function alreadyQueued(pending, step) {
  const steps = pending.label_steps;
  return pending.label_result?.[step + "_queued"] ||
    (steps?.asset_code === pendingCode(pending) && steps?.[step]?.status === "queued");
}

function showConfirmedItem(id, pending) {
  const image = logImageUrl(pending.image_name || pending.source_image_name);
  const thumb = image ? '<img alt="待写签物品" src="' + escapeHtml(image) + '">' : "无照片";
  $(id).innerHTML = thumb + "<div><strong>" + escapeHtml(pending.editable?.name || "未命名") +
    "</strong><br>资产编号 " + escapeHtml(pendingCode(pending)) + "</div>";
}

function renderRfidConfirm(data, code) {
  const payload = data?.target_payload || {};
  const tags = data?.tags || [];
  const next = String(payload.epc_hex_candidate || "").toUpperCase();
  const prior = String(tags[0]?.epc || "").toUpperCase();
  const list = $("rfidTagList");
  $("rfidTargetCode").textContent = next || "未获取";
  if (!data.ok) {
    list.textContent = data.message || "盘点失败，请检查读头后重试。";
  } else if (!data.port || payload.epc_code !== code || asciiFromHex(next) !== code) {
    list.textContent = "读头、物品或拟写 EPC 与当前记录不符，请取消并核对。";
  } else if (tags.length !== 1) {
    list.textContent = tags.length ? "发现多个 EPC，请移走其他标签后重新盘点。" : "未发现标签，请重新盘点。";
  } else if (!/^(?:[0-9A-F]{2})+$/.test(prior)) {
    list.textContent = "原 EPC 无效，请重新盘点。";
  } else {
    const verify = prior === next;
    list.textContent = "原 EPC · " + prior + " · " + data.port + (verify ? " · 已是目标编码，本次仅补验 RFID" : "");
    $("rfidConfirmWrite").textContent = verify ? "确认补验" : "确认写入";
    return { rfid_target_epc: prior, rfid_new_epc: next, rfid_port: data.port };
  }
  return null;
}

function renderRfidProbePanel(data) {
  const panel = $("rfidProbePanel");
  const tags = data?.tags || [];
  setText("rfidConfigState", data?.message || (data?.ok ? `读到 ${tags.length} 个标签` : "探测失败"));
  if (!data?.ok) {
    panel.innerHTML = `<div class="rfid-empty">${escapeHtml(data?.message || "RFID 探测失败")}</div>`;
    return;
  }
  if (!tags.length) {
    panel.innerHTML = `<div class="rfid-empty">没有读到 RFID 标签</div>`;
    return;
  }
  const target = data.target_payload?.epc_code
    ? `<div class="rfid-probe-target"><span>当前待写入</span><strong>${escapeHtml(data.target_payload.epc_code)}</strong></div>`
    : "";
  panel.innerHTML = `
    ${target}
    <div class="rfid-tag-list">
      ${tags
        .map((tag) => {
          const epc = tag.epc || "--";
          const ascii = tag.epc_ascii ? `ASCII: ${escapeHtml(tag.epc_ascii)}` : "ASCII: --";
          const rssi = tag.rssi_dbm === null || tag.rssi_dbm === undefined ? "--" : `${tag.rssi_dbm} dBm`;
          return `
            <div class="rfid-choice rfid-probe-row">
              <span class="rfid-signal-dot"></span>
              <span>
                <strong>${escapeHtml(epc)}</strong>
                <span>${ascii} · Ant ${escapeHtml(tag.antenna ?? "--")}</span>
              </span>
              <span class="rfid-rssi">${escapeHtml(rssi)}</span>
            </div>
          `;
        })
        .join("")}
    </div>
  `;
}

function openRfidConfirm(pending) {
  const modal = $("rfidConfirmModal");
  const write = $("rfidConfirmWrite");
  const isolated = $("rfidIsolated");
  const refresh = $("rfidConfirmRefresh");
  let target = null;
  showConfirmedItem("rfidItem", pending);
  modal.hidden = false;
  return new Promise((resolve) => {
    const finish = (value) => {
      modal.hidden = true;
      state.closeDialog = null;
      $("rfidConfirmClose").onclick = write.onclick = refresh.onclick = isolated.onchange = null;
      resolve(value);
    };
    state.closeDialog = finish;
    $("rfidConfirmClose").onclick = () => finish(null);
    isolated.onchange = () => { write.disabled = !isolated.checked || !target; };
    write.onclick = () => {
      if (target && isolated.checked && !state.stale) finish(target);
    };
    refresh.onclick = async () => {
      refresh.disabled = isolated.disabled = write.disabled = true;
      isolated.checked = false;
      target = null;
      $("rfidTargetCode").textContent = "核对中…";
      $("rfidTagList").textContent = "正在盘点…";
      try {
        const data = await readerRequest("/api/rfid/inventory");
        if (state.closeDialog !== finish) return;
        target = renderRfidConfirm(data, pendingCode(pending));
        isolated.disabled = !target;
      } catch (err) {
        if (state.closeDialog === finish) $("rfidTagList").textContent = "盘点失败，请重试。";
      } finally {
        if (state.closeDialog === finish) refresh.disabled = false;
      }
    };
    refresh.onclick();
  });
}

function openLabelOptions(pending) {
  const modal = $("labelOptionsModal");
  const proceed = $("labelOptionsContinue");
  const printDefaults = fieldChecked("printPetLabels");
  setChecked("labelPrintPet", printDefaults && !alreadyQueued(pending, "human"));
  setChecked("labelPrintCode", printDefaults && !alreadyQueued(pending, "code"));
  setChecked("labelWriteRfid", fieldChecked("writeRfidTags") && !pending.rfid_result?.verified);
  showConfirmedItem("labelItem", pending);
  $("labelHistory").textContent = labelOutcome(pending) + "。重新勾选已排队的项目会再次打印。";
  modal.hidden = false;
  return new Promise((resolve) => {
    const inputs = [$("labelPrintPet"), $("labelPrintCode"), $("labelWriteRfid")];
    const update = () => { proceed.disabled = !inputs.some((input) => input.checked); };
    inputs.forEach((input) => { input.onchange = update; });
    update();
    const finish = (value) => {
      modal.hidden = true;
      state.closeDialog = null;
      $("labelOptionsClose").onclick = proceed.onclick = null;
      inputs.forEach((input) => { input.onchange = null; });
      resolve(value);
    };
    state.closeDialog = finish;
    $("labelOptionsClose").onclick = () => finish(null);
    proceed.onclick = () => {
      if (proceed.disabled) return;
      finish({
        print_pet_labels: inputs[0].checked || inputs[1].checked,
        print_human: inputs[0].checked,
        print_code: inputs[1].checked,
        write_rfid_tags: inputs[2].checked,
      });
    };
  });
}

async function writeLabels(pending) {
  const code = pendingCode(pending);
  if (!code) throw new Error("请先核对入库物品的正式资产编号。");
  const options = await openLabelOptions(pending);
  if (!options || state.stale) return;
  if (options.print_pet_labels && !await fetchLabelPreview(pending)) return;
  let target = {};
  if (options.write_rfid_tags) {
    target = await openRfidConfirm(pending);
    if (!target || state.stale) return;
  } else if (!confirm("确认打印「" + pending.editable.name + "」的 PET 标签？编号 " + code)) {
    return;
  }
  await submitTask("/api/write_labels", { ...options, ...target, asset_code: code }, pending);
}

// Access policy has its own version and owner. Never merge it into the
// workstation settings or overwrite an unsaved selection from the SSE feed.
const accessModes = new Map([
  ["lan", "同网段设备"],
  ["local", "仅本机"],
  ["allowlist", "指定 IPv4"],
]);
let accessRevision = null;
let accessRequest = 0;

function accessFeedback(message, status = "") {
  $("accessStatus").textContent = message || "";
  $("accessStatus").dataset.state = status;
}

function addAccessAddress(label, url) {
  const row = document.createElement("div");
  row.className = "access-address";
  const info = document.createElement("div");
  const name = document.createElement("small");
  name.textContent = label;
  const address = document.createElement("code");
  address.textContent = url;
  info.appendChild(name);
  info.appendChild(address);
  row.appendChild(info);
  const copy = document.createElement("button");
  copy.type = "button";
  copy.className = "mini-button";
  copy.textContent = "复制地址";
  copy.onclick = async () => {
    const request = accessRequest;
    try {
      await navigator.clipboard.writeText(url);
      if (request === accessRequest) accessFeedback("已复制 " + url, "success");
    } catch {
      if (request !== accessRequest) return;
      // HTTP LAN pages may not have access to the asynchronous Clipboard API.
      const selection = window.getSelection?.();
      selection?.selectAllChildren(address);
      accessFeedback("浏览器未授权自动复制，请长按地址或使用复制快捷键。");
    }
  };
  row.appendChild(copy);
  $("accessAddresses").appendChild(row);
}

function updateAccessMode() {
  $("accessList").hidden = $("accessMode").value !== "allowlist";
}

function displayAccess(data, saved) {
  const editable = data.can_edit === true && !!data.revision;
  accessRevision = editable ? data.revision : null;
  $("accessCurrent").textContent = "当前生效 · " + accessModes.get(data.mode);
  $("accessClient").textContent = "当前设备 " + (data.client_ip || "未知");
  $("accessAddresses").innerHTML = "";
  if (editable && data.local_url) addAccessAddress("本机入口", data.local_url);
  if (data.mode !== "local" || !data.local_url) {
    for (const network of data.networks || []) {
      const prefix = data.mode === "local" ? "本机入口" :
        data.mode === "allowlist" ? "仅指定设备 · " + network.cidr : "生效网段 · " + network.cidr;
      addAccessAddress(prefix, network.url);
    }
  }
  $("accessReadOnly").hidden = editable;
  $("accessReadOnly").textContent = "此处仅供查看。请在运行服务的电脑上通过" +
    (data.local_url ? " 127.0.0.1 本机入口" : "绑定的本机地址") + "修改设置。";
  $("accessEditor").hidden = !editable;
  $("accessSave").hidden = !editable;
  $("accessMode").value = data.mode;
  $("accessIPs").value = editable ? (data.allowed_ips || []).join("\n") : "";
  updateAccessMode();
  $("accessContent").hidden = false;
  accessFeedback([saved ? "访问设置已保存" : "", data.message].filter(Boolean).join(" · "), saved ? "success" : "");
}

function clearAccess() {
  accessRequest++;
  accessRevision = null;
  $("accessContent").hidden = $("accessEditor").hidden = $("accessSave").hidden = true;
  $("accessIPs").value = "";
  $("accessAddresses").innerHTML = "";
  accessFeedback("");
}

function accessPayload() {
  const mode = $("accessMode").value;
  if (!accessModes.has(mode)) throw new Error("请选择访问范围。");
  const ips = new Set();
  if (mode === "allowlist") {
    const lines = $("accessIPs").value.split(/\r?\n/);
    lines.forEach((line, index) => {
      const ip = line.trim();
      if (!ip) return;
      const parts = ip.split(".");
      if (parts.length !== 4 || parts.some((part) => !/^(0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255)) {
        throw new Error("第 " + (index + 1) + " 行的 IPv4 地址无效，每行请只填一个地址。");
      }
      ips.add(ip);
    });
    if (!ips.size) throw new Error("请至少填写一个同网段设备的 IPv4 地址。");
  }
  return { mode, allowed_ips: Array.from(ips), revision: accessRevision };
}

async function requestAccess(save = false) {
  if (save && (!accessRevision || $("accessSave").disabled)) return;
  if (!save) clearAccess();
  const request = ++accessRequest;
  const controls = ["accessMode", "accessIPs", "accessSave", "accessRefresh"];
  for (const id of controls) $(id).disabled = true;
  accessFeedback(save ? "正在保存…" : "正在读取访问设置…");
  try {
    const options = save ? {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(accessPayload()),
    } : { cache: "no-store" };
    const response = await fetch("/api/access", options);
    const data = await response.json();
    if (request !== accessRequest) return;
    if (!response.ok || !data.ok || !accessModes.has(data.mode)) {
      accessFeedback(data.message || "访问设置不可用，请重新读取。", "error");
      return;
    }
    displayAccess(data, save);
  } catch (err) {
    if (request !== accessRequest) return;
    accessFeedback(err instanceof Error && !(err instanceof TypeError) && !(err instanceof SyntaxError)
      ? err.message : "连接异常，请重新读取以核对生效范围。", "error");
  } finally {
    if (request === accessRequest) {
      for (const id of controls) $(id).disabled = false;
    }
  }
}

function attachHandlers() {
  $("accessOpen").addEventListener("click", () => {
    $("accessDialog").showModal();
    return requestAccess();
  });
  $("accessClose").addEventListener("click", () => $("accessDialog").close());
  $("accessDialog").addEventListener("close", clearAccess);
  $("accessRefresh").addEventListener("click", () => requestAccess());
  $("accessSave").addEventListener("click", () => requestAccess(true));
  $("accessMode").addEventListener("change", () => {
    updateAccessMode();
    accessFeedback("更改尚未保存。");
  });
  $("accessIPs").addEventListener("input", () => accessFeedback("更改尚未保存。"));
  $("themeToggle").addEventListener("click", toggleTheme);
  document.querySelectorAll("[data-app-mode]").forEach((button) => {
    button.addEventListener("click", () => setAppMode(button.dataset.appMode || "intake"));
  });
  document.querySelectorAll(".module-tab").forEach((tab) => {
    tab.addEventListener("click", () => setActiveModule(tab.dataset.module || "overview"));
  });
  document.querySelectorAll('input[name="ollamaTarget"]').forEach((el) => {
    el.addEventListener("change", updateOllamaControls);
  });
  $("cloudProvider").addEventListener("change", () => {
    $("cloudApiKey").value = "";
    $("cloudApiBase").value = defaultCloudBase(fieldValue("cloudProvider", "openai"));
    updateOllamaControls();
  });
  $("cloudApiBase").addEventListener("input", () => { $("cloudApiKey").value = ""; });
  ["cloudApiBase", "cloudApiKey", "ollamaLanHost"].forEach((id) => {
    $(id).addEventListener("change", () => {
      refreshModels();
      scheduleSaveRuntimeConfig();
    });
  });
  $("refreshModels").addEventListener("click", () => refreshModels());
  $("refreshHomeboxOptions").addEventListener("click", () =>
    state.homeboxConfigDirty ? saveRuntimeConfig() : loadHomeboxOptions(true));
  $("findSearch").addEventListener("click", runFindSearch);
  $("findRfidScan").addEventListener("click", runFindRfidScan);
  $("findClear").addEventListener("click", () => {
    resetFindRequests();
    $("findQuery").value = "";
    state.findDbRows = [];
    state.findRfidRows = [];
    state.findDbLoaded = false;
    $("findCount").textContent = "--";
    $("findRfidCount").textContent = "未盘点";
    showInventoryStatus(null);
    $("findResults").innerHTML = `<div class="empty-state">输入关键词搜索数据库</div>`;
    $("findRfidResults").innerHTML = `<div class="empty-state">点击扫 RFID 读取附近标签</div>`;
    setFindTab("db");
    clearFindDetail();
  });
  document.querySelectorAll("[data-find-tab]").forEach((button) => {
    button.addEventListener("click", () => {
      resetFindRequests();
      setFindTab(button.dataset.findTab || "db", true);
    });
  });
  $("findQuery").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) runFindSearch();
  });
  $("findResults").addEventListener("click", (event) => {
    const button = event.target.closest("[data-find-index]");
    if (!button) return;
    selectFindRow(button.dataset.findSource || "db", Number(button.dataset.findIndex));
  });
  $("findRfidResults").addEventListener("click", (event) => {
    const button = event.target.closest("[data-find-index]");
    if (!button) return;
    selectFindRow(button.dataset.findSource || "rfid", Number(button.dataset.findIndex));
  });
  $("findOpenHomebox").addEventListener("click", () => {
    if (state.findSelectedUrl) window.open(state.findSelectedUrl, "_blank", "noopener");
  });
  $("findTrackRfid").addEventListener("click", toggleFindRfidTracking);
  [
    "mode",
    "model",
    "modelManual",
    "tokens",
    "imageSize",
    "scalePort",
    "scaleBaud",
    "rfidPort",
    "auxCameraEnabled",
    "auxCameraIndex",
    "auxCameraBackend",
    "auxCameraWidth",
    "auxCameraHeight",
    "auxCameraCenterCrop",
    "auxCameraAutoExposure",
    "auxCameraWarmup",
    "printPetLabels",
    "writeRfidTags",
  ].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener("change", scheduleSaveRuntimeConfig);
  });
  $("model").addEventListener("change", () => {
    $("modelManual").value = $("model").value;
    scheduleSaveRuntimeConfig();
  });
  ["homeboxConfigUrl", "homeboxUsername", "homeboxPassword", "homeboxToken"].forEach((id) => {
    $(id).addEventListener("input", () => {
      if (id === "homeboxConfigUrl") {
        $("homeboxPassword").value = "";
        $("homeboxToken").value = "";
      }
      state.optionsRequest++;
      state.homeboxConfigDirty = true;
      state.homeboxOptionsKey = "";
      state.homeboxLocations = [];
      state.homeboxTags = [];
      syncEditorOptionControls();
    });
    $(id).addEventListener("change", scheduleSaveRuntimeConfig);
  });
  $("fieldTagSelect").addEventListener("change", addSelectedHomeboxTag);
  $("fieldLocationSelect").addEventListener("change", applySelectedHomeboxLocation);
  $("fieldLocation").addEventListener("input", clearLocationId);

  $("editor").addEventListener("input", () => {
    if (canEdit()) state.dirty = true;
  });
  const mayReplace = () => !state.dirty ||
    confirm("表单修改尚未存档。继续会丢失这些修改，取消后可以先点「存档」。仍要继续吗？");
  $("reloadTask").addEventListener("click", () => {
    if (!state.dirty || confirm("载入最新任务会丢失当前页面尚未存档的修改，确定继续吗？")) {
      window.location.reload();
    }
  });
  const onAction = (id, action, needsConfig = true) =>
    $(id).addEventListener("click", () => runIntake(action, needsConfig));
  onAction("capture", () => {
    if (mayReplace()) return submitTask("/api/action", modePayload({ action: "capture" }));
  });
  onAction("identifySelection", async (snapshot) => {
    if (!state.imageReady || !state.task.capture_id) throw new Error("请先完成拍照。");
    if (!mayReplace()) return;
    ensureDefaultSelection();
    if (selectedOllamaTarget() === "cloud" && !confirm(
      "向 " + aiEndpointLabel() + " 发送框选目标裁图、可用测量值与标签候选？不发送整图、辅助图和库位。"
    )) return;
    await submitTask("/api/action", modePayload({
      ...guardFor(snapshot),
      action: "identify_selection",
      capture_id: state.task.capture_id,
      bbox: clampSelection(state.selection),
      reexpose: true,
    }));
  });
  $("resetSelection").addEventListener("click", resetSelection);
  onAction("labelPreviewButton", fetchLabelPreview);
  onAction("labelPreviewRefresh", fetchLabelPreview);
  $("importRecord").addEventListener("click", () => $("recordFile").click());
  $("recordFile").addEventListener("change", (event) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    return runIntake(async () => {
      if (!mayReplace()) return;
      if (/^orbit_scan_[a-zA-Z0-9_-]{1,100}\.json$/.test(file.name)) {
        // The server uses its own capture manifest and checks all photo hashes.
        await submitTask("/api/load_pending", { result_name: file.name });
      } else {
        const record = JSON.parse(await file.text());
        await submitTask("/api/import_intake_record", { record });
      }
    }, false);
  });
  onAction("scanWrite", commitPending);
  onAction("labelWrite", writeLabels);
  onAction("savePending", (pending) => {
    const editable = !state.hasCommitted && !pending.commit_operation ? collectPendingFields() : null;
    return submitTask("/api/save_intake_record", editable ? { editable } : {}, pending);
  }, false);
  onAction("discardPending", (pending) => {
    if (confirm("清除当前记录？未存档的表单修改将丢失。")) {
      return submitTask("/api/discard_pending", {}, pending);
    }
  }, false);
  onAction("diagnose", () => submitTask("/api/action", modePayload({ action: "diagnose" })));
  onAction("restartOllama", () => submitTask("/api/action", { action: "ollama_restart" }));
  onAction("cancel", () => submitTask("/api/cancel", { task_id: state.task.id }), false);
  $("rfidProbe").addEventListener("click", async () => {
    const data = await readerRequest("/api/rfid/inventory").catch((err) => ({ ok: false, message: String(err) }));
    appendLog(data.message || (data.ok ? "RFID 探测完成" : "RFID 探测失败"));
    renderRfidProbePanel(data);
  });
  $("rfidRelease").addEventListener("click", async () => {
    const data = await readerRequest("/api/rfid/release").catch((err) => ({ ok: false, message: String(err) }));
    $("rfidProbePanel").textContent = data.message || "串口占用检查结束";
  });
  $("cameraProbe").addEventListener("click", async () => {
    const img = $("cameraProbeImage");
    img.hidden = true;
    if (!await configReady()) return;
    const data = await post("/api/camera/probe");
    appendLog(data.message || JSON.stringify(data));
    if (data.ok && data.image) {
      img.src = logImageUrl(data.image);
      img.hidden = false;
    }
  });
  $("clearLogs").addEventListener("click", () => {
    state.lastLogs = "";
    $("logBox").textContent = "";
  });
}

async function pollFallback() {
  if (state.eventReady) return;
  try {
    const data = await fetch("/api/status", { cache: "no-store" }).then((r) => r.json());
    if (!state.eventReady) render(data);
  } catch (err) {
    appendLog(`状态刷新失败: ${err}`);
  }
}

function connectEvents() {
  const source = new EventSource("/api/events");
  source.onopen = () => {
    state.eventReady = true;
  };
  source.onmessage = (event) => {
    state.eventReady = true;
    render(JSON.parse(event.data));
  };
  source.onerror = () => {
    state.eventReady = false;
  };
  setInterval(pollFallback, 2000);
}

initTheme();
attachHandlers();
attachSelectionHandlers();
setAppMode("intake");
setEditorEnabled(false, true);
setBusy();
connectEvents();
pollFallback();
