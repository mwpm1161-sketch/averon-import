const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const appPath = process.argv[2];
const app = fs.readFileSync(appPath, "utf8");
const guardStart = app.indexOf("function isCurrentOneCHistoryRequest(");
const guardEnd = app.indexOf("function cancelDocumentNavigation(", guardStart);
const fieldsStart = app.indexOf("const ONE_C_HISTORY_FIELDS =");
const fieldsEnd = app.indexOf("function setOneCHistoryMessage(", fieldsStart);
const lifecycleStart = app.indexOf("async function loadOneCHistoryStatus(");
const lifecycleEnd = app.indexOf("function updateSourcingProviderFields(", lifecycleStart);
assert(guardStart >= 0 && guardEnd > guardStart, "request guard source was not found");
assert(fieldsStart >= 0 && fieldsEnd > fieldsStart, "1C import field contract was not found");
assert(lifecycleStart >= 0 && lifecycleEnd > lifecycleStart, "1C lifecycle source was not found");

const status = { active_import: null, profiles: [], activity: { replacement_allowed: true } };
const user = { role: "USER", capabilities: { settings: false, one_c_history_import: true } };
const state = {
  authState: "authenticated",
  currentUser: user,
  oneCHistory: { status: null, preview: null, analysisReady: false, busy: false, requestGeneration: 7 },
};
const calls = [];
const responses = [];
const renderEvents = [];
const nodes = new Map();
const sourcingStatusRefreshes = [];

function node(selector) {
  if (!nodes.has(selector)) {
    nodes.set(selector, {
      value: selector === "#one-c-history-sheet" ? "Purchases" : "",
      files: selector === "#one-c-history-file" ? [{ name: "report.xlsx" }] : [],
      checked: false,
      hidden: false,
      disabled: false,
      textContent: "",
      className: "",
      options: [],
      children: [],
      replaceChildren(...children) { this.children = children; this.options = []; },
      append(...children) { this.children.push(...children); },
      add(option) { this.options.push(option); },
    });
  }
  return nodes.get(selector);
}

class FakeFormData {
  constructor() { this.values = []; }
  append(...value) { this.values.push(value); }
}

class FakeOption {
  constructor(text, value) { this.textContent = text; this.value = value; }
}

function mappingSelects(selector) {
  const containerSelector = selector.startsWith("#one-c-history-group-mappings")
    ? "#one-c-history-group-mappings" : "#one-c-history-mappings";
  return node(containerSelector).children.map((wrapper) => wrapper.children[1]);
}

async function api(path, options) {
  calls.push({ path, options });
  assert(responses.length, `unexpected API call: ${path}`);
  const response = responses.shift();
  if (response instanceof Error) throw response;
  return typeof response === "function" ? response(path, options) : response;
}

const context = vm.createContext({
  state,
  api,
  $: node,
  $$: mappingSelects,
  document: { createElement: (tagName) => ({ tagName, dataset: {}, children: [], options: [], append(...children) { this.children.push(...children); }, add(option) { this.options.push(option); } }) },
  Option: FakeOption,
  FormData: FakeFormData,
  URLSearchParams,
  encodeURIComponent,
  window: { confirm: () => true },
  toast: (...args) => renderEvents.push(["toast", ...args]),
  setOneCHistoryMessage: (...args) => renderEvents.push(["message", ...args]),
  formatSourcingHistoryDate: (value) => value || "",
  loadSourcingHistoryStatus: async () => { sourcingStatusRefreshes.push(true); },
});

vm.runInContext(
  app.slice(fieldsStart, fieldsEnd) + "\n" + app.slice(guardStart, guardEnd) + "\n" + app.slice(lifecycleStart, lifecycleEnd),
  context,
  { filename: "app.js:one-c-history-lifecycle" },
);

context.renderOneCHistoryStatus = () => renderEvents.push(["status-render"]);
context.renderOneCHistoryPreview = (preview) => {
  state.oneCHistory.preview = preview;
  state.oneCHistory.analysisReady = !preview.mapping_required;
  node("#one-c-history-preview-panel").hidden = false;
  context.renderOneCHistoryMapping(preview.group_headers || preview.headers, preview.group_field_mapping || {}, "#one-c-history-group-mappings");
  context.renderOneCHistoryMapping(preview.headers, preview.event_field_mapping || preview.field_mapping || {});
  renderEvents.push(["preview-render", preview.preview_id]);
};
context.renderOneCHistorySummary = () => {};

const preview = {
  preview_id: "user-preview-1", mapping_required: true, sheet_name: "Purchases",
  sheet_names: ["Purchases"], header_row: 4, group_header_row: 3,
  event_header_row: 4, layout_type: "hierarchical_grouped", field_mapping: {},
  headers: ["Name", "Склад", "Склад"], group_headers: ["Code", "Name"],
  group_field_mapping: { item_code: 0, item_name: 1 }, event_field_mapping: { item_name: null, warehouse: null },
  summary: {}, sample: [],
};
const nextPreview = {
  ...preview, preview_id: "user-preview-2", mapping_required: false,
  field_mapping: { item_name: 0, warehouse: 2 },
  event_field_mapping: { item_name: 0, warehouse: 2 },
};

async function main() {
  assert.equal(user.capabilities.settings, false);
  assert.equal(user.capabilities.one_c_history_import, true);

  responses.push({ ...status, revision: "status-for-user" });
  await context.loadOneCHistoryStatus();
  assert.equal(state.oneCHistory.status.revision, "status-for-user", "USER status response must be accepted");

  responses.push(preview);
  await context.startOneCHistoryPreview();
  assert.equal(state.oneCHistory.preview.preview_id, preview.preview_id, "USER preview must be accepted and rendered");
  assert(renderEvents.some((event) => event[0] === "preview-render" && event[1] === preview.preview_id));
  assert.equal(state.oneCHistory.busy, false, "preview completion must clear busy");
  const eventFields = node("#one-c-history-mappings").children;
  const warehouseControl = eventFields.map((wrapper) => wrapper.children[1])
    .find((select) => select.dataset.oneCHistoryField === "warehouse");
  assert(warehouseControl, "ambiguous event warehouse must have a manual mapping selector");
  assert.deepEqual(warehouseControl.options.slice(1).map((option) => option.textContent), ["1. Name", "2. Склад", "3. Склад"]);
  assert(!node("#one-c-history-group-mappings").children.some((wrapper) => wrapper.children[1].dataset.oneCHistoryField === "warehouse"),
    "warehouse must never appear as a group-level mapping");

  responses.push({
    sheet_name: "Purchases", header_row: 4, group_header_row: 3,
    event_header_row: 4, headers: ["Name", "Склад", "Склад"], field_mapping: { item_name: null },
    group_headers: ["Code", "Name"], group_field_mapping: { item_code: 0, item_name: 1 },
    event_field_mapping: { item_name: null, warehouse: null },
    layout_type: "hierarchical_grouped",
  });
  await context.inspectOneCHistorySheet();
  assert.equal(state.oneCHistory.preview.sheet_name, "Purchases", "USER inspect response must be accepted");
  const inspectedWarehouse = node("#one-c-history-mappings").children.map((wrapper) => wrapper.children[1])
    .find((select) => select.dataset.oneCHistoryField === "warehouse");
  inspectedWarehouse.value = "2"; // USER chooses the second duplicate warehouse column.
  assert.equal(context.oneCHistoryMappingPayload().warehouse, 2);
  assert(!Object.hasOwn(context.oneCHistoryMappingPayload("#one-c-history-group-mappings"), "warehouse"));

  responses.push(nextPreview);
  await context.analyzeOneCHistoryMapping();
  assert.equal(state.oneCHistory.analysisReady, true, "USER analyze response must be accepted");
  assert.equal(state.oneCHistory.busy, false, "analysis completion must clear busy");
  const analyzeCall = calls.find((call) => call.path.endsWith("/mapping"));
  const analyzedMapping = JSON.parse(analyzeCall.options.body);
  assert.equal(analyzedMapping.event_field_mapping.warehouse, 2, "manual warehouse selection is sent to analysis");
  assert(!Object.hasOwn(analyzedMapping.group_field_mapping, "warehouse"));

  let completeImport;
  responses.push(() => new Promise((resolve) => { completeImport = resolve; }));
  responses.push({ ...status, revision: "after-import" });
  const importPromise = context.importOneCHistory();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(state.oneCHistory.preview.preview_id, nextPreview.preview_id, "preview remains until terminal import success");
  assert.equal(state.oneCHistory.busy, true);
  completeImport({ status: "succeeded", idempotent: false });
  await importPromise;
  const importCall = calls.find((call) => call.path === "/api/one-c-history/imports");
  const importedMapping = JSON.parse(importCall.options.body);
  assert.equal(importedMapping.event_field_mapping.warehouse, 2, "manual warehouse selection is sent to import");
  assert(!Object.hasOwn(importedMapping.group_field_mapping, "warehouse"));
  assert.equal(importedMapping.save_profile, false, "USER cannot save import profiles");
  assert.equal(state.oneCHistory.preview, null, "successful import consumes the preview");
  assert.equal(state.oneCHistory.busy, false);
  assert.equal(state.oneCHistory.status.revision, "after-import", "success refreshes history status");
  assert.equal(sourcingStatusRefreshes.length, 1, "success refreshes sourcing status");

  state.oneCHistory.preview = { ...nextPreview, preview_id: "retry-preview" };
  state.oneCHistory.analysisReady = true;
  state.oneCHistory.status = status;
  const busy = new Error("История 1С сейчас используется в подборе.");
  busy.code = "ONE_C_HISTORY_IN_USE";
  responses.push(busy);
  responses.push({ ...status, revision: "after-busy" });
  await context.importOneCHistory();
  assert.equal(state.oneCHistory.preview.preview_id, "retry-preview", "busy 409 must preserve the prepared preview");
  assert.equal(state.oneCHistory.analysisReady, true, "busy 409 must preserve analysis");
  assert.equal(state.oneCHistory.busy, false, "busy 409 must clear busy");
  assert.equal(node("#one-c-history-import").disabled, false, "retry remains enabled after status refresh");
  assert.equal(state.oneCHistory.status.revision, "after-busy");

  state.currentUser = { role: "USER", capabilities: { settings: false, one_c_history_import: false } };
  state.oneCHistory.status = null;
  responses.push({ ...status, revision: "must-be-discarded" });
  await context.loadOneCHistoryStatus();
  assert.equal(state.oneCHistory.status, null, "a user without the capability must not accept the response");

  state.currentUser = { role: "ADMIN", capabilities: { settings: true, one_c_history_import: true } };
  responses.push({ ...status, revision: "admin-status" });
  await context.loadOneCHistoryStatus();
  assert.equal(state.oneCHistory.status.revision, "admin-status", "ADMIN lifecycle remains admitted");

  const knownCallCount = calls.length;
  state.oneCHistory.preview = { ...nextPreview, structure_plan_required: false };
  await context.analyzeOneCHistoryStructureWithAI();
  assert.equal(calls.length, knownCallCount, "known formats must never call the structure AI endpoint");

  const unknownPreview = {
    ...preview, preview_id: "qwen-preview", mapping_required: true,
    structure_plan_required: true, structure_plan_confirmed: false,
    structure_ai: { enabled: true, available: true },
  };
  state.oneCHistory.preview = unknownPreview;
  state.oneCHistory.structurePlanInspection = null;
  state.oneCHistory.structureImportRequest = null;
  state.oneCHistory.structurePlanCandidateOnServer = false;
  state.oneCHistory.analysisReady = false;
  const candidateAnswer = {
    status: "candidate_verified_for_human_confirmation",
    source_sha256: "s".repeat(64), plan_sha256: "p".repeat(64), snapshot_activation_allowed: false,
    review_sections: [{
      start_row: 1, end_row: 3, layout_type: "flat",
      mappings: [{ role: "event", label: "Цена из источника", header_cell: "E1", column_label: "E", column_index: 5, header_text: "Unit cost" }],
      sample_rows: [{ source_row: 2, cells: [{ coordinate: "E2", value: "10" }] }],
    }],
  };
  responses.push(candidateAnswer);
  await context.analyzeOneCHistoryStructureWithAI();
  assert.equal(state.oneCHistory.structurePlanInspection.status, "candidate_verified_for_human_confirmation");
  assert.equal(state.oneCHistory.structurePlanCandidateOnServer, true);
  assert.equal(node("#one-c-history-structure-ai-confirm").disabled, false, "a verified plan needs a separate explicit confirmation");
  const firstInspection = state.oneCHistory.structurePlanInspection;
  responses.push({ ...candidateAnswer });
  await context.analyzeOneCHistoryStructureWithAI();
  assert.equal(state.oneCHistory.structurePlanInspection.plan_sha256, firstInspection.plan_sha256, "retry retrieves the same server-checked candidate");
  assert.equal(node("#one-c-history-structure-ai-confirm").disabled, false, "cached review remains confirmable");
  const qwenCall = calls.find((call) => call.path.endsWith("/structure-plan/qwen"));
  assert.equal(qwenCall.options.method, "POST");
  assert.equal(qwenCall.options.body, undefined, "the client cannot submit a plan or financial values to Qwen endpoint");

  const structureImport = {
    preview_id: "qwen-preview", sheet_name: "Purchases", header_row: 1,
    group_header_row: null, event_header_row: 1, layout_type: "flat",
    field_mapping: { item_name: 1, quantity: 3, reported_unit_price_gross: 4 },
    group_field_mapping: {}, event_field_mapping: { item_name: 1, quantity: 3, reported_unit_price_gross: 4 },
    item_name_parse_strategy: "none", structure_source_sha256: "s".repeat(64), structure_plan_sha256: "p".repeat(64),
  };
  responses.push({
    status: "structure_confirmed_for_import_review", snapshot_activation_allowed: false,
    import_request: structureImport, preview: { summary: { event_count: 1 }, sample: [] },
  });
  await context.confirmOneCHistoryStructurePlan();
  assert.equal(state.oneCHistory.structureImportRequest.structure_plan_sha256, "p".repeat(64));
  assert.equal(state.oneCHistory.analysisReady, true, "structure confirmation prepares but does not activate import");
  assert.equal(node("#one-c-history-structure-ai-confirm").disabled, true, "the same structure cannot be confirmed twice");

  responses.push({ status: "succeeded", idempotent: false });
  responses.push({ ...status, revision: "after-qwen-import" });
  await context.importOneCHistory();
  const qwenImportCall = calls.find((call) => call.path === "/api/one-c-history/imports" && JSON.parse(call.options.body).structure_plan_sha256);
  assert(qwenImportCall, "final import must use the server-confirmed structure binding");
  assert.equal(JSON.parse(qwenImportCall.options.body).structure_source_sha256, "s".repeat(64));
  assert.equal(state.oneCHistory.preview, null, "final import consumes the structurally confirmed preview");
  assert.equal(state.oneCHistory.busy, false);

  state.oneCHistory.preview = { ...unknownPreview, preview_id: "manual-fallback-preview" };
  state.oneCHistory.structurePlanInspection = candidateAnswer;
  state.oneCHistory.structurePlanCandidateOnServer = true;
  state.oneCHistory.structureImportRequest = { structure_plan_sha256: "stale" };
  context.invalidateOneCHistoryStructureAIReviewForManualEdit();
  assert.equal(state.oneCHistory.structureImportRequest, null, "manual edits discard any stale import binding");
  assert.equal(state.oneCHistory.structurePlanInspection, null, "manual edits hide the old AI review");
  assert.match(node("#one-c-history-structure-ai-status").textContent, /заново через «Предпросмотр»/i);
  const callsBeforeManualFallback = calls.length;
  await context.analyzeOneCHistoryMapping();
  assert.equal(calls.length, callsBeforeManualFallback, "manual fallback requires a fresh preview after a server candidate exists");

  state.oneCHistory.preview = { ...unknownPreview, preview_id: "lost-response-preview" };
  state.oneCHistory.preview.structure_plan_confirmed = false;
  state.oneCHistory.structurePlanInspection = null;
  state.oneCHistory.structurePlanCandidateOnServer = false;
  responses.push(new Error("simulated lost HTTP response"));
  await context.analyzeOneCHistoryStructureWithAI();
  assert.equal(state.oneCHistory.structurePlanInspection, null, "a lost response does not manufacture a client candidate");
  responses.push({ ...candidateAnswer });
  await context.analyzeOneCHistoryStructureWithAI();
  assert.equal(state.oneCHistory.structurePlanInspection.status, "candidate_verified_for_human_confirmation", "retry restores a candidate already held by the server");

  const stalePreview = { ...unknownPreview, preview_id: "stale-qwen-preview", structure_plan_confirmed: false };
  state.oneCHistory.preview = stalePreview;
  state.oneCHistory.analysisReady = false;
  state.oneCHistory.structurePlanInspection = null;
  state.oneCHistory.structurePlanCandidateOnServer = false;
  let finishStaleRequest;
  responses.push(() => new Promise((resolve) => { finishStaleRequest = resolve; }));
  const stalePromise = context.analyzeOneCHistoryStructureWithAI();
  await new Promise((resolve) => setImmediate(resolve));
  responses.push({ ...preview, preview_id: "replacement-preview", structure_plan_required: true, structure_plan_confirmed: false, structure_ai: { enabled: true, available: true } });
  const replacePromise = context.startOneCHistoryPreview();
  await replacePromise;
  finishStaleRequest({ status: "candidate_verified_for_human_confirmation", plan_sha256: "stale" });
  await stalePromise;
  assert.equal(state.oneCHistory.preview.preview_id, "replacement-preview");
  assert.equal(state.oneCHistory.structurePlanInspection, null, "a late AI response must not replace the current preview candidate");
  assert.equal(node("#one-c-history-structure-ai-run").disabled, false,
    "the AI action must become available as soon as a structural preview is rendered");
  state.oneCHistory.busy = false;

  responses.push({ status: "timeout" });
  await context.analyzeOneCHistoryStructureWithAI();
  assert.match(node("#one-c-history-structure-ai-status").textContent, /сетевое ожидание/i);
  assert.equal(state.oneCHistory.preview.preview_id, "replacement-preview", "AI failure keeps the current preview for manual mapping or retry");

  assert(calls.some((call) => call.path === "/api/one-c-history/previews"));
  assert(calls.some((call) => call.path.includes("/sheets/Purchases")));
  assert(calls.some((call) => call.path.endsWith("/mapping")));
  assert(calls.some((call) => call.path === "/api/one-c-history/imports"));
  assert.equal(responses.length, 0, "all planned responses should be consumed");
  console.log("PASS: capability-scoped 1C request lifecycle");
}

main().catch((error) => {
  console.error(error.stack || error);
  process.exitCode = 1;
});
