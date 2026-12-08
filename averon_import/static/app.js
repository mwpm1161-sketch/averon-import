function createSourcingState(overrides = {}) {
  return {
    row: null,
    result: null,
    projectFilter: "all",
    sourceMode: "provider_only",
    historyStatus: null,
    historyStatusLoaded: false,
    historyStatusGeneration: 0,
    historyStatusPromise: null,
    sourceModeTouched: false,
    modeChangedAfterResult: false,
    requestGeneration: 0,
    modalPhase: "closed",
    modalContext: "none",
    reviewDetailNavigation: {sourceRowId:null, showCompletion:false, showEarlierActionableHint:false, requestPending:false},
    fuzzyConfirmation: null,
    manualHistorySearch: null,
    manualHistoryConfirmation: null,
    pendingSourcing: null,
    activeSubmission: null,
    providerSelectionEnabled: false,
    providerSelectionProviders: new Set(),
    providerSelectionCapabilities: null,
    providerSelectionCapabilitiesPromise: null,
    ...overrides,
  };
}

const state = {
  config: null,
  document: null,
  selectedPages: new Set(),
  aiFirst: {mode:"standard",previousPages:null,data:null,page:1,selectedRows:new Set(),retryPages:new Set(),exportPages:new Set(),locatorRequestId:0,jobId:null,addRowOpen:false,addRowValues:{}},
  previewPage: null,
  crop: null,
  cropSelecting: false,
  pageInspection: {documentId:null,page:null,zoom:1,fitWidth:true,requestId:0},
  rows: [],
  result: null,
  rowIndexes: {byId: new Map(), byPage: new Map(), byPageRefs: new Map()},
  renderedRowById: new Map(),
  activeRowId: null,
  zoom: 1,
  dirty: false,
  exportOrder: [],
  exportSelected: new Set(),
  ocrMode: "standard",
  ocrHealth: null,
  aiProvider: "off",
  reviewFilter: "",
  settings: null,
  oneCHistory: {status:null, preview:null, analysisReady:false, busy:false, requestGeneration:0, structurePlanInspection:null, structureImportRequest:null, structurePlanCandidateOnServer:false},
  sourcing: createSourcingState(),
  sourcingHealth: null,
  currentUser: null,
  authMode: null,
  authState: "checking",
  authGeneration: 0,
  bootComplete: false,
  documentNavigationGeneration: 0,
  documentNavigationController: null,
  documentNavigationKind: null,
  performanceCounters: {
    httpRequests: 0,
    responseBytes: 0,
    lastResponseType: "",
    fullTableRenders: 0,
    rowPatches: 0,
  },
  tableSearchTimer: null,
  reviewMutationQueues: new Map(),
  loginSubmitting: false,
  users: {
    items: [],
    limit: 25,
    offset: 0,
    hasNext: false,
    listRequest: 0,
    loading: false,
    mutating: false,
    selectedUser: null,
  },
  support: {
    pendingIncident: null,
    contextualPendingIncident: null,
    reportMode: null,
    sending: false,
    submissionGeneration: 0,
    admin: {
      reports: [],
      selectedReport: null,
      selectedSnapshot: null,
      statusFilter: "OPEN",
      limit: 25,
      offset: 0,
      listRequest: 0,
      detailRequest: 0,
      snapshotRequest: 0,
      snapshotRequested: false,
      snapshotRowsShown: 0,
    },
  },
  recentDocuments: [],
  recentExcelTenders: [],
  recentExcelTendersActiveCount: 0,
  recentExcelTendersLimit: null,
  recentExcelTendersError: null,
  recentExcelTendersRequest: 0,
  pendingDocumentDelete: null,
  manual: {active: false, rows: []},
  excelTender: {previewId:null,jobId:null,pollGeneration:0,preview:null,workspace:null,selectedIds:new Set(),filterTimer:null,sourcingActive:false,exportActive:false,exportJobId:null,selectedExportRunId:null,latestRuns:[],latestExports:[],selectedExportId:null,historyDecisionRevision:0,historyDecisionDigest:null,multiProviderEnabled:false,multiProviderProviders:new Set(),multiProviderCapabilities:null,multiProviderCapabilitiesPromise:null,multiProviderCapabilitiesTenderId:null,multiProviderCapabilitiesUserId:null},
};

const CRITICAL_FIELDS = ["quantity", "unit", "mass"];
const CRITICAL_LABELS = {quantity:"Количество", unit:"Единица", mass:"Масса"};
const MANUAL_DRAFT_KEY = "averonManualTenderDraft";
const EXCEL_TENDER_VIEW_KEY = "averonExcelTenderView";
const MANUAL_FIELDS = ["name", "type_mark", "manufacturer", "code", "quantity", "unit"];
let authBootPromise = null;
let authBootGeneration = null;
const PAGE_INSPECTION_MIN_ZOOM = 0.2;
const PAGE_INSPECTION_MAX_ZOOM = 2.4;
const PAGE_INSPECTION_ZOOM_STEP = 0.2;

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function toast(message, type = "") {
  const node = document.createElement("div");
  node.className = `toast ${type}`;
  node.textContent = message;
  $("#toast-root").appendChild(node);
  setTimeout(() => node.remove(), 4200);
}

class ApiError extends Error {
  constructor(message, {status = 0, code = null, incidentId = null, reportable = false, payload = null} = {}) {
    super(message || "Ошибка запроса");
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.incidentId = incidentId;
    this.incident_id = incidentId;
    this.reportable = Boolean(reportable);
    this.payload = payload;
  }
}

async function api(url, options = {}) {
  const requestOptions = {...options};
  const method = String(options.method || "GET").toUpperCase();
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    const headers = new Headers(options.headers || {});
    const csrfToken = readCsrfCookie();
    if (csrfToken && !headers.has("X-CSRF-Token")) headers.set("X-CSRF-Token", csrfToken);
    requestOptions.headers = headers;
  }
  state.performanceCounters.httpRequests = Math.min(2147483647, state.performanceCounters.httpRequests + 1);
  const response = await fetch(url, requestOptions);
  const responseBytes = Number(response.headers.get("content-length") || 0);
  state.performanceCounters.responseBytes = Math.min(2147483647, state.performanceCounters.responseBytes + (Number.isFinite(responseBytes) ? responseBytes : 0));
  state.performanceCounters.lastResponseType = response.headers.get("content-type") || "";
  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    let payload = null;
    try {
      payload = await response.json();
      if (typeof payload?.detail === "string" && payload.detail.trim()) message = payload.detail;
      else if (typeof payload?.detail?.message === "string" && payload.detail.message.trim()) message = payload.detail.message;
    } catch (_) {}
    const error = payload?.error && typeof payload.error === "object" ? payload.error : {};
    const detail = payload?.detail && typeof payload.detail === "object" ? payload.detail : {};
    const apiError = new ApiError(message, {
      status: response.status,
      code: typeof error.code === "string" ? error.code : typeof detail.code === "string" ? detail.code : null,
      incidentId: typeof error.incident_id === "string" ? error.incident_id : null,
      reportable: error.reportable === true,
      payload,
    });
    const missingDocumentId = documentIdFromApiUrl(url);
    if (response.status === 404 && message === "Документ не найден" && missingDocumentId) {
      apiError.documentDeleted = true;
      apiError.message = "Документ был удалён администратором.";
      if (state.document?.document_id === missingDocumentId) {
        clearDeletedCurrentDocument(missingDocumentId, {notify:false});
      }
      void loadRecentDocuments().catch(() => {});
    }
    if (response.status === 401 && url !== "/api/auth/login") handleSessionExpired();
    throw apiError;
  }
  const type = response.headers.get("content-type") || "";
  return type.includes("application/json") ? response.json() : response;
}

function documentIdFromApiUrl(url) {
  const match = String(url || "").match(/^\/api\/(?:admin\/)?documents\/([0-9a-f]{32})(?:\/|\?|$)/);
  return match ? match[1] : null;
}

function readCsrfCookie() {
  for (const cookie of document.cookie.split(";")) {
    const value = cookie.trim();
    if (!value.startsWith("averon_csrf=")) continue;
    const encodedToken = value.slice("averon_csrf=".length);
    try { return decodeURIComponent(encodedToken); } catch (_) { return encodedToken; }
  }
  return "";
}

function clearProtectedMemory() {
  clearOneCHistoryProtectedState();
  clearSourcingProtectedState();
  cancelDocumentNavigation();
  state.config = null;
  state.document = null;
  state.selectedPages = new Set();
  state.previewPage = null;
  updatePageInspectionOpenButton();
  state.crop = null;
  state.cropSelecting = false;
  state.rows = [];
  rebuildResultIndexes();
  if (state.tableSearchTimer) clearTimeout(state.tableSearchTimer);
  state.tableSearchTimer = null;
  state.result = null;
  state.activeRowId = null;
  state.dirty = false;
  state.exportOrder = [];
  state.exportSelected = new Set();
  state.settings = null;
  state.sourcingHealth = null;
  state.currentUser = null;
  state.bootComplete = false;
  state.users = {items: [], limit: 25, offset: 0, hasNext: false, listRequest: 0, loading: false, mutating: false, selectedUser: null};
  state.support.pendingIncident = null;
  state.support.contextualPendingIncident = null;
  state.support.reportMode = null;
  state.support.sending = false;
  state.support.submissionGeneration += 1;
  state.support.admin = {
    reports: [], selectedReport: null, selectedSnapshot: null, statusFilter: "OPEN",
    limit: 25, offset: 0, listRequest: 0, detailRequest: 0, snapshotRequest: 0,
    snapshotRequested: false, snapshotRowsShown: 0,
  };
  state.recentDocuments = [];
  state.manual = {active: false, rows: []};
  clearExcelTenderState();
  $$("dialog[open]").forEach((dialog) => dialog.close());
  ["#new-user-password", "#new-user-password-confirm", "#reset-user-password", "#reset-user-password-confirm"]
    .forEach((selector) => { const input = $(selector); if (input) input.value = ""; });
  const createButton = $("#create-user-submit");
  const resetButton = $("#reset-user-password-submit");
  if (createButton) createButton.disabled = false;
  if (resetButton) resetButton.disabled = false;
  const logoutButton = $("#logout-button");
  if (logoutButton) logoutButton.disabled = false;
  clearProtectedUi();
  document.body.classList.remove("manual-mode");
}

function clearSourcingProtectedState() {
  state.sourcing = createSourcingState();
  setSourcingModalPhase("closed", "none");
  const select = $("#sourcing-source-mode");
  if (select) {
    select.value = "provider_only";
    [...select.options].forEach((option) => { option.disabled = option.value !== "provider_only"; });
  }
  const status = $("#sourcing-history-status");
  if (status) status.textContent = "Проверяем доступность истории 1С…";
  const note = $("#sourcing-mode-change-note");
  if (note) note.hidden = true;
  const content = $("#sourcing-content");
  if (content) content.textContent = "Выберите позицию, чтобы начать поиск.";
}

function clearOneCHistoryProtectedState() {
  const generation = (state.oneCHistory?.requestGeneration || 0) + 1;
  state.oneCHistory = {status:null, preview:null, analysisReady:false, busy:false, requestGeneration:generation, structurePlanInspection:null, structureImportRequest:null, structurePlanCandidateOnServer:false};
  const file = $("#one-c-history-file");
  if (file) file.value = "";
  const status = $("#one-c-history-status");
  if (status) { status.textContent = "История ещё не импортирована."; status.className = "mode-status"; }
  const summary = $("#one-c-history-summary");
  if (summary) { summary.textContent = ""; summary.className = "mode-status"; }
  const sample = $("#one-c-history-sample");
  if (sample) sample.replaceChildren();
  ["#one-c-history-group-mappings", "#one-c-history-mappings"].forEach((selector) => {
    const container = $(selector);
    if (container) container.replaceChildren();
  });
  const previewPanel = $("#one-c-history-preview-panel");
  if (previewPanel) previewPanel.hidden = true;
  const structureReview = $("#one-c-history-structure-ai-review");
  if (structureReview) structureReview.hidden = true;
  const structureSections = $("#one-c-history-structure-ai-sections");
  if (structureSections) structureSections.replaceChildren();
  const structureStatus = $("#one-c-history-structure-ai-status");
  if (structureStatus) { structureStatus.textContent = ""; structureStatus.className = "mode-status"; }
  const sheet = $("#one-c-history-sheet");
  if (sheet) sheet.replaceChildren();
  ["#one-c-history-header-row", "#one-c-history-group-header-row"].forEach((selector) => {
    const input = $(selector);
    if (input) input.value = "";
  });
  const importButton = $("#one-c-history-import");
  if (importButton) importButton.disabled = true;
  const layout = $("#one-c-history-layout");
  if (layout) layout.value = "hierarchical_grouped";
  const nameStrategy = $("#one-c-history-name-strategy");
  if (nameStrategy) nameStrategy.value = "none";
  const previewButton = $("#one-c-history-preview");
  if (previewButton) previewButton.disabled = false;
  const profile = $("#one-c-history-profile");
  if (profile) { profile.replaceChildren(new Option("Автоматически определить", "")); profile.value = ""; }
  const profileUpdate = $("#one-c-history-profile-update");
  if (profileUpdate) { profileUpdate.replaceChildren(new Option("Создать новый", "")); profileUpdate.value = ""; }
  const profileName = $("#one-c-history-profile-name");
  if (profileName) profileName.value = "";
  const saveProfile = $("#one-c-history-save-profile");
  if (saveProfile) saveProfile.checked = false;
}

function isCurrentOneCHistoryRequest(generation) {
  return state.oneCHistory.requestGeneration === generation
    && state.authState === "authenticated"
    && state.currentUser?.capabilities?.one_c_history_import === true;
}

function cancelDocumentNavigation() {
  if (typeof resetAIFirstDocumentState === "function") resetAIFirstDocumentState();
  resetPageInspection();
  state.documentNavigationGeneration = (state.documentNavigationGeneration || 0) + 1;
  if (state.documentNavigationController) {
    state.documentNavigationController.abort();
    state.documentNavigationController = null;
  }
  state.documentNavigationKind = null;
  const restoreStatus = $("#restore-document-status");
  if (restoreStatus) restoreStatus.hidden = true;
}

function beginDocumentNavigation({automaticRestore = false} = {}) {
  cancelDocumentNavigation();
  const controller = new AbortController();
  state.documentNavigationController = controller;
  state.documentNavigationKind = automaticRestore ? "automatic_restore" : "explicit";
  if (automaticRestore) {
    const restoreStatus = $("#restore-document-status");
    if (restoreStatus) restoreStatus.hidden = false;
  }
  return {generation: state.documentNavigationGeneration, signal: controller.signal};
}

function isCurrentDocumentNavigation(generation) {
  return generation === state.documentNavigationGeneration;
}

function clearProtectedUi() {
  $("#recent-documents-list").replaceChildren();
  $("#recent-documents-panel").hidden = true;
  state.recentExcelTenders = [];
  state.recentExcelTendersActiveCount = 0;
  state.recentExcelTendersLimit = null;
  state.recentExcelTendersError = null;
  state.recentExcelTendersRequest += 1;
  const recentTendersList = $("#recent-tenders-list");
  if (recentTendersList) recentTendersList.replaceChildren();
  const recentTendersPanel = $("#recent-tenders-panel");
  if (recentTendersPanel) recentTendersPanel.hidden = true;
  $("#thumbnail-grid").replaceChildren();
  $("#result-head").replaceChildren();
  $("#result-body").replaceChildren();
  $("#empty-table").hidden = false;
  $("#pdf-preview").removeAttribute("src");
  $("#crop-image").removeAttribute("src");
  $("#crop-box").hidden = true;
  $("#crop-placeholder").hidden = false;
  $("#clear-crop").hidden = true;
  $("#new-document-button").hidden = true;
  $("#document-name").textContent = "Документ";
  $("#document-meta").textContent = "";
  $("#preview-page-label").textContent = "Страница —";
  $("#manual-body").replaceChildren();
  $("#manual-empty").hidden = false;
  $("#manual-selected-count").textContent = "Выбрано: 0";
  $("#manual-paste-input").value = "";
  $("#users-list").replaceChildren();
  $("#users-status").textContent = "";
  $("#users-page").textContent = "Страница 1";
  $("#users-previous").disabled = true;
  $("#users-next").disabled = true;
  $("#new-user-username").value = "";
  $("#new-user-password").value = "";
  $("#new-user-password-confirm").value = "";
  $("#user-create-status").textContent = "";
  $("#user-create-status").hidden = true;
  $("#reset-user-username").textContent = "";
  $("#reset-user-password-status").textContent = "";
  $("#reset-user-password-status").hidden = true;
  $("#sourcing-content").textContent = "Выберите позицию, чтобы начать поиск.";
  $("#sourcing-subtitle").textContent = "Сопоставление по распознанным характеристикам";
  $("#admin-report-list").replaceChildren();
  $("#admin-report-detail").textContent = "Выберите обращение, чтобы открыть его.";
  $("#admin-reports-status").textContent = "";
  $("#admin-report-status-filter").value = "OPEN";
  $("#admin-report-page").textContent = "Страница 1";
  $("#admin-report-previous").disabled = true;
  $("#admin-report-next").disabled = true;
  $("#support-report-form").reset();
  $("#support-report-error").textContent = "";
  $("#support-report-error").hidden = true;
  $("#export-reportable-error").hidden = true;
  $("#export-safety").textContent = "";
  ["#settings-api-key", "#settings-ai-api-key", "#settings-internet-search-api-key", "#settings-etm-login", "#settings-etm-password"]
    .forEach((selector) => { $(selector).value = ""; });
  $("#toast-root").replaceChildren();
  $("#pdf-file").value = "";
  $("#summary-total").textContent = "0";
  $("#summary-ready").textContent = "0";
  $("#summary-critical").textContent = "0";
  $("#summary-review").textContent = "0";
  $("#summary-selected").textContent = "0";
  $("#processing-title").textContent = "Распознаём спецификацию";
  $("#processing-message").textContent = "Подготовка страниц…";
  $("#processing-count").textContent = "0 / 0";
  $("#processing-progress").style.width = "0%";
  setView("upload");
}

function showCheckingScreen() {
  $("#app-shell").hidden = true;
  $("#auth-login-screen").hidden = true;
  $("#auth-unavailable-screen").hidden = true;
  $("#auth-check-screen").hidden = false;
}

function showLoginScreen(message = "") {
  state.authState = "login";
  $("#app-shell").hidden = true;
  $("#auth-check-screen").hidden = true;
  $("#auth-unavailable-screen").hidden = true;
  $("#auth-login-screen").hidden = false;
  $("#auth-login-error").textContent = message;
  $("#auth-login-error").hidden = !message;
  $("#auth-login-password").value = "";
}

function showUnavailableScreen() {
  state.authState = "unavailable";
  $("#app-shell").hidden = true;
  $("#auth-check-screen").hidden = true;
  $("#auth-login-screen").hidden = true;
  $("#auth-unavailable-screen").hidden = false;
}

function returnToLogin(message = "") {
  state.authGeneration += 1;
  clearProtectedMemory();
  state.authMode = null;
  showLoginScreen(message);
}

function handleSessionExpired() {
  if (state.authState !== "authenticated" || state.authMode !== "session") return;
  returnToLogin("Сессия завершена. Войдите снова.");
}

function authLoginStatus(message) {
  const error = $("#auth-login-error");
  error.textContent = message;
  error.hidden = !message;
}

async function submitAuthLogin(event) {
  event.preventDefault();
  if (state.loginSubmitting) return;
  const form = $("#auth-login-form");
  if (!form.reportValidity()) return;
  const username = $("#auth-login-username").value.trim();
  const password = $("#auth-login-password").value;
  const button = $("#auth-login-submit");
  state.loginSubmitting = true;
  button.disabled = true;
  button.textContent = "Входим…";
  authLoginStatus("");
  try {
    await api("/api/auth/login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({username, password}),
    });
    $("#auth-login-password").value = "";
    await boot();
  } catch (error) {
    $("#auth-login-password").value = "";
    if (error instanceof ApiError && error.status === 401) authLoginStatus("Неверный логин или пароль.");
    else if (error instanceof ApiError && error.status === 429) authLoginStatus("Слишком много попыток входа. Попробуйте немного позже.");
    else if (error instanceof ApiError && error.status === 503) authLoginStatus("Сервис авторизации временно недоступен. Попробуйте позже.");
    else authLoginStatus("Не удалось выполнить вход. Повторите попытку.");
  } finally {
    state.loginSubmitting = false;
    button.disabled = false;
    button.textContent = "Войти";
  }
}

async function logoutSession() {
  if (state.authState !== "authenticated" || state.authMode !== "session") return;
  const button = $("#logout-button");
  button.disabled = true;
  try {
    await api("/api/auth/logout", {method:"POST"});
    returnToLogin("Вы вышли из системы.");
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      if (state.authState !== "login") returnToLogin("Сессия завершена. Войдите снова.");
    } else if (error instanceof ApiError && error.status === 503) {
      toast("Сервис авторизации временно недоступен. Не удалось завершить сеанс.", "error");
    } else {
      toast("Не удалось завершить сеанс. Повторите попытку.", "error");
    }
  } finally {
    button.disabled = false;
  }
}

function accountErrorMessage(error) {
  if (error?.code === "USERNAME_EXISTS") return "Пользователь с таким логином уже существует.";
  if (error?.code === "SELF_PROTECTION") return "Нельзя отключить, изменить пароль или удалить свою учётную запись.";
  if (error?.code === "ADMIN_ACCOUNT_PROTECTED") return "Учётные записи администраторов нельзя изменять.";
  if (error?.code === "USER_NOT_FOUND") return "Пользователь уже отсутствует. Обновите список.";
  if (error?.status === 403) return "Недостаточно прав для управления пользователями.";
  if (error?.status === 503) return "Сервис авторизации временно недоступен.";
  if (error?.status === 422) return "Проверьте логин и пароль: формат или длина не подходят требованиям.";
  return "Не удалось выполнить действие. Проверьте данные и повторите попытку.";
}

function scrubUserCreateDialogSecrets() {
  $("#new-user-password").value = "";
  $("#new-user-password-confirm").value = "";
  $("#user-create-status").textContent = "";
  $("#user-create-status").hidden = true;
}

function scrubResetUserPasswordDialogSecrets() {
  $("#reset-user-password").value = "";
  $("#reset-user-password-confirm").value = "";
  $("#reset-user-password-status").textContent = "";
  $("#reset-user-password-status").hidden = true;
  state.users.selectedUser = null;
}

function accountTimestampLabel(value) {
  if (typeof value !== "string" || !value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("ru-RU", {dateStyle:"short", timeStyle:"short"}).format(date);
}

function renderAdminUsers() {
  const users = state.users;
  const list = $("#users-list");
  list.replaceChildren();
  for (const user of users.items) {
    const row = document.createElement("article");
    row.className = "user-row";
    const identity = document.createElement("div");
    identity.className = "user-identity";
    const username = document.createElement("b");
    username.textContent = typeof user.username === "string" ? user.username : "Без имени";
    const role = document.createElement("span");
    role.textContent = String(user.role || "").toLowerCase() === "admin" ? "Администратор" : "Пользователь";
    const metadata = document.createElement("small");
    metadata.className = "user-meta";
    metadata.textContent = `Создан: ${accountTimestampLabel(user.created_at)} · Последний вход: ${user.last_login_at ? accountTimestampLabel(user.last_login_at) : "не было"}`;
    identity.append(username, role, metadata);
    const status = document.createElement("span");
    const enabled = user.enabled === true;
    status.className = `user-state ${enabled ? "enabled" : "disabled"}`;
    status.textContent = enabled ? "Активен" : "Отключён";
    row.append(identity, status);
    if (String(user.role || "").toLowerCase() === "user") {
      const actions = document.createElement("div");
      actions.className = "user-actions";
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = enabled ? "button ghost user-disable" : "button ghost";
      toggle.textContent = enabled ? "Отключить" : "Включить";
      toggle.disabled = users.loading || users.mutating;
      toggle.addEventListener("click", () => setAccountUserEnabled(user, !enabled));
      const reset = document.createElement("button");
      reset.type = "button";
      reset.className = "button ghost";
      reset.textContent = "Сбросить пароль пользователя";
      reset.disabled = users.loading || users.mutating;
      reset.addEventListener("click", () => openAccountPasswordReset(user));
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "button ghost user-delete";
      remove.textContent = "Удалить";
      remove.disabled = users.loading || users.mutating;
      remove.addEventListener("click", () => deleteAccountUser(user));
      actions.append(toggle, reset, remove);
      row.append(actions);
    }
    list.append(row);
  }
  $("#users-previous").disabled = users.loading || users.mutating || users.offset === 0;
  $("#users-next").disabled = users.loading || users.mutating || !users.hasNext;
  $("#users-page").textContent = `Страница ${Math.floor(users.offset / users.limit) + 1}`;
}

async function loadAdminUsers(statusAfterLoad = "") {
  if (state.currentUser?.capabilities?.user_management !== true || state.authState !== "authenticated") return;
  const users = state.users;
  const requestId = ++users.listRequest;
  const generation = state.authGeneration;
  users.loading = true;
  $("#users-status").textContent = "Загрузка списка пользователей…";
  renderAdminUsers();
  try {
    const result = await api(`/api/admin/users?limit=${users.limit}&offset=${users.offset}`);
    if (requestId !== state.users.listRequest || generation !== state.authGeneration || state.authState !== "authenticated") return;
    users.items = Array.isArray(result?.users) ? result.users : [];
    users.hasNext = users.items.length === users.limit;
    $("#users-status").textContent = statusAfterLoad || (users.items.length ? "" : "На этой странице пользователей нет.");
    renderAdminUsers();
  } catch (error) {
    if (requestId !== state.users.listRequest || generation !== state.authGeneration || state.authState !== "authenticated") return;
    $("#users-status").textContent = accountErrorMessage(error);
  } finally {
    if (requestId === state.users.listRequest && generation === state.authGeneration) {
      users.loading = false;
      renderAdminUsers();
    }
  }
}

function openAdminUsers() {
  if (state.currentUser?.capabilities?.user_management !== true) return;
  const modal = $("#users-modal");
  if (!modal.open) modal.showModal();
  loadAdminUsers();
}

async function refreshUsersAfterStaleVersion(generation) {
  if (generation !== state.authGeneration || state.authState !== "authenticated") return;
  await loadAdminUsers("Данные пользователя изменились. Список обновлён; повторите действие вручную.");
}

async function setAccountUserEnabled(user, enabled) {
  if (state.currentUser?.capabilities?.user_management !== true || String(user.role || "").toLowerCase() !== "user" || state.users.mutating) return;
  if (!enabled && user.enabled === true && !confirm("Пользователь потеряет доступ и активные сессии будут завершены. Отключить?")) return;
  const generation = state.authGeneration;
  state.users.mutating = true;
  renderAdminUsers();
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.user_id)}`, {
      method:"PATCH",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({enabled, version:user.version}),
    });
    if (generation !== state.authGeneration) return;
    await loadAdminUsers();
    toast(enabled ? "Пользователь включён." : "Пользователь отключён; его активные сеансы завершены.", "success");
  } catch (error) {
    if (generation !== state.authGeneration) return;
    if (error?.code === "STALE_USER_VERSION") await refreshUsersAfterStaleVersion(generation);
    else {
      $("#users-status").textContent = accountErrorMessage(error);
      if (error?.code === "SELF_PROTECTION" || error?.code === "ADMIN_ACCOUNT_PROTECTED") await loadAdminUsers();
    }
  } finally {
    if (generation === state.authGeneration) {
      state.users.mutating = false;
      renderAdminUsers();
    }
  }
}

function openAccountPasswordReset(user) {
  if (state.currentUser?.capabilities?.user_management !== true || String(user.role || "").toLowerCase() !== "user" || state.users.mutating) return;
  state.users.selectedUser = user;
  $("#reset-user-username").textContent = typeof user.username === "string" ? user.username : "";
  $("#reset-user-password").value = "";
  $("#reset-user-password-confirm").value = "";
  $("#reset-user-password-status").textContent = "";
  $("#reset-user-password-status").hidden = true;
  $("#reset-user-password-modal").showModal();
}

async function submitAccountPasswordReset(event) {
  event.preventDefault();
  const user = state.users.selectedUser;
  if (state.currentUser?.capabilities?.user_management !== true || !user || String(user.role || "").toLowerCase() !== "user" || state.users.mutating) return;
  const form = $("#reset-user-password-form");
  if (!form.reportValidity()) return;
  const password = $("#reset-user-password").value;
  const confirmation = $("#reset-user-password-confirm").value;
  const status = $("#reset-user-password-status");
  if (password.length < 12 || password.length > 128 || password !== confirmation) {
    status.textContent = password !== confirmation ? "Пароли не совпадают." : "Пароль должен содержать от 12 до 128 символов.";
    status.hidden = false;
    return;
  }
  const generation = state.authGeneration;
  state.users.mutating = true;
  $("#reset-user-password-submit").disabled = true;
  status.textContent = "Сохраняем новый пароль…";
  status.hidden = false;
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.user_id)}/reset-password`, {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({password, version:user.version}),
    });
    $("#reset-user-password").value = "";
    $("#reset-user-password-confirm").value = "";
    if (generation !== state.authGeneration) return;
    state.users.selectedUser = null;
    $("#reset-user-password-modal").close();
    await loadAdminUsers();
    toast("Пароль изменён. Активные сеансы пользователя завершены.", "success");
  } catch (error) {
    if (generation !== state.authGeneration) return;
    if (error?.code === "STALE_USER_VERSION") {
      $("#reset-user-password").value = "";
      $("#reset-user-password-confirm").value = "";
      state.users.selectedUser = null;
      $("#reset-user-password-modal").close();
      await refreshUsersAfterStaleVersion(generation);
    } else {
      status.textContent = accountErrorMessage(error);
      status.hidden = false;
      if (error?.code === "SELF_PROTECTION" || error?.code === "ADMIN_ACCOUNT_PROTECTED") await loadAdminUsers();
    }
  } finally {
    if (generation === state.authGeneration) {
      state.users.mutating = false;
      $("#reset-user-password-submit").disabled = false;
      $("#reset-user-password").value = "";
      $("#reset-user-password-confirm").value = "";
      renderAdminUsers();
    }
  }
}

async function deleteAccountUser(user) {
  if (state.currentUser?.capabilities?.user_management !== true || String(user.role || "").toLowerCase() !== "user" || state.users.mutating) return;
  const username = typeof user.username === "string" ? user.username : "этого пользователя";
  if (!confirm(`Удалить пользователя ${username}?\nЕго активные сессии будут завершены.\nИстория обращений останется сохранённой.`)) return;
  const generation = state.authGeneration;
  state.users.mutating = true;
  renderAdminUsers();
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.user_id)}`, {
      method:"DELETE",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({version:user.version}),
    });
    if (generation !== state.authGeneration) return;
    state.users.selectedUser = null;
    await loadAdminUsers();
    toast("Пользователь удалён. История обращений сохранена.", "success");
  } catch (error) {
    if (generation !== state.authGeneration) return;
    if (error?.code === "STALE_USER_VERSION") await refreshUsersAfterStaleVersion(generation);
    else {
      $("#users-status").textContent = accountErrorMessage(error);
      if (error?.code === "SELF_PROTECTION" || error?.code === "ADMIN_ACCOUNT_PROTECTED") await loadAdminUsers();
    }
  } finally {
    if (generation === state.authGeneration) {
      state.users.mutating = false;
      renderAdminUsers();
    }
  }
}

async function createAccountUser(event) {
  event.preventDefault();
  if (state.currentUser?.capabilities?.user_management !== true || state.users.mutating) return;
  const form = $("#user-create-form");
  if (!form.reportValidity()) return;
  const username = $("#new-user-username").value.trim();
  const password = $("#new-user-password").value;
  const confirmation = $("#new-user-password-confirm").value;
  const status = $("#user-create-status");
  if (!/^[a-z0-9._-]{3,64}$/.test(username)) {
    status.textContent = "Логин должен содержать 3–64 символа: строчные латинские буквы, цифры, точку, дефис или подчёркивание.";
    status.hidden = false;
    return;
  }
  if (password.length < 12 || password.length > 128) {
    status.textContent = "Пароль должен содержать от 12 до 128 символов.";
    status.hidden = false;
    return;
  }
  if (password !== confirmation) {
    status.textContent = "Пароли не совпадают.";
    status.hidden = false;
    return;
  }
  const generation = state.authGeneration;
  state.users.mutating = true;
  const button = $("#create-user-submit");
  button.disabled = true;
  status.textContent = "Создаём учётную запись…";
  status.hidden = false;
  try {
    await api("/api/admin/users", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({username, password}),
    });
    $("#new-user-username").value = "";
    $("#new-user-password").value = "";
    $("#new-user-password-confirm").value = "";
    if (generation !== state.authGeneration) return;
    status.textContent = "Пользователь добавлен";
    await loadAdminUsers("Пользователь добавлен");
    toast("Пользователь добавлен", "success");
  } catch (error) {
    if (generation !== state.authGeneration) return;
    status.textContent = accountErrorMessage(error);
    status.hidden = false;
  } finally {
    if (generation === state.authGeneration) {
      state.users.mutating = false;
      button.disabled = false;
      $("#new-user-password").value = "";
      $("#new-user-password-confirm").value = "";
      renderAdminUsers();
    }
  }
}

function changeAdminUsersPage(delta) {
  if (state.users.loading || state.users.mutating) return;
  const nextOffset = state.users.offset + delta * state.users.limit;
  if (nextOffset < 0 || (delta > 0 && !state.users.hasNext)) return;
  state.users.offset = nextOffset;
  loadAdminUsers();
}

function updateContextualSupportButton() {
  const button = $("#contextual-support-report-button");
  if (!button) return;
  const activeView = $$(".view").find((view) => view.classList.contains("visible"));
  button.hidden = state.authState !== "authenticated" || !state.document || activeView?.id === "manual-view" || activeView?.id === "excel-tender-view";
}

function setView(name) {
  $$(".view").forEach((view) => view.classList.remove("visible"));
  $(`#${name}-view`).classList.add("visible");
  document.body.classList.toggle("manual-mode", name === "manual");
  const stepMap = {upload:"upload", pages:"pages", processing:"recognition", review:"review", "ai-first-review":"review"};
  const step = stepMap[name] || name;
  $$(".step").forEach((button) => button.classList.toggle("active", button.dataset.step === step));
  const titles = {
    upload: ["Импорт спецификации", "Перенос таблиц из PDF в редактируемый Excel"],
    pages: ["Выбор страниц", "Укажите, какие таблицы необходимо распознать"],
    processing: ["Распознавание документа", "Определение строк, столбцов и текста"],
    review: ["Проверка данных", "Сравните результат с PDF и подготовьте экспорт"],
    "ai-first-review": ["Проверка данных", "Сверьте позиции с PDF, сохраните изменения и подтвердите полноту страниц"],
    manual: ["Тендер без спецификации", "Введите позиции и подберите предложения в общем sourcing-процессе"],
    "excel-tender": ["Тендер из Excel", "Проверка структуры и чтение исходной ресурсной ведомости"],
  };
  const [title, subtitle] = titles[name] || titles.upload;
  $("#page-title").textContent = title;
  $("#page-subtitle").textContent = subtitle;
  updateContextualSupportButton();
}

function configureAIFirstControls() {
  const options = state.config?.ai_first_experimental || {};
  const enabled = options.enabled === true && (options.fake_ocr_enabled === true || options.live_qwen_enabled === true);
  const controls = $("#ai-first-local-controls");
  if (!controls) return;
  controls.hidden = !enabled;
  $(".ai-disabled-note").hidden = enabled;
  const fake = $("#ai-first-mode option[value='fake']");
  const qwen = $("#ai-first-mode option[value='qwen']");
  fake.hidden = options.fake_ocr_enabled !== true;
  qwen.hidden = options.live_qwen_enabled !== true;
  if (!enabled && state.aiFirst.mode !== "standard") {
    state.aiFirst.mode = "standard";
    $("#ai-first-mode").value = "standard";
  }
  updateAIFirstModeControls();
}

function updateAIFirstModeControls() {
  const mode = $("#ai-first-mode")?.value || "standard";
  const experimental = mode !== "standard";
  state.aiFirst.mode = mode;
  $("#ai-first-context").disabled = !experimental;
  $("#ai-first-context").parentElement?.classList.toggle("is-disabled", !experimental);
  $("#ai-first-demo-warning").hidden = mode !== "fake";
  $("#ai-first-live-confirm-wrap").hidden = mode !== "qwen";
  const note = $("#ai-first-mode-note");
  if (mode === "fake") note.textContent = "Синтетический тест проверяет интерфейс и Human Review. PDF не отправляется и не анализируется.";
  else if (mode === "qwen") note.textContent = "Выбранные страницы будут переданы Qwen Vision только после отдельного подтверждения.";
  else note.textContent = "Обычный Yandex Vision OCR продолжит работать без изменений.";
  const context = $("#ai-first-context");
  $("#ai-first-context-count").textContent = `${context.value.length} / 1000`;
  const recognizeButton = $("#recognize-button");
  if (recognizeButton) {
    recognizeButton.textContent = mode === "standard" ? "Распознать выбранные страницы" : "Начать AI-first распознавание";
    recognizeButton.disabled = state.selectedPages.size === 0 || (mode === "qwen" && !$("#ai-first-live-confirm").checked);
  }
  renderAIFirstResumeControls();
}

function selectAllPagesForAIFirst() {
  if (!state.document) return;
  state.selectedPages = new Set(Array.from({length:state.document.page_count}, (_, index) => index + 1));
  updatePageSelection();
}

function bytes(value) {
  if (!Number.isFinite(value)) return "";
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} КБ`;
  return `${(value / 1024 / 1024).toFixed(1)} МБ`;
}

async function boot() {
  if (state.authState === "authenticated" && state.bootComplete) return;
  if (authBootPromise && authBootGeneration === state.authGeneration) return authBootPromise;
  const generation = ++state.authGeneration;
  state.authState = "checking";
  showCheckingScreen();
  const pending = (async () => {
    try {
      const currentUser = await api("/api/me");
      if (generation !== state.authGeneration) return;
      const authMode = ["session", "trusted_proxy", "local_dev"].includes(currentUser?.auth_mode) ? currentUser.auth_mode : null;
      if (!authMode || !currentUser?.username) throw new ApiError("Сервис авторизации временно недоступен", {status:503});
      const previousUser = state.currentUser;
      if (previousUser && (
        previousUser.username !== currentUser.username
        || String(previousUser.role || "").toLowerCase() !== String(currentUser.role || "").toLowerCase()
      )) {
        clearOneCHistoryProtectedState();
        clearSourcingProtectedState();
        clearExcelTenderState();
        state.recentExcelTenders = [];
        state.recentExcelTendersActiveCount = 0;
        state.recentExcelTendersLimit = null;
        state.recentExcelTendersError = null;
        state.recentExcelTendersRequest += 1;
        const recentTendersList = $("#recent-tenders-list");
        if (recentTendersList) recentTendersList.replaceChildren();
        const recentTendersPanel = $("#recent-tenders-panel");
        if (recentTendersPanel) recentTendersPanel.hidden = true;
      }
      state.currentUser = currentUser;
      state.authMode = authMode;
      state.authState = "authenticated";
      updateContextualSupportButton();
      const capabilities = currentUser?.capabilities || {};
      $("#settings-button").hidden = capabilities.settings !== true && capabilities.one_c_history_import !== true;
      const isAdmin = capabilities.settings === true;
      $("#logout-button").hidden = authMode !== "session";
      $("#users-button").hidden = currentUser?.capabilities?.user_management !== true;
      const reportsButton = $("#admin-reports-button");
      if (reportsButton) {
        if (currentUser?.capabilities?.admin_reports === true) reportsButton.hidden = false;
        else reportsButton.hidden = true;
      }
      $("#auth-check-screen").hidden = true;
      $("#auth-login-screen").hidden = true;
      $("#auth-unavailable-screen").hidden = true;
      $("#app-shell").hidden = false;
      const [config, health] = await Promise.all([
        api("/api/config"),
        api("/api/health"),
      ]);
      if (generation !== state.authGeneration) return;
      state.config = config;
      configureAIFirstControls();
      state.sourcingHealth = health.sourcing || null;
      await loadSourcingHistoryStatus();
      if (generation !== state.authGeneration) return;
      const ocr = health.cloud_ocr;
      state.ocrHealth = ocr;
      updateCloudStatus();
      if (isAdmin) {
        state.settings = await api("/api/settings");
        if (generation !== state.authGeneration) return;
        initializeSettings(state.settings);
      } else {
        state.settings = null;
      }
      populateFilters();
      initializeExportColumns();
      loadManualDraft();
      try { await loadRecentDocuments(); } catch (_) { state.recentDocuments = []; renderRecentDocuments(); }
      try { await loadRecentExcelTenders(); } catch (_) { renderRecentExcelTenders(); }
      if (generation !== state.authGeneration) return;
      const manualDraftActive = state.manual.active;
      if (manualDraftActive) openManualWorkspace();
      state.bootComplete = true;
      if (!manualDraftActive) {
        const tenderRestored = await restoreExcelTenderWorkspace();
        if (!tenderRestored) void resumeLastDocument();
      }
    } catch (error) {
      if (generation !== state.authGeneration) return;
      if (state.authState === "checking") {
        if (error instanceof ApiError && error.status === 401) returnToLogin("Введите логин и пароль для входа.");
        else showUnavailableScreen();
      } else if (state.authState === "authenticated") {
        toast(error.message || "Не удалось загрузить приложение", "error");
      }
    }
  })();
  authBootPromise = pending;
  authBootGeneration = generation;
  try { await pending; }
  finally {
    if (authBootPromise === pending) {
      authBootPromise = null;
      authBootGeneration = null;
    }
  }
}

function updateCloudStatus() {
  const ocr = state.ocrHealth || {};
  const ready = Boolean(ocr.available);
  $("#ocr-dot").classList.toggle("ok", ready);
  $("#ocr-dot").classList.toggle("bad", !ready);
  $("#ocr-title").textContent = ready ? "Yandex Vision готов" : "Yandex Vision не настроен";
  $("#ocr-text").textContent = ready ? "Облачный OCR · подключено" : "Для распознавания настройте Yandex Cloud";
  const status = $("#yandex-ocr-status");
  status.textContent = ready
    ? "Подключено. Можно запускать распознавание выбранных страниц."
    : "Не настроено. Укажите Folder ID и API key в настройках.";
  status.className = ready ? "mode-status ok" : "mode-status warning";
  $("#yandex-language-codes").textContent = (state.settings?.yandex?.language_codes || ["ru", "en"]).join(", ");
}

function initializeSettings(settings) {
  $("#settings-folder-id").value = settings?.yandex?.folder_id || "";
  $("#settings-vision-model").value = settings?.yandex?.vision_model || "table";
  $("#settings-language-codes").value = (settings?.yandex?.language_codes || ["ru", "en"]).join(",");
  const sourcingProvider = settings?.sourcing?.provider;
  $("#settings-sourcing-provider").value = ["local_catalog", "demo_store_http", "etm_ipro"].includes(sourcingProvider)
    ? sourcingProvider : "local_catalog";
  $("#settings-demo-store-url").value = settings?.sourcing?.demo_store_base_url || "http://127.0.0.1:8877";
  const etm = settings?.sourcing?.etm_ipro || {};
  const internetSearch = settings?.sourcing?.internet_search || {};
  $("#settings-etm-environment").value = etm.environment || "test";
  $("#settings-etm-warehouses").value = (etm.warehouse_codes || []).join(",");
  $("#settings-etm-base-url").value = etm.base_url_override || "";
  $("#settings-etm-login").value = "";
  $("#settings-etm-password").value = "";
  $("#settings-internet-search-enabled").checked = internetSearch.enabled === true;
  $("#settings-internet-search-queries").value = String(internetSearch.max_search_queries_per_job ?? 4);
  $("#settings-internet-search-daily").value = String(internetSearch.daily_search_operation_limit ?? 0);
  $("#settings-internet-search-pages").value = String(internetSearch.max_page_requests_per_job ?? 20);
  $("#settings-internet-search-cards").value = String(internetSearch.max_published_cards ?? 20);
  $("#settings-internet-search-concurrency").value = String(internetSearch.parallel_page_downloads ?? 3);
  $("#settings-internet-search-api-key").value = "";
  const searchReadiness = settings?.sourcing?.internet_search_readiness || {};
  $("#settings-internet-search-api-key").disabled = searchReadiness.search_api_key_writable !== true;
  $("#settings-delete-internet-search-key").disabled = !Boolean(searchReadiness.search_api_key_configured)
    || searchReadiness.search_api_key_writable !== true;
  updateSourcingProviderFields();
  const ready = Boolean(state.ocrHealth?.available);
  const visionKeyReady = Boolean(settings?.yandex?.vision_api_key_configured ?? settings?.yandex?.api_key_configured);
  $("#settings-connection").textContent = ready
    ? `Yandex Vision подключён · ключ ${visionKeyReady ? "настроен" : "не настроен"}.`
    : `Yandex Vision не настроен · ключ ${visionKeyReady ? "настроен" : "не настроен"}.`;
  $("#settings-connection").className = ready ? "mode-status ok" : "mode-status warning";
  const folder = settings?.yandex?.folder_id || "";
  const proposal = folder ? `gpt://${folder}/qwen3.6-35b-a3b/latest` : "";
  $("#settings-llm-model").value = settings?.yandex?.llm_model || proposal;
  const aiKeyReady = Boolean(settings?.yandex?.ai_api_key_configured);
  const structureAi = $("#settings-one-c-structure-ai-enabled");
  if (structureAi) structureAi.checked = settings?.one_c_history?.structure_ai_enabled === true;
  const orgCurrency = $("#settings-one-c-history-currency");
  if (orgCurrency) orgCurrency.value = settings?.one_c_history?.currency || "";
  $("#settings-ai-connection").textContent = `Qwen / AI Studio: ключ ${aiKeyReady ? "настроен" : "не настроен"}.`;
  $("#settings-ai-connection").className = aiKeyReady ? "mode-status ok" : "mode-status warning";
  const etmLoginReady = Boolean(etm.login_configured);
  const etmPasswordReady = Boolean(etm.password_configured);
  const etmStatus = $("#settings-etm-connection");
  if (etmStatus) {
    etmStatus.textContent = "ЭТМ iPRO: " + (etmLoginReady && etmPasswordReady ? "учётные данные настроены." : "учётные данные не настроены.");
    etmStatus.className = etmLoginReady && etmPasswordReady ? "mode-status ok" : "mode-status warning";
  }
  updateSourcingStatus();
  updateInternetSearchStatus(settings?.sourcing?.internet_search_readiness || {});
}

function updateInternetSearchStatus(readiness) {
  const labels = {
    disabled: "Источник выключен в настройках.",
    server_gate_off: "Локальная настройка сохранена; серверный флаг выключен.",
    secret_store_error: "Не удалось проверить secret store; источник закрыт.",
    search_api_key_backend_unsupported: "Защищённое хранилище Search API не поддерживается. На Linux задайте systemd credential.",
    search_api_key_missing: "Не настроен отдельный ключ Yandex Search API.",
    folder_id_missing: "Не задан Yandex Folder ID.",
    daily_limit_zero: "Дневной лимит Search API равен нулю.",
    runtime_not_ready: "Runtime ещё не готов; источник остаётся закрытым.",
    runtime_preparation_error: "Не удалось безопасно собрать runtime; источник закрыт.",
    configuration_error: "Ошибка локальной конфигурации; источник закрыт.",
    ready: "Источник готов. Сетевые обращения начнутся только после запуска поиска.",
  };
  const element = $("#settings-internet-search-status");
  element.textContent = labels[readiness?.status] || "Статус интернет-поиска не подтверждён.";
  element.className = readiness?.status === "ready" ? "mode-status ok" : "mode-status warning";
}

const ONE_C_HISTORY_FIELDS = [
  ["item_code", "Номер/код номенклатуры", true], ["item_name", "Наименование номенклатуры", false],
  ["unit", "Единица измерения", false], ["quantity", "Количество", false],
  ["reported_unit_price_gross", "Цена с НДС", false], ["amount_gross", "Сумма с НДС", false],
  ["document_date", "Дата документа", false], ["document_type", "Тип документа", false],
  ["document_reference", "Документ прихода", false], ["counterparty", "Контрагент / поставщик", false],
  ["warehouse", "Склад", false],
  ["contract", "Договор", false], ["article", "Артикул", false], ["manufacturer", "Производитель / бренд", false],
  ["characteristic", "Характеристика", false], ["supplier_code", "Код поставщика", false],
  ["supplier_inn", "ИНН поставщика", false], ["vat_rate", "Ставка НДС", false], ["currency", "Валюта", false],
  ["organization", "Организация", false], ["document_stable_reference", "Стабильная ссылка документа", false],
  ["document_line_number", "Номер строки документа", false],
];

function setOneCHistoryMessage(message, kind = "") {
  const node = $("#one-c-history-summary");
  if (!node) return;
  node.textContent = message;
  node.className = `mode-status${kind ? ` ${kind}` : ""}`;
}

function formatOneCHistoryDate(value) {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString("ru-RU");
}

const SOURCING_MODE_LABELS = Object.freeze({
  one_c_then_provider: "История 1С → поставщик",
  one_c_only: "Только история 1С",
  provider_only: "Только поставщик",
});

function sourcingModeLabel(mode) {
  return SOURCING_MODE_LABELS[mode] || SOURCING_MODE_LABELS.provider_only;
}

function sourcingResultMode(result) {
  return result?.route?.source_mode || result?.source_mode || "provider_only";
}

function formatSourcingHistoryDate(value) {
  const match = String(value || "").match(/^(\d{4})-(\d{2})-(\d{2})$/);
  return match ? `${match[3]}.${match[2]}.${match[1]}` : "";
}

function sourcingHistoryPeriod(status) {
  const start = formatSourcingHistoryDate(status?.period_start);
  const end = formatSourcingHistoryDate(status?.period_end);
  if (start && end) return `${start} — ${end}`;
  if (start || end) return start || end;
  return "Период истории не указан";
}

function renderSourcingHistoryControls() {
  const sourcing = state.sourcing;
  const select = $("#sourcing-source-mode");
  const statusNode = $("#sourcing-history-status");
  const note = $("#sourcing-mode-change-note");
  if (!select || !statusNode) return;
  const available = sourcing.historyStatusLoaded && sourcing.historyStatus?.available === true;
  [...select.options].forEach((option) => {
    option.disabled = option.value !== "provider_only" && !available;
  });
  if (!available && sourcing.sourceMode !== "provider_only") {
    sourcing.sourceMode = "provider_only";
    if (sourcing.result) sourcing.modeChangedAfterResult = sourcingResultMode(sourcing.result) !== "provider_only";
  }
  select.value = SOURCING_MODE_LABELS[sourcing.sourceMode] ? sourcing.sourceMode : "provider_only";
  if (!sourcing.historyStatusLoaded) {
    statusNode.textContent = "Проверяем доступность истории 1С…";
  } else if (!available) {
    statusNode.textContent = "История 1С не загружена. Используется поставщик.";
  } else {
    const history = sourcing.historyStatus;
    statusNode.textContent = `История 1С активна · Период данных: ${sourcingHistoryPeriod(history)} · Событий закупки: ${sourcingCount(history.event_count)}`;
  }
  if (note) note.hidden = !sourcing.modeChangedAfterResult;
  renderStaleSourcingHistoryWarning();
}

function resultHistoryCatalogVersions(result) {
  if (!result || typeof result !== "object") return [];
  const rows = Array.isArray(result.results) ? result.results : [result];
  return rows.map((row) => row?.route?.history_catalog_version).filter((version) => typeof version === "string" && version);
}

function renderStaleSourcingHistoryWarning() {
  const warning = $("#sourcing-stale-history-warning");
  if (!warning) return;
  const activeVersion = state.sourcing.historyStatus?.catalog_version;
  const versions = resultHistoryCatalogVersions(state.sourcing.result);
  warning.hidden = !activeVersion || !versions.some((version) => version !== activeVersion);
}

async function loadSourcingHistoryStatus() {
  const sourcing = state.sourcing;
  if (sourcing.historyStatusPromise) return sourcing.historyStatusPromise;
  if (state.authState !== "authenticated") return;
  const generation = ++sourcing.historyStatusGeneration;
  const pending = (async () => {
    try {
      const status = await api("/api/sourcing/history-status");
      if (state.sourcing !== sourcing || state.authState !== "authenticated" || sourcing.historyStatusGeneration !== generation) return;
      sourcing.historyStatus = status && typeof status === "object" ? status : {available:false};
      sourcing.historyStatusLoaded = true;
      if (!sourcing.sourceModeTouched && !sourcing.result) {
        sourcing.sourceMode = sourcing.historyStatus.available === true ? "one_c_only" : "provider_only";
      }
    } catch (_) {
      if (state.sourcing !== sourcing || state.authState !== "authenticated" || sourcing.historyStatusGeneration !== generation) return;
      sourcing.historyStatus = null;
      sourcing.historyStatusLoaded = false;
    }
    renderSourcingHistoryControls();
  })();
  sourcing.historyStatusPromise = pending;
  try { await pending; }
  finally {
    if (state.sourcing === sourcing && sourcing.historyStatusPromise === pending) sourcing.historyStatusPromise = null;
  }
}

async function loadTstnReadinessStatus() {
  const node = $("#settings-tstn-readiness");
  if (!node || state.authState !== "authenticated" || state.currentUser?.capabilities?.settings !== true) return;
  node.textContent = "Проверяем локальную конфигурацию и каталог…";
  node.className = "mode-status";
  try {
    const readiness = await api("/api/sourcing/providers/tstn/readiness");
    const config = readiness.configuration_enabled ? "конфигурация включена" : "конфигурация выключена";
    const credentials = readiness.credentials_configured ? "учётные данные настроены" : "учётные данные не настроены";
    const catalog = readiness.catalog_present
      ? `${readiness.catalog_state || "состояние неизвестно"} · товаров ${Number(readiness.item_count || 0)}`
      : "каталог отсутствует";
    const index = readiness.search_index_ready ? "индекс готов" : "индекс не готов";
    const synced = readiness.last_synced_at ? ` · синхронизация ${formatRecentTimestamp(readiness.last_synced_at)}` : "";
    const live = readiness.live_gate_enabled
      ? (readiness.live_verified ? "live-проверка выполнена" : "live-проверка не выполнена")
      : "live-поиск закрыт серверным разрешением";
    node.textContent = `${config} · ${credentials} · ${catalog} · ${index}${synced} · ${live}. Значения секретов не читаются.`;
    node.className = readiness.catalog_present && readiness.search_index_ready ? "mode-status ok" : "mode-status warning";
  } catch (error) {
    node.textContent = `Не удалось прочитать локальный статус ТСТН: ${error.message || "повторите попытку"}`;
    node.className = "mode-status warning";
  }
}

function resetExcelMultiProviderChoice() {
  const tender = state.excelTender;
  if (!tender) return;
  tender.multiProviderEnabled = false;
  tender.multiProviderProviders = new Set();
  const toggle = $("#multi-provider-toggle");
  if (toggle) toggle.checked = false;
  const admission = $("#multi-provider-admission");
  if (admission) { admission.hidden = true; admission.textContent = ""; }
  renderExcelMultiProviderPanel();
}

function resetExcelMultiProviderState() {
  resetExcelMultiProviderChoice();
  const tender = state.excelTender;
  tender.multiProviderCapabilities = null;
  tender.multiProviderCapabilitiesPromise = null;
  tender.multiProviderCapabilitiesTenderId = null;
  tender.multiProviderCapabilitiesUserId = null;
}

function renderExcelMultiProviderPanel() {
  const panel = $("#multi-provider-panel");
  if (!panel) return;
  const visible = state.sourcing?.modalContext === "excel_tender"
    && state.sourcing.sourceMode === "provider_only";
  panel.hidden = !visible;
  if (!visible) return;
  const toggle = $("#multi-provider-toggle");
  const options = $("#multi-provider-options");
  const warning = $("#multi-provider-warning");
  const admission = $("#multi-provider-admission");
  const enabled = state.excelTender.multiProviderEnabled === true;
  if (toggle) {
    toggle.checked = enabled;
    toggle.disabled = state.excelTender.sourcingActive || state.excelTender.exportActive;
  }
  if (warning) warning.hidden = !enabled;
  if (!options) return;
  options.hidden = !enabled;
  options.replaceChildren();
  const capabilities = state.excelTender.multiProviderCapabilities;
  if (!enabled || !capabilities) return;
  const available = Array.isArray(capabilities.options) ? capabilities.options : (capabilities.providers || []);
  const allowed = available.filter((item) => ["etm_ipro", "vseinstrumenti", "tstn"].includes(item?.key));
  const minProviders = Number(capabilities.min_providers || 1);
  if (allowed.length < minProviders) {
    if (admission) {
      admission.hidden = false;
      admission.textContent = "Поставщики пока не готовы к поиску.";
    }
  }
  options.innerHTML = allowed.map((provider) => `<label class="multi-provider-option"><input type="checkbox" data-multi-provider-key="${escapeHtml(provider.key)}" ${state.excelTender.multiProviderProviders.has(provider.key) ? "checked" : ""} ${state.excelTender.sourcingActive || provider.available === false ? "disabled" : ""}><span><b>${escapeHtml(provider.label)}</b><small>${escapeHtml(provider.available === false ? (provider.reason || "Не готов к поиску") : provider.description || "" )}</small></span></label>`).join("");
}

function renderSharedProviderSelectionPanel() {
  const panel = $("#shared-provider-selection");
  const start = $("#shared-sourcing-start");
  if (!panel || !start) return;
  const sourcing = state.sourcing;
  const sharedBeforeRun = sourcing?.modalContext === "shared" && ["before_run", "failed"].includes(sourcing.modalPhase);
  const internetPanel = $("#internet-sourcing-actions");
  if (internetPanel) {
    internetPanel.hidden = !(sharedBeforeRun && sourcing.pendingSourcing?.kind === "row" && state.document?.document_id);
  }

  const visible = sharedBeforeRun && sourcing.sourceMode === "provider_only";
  panel.hidden = !visible;
  start.hidden = !sharedBeforeRun;
  start.disabled = !start.hidden && sourcing.providerSelectionEnabled
    && sourcing.providerSelectionProviders.size === 0;
  start.textContent = sourcing?.modalPhase === "failed" ? "Повторить подбор" : "Запустить подбор";
  const toggle = $("#shared-provider-selection-toggle");
  const options = $("#shared-provider-selection-options");
  const status = $("#shared-provider-selection-status");
  if (!visible || !toggle || !options) return;
  toggle.textContent = sourcing.providerSelectionEnabled ? "Поставщики выбраны" : "Выбрать поставщиков";
  toggle.disabled = sourcing.providerSelectionEnabled;
  options.hidden = !sourcing.providerSelectionEnabled;
  options.replaceChildren();
  const capabilities = sourcing.providerSelectionCapabilities;
  if (!sourcing.providerSelectionEnabled || !capabilities) return;
  const entries = (capabilities.options || capabilities.providers || [])
    .filter((item) => ["etm_ipro", "vseinstrumenti", "tstn"].includes(item?.key));
  options.innerHTML = entries.map((provider) => `<label class="multi-provider-option"><input type="checkbox" data-shared-provider-key="${escapeHtml(provider.key)}" ${sourcing.providerSelectionProviders.has(provider.key) ? "checked" : ""} ${provider.available === false ? "disabled" : ""}><span><b>${escapeHtml(provider.label)}</b><small>${escapeHtml(provider.available === false ? (provider.reason || "Не готов к поиску") : provider.description || "" )}</small></span></label>`).join("");
  if (status) {
    status.hidden = false;
    status.textContent = sourcing.providerSelectionProviders.size
      ? `Выбрано поставщиков: ${sourcing.providerSelectionProviders.size}. Поиск начнётся после нажатия «Запустить подбор».`
      : "Выберите от одного до трёх доступных поставщиков.";
  }
  start.disabled = sourcing.providerSelectionProviders.size === 0;
}

async function handleSharedProviderSelectionToggle() {
  const sourcing = state.sourcing;
  if (!sourcing || sourcing.sourceMode !== "provider_only" || sourcing.modalPhase !== "before_run") return;
  const generation = sourcing.requestGeneration;
  if (sourcing.providerSelectionCapabilities) {
    sourcing.providerSelectionEnabled = true;
    renderSharedProviderSelectionPanel();
    return;
  }
  const status = $("#shared-provider-selection-status");
  if (status) { status.hidden = false; status.textContent = "Проверяем локальную готовность…"; }
  try {
    const capabilities = await api("/api/sourcing/provider-selection-capabilities");
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation || sourcing.modalPhase !== "before_run") return;
    sourcing.providerSelectionCapabilities = capabilities;
    sourcing.providerSelectionEnabled = true;
    renderSharedProviderSelectionPanel();
  } catch (error) {
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation || sourcing.modalPhase !== "before_run") return;
    if (status) { status.hidden = false; status.textContent = error.message || "Не удалось проверить локальную готовность."; }
  }
}

async function startSharedSourcing() {
  const sourcing = state.sourcing;
  const pending = sourcing?.pendingSourcing;
  if (!pending || sourcing.modalContext !== "shared" || !["before_run", "failed"].includes(sourcing.modalPhase)) return;
  const providers = sourcing.providerSelectionEnabled
    ? [...sourcing.providerSelectionProviders]
    : null;
  if (sourcing.sourceMode === "provider_only" && sourcing.providerSelectionEnabled && !providers?.length) {
    renderSharedProviderSelectionPanel();
    return;
  }
  if (pending.kind === "row") {
    await executeSourcingForRow(pending.row, providers);
  } else if (pending.kind === "project") {
    await executeProjectSourcing(pending.rows, pending.documentId, pending.submitButton, providers);
  }
}

function handleSharedProviderSelection(event) {
  const key = String(event?.target?.dataset?.sharedProviderKey || "");
  if (!["etm_ipro", "vseinstrumenti", "tstn"].includes(key)) return;
  if (event.target.checked) state.sourcing.providerSelectionProviders.add(key);
  else state.sourcing.providerSelectionProviders.delete(key);
  renderSharedProviderSelectionPanel();
}

async function loadExcelMultiProviderCapabilities(tenderId) {
  const tender = state.excelTender;
  const userId = String(state.currentUser?.user_id || state.currentUser?.username || "");
  if (tender.multiProviderCapabilities && tender.multiProviderCapabilitiesTenderId === tenderId
      && tender.multiProviderCapabilitiesUserId === userId) return tender.multiProviderCapabilities;
  if (tender.multiProviderCapabilitiesPromise && tender.multiProviderCapabilitiesTenderId === tenderId
      && tender.multiProviderCapabilitiesUserId === userId) return tender.multiProviderCapabilitiesPromise;
  tender.multiProviderCapabilities = null;
  tender.multiProviderCapabilitiesTenderId = tenderId;
  tender.multiProviderCapabilitiesUserId = userId;
  const pending = api("/api/manual-tenders/sourcing/multi-provider-capabilities").then((capabilities) => {
    if (state.excelTender !== tender || state.authState !== "authenticated"
        || tender.workspace?.tender_id !== tenderId
        || String(state.currentUser?.user_id || state.currentUser?.username || "") !== userId) return null;
    tender.multiProviderCapabilities = capabilities;
    renderExcelMultiProviderPanel();
    return capabilities;
  }).finally(() => {
    if (state.excelTender === tender && tender.multiProviderCapabilitiesPromise === pending) {
      tender.multiProviderCapabilitiesPromise = null;
    }
  });
  tender.multiProviderCapabilitiesPromise = pending;
  return pending;
}

async function handleExcelMultiProviderToggle(event) {
  const enabled = event?.target?.checked === true;
  if (!enabled) {
    resetExcelMultiProviderChoice();
    return;
  }
  if (!state.excelTender.workspace || state.sourcing.sourceMode !== "provider_only") {
    resetExcelMultiProviderChoice();
    return;
  }
  state.excelTender.multiProviderEnabled = true;
  state.excelTender.multiProviderProviders = new Set();
  const tenderId = state.excelTender.workspace.tender_id;
  renderExcelMultiProviderPanel();
  const admission = $("#multi-provider-admission");
  try {
    const capabilities = await loadExcelMultiProviderCapabilities(tenderId);
    if (state.excelTender.workspace?.tender_id !== tenderId || !state.excelTender.multiProviderEnabled) return;
    if (!capabilities || !Array.isArray(capabilities.options || capabilities.providers)
        || !(capabilities.options || capabilities.providers).some((item) => item.available !== false)) {
      if (admission) { admission.hidden = false; admission.textContent = "Поставщики пока не готовы к поиску."; }
    } else if (admission) admission.hidden = true;
    renderExcelMultiProviderPanel();
  } catch (error) {
    if (state.excelTender.workspace?.tender_id !== tenderId) return;
    if (admission) { admission.hidden = false; admission.textContent = error.message || "Не удалось проверить доступность сравнения."; }
  }
}

function handleExcelMultiProviderSelection(event) {
  const key = String(event?.target?.dataset?.multiProviderKey || "");
  if (!["etm_ipro", "vseinstrumenti", "tstn"].includes(key)) return;
  if (event.target.checked) state.excelTender.multiProviderProviders.add(key);
  else state.excelTender.multiProviderProviders.delete(key);
  const admission = $("#multi-provider-admission");
  if (admission) admission.hidden = true;
}

function openSourcingModal() {
  renderSourcingHistoryControls();
  if (state.excelTender && typeof renderExcelMultiProviderPanel === "function") renderExcelMultiProviderPanel();
  renderSharedProviderSelectionPanel();
  $("#sourcing-modal").showModal();
  if (!state.sourcing.historyStatusLoaded) void loadSourcingHistoryStatus();
}

function restoreSourcingSubmitButton(sourcing, submission = sourcing?.activeSubmission) {
  if (!submission?.button) return;
  submission.button.disabled = submission.previousDisabled;
  submission.button.textContent = submission.previousLabel;
  if (sourcing.activeSubmission === submission) sourcing.activeSubmission = null;
}

function invalidateSourcingOperation(sourcing = state.sourcing) {
  if (!sourcing) return;
  sourcing.requestGeneration = (Number(sourcing.requestGeneration) || 0) + 1;
  restoreSourcingSubmitButton(sourcing);
}

function handleSourcingModalClose() {
  const modal = $("#sourcing-modal");
  if (modal?.open) return;
  const sourcing = state.sourcing;
  if (!sourcing) return;
  invalidateSourcingOperation(sourcing);
  sourcing.pendingSourcing = null;
  sourcing.providerSelectionEnabled = false;
  sourcing.providerSelectionProviders = new Set();
  sourcing.providerSelectionCapabilities = null;
  setSourcingModalPhase("closed", "none");
}

function setSourcingModalPhase(phase, context = state.sourcing?.modalContext || "shared") {
  if (!state.sourcing) return;
  state.sourcing.modalPhase = phase;
  state.sourcing.modalContext = phase === "closed" ? "none" : context;
  for (const control of $("#sourcing-modal")?.querySelectorAll?.(".sourcing-mode-controls, .modal-footer") || []) {
    control.hidden = context === "internet";
  }
  if (phase === "closed") {
    state.sourcing.reviewDetailNavigation = {sourceRowId:null, showCompletion:false, showEarlierActionableHint:false, requestPending:false};
    state.sourcing.fuzzyConfirmation = null;
    state.sourcing.manualHistorySearch = null;
    state.sourcing.manualHistoryConfirmation = null;
  }
  const submit = $("#tender-sourcing-submit");
  const sharedStart = $("#shared-sourcing-start");
  if (sharedStart) {
    sharedStart.hidden = context !== "shared" || !["before_run", "failed"].includes(phase);
    sharedStart.disabled = false;
    sharedStart.textContent = phase === "failed" ? "Повторить подбор" : "Запустить подбор";
  }
  if (!submit) return;
  const canLaunch = context === "excel_tender" && ["before_run", "failed"].includes(phase);
  submit.hidden = !canLaunch;
  if (canLaunch) {
    submit.disabled = false;
    submit.textContent = state.excelTender?.multiProviderEnabled
      ? (phase === "failed" ? "Повторить сравнение" : "Сравнить поставщиков")
      : (phase === "failed" ? "Повторить подбор" : "Запустить подбор по выбранным строкам");
  } else {
    submit.disabled = true;
    submit.textContent = phase === "queued" ? "В очереди…" : "Подбираем…";
  }
  renderSharedProviderSelectionPanel();
}

function sourcingModeLoadingCopy(mode) {
  return {
    one_c_then_provider: {
      title: "Проверяем историю 1С",
      detail: "Безопасно подтверждённые позиции останутся в истории; остальные будут проверены у поставщика.",
    },
    one_c_only: {
      title: "Ищем в истории 1С",
      detail: "Внешний поставщик не вызывается.",
    },
    provider_only: {
      title: "Ищем у поставщика",
      detail: "Позиции обрабатываются последовательно. Сравниваем структурированные характеристики.",
    },
  }[mode] || {
    title: "Ищем у поставщика",
    detail: "Позиции обрабатываются последовательно. Сравниваем структурированные характеристики.",
  };
}

function handleSourcingModeChange(event) {
  const nextMode = String(event?.target?.value || "");
  if (!Object.prototype.hasOwnProperty.call(SOURCING_MODE_LABELS, nextMode)) return;
  if (nextMode !== "provider_only" && state.sourcing.historyStatus?.available !== true) {
    renderSourcingHistoryControls();
    return;
  }
  state.sourcing.sourceMode = nextMode;
  if (nextMode !== "provider_only" && state.excelTender) resetExcelMultiProviderChoice();
  if (nextMode !== "provider_only") {
    state.sourcing.providerSelectionEnabled = false;
    state.sourcing.providerSelectionProviders = new Set();
  }
  state.sourcing.sourceModeTouched = true;
  state.sourcing.modeChangedAfterResult = Boolean(
    state.sourcing.result && sourcingResultMode(state.sourcing.result) !== nextMode,
  );
  renderSourcingHistoryControls();
  if (state.excelTender && typeof renderExcelMultiProviderPanel === "function") renderExcelMultiProviderPanel();
  renderSharedProviderSelectionPanel();
}

async function loadOneCHistoryStatus() {
  const generation = state.oneCHistory.requestGeneration;
  try {
    const status = await api("/api/one-c-history");
    if (!isCurrentOneCHistoryRequest(generation)) return;
    state.oneCHistory.status = status;
    renderOneCHistoryStatus();
  } catch (error) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    const node = $("#one-c-history-status");
    node.textContent = `Не удалось загрузить состояние истории: ${error.message}`;
    node.className = "mode-status warning";
  }
}

function renderOneCHistoryStatus() {
  const status = state.oneCHistory.status || {};
  const active = status.active_import;
  const profileById = new Map((status.profiles || []).map((profile) => [profile.profile_id, profile.name]));
  const node = $("#one-c-history-status");
  if (active) {
    const period = active.period_start || active.period_end ? `${active.period_start || "?"} — ${active.period_end || "?"}` : "период не определён";
    const profileName = active.mapping_profile_id ? profileById.get(active.mapping_profile_id) || "сохранённый профиль" : "без профиля";
    node.textContent = `Активная история: ${period}; ${active.item_count || 0} номенклатурных идентификаторов; ${active.event_count || 0} событий; ${active.usable_price_event_count || 0} событий с пригодной ценой; импортирована ${formatOneCHistoryDate(active.imported_at)}; профиль: ${profileName}.`;
    node.className = active.warning_count ? "mode-status warning" : "mode-status ok";
    if (Array.isArray(active.warnings) && active.warnings.length) {
      node.textContent += ` Предупреждения: ${active.warnings.map((warning) => `${warning.message} (${warning.count})`).join(" ")}`;
    }
  } else {
    node.textContent = "История ещё не импортирована.";
    node.className = "mode-status";
  }
  const lastAttempt = status.last_attempt;
  if (lastAttempt) node.textContent += ` Последняя попытка: ${lastAttempt.status} · ${formatOneCHistoryDate(lastAttempt.attempted_at)}.`;
  const activity = status.activity || {};
  const activityNode = $("#one-c-history-activity");
  if (activityNode) {
    const count = Number(activity.active_sourcing_count) || 0;
    activityNode.hidden = count === 0 && activity.update_in_progress !== true;
    activityNode.textContent = activity.update_in_progress === true
      ? "История 1С сейчас обновляется. Новый отчёт можно подготовить, а импорт станет доступен после завершения замены."
      : `История 1С сейчас используется в ${count} ${count === 1 ? "подборе" : count >= 2 && count <= 4 ? "подборах" : "подборах"}. Новый отчёт можно подготовить, но заменить активную историю можно после их завершения.`;
    activityNode.className = "mode-status history-activity-warning";
  }
  updateOneCHistoryImportButton();
  for (const selector of ["#one-c-history-profile", "#one-c-history-profile-update"]) {
    const select = $(selector);
    if (!select) continue;
    const selected = select.value;
    while (select.options.length > (selector.endsWith("profile-update") ? 1 : 1)) select.remove(1);
    (status.profiles || []).forEach((profile) => select.add(new Option(profile.name, profile.profile_id)));
    if ([...select.options].some((option) => option.value === selected)) select.value = selected;
  }
}

function renderOneCHistoryMapping(headers, mapping = {}, containerSelector = "#one-c-history-mappings") {
  const container = $(containerSelector);
  if (!container) return;
  container.replaceChildren();
  const groupFields = new Set(["item_code", "item_name", "unit", "article", "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency", "organization"]);
  const fields = containerSelector === "#one-c-history-group-mappings"
    ? ONE_C_HISTORY_FIELDS.filter(([field]) => groupFields.has(field))
    : state.oneCHistory.preview?.layout_type === "hierarchical_grouped"
      ? ONE_C_HISTORY_FIELDS.filter(([field]) => field !== "item_name")
      : ONE_C_HISTORY_FIELDS;
  fields.forEach(([field, label, recommended]) => {
    const wrapper = document.createElement("label");
    wrapper.className = `one-c-history-map${recommended ? " recommended" : ""}`;
    const title = document.createElement("span");
    title.className = "field-label";
    title.textContent = label;
    const select = document.createElement("select");
    select.className = "select";
    select.dataset.oneCHistoryField = field;
    select.add(new Option("Не сопоставлено", ""));
    (headers || []).forEach((header, index) => select.add(new Option(`${index + 1}. ${header || "(пустой заголовок)"}`, String(index))));
    const selected = mapping[field];
    select.value = selected === null || selected === undefined ? "" : String(selected);
    wrapper.append(title, select);
    container.append(wrapper);
  });
}

function oneCHistoryMappingPayload(containerSelector = "#one-c-history-mappings") {
  const mapping = {};
  $$(`${containerSelector} select`).forEach((select) => {
    mapping[select.dataset.oneCHistoryField] = select.value === "" ? null : Number(select.value);
  });
  return mapping;
}

function renderOneCHistoryPreview(preview) {
  state.oneCHistory.preview = preview;
  state.oneCHistory.analysisReady = !preview.mapping_required;
  $("#one-c-history-preview-panel").hidden = false;
  const sheet = $("#one-c-history-sheet");
  sheet.replaceChildren();
  (preview.sheet_names || [preview.sheet_name]).forEach((name) => sheet.add(new Option(name, name)));
  sheet.value = preview.sheet_name;
  $("#one-c-history-header-row").value = preview.header_row;
  $("#one-c-history-group-header-row").value = preview.group_header_row || "";
  $("#one-c-history-layout").value = preview.layout_type;
  $("#one-c-history-name-strategy").value = preview.item_name_parse_strategy || "none";
  const grouped = preview.layout_type === "hierarchical_grouped";
  $("#one-c-history-group-mappings").hidden = !grouped;
  $("#one-c-history-group-heading").hidden = !grouped;
  $("#one-c-history-group-hint").hidden = !grouped;
  renderOneCHistoryMapping(preview.group_headers || preview.headers, preview.group_field_mapping || {}, "#one-c-history-group-mappings");
  renderOneCHistoryMapping(preview.headers, preview.event_field_mapping || preview.field_mapping || {});
  updateOneCHistoryStructureAI(preview);
  const structureConfirmed = preview.structure_plan_confirmed === true;
  ["#one-c-history-sheet", "#one-c-history-header-row", "#one-c-history-group-header-row", "#one-c-history-layout", "#one-c-history-name-strategy", "#one-c-history-save-profile", "#one-c-history-profile-name", "#one-c-history-profile-update"].forEach((selector) => {
    const element = $(selector);
    if (element) element.disabled = structureConfirmed;
  });
  $$("#one-c-history-group-mappings select, #one-c-history-mappings select").forEach((select) => { select.disabled = structureConfirmed; });
  renderOneCHistorySummary(preview);
}

function updateOneCHistoryStructureAI(preview) {
  const panel = $("#one-c-history-structure-ai");
  if (!panel) return;
  const required = preview?.structure_plan_required === true;
  panel.hidden = !required;
  if (!required) return;
  const ai = preview.structure_ai || state.oneCHistory.status?.structure_ai || {};
  const status = $("#one-c-history-structure-ai-status");
  const button = $("#one-c-history-structure-ai-run");
  const confirm = $("#one-c-history-structure-ai-confirm");
  const confirmed = preview.structure_plan_confirmed === true;
  if (confirmed) {
    status.textContent = "Структура подтверждена. Проверьте предпросмотр и отдельно подтвердите импорт.";
    status.className = "mode-status ok";
    button.hidden = true;
    $("#one-c-history-structure-ai-review").hidden = false;
    confirm.disabled = true;
    confirm.textContent = "Структура подтверждена";
  } else {
    button.hidden = false;
    const multiSheet = Array.isArray(preview.sheet_names) && preview.sheet_names.length !== 1;
    button.disabled = state.oneCHistory.busy || ai.available !== true || multiSheet;
    status.textContent = multiSheet
      ? "В книге несколько листов. Частичная активация запрещена; сопоставьте её вручную или подготовьте одно-листовую выгрузку."
      : ai.enabled !== true
      ? "Анализ через Qwen отключён администратором. Можно продолжить ручное сопоставление."
      : ai.available === true
        ? "Формат документа не распознан. Qwen будет предложен только после нажатия этой кнопки: передаются лишь координаты, типы ячеек и структурные признаки; значения, заголовки и имена листов не отправляются."
        : "Qwen недоступен. Проверьте настройки; ручное сопоставление остаётся доступным.";
    status.className = ai.available === true ? "mode-status warning" : "mode-status";
    confirm.disabled = state.oneCHistory.busy || state.oneCHistory.structurePlanInspection?.status !== "candidate_verified_for_human_confirmation";
  }
}

function renderOneCHistoryStructurePlan(result) {
  const review = $("#one-c-history-structure-ai-review");
  const container = $("#one-c-history-structure-ai-sections");
  container.replaceChildren();
  (result.review_sections || []).forEach((section, sectionIndex) => {
    const block = document.createElement("section");
    block.className = "structure-ai-section";
    const heading = document.createElement("h5");
    heading.textContent = `Секция ${sectionIndex + 1}: строки ${section.start_row}–${section.end_row} · ${section.layout_type === "hierarchical_grouped" ? "с группами" : "плоская таблица"}`;
    block.append(heading);
    const table = document.createElement("table");
    table.className = "structure-ai-table";
    const head = document.createElement("tr");
    ["Роль", "Поле", "Ячейка заголовка", "Назначение", "Исходный заголовок"].forEach((label) => {
      const th = document.createElement("th"); th.textContent = label; head.append(th);
    });
    table.append(head);
    (section.mappings || []).forEach((mapping) => {
      const row = document.createElement("tr");
      [mapping.role === "group" ? "Группа" : "Событие", mapping.label, mapping.header_cell, `${mapping.column_label} · столбец ${mapping.column_index}`, mapping.header_text || "(пустой заголовок)"].forEach((value) => {
        const td = document.createElement("td"); td.textContent = String(value ?? ""); row.append(td);
      });
      table.append(row);
    });
    block.append(table);
    (section.sample_rows || []).forEach((sample) => {
      const line = document.createElement("p"); line.className = "structure-ai-samples";
      line.textContent = `Строка ${sample.source_row}: ${(sample.cells || []).map((cell) => `${cell.coordinate} = ${cell.value || "—"}`).join(" · ")}`;
      block.append(line);
    });
    container.append(block);
  });
  review.hidden = false;
  $("#one-c-history-structure-ai-confirm").disabled = result.status !== "candidate_verified_for_human_confirmation";
}

function oneCHistoryStructureAIMessage(status) {
  return ({
    timeout: "Сетевое ожидание провайдера завершилось. Предпросмотр сохранён; повторите запрос или используйте ручное сопоставление.",
    unavailable: "Qwen сейчас недоступен. Предпросмотр сохранён; используйте ручное сопоставление.",
    disabled: "Анализ через Qwen отключён администратором.",
    expired: "Время предпросмотра истекло. Загрузите файл повторно.",
    unsupported: "Для этой книги автоматическая интерпретация недоступна. Многолистовые книги нужно сопоставить вручную; частичная активация запрещена.",
    rejected: "Предложение Qwen не прошло независимую проверку. Используйте ручное сопоставление; активная история не изменилась.",
    review: "Не удалось надёжно подготовить контекст. Продолжите ручное сопоставление.",
    already_running: "Анализ структуры уже выполняется.",
    provider_busy: "Другой структурный запрос уже выполняется. Повторите позже; второй запрос не отправлялся.",
    attempt_limit: "Лимит попыток для этого предпросмотра исчерпан. Для новой попытки загрузите XLSX заново.",
    configuration_changed: "Настройки Qwen изменились во время запроса. Предложение отброшено; начните новый предпросмотр.",
    structure_already_confirmed: "Структура уже подтверждена. Проверьте предпросмотр и отдельно подтвердите импорт.",
    candidate_already_available: "Кандидат уже подготовлен. Проверьте его и подтвердите структурную интерпретацию.",
  })[status] || "Не удалось надёжно определить структуру документа. Продолжите ручное сопоставление.";
}

function invalidateOneCHistoryStructureAIReviewForManualEdit() {
  const preview = state.oneCHistory.preview;
  if (!preview) return;
  const hadCandidate = state.oneCHistory.structurePlanInspection?.status === "candidate_verified_for_human_confirmation";
  state.oneCHistory.structureImportRequest = null;
  state.oneCHistory.analysisReady = false;
  if (hadCandidate) {
    state.oneCHistory.structurePlanCandidateOnServer = true;
    state.oneCHistory.structurePlanInspection = null;
    $("#one-c-history-structure-ai-review").hidden = true;
    $("#one-c-history-structure-ai-sections").replaceChildren();
    $("#one-c-history-structure-ai-confirm").disabled = true;
    $("#one-c-history-structure-ai-status").textContent = "Для ручного сопоставления после проверки предложения загрузите этот XLSX заново через «Предпросмотр».";
    $("#one-c-history-structure-ai-status").className = "mode-status warning";
  }
}

function renderOneCHistorySummary(preview) {
  const summary = preview.summary || {};
  const warningLines = (summary.warnings || []).map((warning) => `${warning.message} (${warning.count})`);
  if (summary.missing_code_count > 0 && !warningLines.some((line) => line.includes("код номенклатуры"))) {
    warningLines.unshift("В отчёте не выгружен код номенклатуры. История будет импортирована, но идентификация одинаковых позиций будет менее надёжной.");
  }
  const lines = [];
  const identityMapping = preview.layout_type === "hierarchical_grouped" ? preview.group_field_mapping : preview.field_mapping;
  if (summary.event_count !== undefined && summary.missing_code_count === 0 && identityMapping?.item_code !== null && identityMapping?.item_code !== undefined) {
    lines.push("В сопоставлении обнаружен стабильный код номенклатуры; он используется как каноническая идентичность.");
  }
  if (summary.event_count !== undefined) {
    const period = summary.period_start || summary.period_end ? `${summary.period_start || "?"} — ${summary.period_end || "?"}` : "период не определён";
    lines.push(`Предпросмотр: ${period}; ${summary.physical_row_count || 0} физических строк; ${summary.group_count || 0} групп; ${summary.event_count || 0} событий; ${summary.item_count || 0} номенклатурных идентификаторов; ${summary.distinct_counterparty_count || 0} контрагентов; ${summary.unit_vocabulary_count || 0} единиц; ${summary.usable_price_event_count || 0} событий с пригодной ценой.`);
  }
  if (preview.mapping_required) lines.push("Сопоставление требует проверки. Импорт станет доступен после обновления предпросмотра.");
  if (warningLines.length) lines.push(...warningLines);
  setOneCHistoryMessage(lines.join(" ") || "Выберите сопоставление и нажмите «Проверить сопоставление».", warningLines.length || preview.mapping_required ? "warning" : "ok");
  const tbody = $("#one-c-history-sample");
  tbody.replaceChildren();
  (preview.sample || []).slice(0, 12).forEach((row) => {
    const tr = document.createElement("tr");
    [row.source_row, row.item_name, row.item_code_present ? "есть" : "нет", row.unit, row.document_date, row.quantity, row.effective_unit_price_gross || row.reported_unit_price_gross, row.amount_gross]
      .forEach((value) => { const td = document.createElement("td"); td.textContent = value === null || value === undefined || value === "" ? "—" : String(value); tr.append(td); });
    tbody.append(tr);
  });
  updateOneCHistoryImportButton();
}

function updateOneCHistoryImportButton() {
  const button = $("#one-c-history-import");
  if (!button) return;
  const activity = state.oneCHistory.status?.activity || {};
  button.disabled = !state.oneCHistory.analysisReady || state.oneCHistory.busy || activity.replacement_allowed === false;
}

async function startOneCHistoryPreview() {
  state.oneCHistory.requestGeneration += 1;
  const generation = state.oneCHistory.requestGeneration;
  const file = $("#one-c-history-file").files?.[0];
  if (!file) { toast("Выберите отчёт XLSX", "error"); return; }
  state.oneCHistory.busy = true;
  state.oneCHistory.preview = null;
  state.oneCHistory.analysisReady = false;
  state.oneCHistory.structurePlanInspection = null;
  state.oneCHistory.structureImportRequest = null;
  state.oneCHistory.structurePlanCandidateOnServer = false;
  $("#one-c-history-structure-ai-review").hidden = true;
  $("#one-c-history-structure-ai-sections").replaceChildren();
  $("#one-c-history-structure-ai-confirm").disabled = true;
  $("#one-c-history-preview").disabled = true;
  $("#one-c-history-preview-panel").hidden = true;
  setOneCHistoryMessage("Проверяем архив и строим ограниченный предпросмотр…");
  try {
    const form = new FormData();
    form.append("file", file);
    if ($("#one-c-history-profile").value) form.append("profile_id", $("#one-c-history-profile").value);
    const preview = await api("/api/one-c-history/previews", {method:"POST", body:form});
    if (!isCurrentOneCHistoryRequest(generation)) return;
    renderOneCHistoryPreview(preview);
  } catch (error) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    setOneCHistoryMessage(error.message, "warning");
    toast(error.message, "error");
  } finally {
    if (isCurrentOneCHistoryRequest(generation)) {
      state.oneCHistory.busy = false;
      $("#one-c-history-preview").disabled = false;
      if (state.oneCHistory.preview) updateOneCHistoryStructureAI(state.oneCHistory.preview);
      updateOneCHistoryImportButton();
    }
  }
}

async function inspectOneCHistorySheet() {
  const preview = state.oneCHistory.preview;
  if (!preview) return;
  const generation = state.oneCHistory.requestGeneration;
  try {
    const sheetName = $("#one-c-history-sheet").value;
    const headerRow = Number($("#one-c-history-header-row").value) || null;
    const groupHeaderRow = Number($("#one-c-history-group-header-row").value) || null;
    const queryParams = new URLSearchParams();
    if (headerRow) queryParams.set("event_header_row", String(headerRow));
    if (groupHeaderRow) queryParams.set("group_header_row", String(groupHeaderRow));
    const queryString = queryParams.toString();
    const query = queryString ? `?${queryString}` : "";
    const result = await api(`/api/one-c-history/previews/${encodeURIComponent(preview.preview_id)}/sheets/${encodeURIComponent(sheetName)}${query}`);
    if (!isCurrentOneCHistoryRequest(generation)) return;
    preview.sheet_name = sheetName;
    preview.header_row = result.header_row;
    preview.group_header_row = result.group_header_row;
    preview.event_header_row = result.event_header_row;
    preview.headers = result.headers;
    preview.group_headers = result.group_headers;
    preview.field_mapping = result.field_mapping;
    preview.group_field_mapping = result.group_field_mapping;
    preview.event_field_mapping = result.event_field_mapping;
    preview.layout_type = result.layout_type || preview.layout_type;
    $("#one-c-history-header-row").value = result.header_row;
    $("#one-c-history-group-header-row").value = result.group_header_row || "";
    $("#one-c-history-layout").value = preview.layout_type;
    const grouped = preview.layout_type === "hierarchical_grouped";
    $("#one-c-history-group-mappings").hidden = !grouped;
    $("#one-c-history-group-heading").hidden = !grouped;
    $("#one-c-history-group-hint").hidden = !grouped;
    renderOneCHistoryMapping(result.group_headers || result.headers, result.group_field_mapping || {}, "#one-c-history-group-mappings");
    renderOneCHistoryMapping(result.headers, result.event_field_mapping || result.field_mapping);
    state.oneCHistory.analysisReady = false;
    renderOneCHistorySummary({...preview, mapping_required:true, summary:{warnings:[]}, sample:[]});
    if (state.oneCHistory.structurePlanCandidateOnServer) {
      setOneCHistoryMessage("Для ручного сопоставления после проверки предложения загрузите этот XLSX заново через «Предпросмотр».", "warning");
    }
  } catch (error) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    setOneCHistoryMessage(error.message, "warning");
  }
}

async function analyzeOneCHistoryMapping() {
  const preview = state.oneCHistory.preview;
  if (!preview) return;
  if (state.oneCHistory.structurePlanCandidateOnServer) {
    setOneCHistoryMessage("Для ручного сопоставления после проверки предложения загрузите этот XLSX заново через «Предпросмотр».", "warning");
    return;
  }
  state.oneCHistory.structureImportRequest = null;
  const generation = state.oneCHistory.requestGeneration;
  state.oneCHistory.busy = true;
  state.oneCHistory.analysisReady = false;
  $("#one-c-history-import").disabled = true;
  try {
    const analyzed = await api(`/api/one-c-history/previews/${encodeURIComponent(preview.preview_id)}/mapping`, {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({
        sheet_name:$("#one-c-history-sheet").value,
        header_row:Number($("#one-c-history-header-row").value),
        group_header_row:Number($("#one-c-history-group-header-row").value) || null,
        event_header_row:Number($("#one-c-history-header-row").value),
        layout_type:$("#one-c-history-layout").value,
        field_mapping:oneCHistoryMappingPayload(),
        group_field_mapping:oneCHistoryMappingPayload("#one-c-history-group-mappings"),
        event_field_mapping:oneCHistoryMappingPayload(),
        item_name_parse_strategy:$("#one-c-history-name-strategy").value,
      }),
    });
    if (!isCurrentOneCHistoryRequest(generation)) return;
    state.oneCHistory.preview = analyzed;
    renderOneCHistoryPreview(analyzed);
    state.oneCHistory.analysisReady = true;
    updateOneCHistoryImportButton();
  } catch (error) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    setOneCHistoryMessage(error.message, "warning");
    toast(error.message, "error");
  } finally {
    if (isCurrentOneCHistoryRequest(generation)) {
      state.oneCHistory.busy = false;
      updateOneCHistoryImportButton();
    }
  }
}

async function analyzeOneCHistoryStructureWithAI() {
  const preview = state.oneCHistory.preview;
  if (!preview?.structure_plan_required || preview.structure_plan_confirmed === true || state.oneCHistory.busy || preview.structure_ai?.available !== true) return;
  const generation = state.oneCHistory.requestGeneration;
  state.oneCHistory.busy = true;
  $("#one-c-history-structure-ai-run").disabled = true;
  $("#one-c-history-structure-ai-confirm").disabled = true;
  $("#one-c-history-structure-ai-status").textContent = "ИИ анализирует признаки структуры таблицы… Значения ячеек не отправляются.";
  $("#one-c-history-structure-ai-status").className = "mode-status";
  updateOneCHistoryImportButton();
  try {
    const result = await api(`/api/one-c-history/previews/${encodeURIComponent(preview.preview_id)}/structure-plan/qwen`, {method:"POST"});
    if (!isCurrentOneCHistoryRequest(generation)) return;
    if (result.status === "candidate_verified_for_human_confirmation") {
      state.oneCHistory.structurePlanInspection = result;
      state.oneCHistory.structurePlanCandidateOnServer = true;
      renderOneCHistoryStructurePlan(result);
      $("#one-c-history-structure-ai-status").textContent = "Предложение прошло структурную проверку. Проверьте заголовки, назначения столбцов и примеры перед подтверждением.";
      $("#one-c-history-structure-ai-status").className = "mode-status warning";
    } else {
      $("#one-c-history-structure-ai-status").textContent = oneCHistoryStructureAIMessage(result.status);
      $("#one-c-history-structure-ai-status").className = "mode-status warning";
      $("#one-c-history-structure-ai-confirm").disabled = true;
    }
  } catch (_) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    $("#one-c-history-structure-ai-status").textContent = "Не удалось получить структурное предложение. Предпросмотр сохранён; используйте ручное сопоставление.";
    $("#one-c-history-structure-ai-status").className = "mode-status warning";
  } finally {
    if (isCurrentOneCHistoryRequest(generation)) {
      state.oneCHistory.busy = false;
      $("#one-c-history-structure-ai-run").disabled = preview.structure_ai?.available !== true;
      $("#one-c-history-structure-ai-confirm").disabled = state.oneCHistory.structurePlanInspection?.status !== "candidate_verified_for_human_confirmation";
      updateOneCHistoryImportButton();
    }
  }
}

async function confirmOneCHistoryStructurePlan() {
  const preview = state.oneCHistory.preview;
  const candidate = state.oneCHistory.structurePlanInspection;
  if (!preview || candidate?.status !== "candidate_verified_for_human_confirmation" || state.oneCHistory.busy) return;
  const generation = state.oneCHistory.requestGeneration;
  state.oneCHistory.busy = true;
  $("#one-c-history-structure-ai-confirm").disabled = true;
  $("#one-c-history-structure-ai-status").textContent = "Повторно проверяем план по исходному файлу…";
  $("#one-c-history-structure-ai-status").className = "mode-status";
  updateOneCHistoryImportButton();
  try {
    const confirmed = await api(`/api/one-c-history/previews/${encodeURIComponent(preview.preview_id)}/structure-plan/confirm`, {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({source_sha256:candidate.source_sha256, plan_sha256:candidate.plan_sha256, confirmed:true}),
    });
    if (!isCurrentOneCHistoryRequest(generation)) return;
    if (confirmed.status !== "structure_confirmed_for_import_review" || confirmed.snapshot_activation_allowed !== false) {
      throw new Error("Структурный план не подтверждён.");
    }
    state.oneCHistory.structureImportRequest = confirmed.import_request;
    state.oneCHistory.structurePlanCandidateOnServer = true;
    preview.sheet_name = confirmed.import_request.sheet_name;
    preview.header_row = confirmed.import_request.header_row;
    preview.group_header_row = confirmed.import_request.group_header_row;
    preview.event_header_row = confirmed.import_request.event_header_row;
    preview.layout_type = confirmed.import_request.layout_type;
    preview.field_mapping = confirmed.import_request.field_mapping;
    preview.group_field_mapping = confirmed.import_request.group_field_mapping;
    preview.event_field_mapping = confirmed.import_request.event_field_mapping;
    preview.mapping_required = false;
    preview.structure_plan_confirmed = true;
    preview.summary = confirmed.preview?.summary || {};
    preview.sample = confirmed.preview?.sample || [];
    renderOneCHistoryPreview(preview);
    state.oneCHistory.analysisReady = true;
    updateOneCHistoryImportButton();
  } catch (error) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    $("#one-c-history-structure-ai-status").textContent = error.message === "Структурный план не подтверждён."
      ? error.message : "Не удалось подтвердить структуру по исходному файлу. Загрузите файл повторно или используйте ручное сопоставление.";
    $("#one-c-history-structure-ai-status").className = "mode-status warning";
  } finally {
    if (isCurrentOneCHistoryRequest(generation)) {
      state.oneCHistory.busy = false;
      if (preview.structure_plan_confirmed === true) updateOneCHistoryStructureAI(preview);
      else {
        $("#one-c-history-structure-ai-run").disabled = preview.structure_ai?.available !== true;
        $("#one-c-history-structure-ai-confirm").disabled = state.oneCHistory.structurePlanInspection?.status !== "candidate_verified_for_human_confirmation";
      }
      updateOneCHistoryImportButton();
    }
  }
}

async function importOneCHistory() {
  const preview = state.oneCHistory.preview;
  if (!preview || !state.oneCHistory.analysisReady) return;
  const canManageProfiles = state.currentUser?.capabilities?.settings === true;
  const saveProfile = canManageProfiles && $("#one-c-history-save-profile").checked;
  const profileId = canManageProfiles ? $("#one-c-history-profile-update").value || null : null;
  const profileName = canManageProfiles ? $("#one-c-history-profile-name").value.trim() : "";
  if (saveProfile && !profileId && !profileName) { toast("Укажите название нового профиля", "error"); return; }
  const active = state.oneCHistory.status?.active_import || {};
  const next = preview.summary || {};
  const period = (value) => {
    const start = formatSourcingHistoryDate(value?.period_start) || "?";
    const end = formatSourcingHistoryDate(value?.period_end) || "?";
    return value?.period_start || value?.period_end ? `${start} — ${end}` : "период не определён";
  };
  const confirmation = `Заменить общую историю закупок 1С?\n\nТекущий период: ${period(active)}\nНовый период: ${period(next)}\n\nПосле активации новый отчёт будет использоваться всеми пользователями.`;
  if (!window.confirm(confirmation)) return;
  const generation = state.oneCHistory.requestGeneration;
  state.oneCHistory.busy = true;
  $("#one-c-history-import").disabled = true;
  try {
    const importPayload = state.oneCHistory.structureImportRequest
      ? {...state.oneCHistory.structureImportRequest, save_profile:false, profile_id:null, profile_name:null}
      : {
        preview_id:preview.preview_id,
        sheet_name:$("#one-c-history-sheet").value,
        header_row:Number($("#one-c-history-header-row").value),
        group_header_row:Number($("#one-c-history-group-header-row").value) || null,
        event_header_row:Number($("#one-c-history-header-row").value),
        layout_type:$("#one-c-history-layout").value,
        field_mapping:oneCHistoryMappingPayload(),
        group_field_mapping:oneCHistoryMappingPayload("#one-c-history-group-mappings"),
        event_field_mapping:oneCHistoryMappingPayload(),
        item_name_parse_strategy:$("#one-c-history-name-strategy").value,
        save_profile:saveProfile,
        profile_id:saveProfile ? profileId : null,
        profile_name:profileName || null,
      };
    const result = await api("/api/one-c-history/imports", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(importPayload),
    });
    if (!isCurrentOneCHistoryRequest(generation)) return;
    const importMessage = result.idempotent ? "Этот XLSX уже является активной историей" : "История закупок 1С заменена";
    const postCommitWarnings = Array.isArray(result.warnings) ? result.warnings.filter(Boolean) : [];
    const warningSuffix = result.status === "succeeded" && postCommitWarnings.length
      ? `, но есть предупреждение: ${postCommitWarnings.join(" ")}`
      : "";
    toast(`${importMessage}${warningSuffix}`, "success");
    state.oneCHistory.preview = null;
    state.oneCHistory.analysisReady = false;
    state.oneCHistory.structurePlanInspection = null;
    state.oneCHistory.structureImportRequest = null;
    state.oneCHistory.structurePlanCandidateOnServer = false;
    $("#one-c-history-preview-panel").hidden = true;
    await Promise.all([loadOneCHistoryStatus(), loadSourcingHistoryStatus()]);
  } catch (error) {
    if (!isCurrentOneCHistoryRequest(generation)) return;
    setOneCHistoryMessage(error.message, "warning");
    toast(error.message, "error");
    await Promise.all([loadOneCHistoryStatus(), loadSourcingHistoryStatus()]);
  } finally {
    if (isCurrentOneCHistoryRequest(generation)) {
      state.oneCHistory.busy = false;
      updateOneCHistoryImportButton();
    }
  }
}

function updateSourcingProviderFields() {
  const provider = $("#settings-sourcing-provider");
  const url = $("#settings-demo-store-url");
  if (!provider || !url) return;
  url.disabled = provider.value !== "demo_store_http";
  ["#settings-etm-environment", "#settings-etm-warehouses", "#settings-etm-base-url", "#settings-etm-login", "#settings-etm-password"]
    .forEach((selector) => { const element = $(selector); if (element) element.disabled = provider.value !== "etm_ipro"; });
}

function updateSourcingStatus() {
  const ai = state.sourcingHealth?.ai || state.config?.sourcing?.ai || {};
  const status = ai.status || "not_configured";
  const keyReady = Boolean(state.settings?.yandex?.ai_api_key_configured);
  const element = $("#settings-ai-connection");
  if (!element) return;
  if (status === "ready") {
    element.textContent = "Qwen подключён · AI Studio";
    element.className = "mode-status ok";
  } else if (status === "access_denied") {
    element.textContent = "Ключ не имеет доступа к AI Studio. Используется резервный режим.";
    element.className = "mode-status warning";
  } else if (!keyReady) {
    element.textContent = "Qwen / AI Studio: ключ не настроен.";
    element.className = "mode-status warning";
  } else if (ai.available) {
    element.textContent = "Qwen настроен; доступ проверится при подборе.";
    element.className = "mode-status warning";
  } else {
    element.textContent = "Qwen / AI Studio: ключ настроен; модель или доступ не проверены.";
    element.className = "mode-status warning";
  }
}

async function saveSettings() {
  if (state.currentUser?.capabilities?.settings !== true) return;
  const codes = $("#settings-language-codes").value.split(",").map((value) => value.trim()).filter(Boolean);
  if (!codes.length) { toast("Укажите хотя бы один язык OCR", "error"); return; }
  const apiKey = $("#settings-api-key").value.trim();
  const aiApiKey = $("#settings-ai-api-key").value.trim();
  const internetSearchApiKey = $("#settings-internet-search-api-key").value.trim();
  const etmLogin = $("#settings-etm-login").value.trim();
  const etmPassword = $("#settings-etm-password").value.trim();
  const etmWarehouses = $("#settings-etm-warehouses").value.split(",").map((value) => value.trim()).filter(Boolean);
  const selectedProvider = $("#settings-sourcing-provider").value;
  const payload = {
    processing_mode: "cloud",
    yandex: {
      folder_id: $("#settings-folder-id").value.trim(),
      vision_model: $("#settings-vision-model").value,
      language_codes: codes,
      llm_model: $("#settings-llm-model").value.trim(),
    },
    sourcing: {
      provider: selectedProvider,
      demo_store_base_url: $("#settings-demo-store-url").value.trim(),
      etm_ipro: {
        enabled: selectedProvider === "etm_ipro" || Boolean(state.settings?.sourcing?.etm_ipro?.enabled),
        environment: $("#settings-etm-environment").value,
        warehouse_codes: etmWarehouses,
        base_url_override: $("#settings-etm-base-url").value.trim(),
      },
      internet_search: {
        enabled: $("#settings-internet-search-enabled").checked === true,
        max_search_queries_per_job: Number($("#settings-internet-search-queries").value),
        daily_search_operation_limit: Number($("#settings-internet-search-daily").value),
        max_page_requests_per_job: Number($("#settings-internet-search-pages").value),
        max_published_cards: Number($("#settings-internet-search-cards").value),
        parallel_page_downloads: Number($("#settings-internet-search-concurrency").value),
      },
    },
    one_c_history: {
      structure_ai_enabled: $("#settings-one-c-structure-ai-enabled").checked === true,
      currency: ($("#settings-one-c-history-currency")?.value || "").trim().toUpperCase(),
    },
  };
  if (apiKey) payload.api_key = apiKey;
  if (aiApiKey) payload.ai_api_key = aiApiKey;
  if (internetSearchApiKey) payload.internet_search_api_key = internetSearchApiKey;
  if (etmLogin) payload.etm_login = etmLogin;
  if (etmPassword) payload.etm_password = etmPassword;
  try {
    state.settings = await api("/api/settings", {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    const health = await api("/api/health");
    state.ocrHealth = health.cloud_ocr;
    state.sourcingHealth = health.sourcing || null;
    $("#settings-api-key").value = "";
    $("#settings-ai-api-key").value = "";
    $("#settings-internet-search-api-key").value = "";
    $("#settings-etm-login").value = "";
    $("#settings-etm-password").value = "";
    initializeSettings(state.settings);
    updateCloudStatus();
    updateSourcingStatus();
    $("#settings-modal").close();
    toast("Системные настройки сохранены", "success");
  } catch (error) { toast(error.message, "error"); }
}

async function deleteInternetSearchApiKey() {
  if (state.currentUser?.capabilities?.settings !== true) return;
  if (!window.confirm("Удалить сохранённый ключ Yandex Search API?")) return;
  try {
    await api("/api/settings/internet-search-api-key", {method: "DELETE"});
    state.settings = await api("/api/settings");
    initializeSettings(state.settings);
    toast("Ключ Yandex Search API удалён", "success");
  } catch (error) { toast(error.message, "error"); }
}

function populateFilters() {
  const type = $("#type-filter");
  Object.entries(state.config.row_types).forEach(([value, label]) => type.add(new Option(label, value)));
  const status = $("#status-filter");
  Object.entries(state.config.statuses).forEach(([value, label]) => status.add(new Option(label, value)));
}

function initializeExportColumns() {
  const available = new Set(state.config.columns.map((column) => column.key));
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("averonExportConfig") || "null"); } catch (_) {}
  const savedOrder = Array.isArray(saved?.order) ? saved.order.filter((key) => available.has(key)) : [];
  const remaining = state.config.columns.map((column) => column.key).filter((key) => !savedOrder.includes(key));
  state.exportOrder = [...savedOrder, ...remaining];
  const selected = Array.isArray(saved?.selected) ? saved.selected.filter((key) => available.has(key)) : state.config.default_export_columns;
  state.exportSelected = new Set(selected);
  renderExportColumns();
}

function saveExportPreferences() {
  localStorage.setItem("averonExportConfig", JSON.stringify({
    order: state.exportOrder,
    selected: [...state.exportSelected],
  }));
}

function newManualRowId() {
  if (globalThis.crypto?.randomUUID) return `manual-${globalThis.crypto.randomUUID()}`;
  return `manual-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function manualRow(values = {}) {
  const row = {id: String(values.id || newManualRowId()), row_type: "item", source_origin: "manual", selected: values.selected !== false};
  MANUAL_FIELDS.forEach((key) => { row[key] = String(values[key] ?? ""); });
  return row;
}

function manualDraftPayload() {
  return {
    active: Boolean(state.manual.active),
    rows: state.manual.rows.map((row) => ({
      id: row.id,
      selected: row.selected !== false,
      ...Object.fromEntries(MANUAL_FIELDS.map((key) => [key, String(row[key] ?? "")])),
    })),
  };
}

function saveManualDraft() {
  try { sessionStorage.setItem(MANUAL_DRAFT_KEY, JSON.stringify(manualDraftPayload())); } catch (_) {}
}

function loadManualDraft() {
  try {
    const payload = JSON.parse(sessionStorage.getItem(MANUAL_DRAFT_KEY) || "null");
    if (!payload || !Array.isArray(payload.rows)) return;
    state.manual.active = Boolean(payload.active);
    state.manual.rows = payload.rows.map((row) => manualRow(row));
  } catch (_) {
    state.manual = {active: false, rows: []};
  }
}

function manualRowById(id) {
  return state.manual.rows.find((row) => row.id === id);
}

function manualRowValidation(row) {
  const errors = [];
  const warnings = [];
  const identity = ["name", "type_mark", "code"].some((key) => String(row[key] || "").trim());
  if (!identity) errors.push("Укажите наименование, модель или артикул.");
  const quantity = String(row.quantity || "").trim();
  const unit = String(row.unit || "").trim();
  let quantityValid = true;
  if (quantity) {
    quantityValid = /^\d+(?:[.,]\d+)?$/.test(quantity) && Number(quantity.replace(",", ".")) > 0;
    if (!quantityValid) errors.push("Количество должно быть числом больше нуля.");
    else if (!unit) warnings.push("Для расчёта итоговой стоимости укажите количество и единицу.");
  }
  return {valid: !errors.length, errors, warnings, quantityTrusted: Boolean(quantity && quantityValid && unit)};
}

function isBlankManualPlaceholder(row) {
  return MANUAL_FIELDS.every((key) => !String(row[key] || "").trim());
}

function manualFeedbackHtml(validation) {
  return [...validation.errors.map((message) => `<span class="manual-error">${escapeHtml(message)}</span>`), ...validation.warnings.map((message) => `<span class="manual-warning">${escapeHtml(message)}</span>`)].join("");
}

function updateManualRowFeedback(row) {
  const node = document.querySelector(`#manual-body tr[data-manual-id="${CSS.escape(row.id)}"]`);
  if (!node) return;
  const validation = manualRowValidation(row);
  node.classList.toggle("manual-invalid", !validation.valid);
  const feedback = node.querySelector(".manual-row-feedback");
  if (feedback) feedback.innerHTML = manualFeedbackHtml(validation);
  updateManualSummary();
}

function updateManualSummary() {
  const selected = state.manual.rows.filter((row) => row.selected !== false).length;
  const badge = $("#manual-selected-count");
  if (badge) badge.textContent = `Выбрано: ${selected}`;
  const selectAll = $("#manual-select-all");
  if (selectAll) {
    selectAll.checked = Boolean(state.manual.rows.length) && state.manual.rows.every((row) => row.selected !== false);
    selectAll.indeterminate = state.manual.rows.some((row) => row.selected !== false) && !selectAll.checked;
  }
}

function renderManualRows() {
  const body = $("#manual-body");
  if (!body) return;
  body.innerHTML = state.manual.rows.map((row, index) => {
    const validation = manualRowValidation(row);
    const input = (key, label, placeholder = "") => `<input class="manual-cell-input" data-manual-id="${escapeHtml(row.id)}" data-key="${key}" aria-label="${escapeHtml(label)}" placeholder="${escapeHtml(placeholder)}" value="${escapeHtml(row[key])}">`;
    return `<tr data-manual-id="${escapeHtml(row.id)}" class="${validation.valid ? "" : "manual-invalid"}">
      <td class="manual-selector"><input class="manual-row-select" data-manual-id="${escapeHtml(row.id)}" type="checkbox" ${row.selected !== false ? "checked" : ""} aria-label="Выбрать строку ${index + 1}"></td>
      <td class="manual-number">${index + 1}</td>
      <td>${input("name", "Наименование или описание", "Например: насос циркуляционный")}</td>
      <td>${input("type_mark", "Модель или тип", "Модель / тип")}</td>
      <td>${input("manufacturer", "Производитель", "Производитель")}</td>
      <td>${input("code", "Артикул или код", "Артикул / код")}</td>
      <td>${input("quantity", "Количество", "2 или 2,5")}</td>
      <td><input class="manual-cell-input" list="manual-unit-suggestions" data-manual-id="${escapeHtml(row.id)}" data-key="unit" aria-label="Единица измерения" placeholder="шт." value="${escapeHtml(row.unit)}"></td>
      <td class="manual-actions"><div><button class="button text manual-understand" type="button" data-manual-id="${escapeHtml(row.id)}">Разобрать</button><button class="button text manual-delete" type="button" data-manual-id="${escapeHtml(row.id)}" aria-label="Удалить строку ${index + 1}">Удалить</button></div><div class="manual-row-feedback">${manualFeedbackHtml(validation)}</div></td>
    </tr>`;
  }).join("");
  $("#manual-empty").hidden = state.manual.rows.length > 0;
  body.querySelectorAll(".manual-cell-input").forEach((input) => {
    input.addEventListener("input", () => {
      const row = manualRowById(input.dataset.manualId);
      if (!row) return;
      row[input.dataset.key] = input.value;
      saveManualDraft();
      updateManualRowFeedback(row);
    });
    input.addEventListener("focus", () => { const row = manualRowById(input.dataset.manualId); if (row) input.closest("tr")?.classList.add("manual-focused"); });
    input.addEventListener("blur", () => input.closest("tr")?.classList.remove("manual-focused"));
  });
  body.querySelectorAll(".manual-row-select").forEach((input) => input.addEventListener("change", () => {
    const row = manualRowById(input.dataset.manualId);
    if (!row) return;
    row.selected = input.checked;
    saveManualDraft();
    updateManualSummary();
  }));
  body.querySelectorAll(".manual-delete").forEach((button) => button.addEventListener("click", () => {
    state.manual.rows = state.manual.rows.filter((row) => row.id !== button.dataset.manualId);
    saveManualDraft();
    renderManualRows();
  }));
  body.querySelectorAll(".manual-understand").forEach((button) => button.addEventListener("click", () => {
    const row = manualRowById(button.dataset.manualId);
    if (row) openManualUnderstanding(row);
  }));
  updateManualSummary();
}

function addManualRow(values = {}) {
  state.manual.rows.push(manualRow(values));
  saveManualDraft();
  renderManualRows();
  const last = state.manual.rows[state.manual.rows.length - 1];
  requestAnimationFrame(() => document.querySelector(`.manual-cell-input[data-manual-id="${CSS.escape(last.id)}"][data-key="name"]`)?.focus());
}

function openManualWorkspace() {
  cancelDocumentNavigation();
  state.manual.active = true;
  if (!state.manual.rows.length) state.manual.rows.push(manualRow());
  saveManualDraft();
  renderManualRows();
  setView("manual");
}

function returnToStartFromManual() {
  state.manual.active = false;
  saveManualDraft();
  setView("upload");
  void loadRecentExcelTenders().catch(() => {});
}

function clearExcelTenderState() {
  const generation = (state.excelTender?.pollGeneration || 0) + 1;
  clearTenderExportFailure();
  if (state.excelTender?.filterTimer) clearTimeout(state.excelTender.filterTimer);
  state.excelTender = {previewId:null,jobId:null,pollGeneration:generation,preview:null,workspace:null,selectedIds:new Set(),filterTimer:null,sourcingActive:false,exportActive:false,exportJobId:null,selectedExportRunId:null,latestRuns:[],latestExports:[],selectedExportId:null,historyDecisionRevision:0,historyDecisionDigest:null,multiProviderEnabled:false,multiProviderProviders:new Set(),multiProviderCapabilities:null,multiProviderCapabilitiesPromise:null,multiProviderCapabilitiesTenderId:null,multiProviderCapabilitiesUserId:null};
  try { sessionStorage.removeItem(EXCEL_TENDER_VIEW_KEY); } catch (_) {}
  const file = $("#tender-xlsx-file");
  if (file) file.value = "";
  const rows = $("#tender-rows");
  if (rows) rows.replaceChildren();
  const summary = $("#tender-preview-summary");
  if (summary) summary.replaceChildren();
  const status = $("#tender-preview-status");
  if (status) status.textContent = "Выберите файл .xlsx или скачайте шаблон Averon.";
  const workspacePane = $("#tender-workspace-pane");
  if (workspacePane) workspacePane.hidden = true;
  const previewPane = $("#tender-preview-pane");
  if (previewPane) previewPane.hidden = false;
  const sourcingSubmit = $("#tender-sourcing-submit");
  if (sourcingSubmit) setSourcingModalPhase("closed", "none");
}

function storeExcelTenderView(tenderId) {
  const userId = String(state.currentUser?.user_id || state.currentUser?.username || "");
  if (!tenderId || !userId) return;
  try { sessionStorage.setItem(EXCEL_TENDER_VIEW_KEY, JSON.stringify({tender_id:tenderId,user_id:userId})); } catch (_) {}
}

async function restoreExcelTenderWorkspace() {
  let stored;
  try { stored = JSON.parse(sessionStorage.getItem(EXCEL_TENDER_VIEW_KEY) || "null"); } catch (_) { stored = null; }
  const userId = String(state.currentUser?.user_id || state.currentUser?.username || "");
  if (!stored || stored.user_id !== userId || typeof stored.tender_id !== "string") {
    if (stored) { try { sessionStorage.removeItem(EXCEL_TENDER_VIEW_KEY); } catch (_) {} }
    return false;
  }
  try {
    const workspace = await api(`/api/manual-tenders/${encodeURIComponent(stored.tender_id)}`);
    openExcelTenderWorkspace(workspace, {persist:false});
    return true;
  } catch (_) {
    try { sessionStorage.removeItem(EXCEL_TENDER_VIEW_KEY); } catch (_) {}
    return false;
  }
}

async function downloadExcelTenderTemplate() {
  try {
    const response = await api("/api/manual-tenders/template");
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = "Averon_Шаблон_тендера_v1.xlsx";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) { toast(error.message || "Не удалось скачать шаблон", "error"); }
}

function openExcelTenderImport() {
  state.excelTender.pollGeneration += 1;
  state.excelTender.previewId = null;
  state.excelTender.jobId = null;
  state.excelTender.workspace = null;
  state.excelTender.sourcingActive = false;
  state.excelTender.exportActive = false;
  state.excelTender.exportJobId = null;
  state.excelTender.selectedExportRunId = null;
  state.excelTender.latestRuns = [];
  state.excelTender.latestExports = [];
  state.excelTender.selectedExportId = null;
  state.excelTender.historyDecisionRevision = 0;
  state.excelTender.historyDecisionDigest = null;
  state.excelTender.exportActive = false;
  state.excelTender.exportJobId = null;
  state.excelTender.selectedExportRunId = null;
  state.excelTender.latestExports = [];
  state.excelTender.selectedExportId = null;
  state.excelTender.selectedIds = new Set();
  resetExcelMultiProviderState();
  setSourcingModalPhase("closed", "none");
  $("#tender-preview-pane").hidden = false;
  $("#tender-workspace-pane").hidden = true;
  $("#tender-document-name").textContent = "Тендер из Excel";
  $("#tender-document-meta").textContent = "Загрузка выполняется в отдельной очереди проверки документов.";
  $("#tender-preview-status").textContent = "Выберите книгу .xlsx для проверки.";
  $("#tender-preview-summary").replaceChildren();
  $("#tender-mapping-controls").hidden = true;
  $("#tender-map-submit").hidden = true;
  $("#tender-confirm-import").hidden = true;
  setView("excel-tender");
  $("#tender-xlsx-file").click();
}

async function uploadExcelTender(file) {
  if (!file) return;
  const generation = ++state.excelTender.pollGeneration;
  state.excelTender.previewId = null;
  state.excelTender.workspace = null;
  state.excelTender.preview = null;
  $("#tender-preview-pane").hidden = false;
  $("#tender-workspace-pane").hidden = true;
  $("#tender-document-name").textContent = file.name;
  $("#tender-document-meta").textContent = "Проверяем файл в ограниченной очереди обработки.";
  $("#tender-preview-status").textContent = "Загружаем файл…";
  $("#tender-preview-summary").replaceChildren();
  $("#tender-map-submit").hidden = true;
  $("#tender-confirm-import").hidden = true;
  setView("excel-tender");
  try {
    const form = new FormData();
    form.append("file", file, file.name);
    const result = await api("/api/manual-tenders/previews", {method:"POST", body:form});
    if (generation !== state.excelTender.pollGeneration) return;
    state.excelTender.previewId = result.preview_id;
    state.excelTender.jobId = result.job_id || null;
    if (result.status === "ready") {
      await refreshExcelTenderPreview(generation);
      return;
    }
    $("#tender-preview-status").textContent = "Файл принят. Проверяем структуру…";
    await waitForExcelTenderPreview(generation);
  } catch (error) {
    if (generation === state.excelTender.pollGeneration) $("#tender-preview-status").textContent = error.message || "Не удалось загрузить XLSX.";
  } finally { $("#tender-xlsx-file").value = ""; }
}

async function waitForExcelTenderPreview(generation) {
  let queuedDelay = 2000;
  let fallbackDelay = 2000;
  for (let attempt = 0; attempt < 240; attempt += 1) {
    if (generation !== state.excelTender.pollGeneration || !state.excelTender.previewId) return;
    const preview = await api(`/api/manual-tenders/previews/${encodeURIComponent(state.excelTender.previewId)}`);
    if (generation !== state.excelTender.pollGeneration) return;
    if (preview.status === "ready" || preview.status === "failed" || preview.status === "interrupted") {
      renderExcelTenderPreview(preview);
      return;
    }
    const delay = preview.status === "analyzing"
      ? 1000
      : preview.status === "queued" ? queuedDelay : Math.min(fallbackDelay, 8000);
    if (preview.status === "queued") queuedDelay = Math.min(queuedDelay * 2, 8000);
    else if (preview.status !== "analyzing") fallbackDelay = Math.min(fallbackDelay * 2, 8000);
    await new Promise((resolve) => setTimeout(resolve, delay));
    if (generation !== state.excelTender.pollGeneration) return;
  }
  if (generation === state.excelTender.pollGeneration) $("#tender-preview-status").textContent = "Проверка длится дольше обычного. Повторно откройте эту подготовку или загрузите файл снова.";
}

async function refreshExcelTenderPreview(generation = state.excelTender.pollGeneration) {
  if (!state.excelTender.previewId) return;
  const preview = await api(`/api/manual-tenders/previews/${encodeURIComponent(state.excelTender.previewId)}`);
  if (generation === state.excelTender.pollGeneration) renderExcelTenderPreview(preview);
}

function tenderColumnLetters(index) {
  let value = Number(index) + 1;
  let result = "";
  while (value > 0) { value -= 1; result = String.fromCharCode(65 + (value % 26)) + result; value = Math.floor(value / 26); }
  return result;
}

function tenderColumnOptions(headers, selected) {
  const options = [`<option value="">Не сопоставлять</option>`, ...headers.map((header, index) => `<option value="${index + 1}" ${selected === index + 1 ? "selected" : ""}>${tenderColumnLetters(index)}: ${escapeHtml(header || "пустой заголовок")}</option>`)];
  return options.join("");
}

function renderExcelTenderPreview(preview) {
  state.excelTender.preview = preview;
  const status = $("#tender-preview-status");
  const analysis = preview.analysis;
  if (preview.status !== "ready" || !analysis) {
    status.textContent = preview.error || (preview.status === "interrupted" ? "Проверка была прервана перезапуском. Выберите файл повторно." : "Не удалось проверить файл. Выберите файл повторно.");
    $("#tender-confirm-import").hidden = true;
    $("#tender-map-submit").hidden = true;
    return;
  }
  const invalidCount = Number(analysis.invalid_count || 0);
  status.textContent = `${analysis.official_template ? "Шаблон Averon v1" : "Предпросмотр Excel ведомости"}${invalidCount ? ` · Требуют исправления: ${invalidCount}` : ""}`;
  const sample = (analysis.sample_rows || []).map((row) => `<tr><td>${row.excel_row}</td><td>${escapeHtml(row.resource_code || "")}</td><td>${escapeHtml(row.name || "")}</td><td>${escapeHtml(row.raw_unit || "")}</td><td>${escapeHtml(row.quantity_raw || "")}</td></tr>`).join("");
  const warnings = (analysis.warnings || []).map((warning) => `<p class="tender-warnings">${escapeHtml(warning.message || "Структурное предупреждение")}</p>`).join("");
  const invalidReasonLabels = {missing_name:"не заполнено наименование",missing_quantity:"не заполнено количество",invalid_quantity:"некорректное количество"};
  const invalidRows = (analysis.invalid_examples || []).map((row) => `<li>Строка ${Number(row.excel_row) || "—"}: ${(row.reasons || []).map((reason) => escapeHtml(invalidReasonLabels[reason] || "некорректные обязательные данные")).join(", ")}</li>`).join("");
  const counts = analysis.counts || {};
  const mappingLabels = {resource_code:"Код ресурса",name:"Наименование",unit:"Ед. изм.",quantity:"Кол-во",article:"Артикул",manufacturer:"Производитель",model:"Модель / тип"};
  const mappingText = Object.entries(analysis.mapping || {}).filter(([, column]) => column).map(([field, column]) => `${mappingLabels[field] || field} ← ${tenderColumnLetters(Number(column) - 1)}: ${analysis.headers?.[Number(column) - 1] || ""}`).join(" · ") || "Сопоставление нужно задать вручную";
  const outputPlans = (analysis.future_output_columns || []).map((target) => `${target.column} (${target.planned_header || "будущая колонка"}): занято ${target.value_count || 0}, формул ${target.formula_count || 0}, объединений ${target.merges?.length || 0}, комментариев ${target.comments?.length || 0}, объекты ${target.meaningful_objects ? "есть" : "нет"}${target.hidden ? ", скрыт" : ""}`).join(" · ");
  $("#tender-preview-summary").innerHTML = `<div class="tender-preview-summary">
    <p><b>Файл:</b> ${escapeHtml(preview.filename || "—")} · <b>лист:</b> ${escapeHtml(analysis.sheet_name || "—")} · <b>строка заголовка:</b> ${analysis.header_row || "—"} · <b>позиции:</b> ${analysis.item_count || 0}</p>
    <p><b>Разделы:</b> ${counts.section || 0} · <b>итоги:</b> ${counts.total || 0} · <b>граница таблицы:</b> ${escapeHtml(analysis.logical_right_column || "—")}</p>
    ${invalidCount ? `<p class="tender-warnings"><b>Требуют исправления: ${invalidCount}</b>. Подтверждение импорта недоступно.</p><ul class="tender-warnings">${invalidRows}</ul>` : ""}
    ${analysis.item_count ? "" : "<p class=\"tender-warnings\">Позиции не найдены. Добавьте строки позиций и загрузите книгу повторно.</p>"}
    <p><b>Сопоставление:</b> ${escapeHtml(mappingText)}</p>
    ${outputPlans ? `<p><b>Кандидаты будущих колонок:</b> ${escapeHtml(outputPlans)}</p>` : ""}
    ${analysis.official_template ? "<p>Структура шаблона распознана.</p>" : ""}${warnings}
    <div class="tender-table-wrap"><table class="tender-table"><thead><tr><th>Строка</th><th>Код ресурса</th><th>Наименование</th><th>Ед. изм.</th><th>Кол-во</th></tr></thead><tbody>${sample}</tbody></table></div>
    </div>`;
  renderTenderMappingControls(analysis);
  $("#tender-map-submit").hidden = analysis.official_template || !analysis.mapping_required;
  $("#tender-confirm-import").hidden = analysis.mapping_required || invalidCount > 0 || Number(analysis.item_count || 0) < 1;
}

function renderTenderMappingControls(analysis) {
  const container = $("#tender-mapping-controls");
  if (!analysis.mapping_required) { container.replaceChildren(); container.hidden = true; return; }
  const candidates = analysis.header_candidates || [{sheet_name:analysis.sheet_name,header_row:analysis.header_row,headers:analysis.headers,mapping:analysis.mapping}];
  const selectedIndex = Math.max(0, candidates.findIndex((candidate) => candidate.sheet_name === analysis.sheet_name && candidate.header_row === analysis.header_row));
  container.innerHTML = `<div class="tender-mapping-field"><label for="tender-map-header">Лист и строка заголовка</label><select id="tender-map-header">${candidates.map((candidate,index) => `<option value="${index}" ${index === selectedIndex ? "selected" : ""}>${escapeHtml(candidate.sheet_name)} · строка ${candidate.header_row}</option>`).join("")}</select></div><div id="tender-mapping-fields"></div>`;
  renderTenderMappingFields(candidates[selectedIndex]);
  container.hidden = false;
}

function renderTenderMappingFields(candidate) {
  if (!candidate) return;
  const grid = document.querySelector("#tender-mapping-fields");
  const labels = {resource_code:"Код ресурса / исходная ссылка",name:"Наименование (обязательно)",unit:"Единица измерения",quantity:"Количество (обязательно)",article:"Артикул (только явная колонка артикула)",manufacturer:"Производитель",model:"Модель / тип"};
  grid.innerHTML = `<p class="hint">Сопоставьте колонки явно. Общий заголовок «Код» не считается артикулом автоматически.</p><div class="tender-mapping-grid">${Object.entries(labels).map(([field,label]) => `<div class="tender-mapping-field"><label for="tender-map-${field}">${label}</label><select id="tender-map-${field}" data-tender-map="${field}">${tenderColumnOptions(candidate.headers || [], candidate.mapping?.[field] ?? null)}</select></div>`).join("")}</div>`;
}

async function submitExcelTenderMapping() {
  const previewId = state.excelTender.previewId;
  if (!previewId) return;
  const generation = ++state.excelTender.pollGeneration;
  const candidateIndex = Number(document.querySelector("#tender-map-header")?.value || 0);
  const candidate = state.excelTender.preview?.analysis?.header_candidates?.[candidateIndex] || state.excelTender.preview?.analysis;
  const selects = $$("#tender-mapping-controls [data-tender-map]");
  const mapping = Object.fromEntries(selects.map((select) => [select.dataset.tenderMap, select.value ? Number(select.value) : null]));
  try {
    const result = await api(`/api/manual-tenders/previews/${encodeURIComponent(previewId)}/mapping`, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({sheet_name:candidate.sheet_name,header_row:candidate.header_row,mapping})});
    state.excelTender.jobId = result.job_id;
    $("#tender-preview-status").textContent = "Проверяем выбранное сопоставление…";
    await waitForExcelTenderPreview(generation);
  } catch (error) { toast(error.message || "Не удалось проверить сопоставление", "error"); }
}

async function confirmExcelTenderImport() {
  const previewId = state.excelTender.previewId;
  if (!previewId) return;
  try {
    const workspace = await api(`/api/manual-tenders/previews/${encodeURIComponent(previewId)}/confirm`, {method:"POST"});
    openExcelTenderWorkspace(workspace);
  } catch (error) {
    if (error?.code === "TENDER_WORKSPACE_QUOTA") {
      setView("upload");
      await loadRecentExcelTenders().catch(() => {});
      const count = state.recentExcelTendersActiveCount;
      const limit = state.recentExcelTendersLimit;
      const message = Number.isInteger(limit) && count >= limit
        ? `Достигнут лимит активных тендеров (${count} из ${limit}). Удалите ненужный тендер в разделе «Недавние тендеры».`
        : error.message || "Достигнут лимит активных тендеров. Удалите ненужный тендер или повторите позже.";
      toast(message, "error");
      return;
    }
    toast(error.message || "Не удалось импортировать позиции", "error");
  }
}

function openExcelTenderWorkspace(workspace, {persist = true} = {}) {
  const previousTenderId = state.excelTender.workspace?.tender_id || state.excelTender.multiProviderCapabilitiesTenderId;
  if (previousTenderId && previousTenderId !== workspace.tender_id) resetExcelMultiProviderState();
  state.excelTender.pollGeneration += 1;
  state.excelTender.workspace = workspace;
  state.excelTender.jobId = null;
  state.excelTender.sourcingActive = false;
  state.excelTender.exportActive = false;
  state.excelTender.exportJobId = null;
  state.excelTender.selectedExportRunId = null;
  state.excelTender.latestRuns = [];
  state.excelTender.latestExports = [];
  state.excelTender.selectedExportId = null;
  state.excelTender.selectedIds = new Set((workspace.rows || []).filter((row) => row.row_type === "item").map((row) => row.source_row_id));
  $("#tender-document-name").textContent = workspace.filename || "Тендер из Excel";
  $("#tender-document-meta").textContent = `Лист ${workspace.sheet_name} · исходная книга ${String(workspace.source_sha256 || "").slice(0,12)}`;
  $("#tender-preview-pane").hidden = true;
  $("#tender-workspace-pane").hidden = false;
  $("#tender-workspace-summary").textContent = `Позиций: ${workspace.counts?.item || 0} · исходная строка заголовка: ${workspace.header_row} · граница таблицы: ${workspace.logical_right_edge ? String.fromCharCode(64 + workspace.logical_right_edge) : "—"}`;
  $("#tender-row-search").value = "";
  renderExcelTenderRows();
  if (persist) storeExcelTenderView(workspace.tender_id);
  setView("excel-tender");
  void refreshExcelTenderRuns(workspace.tender_id);
}

function renderExcelTenderLatestRun() {
  const node = $("#tender-last-run");
  if (!node) return;
  const run = state.excelTender.latestRuns?.[0];
  const openButton = $("#tender-open-latest-run");
  const openable = state.excelTender.latestRuns?.find((item) => item.run_kind === "multi_provider" || item.schema_version === 2 || item.status === "completed");
  if (openButton) {
    openButton.hidden = !openable;
    openButton.dataset.runId = openable?.run_id || "";
    openButton.textContent = openable?.run_kind === "multi_provider" || openable?.schema_version === 2
      ? "Открыть сравнение поставщиков" : "Открыть последний подбор";
  }
  const historySelect = $("#tender-run-history");
  const openSelected = $("#tender-open-selected-run");
  if (historySelect && openSelected) {
    const entries = state.excelTender.latestRuns || [];
    historySelect.innerHTML = entries.map((item) => {
      const v2 = item.run_kind === "multi_provider" || item.schema_version === 2;
      const when = item.completed_at ? new Date(item.completed_at).toLocaleString("ru-RU") : "";
      const label = v2 ? "Сравнение поставщиков" : ({one_c_only:"История 1С", one_c_then_provider:"История 1С → поставщик", provider_only:"Поставщик"}[item.source_mode] || "Подбор");
      const status = item.status === "failed" ? " · ошибка" : item.status === "interrupted" ? " · прерван" : "";
      return `<option value="${escapeHtml(item.run_id)}">${escapeHtml(label)}${escapeHtml(status)} · ${escapeHtml(when)} · ${escapeHtml(String(item.run_id || "").slice(0,8))}</option>`;
    }).join("");
    historySelect.disabled = !entries.length;
    openSelected.disabled = !entries.length;
  }
  if (!run) { node.textContent = "Последние запуски: пока нет."; return; }
  if (run.run_kind === "multi_provider" || run.schema_version === 2) {
    const when = run.completed_at ? new Date(run.completed_at).toLocaleString("ru-RU") : "выполнение не завершено";
    const suffix = run.status === "failed" ? "Завершился с ошибкой после сохранения безопасных результатов."
      : run.status === "interrupted" ? "Запуск был прерван."
      : run.status === "running" ? "Сравнение выполняется."
      : `Обработано ${run.evaluated_positions || 0} из ${run.selected_positions || 0} позиций.`;
    node.textContent = `Последний запуск · Сравнение поставщиков · ${when} · ${suffix} · запуск ${String(run.run_id || "").slice(0,8)}`;
    return;
  }
  const modeLabels = {one_c_only:"Только история 1С", one_c_then_provider:"История 1С → поставщик", provider_only:"Только поставщик"};
  const summary = run.summary || {};
  const when = run.completed_at ? new Date(run.completed_at).toLocaleString("ru-RU") : "выполнение не завершено";
  const prefix = `Последний подбор · ${modeLabels[run.source_mode] || "Подбор"} · ${when} · ${summary.positions_processed || 0}/${summary.positions_total || 0} · совпадений ${summary.positions_matched || 0} · на проверку ${summary.positions_review || 0} · без предложений ${summary.positions_without_offers || 0} · запуск ${String(run.run_id || "").slice(0,8)}`;
  node.textContent = run.status === "interrupted"
    ? `${prefix}. Подбор был прерван перезапуском сервера. Запустите его повторно.`
    : run.status === "failed" ? `${prefix}. ${run.failure?.message || "Подбор не выполнен."}`
    : run.status === "running" ? `${prefix}. Подбор выполняется.` : prefix;
}

function applyTenderHistoryDecisionSnapshot(result, snapshot) {
  if (!result || !snapshot || !Array.isArray(result.results)) return result;
  const byRow = new Map((snapshot.rows || []).map((item) => [item.source_row_id, item]));
  for (const item of result.results) {
    const sourceRowId = item.intent?.source_row_id;
    const decisionRow = byRow.get(sourceRowId);
    if (!decisionRow) continue;
    item.historyDecisionCandidates = decisionRow.candidates || [];
    item.historyEffectiveDecision = decisionRow.effective_decision || null;
  }
  result.historyDecisionRevision = snapshot.decision_revision;
  result.historyDecisionDigest = snapshot.decision_digest;
  result.human_confirmed_count = Object.keys(snapshot.effective || {}).length;
  state.excelTender.historyDecisionRevision = snapshot.decision_revision;
  state.excelTender.historyDecisionDigest = snapshot.decision_digest;
  return result;
}

function renderMultiProviderPublicRun(run) {
  if ($("#sourcing-modal")?.open) setSourcingModalPhase("project_result", "excel_tender");
  const content = $("#sourcing-content");
  const providerLabels = {etm_ipro:"ЭТМ iPRO", lemana_b2b:"Лемана ПРО", vseinstrumenti:"ВсеИнструменты.ru", tstn:"ТЕХНОНИКОЛЬ"};
  const outcomeLabels = {
    success:"Поиск завершён", empty:"Предложения не найдены", partial_success:"Поиск завершён частично",
    failure:"Ошибка поставщика", suppressed:"Запрос не выполнен", not_attempted:"Запрос не выполнялся",
  };
  const decisionLabels = {MATCH:"Совпадение", LIKELY_MATCH:"Вероятное совпадение", ALTERNATIVE:"Альтернатива", REVIEW:"Нужна проверка", REJECT:"Не подходит"};
  const reasonLabels = {
    NO_IDENTITY_CANDIDATE:"Нет кандидата с подходящим совпадением",
    COMMERCIAL_EVIDENCE_INCOMPLETE:"Коммерческих данных недостаточно",
    COMMERCIAL_EVIDENCE_INVALID:"Коммерческие данные некорректны",
    COMMERCIAL_BASIS_NOT_COMPARABLE:"Цены нельзя безопасно сравнить",
    LOWEST_PRICE_TIED:"Наименьшая цена совпала у нескольких вариантов",
  };
  const basisLabels = {SOLE_STRONGEST_IDENTITY:"Единственный сильный кандидат", LOWEST_COMPARABLE_PRICE:"Наименьшая сопоставимая цена"};
  const stateLabels = {COMPLETE:"проверены", INCOMPLETE:"неполные", INVALID:"некорректные"};
  const refKey = (ref) => ref ? JSON.stringify([ref.provider_key, ref.offer_id]) : "";
  const detailOffer = (offer, match, evidence, selected) => {
    const price = offer.price === null ? "Цена не указана" : `${escapeHtml(offer.price)} ${escapeHtml(offer.currency || "")} / ${escapeHtml(offer.price_unit || "ед.")}`;
    const identity = [offer.article && `Артикул: ${offer.article}`, offer.manufacturer && `Производитель: ${offer.manufacturer}`, offer.brand && `Бренд: ${offer.brand}`].filter(Boolean).map(escapeHtml).join(" · ");
    const commercialNote = evidence?.state !== "COMPLETE"
      ? '<p class="multi-provider-commercial-note">Предварительная цена: НДС и единица цены не подтверждены.</p>'
      : evidence ? `<p>Коммерческие сведения: ${escapeHtml(stateLabels[evidence.state] || "требуют проверки")}; НДС: ${escapeHtml(evidence.vat_basis || "не подтверждён")}.</p>` : "<p>Коммерческие условия требуют проверки.</p>";
    return `<article class="multi-provider-offer ${selected ? "is-selected" : ""}"><h4>${escapeHtml(providerLabels[offer.provider_key] || "Поставщик")}: ${escapeHtml(offer.title)}</h4><p class="multi-provider-price">${price}</p>${identity ? `<p>${identity}</p>` : ""}<p>${match ? `Сопоставление: ${escapeHtml(decisionLabels[match.decision] || "Нужна проверка")}.` : ""}${offer.availability_text ? ` ${escapeHtml(offer.availability_text)}` : ""}${offer.availability === true ? " · В наличии" : offer.availability === false ? " · Нет в наличии" : ""}</p>${commercialNote}${offer.url ? `<a href="${escapeHtml(offer.url)}" target="_blank" rel="noopener noreferrer">Открыть предложение</a>` : ""}</article>`;
  };
  const rows = (run.rows || []).map((row) => {
    const offers = new Map((row.offers || []).map((offer) => [JSON.stringify([offer.provider_key, offer.offer_id]), offer]));
    const matches = new Map((row.matches || []).map((match) => [JSON.stringify([match.provider_key, match.offer_id]), match]));
    const evidence = new Map((row.commercial_evidence || []).map((item) => [JSON.stringify([item.provider_key, item.offer_id]), item]));
    const selection = row.commercial_selection || {};
    const selectedKey = refKey(selection.selected_reference);
    const providerOutcomes = row.provider_outcomes || [];
    const allFailed = providerOutcomes.length > 0 && providerOutcomes.every((item) => item.state === "failure");
    const outcomes = providerOutcomes.map((item) => {
      const label = providerLabels[item.provider_key] || "Поставщик";
      const returned = Number(item.offers_returned_count || 0);
      const retained = Number(item.retained_offer_count || 0);
      const countText = returned !== retained
        ? `Поставщик вернул ${returned} предложений. Показаны варианты, участвовавшие в решении.`
        : returned ? `Получено предложений: ${returned}.` : "Предложения не получены.";
      return `<li><b>${escapeHtml(label)}</b> · ${escapeHtml(outcomeLabels[item.state] || "Статус неизвестен")} · ${escapeHtml(countText)}${item.failure_category ? ` Код: ${escapeHtml(item.failure_category)}.` : ""}</li>`;
    }).join("");
    const winner = selectedKey ? offers.get(selectedKey) : null;
    const refs = new Map();
    for (const ref of selection.candidate_references || []) refs.set(refKey(ref), ref);
    if (!refs.size) {
      if (row.recommended_reference) refs.set(refKey(row.recommended_reference), row.recommended_reference);
      if (row.review_candidate_reference) refs.set(refKey(row.review_candidate_reference), row.review_candidate_reference);
    }
    const candidates = [...refs.keys()].map((key) => offers.get(key)).filter(Boolean);
    const reason = (selection.reason_codes || []).map((code) => reasonLabels[code] || "Выбор требует проверки").map(escapeHtml).join("; ");
    const winnerMarkup = winner
      ? `<h4>Безопасно выбранный вариант</h4>${detailOffer(winner, matches.get(selectedKey), evidence.get(selectedKey), true)}<p>Основание выбора: ${escapeHtml(basisLabels[selection.selection_basis] || "проверенное коммерческое основание")}.</p>`
      : `<div class="sourcing-warning"><b>${allFailed ? "Все выбранные поставщики завершили поиск ошибкой." : "Безопасный победитель не определён."}</b>${reason ? `<p>${reason}</p>` : ""}</div>`;
    const candidateMarkup = candidates.length
      ? `<h4>Варианты, участвовавшие в решении</h4><div class="multi-provider-offers">${candidates.slice(0, 10).map((offer) => {
        const key = JSON.stringify([offer.provider_key, offer.offer_id]);
        return detailOffer(offer, matches.get(key), evidence.get(key), false);
      }).join("")}</div>${candidates.length > 10 ? `<p class="hint">Показаны первые 10 из ${candidates.length} вариантов.</p>` : ""}`
      : "";
    const partial = row.partial_failure ? '<p class="multi-provider-partial-warning" role="status">Один из поставщиков завершил поиск с частичной ошибкой.</p>' : "";
    return `<article class="multi-provider-row"><h3>Строка Excel ${Number(row.excel_row) || "—"}</h3>${partial}<ul class="multi-provider-outcomes">${outcomes}</ul>${winnerMarkup}${candidateMarkup}</article>`;
  }).join("");
  const failed = run.status === "failed";
  const status = failed ? "Запуск завершился ошибкой после сохранения безопасно обработанных строк."
    : run.status === "interrupted" ? "Запуск был прерван."
    : run.status === "running" ? "Сравнение выполняется."
    : "Сравнение завершено.";
  $("#sourcing-subtitle").textContent = status;
  const summary = `<div class="multi-provider-summary"><div><small>Позиции обработаны</small><b>${Number(run.evaluated_positions || 0)} / ${Number(run.selected_positions || 0)}</b></div><div><small>Безопасный победитель</small><b>${Number(run.safe_winner_rows || 0)}</b></div><div><small>Победитель не определён</small><b>${Number(run.no_safe_winner_rows || 0)}</b></div></div>`;
  content.innerHTML = `${summary}${run.partial_failure_rows ? `<p class="multi-provider-partial-warning" role="status">Есть строки с частичным отказом одного из поставщиков: ${Number(run.partial_failure_rows)}.</p>` : ""}${rows || '<p class="sourcing-warning">Для этого запуска нет полностью обработанных строк.</p>'}`;
}

async function openExcelTenderRunDetail(runId = null) {
  const workspace = state.excelTender.workspace;
  const selected = runId || state.excelTender.latestRuns?.find((item) => item.run_kind === "multi_provider" || item.schema_version === 2 || item.status === "completed")?.run_id;
  if (!workspace || !selected) return;
  const listed = state.excelTender.latestRuns?.find((item) => item.run_id === selected);
  const isMultiProvider = listed?.run_kind === "multi_provider" || listed?.schema_version === 2;
  const dialog = $("#sourcing-modal");
  setSourcingModalPhase("project_result", "excel_tender");
  $("#sourcing-subtitle").textContent = "Загружаем сохранённый подбор";
  $("#sourcing-content").innerHTML = isMultiProvider
    ? '<p class="hint">Загружаем сохранённое сравнение поставщиков…</p>'
    : '<p class="hint">Загружаем неизменяемый результат и журнал подтверждений…</p>';
  dialog.showModal();
  try {
    const base = `/api/manual-tenders/${encodeURIComponent(workspace.tender_id)}/runs/${encodeURIComponent(selected)}`;
    if (isMultiProvider) {
      const run = await api(base);
      if (state.excelTender.workspace?.tender_id !== workspace.tender_id) return;
      renderMultiProviderPublicRun(run);
      return;
    }
    const [run, snapshot] = await Promise.all([api(base), api(`${base}/history-decisions`)]);
    if (state.excelTender.workspace?.tender_id !== workspace.tender_id) return;
    state.excelTender.selectedExportRunId = selected;
    renderExcelTenderExportControls();
    const decisionRows = new Map((snapshot.rows || []).map((item) => [item.source_row_id, item]));
    const summary = run.summary || {};
    const result = {
      run_id: run.run_id, source_mode: run.source_mode, catalog_version: run.catalog_version || "",
      positions_total: summary.positions_total || 0, positions_processed: summary.positions_processed || 0,
      positions_matched: summary.positions_matched || 0, positions_alternatives: summary.positions_alternatives || 0,
      positions_review: summary.positions_review || 0, positions_without_offers: summary.positions_without_offers || 0,
      positions_history_matched: summary.positions_history_matched || 0,
      positions_provider_matched: summary.positions_provider_matched || 0,
      positions_fallback_called: summary.positions_fallback_called || 0,
      positions_history_review: summary.positions_history_review || 0,
      results: (run.rows || []).map((row) => {
        const decisionState = decisionRows.get(row.source_row_id);
        const durableCandidates = decisionState?.candidates || [];
        const candidates = durableCandidates.map((candidate) => ({
          ...candidate.offer,
          history_retrieval_classification: candidate.offer?.retrieval_classification,
          data_provenance: candidate.price_provenance || {},
        }));
        const matches = durableCandidates.map((candidate, index) => ({
          ...(candidate.match || {}), offer: candidates[index],
        }));
        return {
          intent: {source_row_id:row.source_row_id, ...(row.identity || {}), source_text:row.identity?.normalized_name || ""},
          route: row.route || {}, recommended_offer: row.recommended_offer
            ? {...row.recommended_offer, data_provenance:row.price_provenance || {}}
            : null,
          review_candidate: matches[0] || null, offers: candidates, match_results: matches,
          historyDecisionCandidates: decisionState?.candidates || [],
          historyEffectiveDecision: decisionState?.effective_decision || null,
        };
      }),
    };
    applyTenderHistoryDecisionSnapshot(result, snapshot);
    state.sourcing.result = result;
    renderSourcingResult(result);
  } catch (error) {
    $("#sourcing-subtitle").textContent = "Не удалось загрузить сохранённый подбор";
    $("#sourcing-content").innerHTML = `<p class="sourcing-warning">${escapeHtml(error.message || "Повторите попытку.")}</p>`;
  }
}

async function refreshExcelTenderRuns(tenderId = state.excelTender.workspace?.tender_id) {
  if (!tenderId) return;
  try {
    const payload = await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}/runs`);
    if (state.excelTender.workspace?.tender_id !== tenderId) return;
    state.excelTender.latestRuns = Array.isArray(payload.runs) ? payload.runs : [];
    renderExcelTenderLatestRun();
    renderExcelTenderExportControls();
    void refreshExcelTenderExports(tenderId);
  } catch (_) {
    if (state.excelTender.workspace?.tender_id === tenderId) {
      $("#tender-last-run").textContent = "Историю запусков сейчас загрузить не удалось.";
    }
  }
}

function renderExcelTenderExportControls() {
  const runSelect = $("#tender-export-run");
  const artifactSelect = $("#tender-export-artifact");
  const button = $("#tender-export-button");
  const download = $("#tender-export-download");
  if (!runSelect || !artifactSelect || !button || !download) return;
  const completed = (state.excelTender.latestRuns || []).filter((run) => run.status === "completed" && /^[a-f0-9]{32}$/.test(run.run_id || ""));
  const modes = {one_c_only:"История 1С", one_c_then_provider:"История 1С → поставщик", provider_only:"Поставщик"};
  const selectedRun = completed.some((run) => run.run_id === state.excelTender.selectedExportRunId)
    ? state.excelTender.selectedExportRunId : completed[0]?.run_id || "";
  state.excelTender.selectedExportRunId = selectedRun || null;
  runSelect.innerHTML = completed.map((run) => {
    const when = run.completed_at ? new Date(run.completed_at).toLocaleString("ru-RU") : "";
    const multiProvider = run.run_kind === "multi_provider" || run.schema_version === 2;
    const label = multiProvider ? `Поставщики: ${(run.providers || []).map((key) => sourcingProviderLabel({provider:key})).join(", ")}` : modes[run.source_mode] || "Подбор";
    return `<option value="${escapeHtml(run.run_id)}">${escapeHtml(label)} · ${escapeHtml(when)} · запуск ${escapeHtml(String(run.run_id).slice(0,8))}</option>`;
  }).join("");
  runSelect.value = selectedRun;
  runSelect.disabled = !completed.length || state.excelTender.exportActive || state.excelTender.sourcingActive;
  button.disabled = !selectedRun || state.excelTender.exportActive || state.excelTender.sourcingActive;
  button.textContent = state.excelTender.exportActive ? "Формируем Excel…" : "Скачать Excel с ценами";
  const artifacts = (state.excelTender.latestExports || []).filter((item) => item.run_id === selectedRun);
  const selectedArtifact = artifacts.some((item) => item.export_id === state.excelTender.selectedExportId)
    ? state.excelTender.selectedExportId : artifacts[0]?.export_id || "";
  state.excelTender.selectedExportId = selectedArtifact || null;
  artifactSelect.innerHTML = artifacts.map((item) => {
    const when = item.created_at ? new Date(item.created_at).toLocaleString("ru-RU") : "";
    return `<option value="${escapeHtml(item.export_id)}">${escapeHtml(item.filename || "Экспорт") } · ${escapeHtml(when)} · ${item.priced_count || 0} цен</option>`;
  }).join("");
  artifactSelect.value = selectedArtifact;
  artifactSelect.disabled = !artifacts.length;
  download.disabled = !selectedArtifact || state.excelTender.exportActive;
  const v2Note = $("#tender-export-v2-note");
  if (v2Note) v2Note.hidden = !["multi_provider"].includes(state.excelTender.latestRuns?.[0]?.run_kind)
    && state.excelTender.latestRuns?.[0]?.schema_version !== 2;
}

async function refreshExcelTenderExports(tenderId = state.excelTender.workspace?.tender_id) {
  if (!tenderId) return;
  try {
    const payload = await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}/exports`);
    if (state.excelTender.workspace?.tender_id !== tenderId) return;
    state.excelTender.latestExports = Array.isArray(payload.exports) ? payload.exports : [];
    renderExcelTenderExportControls();
  } catch (_) {
    if (state.excelTender.workspace?.tender_id === tenderId) {
      const status = $("#tender-export-status");
      if (status) status.textContent = "Список готовых экспортов сейчас недоступен.";
    }
  }
}

function tenderExportConfirmationSummary(summary, runId = state.excelTender.selectedExportRunId) {
  const selected = Number(summary?.selected_count || 0);
  const priced = Number(summary?.priced_count || 0);
  const blank = Number(summary?.blank_count || 0);
  const historical = Number(summary?.historical_count || 0);
  const shortRunId = runId ? String(runId).slice(0,8) : "—";
  return `Запуск: ${shortRunId}. Позиции: ${selected}; с ценой: ${priced}; без цены: ${blank}; исторические цены 1С: ${historical}.`;
}

function clearTenderExportFailure() {
  const panel = $("#tender-export-failure");
  const message = $("#tender-export-failure-message");
  if (panel) panel.hidden = true;
  if (message) message.textContent = "";
}

function safeTenderExportErrorMessage(error) {
  const message = String(error?.message || "").replace(/\s+/g, " ").trim();
  const unsafe = !message || message.length > 240
    || /(?:[A-Za-z]:\\|\\\\[^\\\s]+\\|(?:^|\s)\/[^\s]+|Traceback|Error:|Exception:|\.py:\d+)/i.test(message)
    || /(api[-_ ]?key|authorization|secret|token|password)/i.test(message);
  return unsafe
    ? "Не удалось безопасно проверить копию исходной книги. Повторите экспорт; если ошибка повторится, обратитесь к администратору."
    : message;
}

function showTenderExportFailure(error) {
  const panel = $("#tender-export-failure");
  const message = $("#tender-export-failure-message");
  if (!panel || !message) return;
  message.textContent = safeTenderExportErrorMessage(error);
  panel.hidden = false;
}

function chooseTenderHistoricalPricePolicy(summary, runId = state.excelTender.selectedExportRunId) {
  const dialog = $("#tender-history-confirmation-modal");
  const summaryNode = $("#tender-history-confirmation-summary");
  if (!dialog || typeof dialog.showModal !== "function") return Promise.resolve("cancel");
  if (summaryNode) summaryNode.textContent = tenderExportConfirmationSummary(summary, runId);
  dialog.returnValue = "cancel";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => {
      resolve(["include", "exclude"].includes(dialog.returnValue) ? dialog.returnValue : "cancel");
    }, {once:true});
    dialog.showModal();
  });
}

async function startExcelTenderPriceExport() {
  const workspace = state.excelTender.workspace;
  const runId = state.excelTender.selectedExportRunId;
  if (!workspace || !runId || state.excelTender.exportActive || state.excelTender.sourcingActive) return;
  const tenderId = workspace.tender_id;
  const generation = ++state.excelTender.pollGeneration;
  const current = () => state.excelTender.workspace?.tender_id === tenderId
    && state.excelTender.pollGeneration === generation
    && state.excelTender.exportActive;
  state.excelTender.exportActive = true;
  state.excelTender.exportJobId = "submitting";
  clearTenderExportFailure();
  const status = $("#tender-export-status");
  if (status) status.textContent = "Проверяем цены и ограничения экспорта…";
  renderExcelTenderExportControls();
  const options = {include_historical_prices:false, allow_partial:false};
  try {
    let job;
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        job = await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}/runs/${encodeURIComponent(runId)}/export`, {
          method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(options),
        });
        break;
      } catch (error) {
        const summary = error.payload?.detail?.summary || {};
        if (error.code === "TENDER_EXPORT_HISTORICAL_CONFIRMATION_REQUIRED" && !options.include_historical_prices) {
          const choice = await chooseTenderHistoricalPricePolicy(summary, runId);
          if (choice === "cancel") throw new Error("Экспорт отменён.");
          if (choice === "include") options.include_historical_prices = true;
          else options.historical_decision_confirmed = true;
          continue;
        }
        if (error.code === "TENDER_EXPORT_PARTIAL_CONFIRMATION_REQUIRED" && !options.allow_partial) {
          const accepted = confirm(`Часть строк останется без цены. Продолжить частичный экспорт?\n\n${tenderExportConfirmationSummary(summary, runId)}`);
          if (!accepted) throw new Error("Экспорт отменён.");
          options.allow_partial = true;
          continue;
        }
        throw error;
      }
    }
    if (!job?.id || !current()) return;
    state.excelTender.exportJobId = job.id;
    await pollExcelTenderPriceExport(job.id, tenderId, generation);
  } catch (error) {
    if (current()) {
      if (error.message === "Экспорт отменён.") {
        if (status) status.textContent = error.message;
      } else {
        showTenderExportFailure(error);
        if (status) status.textContent = "Экспорт не выполнен.";
      }
    }
  } finally {
    if (current()) {
      state.excelTender.exportActive = false;
      state.excelTender.exportJobId = null;
      renderExcelTenderExportControls();
    }
  }
}

async function pollExcelTenderPriceExport(jobId, tenderId, generation) {
  let queuedPoll = 0;
  const current = () => state.excelTender.workspace?.tender_id === tenderId
    && state.excelTender.pollGeneration === generation
    && state.excelTender.exportActive
    && state.excelTender.exportJobId === jobId;
  while (current()) {
    const job = await getJobForPolling(jobId);
    if (!current()) return;
    const status = $("#tender-export-status");
    if (job.status === "completed") {
      clearTenderExportFailure();
      const record = job.result;
      if (!record || !/^[a-f0-9]{32}$/.test(record.export_id || "")) throw new Error("Сервер вернул некорректный результат экспорта.");
      state.excelTender.latestExports = [record, ...(state.excelTender.latestExports || []).filter((item) => item.export_id !== record.export_id)].slice(0, 3);
      state.excelTender.selectedExportId = record.export_id;
      if (status) status.textContent = `Готово: заполнено ${record.priced_count} из ${record.selected_count}; без цены ${record.blank_count}. Файл создан как копия исходной книги.`;
      renderExcelTenderExportControls();
      void refreshExcelTenderExports(tenderId);
      return;
    }
    if (job.status === "failed" || job.status === "expired" || job.status === "interrupted") {
      throw new Error(job.error || "Экспорт не выполнен. Запустите его повторно.");
    }
    if (status) status.textContent = job.status === "queued" ? "Экспорт ожидает очереди обработки…" : "Формируем и проверяем копию книги…";
    if (job.status === "queued") {
      queuedPoll += 1;
      await new Promise((resolve) => setTimeout(resolve, Math.min(2000 * (2 ** (queuedPoll - 1)), 8000)));
    } else {
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
}

async function downloadExcelTenderPriceExport() {
  const workspace = state.excelTender.workspace;
  const exportId = state.excelTender.selectedExportId;
  if (!workspace || !exportId) return;
  try {
    const response = await api(`/api/manual-tenders/${encodeURIComponent(workspace.tender_id)}/exports/${encodeURIComponent(exportId)}/download`);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    const record = (state.excelTender.latestExports || []).find((item) => item.export_id === exportId);
    link.download = record?.filename || "Тендер_Averon_цены.xlsx";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    const status = $("#tender-export-status");
    if (status) status.textContent = error.message || "Не удалось скачать готовый экспорт.";
  }
}

function renderExcelTenderRows() {
  const workspace = state.excelTender.workspace;
  if (!workspace) return;
  const query = String($("#tender-row-search").value || "").trim().toLocaleLowerCase();
  const items = (workspace.rows || []).filter((row) => row.row_type === "item");
  const visible = items.filter((row) => !query || [row.name,row.resource_code,row.article,row.manufacturer,row.model].some((value) => String(value || "").toLocaleLowerCase().includes(query)));
  $("#tender-rows").innerHTML = visible.map((row) => `<tr data-tender-row="${escapeHtml(row.source_row_id)}"><td><input type="checkbox" class="tender-row-select" data-row-id="${escapeHtml(row.source_row_id)}" ${state.excelTender.selectedIds.has(row.source_row_id) ? "checked" : ""} aria-label="Выбрать строку Excel ${row.excel_row}"></td><td>${row.excel_row}</td><td>${escapeHtml(row.resource_code || "")}</td><td>${escapeHtml(row.name || "")}</td><td>${escapeHtml(row.raw_unit || "")}</td><td>${escapeHtml(row.quantity_raw || "")}</td><td>${escapeHtml(row.article || "")}</td><td>${escapeHtml([row.manufacturer,row.model].filter(Boolean).join(" · "))}</td><td>${escapeHtml((row.warnings || []).join(" "))}${row.quantity_trusted ? "" : " · Количество требует проверки"}</td></tr>`).join("");
  $("#tender-row-count").textContent = `Показано ${visible.length} из ${items.length} позиций. Выбрано: ${state.excelTender.selectedIds.size}. Исходные значения доступны только для чтения.`;
  const selectAll = $("#tender-select-all");
  selectAll.checked = visible.length > 0 && visible.every((row) => state.excelTender.selectedIds.has(row.source_row_id));
  selectAll.indeterminate = visible.some((row) => state.excelTender.selectedIds.has(row.source_row_id)) && !selectAll.checked;
  const sourcingButton = $("#tender-sourcing-button");
  if (sourcingButton) {
    sourcingButton.disabled = state.excelTender.sourcingActive || state.excelTender.exportActive || state.excelTender.selectedIds.size === 0;
    sourcingButton.textContent = state.excelTender.sourcingActive ? "Подбор выполняется…" : "Подобрать предложения";
  }
}

function openExcelTenderSourcing() {
  if (!state.excelTender.workspace || state.excelTender.sourcingActive) return;
  if (!state.excelTender.selectedIds.size) { toast("Выберите хотя бы одну позицию для подбора", "error"); return; }
  invalidateSourcingOperation(state.sourcing);
  state.sourcing.pendingSourcing = null;
  setSourcingModalPhase("before_run", "excel_tender");
  $("#sourcing-subtitle").textContent = "Будут отправлены только выбранные строки Excel";
  $("#sourcing-content").innerHTML = '<p class="hint">Проверьте выбранный источник подбора и запустите задание.</p>';
  openSourcingModal();
}

async function deleteExcelTenderWorkspace() {
  const workspace = state.excelTender.workspace;
  if (!workspace || !confirm("Удалить рабочее пространство этого тендера? Исходный файл будет удалён вместе с ним.")) return;
  const tenderId = workspace.tender_id;
  try {
    await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}`, {method:"DELETE"});
    clearExcelTenderState();
    setView("upload");
    removeRecentExcelTenderFromState(tenderId);
    await loadRecentExcelTenders().catch(() => {});
  } catch (error) { toast(recentTenderErrorMessage(error, "Не удалось удалить тендер"), "error"); }
}

async function pollExcelTenderJob(jobId, tenderId, generation, expectedTotal) {
  const sourcingContext = state.sourcing;
  const sourcingUiGeneration = sourcingContext?.requestGeneration;
  const hasSourcingModalContext = typeof sourcingContext?.modalContext === "string";
  const isSourcingUiCurrent = () => !hasSourcingModalContext || (
    state.sourcing === sourcingContext
    && state.sourcing.requestGeneration === sourcingUiGeneration
    && state.sourcing.modalContext === "excel_tender"
    && $("#sourcing-modal").open
  );
  let queuedPoll = 0;
  const current = () => state.excelTender.workspace?.tender_id === tenderId
    && state.excelTender.pollGeneration === generation
    && state.excelTender.sourcingActive
    && state.excelTender.jobId === jobId;
  while (current()) {
    let job;
    try { job = await getJobForPolling(jobId); }
    catch (error) {
      if (error.message === JOB_RESTART_MESSAGE) {
        throw new Error("Подбор был прерван перезапуском сервера. Запустите его повторно.");
      }
      throw error;
    }
    if (!current()) return;
    const total = job.total || expectedTotal;
    const completed = Math.min(Number(job.current || 0), total || Number(job.current || 0));
    if (job.status === "queued" || job.status === "running") {
      if (isSourcingUiCurrent()) {
        if ($("#sourcing-modal").open) setSourcingModalPhase(job.status, "excel_tender");
        $("#sourcing-subtitle").textContent = job.status === "queued" ? "Задание в очереди" : "Подбираем предложения";
        $("#sourcing-content").innerHTML = `<div class="sourcing-loading"><span class="spinner"></span><b>${job.status === "queued" ? "В очереди" : "Выполняется"}</b><strong>${completed} из ${total}</strong><small>${job.status === "queued" ? "Задание начнётся, когда освободится очередь." : "Product Understanding → поиск → deterministic matching"}</small></div>`;
      }
    } else if (job.status === "completed") {
      if (!isSourcingUiCurrent()) {
        void refreshExcelTenderRuns(tenderId);
        return;
      }
      const result = job.result;
      const multiProvider = result?.run_kind === "multi_provider" || result?.schema_version === 2;
      if (multiProvider && result?.run_id) {
        const endpoint = `/api/manual-tenders/${encodeURIComponent(tenderId)}/runs/${encodeURIComponent(result.run_id)}`;
        const run = await api(endpoint);
        if (!current()) return;
        if (!isSourcingUiCurrent()) {
          void refreshExcelTenderRuns(tenderId);
          return;
        }
        renderMultiProviderPublicRun(run);
        void refreshExcelTenderRuns(tenderId);
        return;
      }
      if (result?.source_mode === "one_c_only" && result.run_id && state.excelTender.workspace?.tender_id === tenderId) {
        try {
          const endpoint = `/api/manual-tenders/${encodeURIComponent(tenderId)}/runs/${encodeURIComponent(result.run_id)}/history-decisions`;
          const snapshot = await api(endpoint);
          if (!current()) return;
          if (!isSourcingUiCurrent()) {
            void refreshExcelTenderRuns(tenderId);
            return;
          }
          applyTenderHistoryDecisionSnapshot(result, snapshot);
        } catch (_) {}
      }
      if (!current()) return;
      if (!isSourcingUiCurrent()) {
        void refreshExcelTenderRuns(tenderId);
        return;
      }
      $("#sourcing-subtitle").textContent = "Подбор тендера завершён";
      if (result?.run_id) {
        state.excelTender.selectedExportRunId = result.run_id;
        state.excelTender.selectedExportId = null;
      }
      renderSourcingResult(result);
      void refreshExcelTenderRuns(tenderId);
      return;
    } else if (job.status === "failed") throw new Error(job.error || "Подбор не выполнен");
    else if (job.status === "expired") throw new Error(job.error || "Задание истекло в очереди. Запустите его повторно.");
    if (job.status === "queued") {
      queuedPoll += 1;
      await new Promise((resolve) => setTimeout(resolve, Math.min(2000 * (2 ** (queuedPoll - 1)), 8000)));
    } else {
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
}

async function startExcelTenderSourcing() {
  const workspace = state.excelTender.workspace;
  if (!workspace || state.excelTender.sourcingActive || state.excelTender.exportActive) return;
  const selectedIds = [...state.excelTender.selectedIds];
  if (!selectedIds.length) { toast("Выберите хотя бы одну позицию для подбора", "error"); return; }
  const multiProvider = state.excelTender.multiProviderEnabled === true;
  if (multiProvider && selectedIds.length > 100) {
    const admission = $("#multi-provider-admission");
    if (admission) {
      admission.hidden = false;
      admission.textContent = "Для сравнения выбрано больше 100 позиций. Сократите выбор вручную; лишние строки не будут отбрасываться автоматически.";
    }
    return;
  }
  const providers = [...state.excelTender.multiProviderProviders].sort();
  const capabilities = state.excelTender.multiProviderCapabilities;
  const minProviders = Number(capabilities?.min_providers || 1);
  const maxProviders = Number(capabilities?.max_providers || 3);
  if (multiProvider && (providers.length < minProviders || providers.length > maxProviders || !capabilities?.enabled)) {
    const admission = $("#multi-provider-admission");
    if (admission) { admission.hidden = false; admission.textContent = "Проверьте доступность и выберите от одного до трёх поставщиков."; }
    return;
  }
  const tenderId = workspace.tender_id;
  const generation = ++state.excelTender.pollGeneration;
  const sourcingContext = state.sourcing;
  const sourcingUiGeneration = sourcingContext.requestGeneration;
  const isSourcingUiCurrent = () => state.sourcing === sourcingContext
    && state.sourcing.requestGeneration === sourcingUiGeneration
    && state.sourcing.modalContext === "excel_tender"
    && $("#sourcing-modal").open;
  const mode = state.sourcing.sourceMode;
  state.excelTender.sourcingActive = true;
  if (typeof renderExcelMultiProviderPanel === "function") renderExcelMultiProviderPanel();
  state.excelTender.jobId = "submitting";
  setSourcingModalPhase("running", "excel_tender");
  renderExcelTenderRows();
  const modeSelect = $("#sourcing-source-mode");
  const wasModeDisabled = modeSelect.disabled;
  modeSelect.disabled = true;
  $("#sourcing-subtitle").textContent = sourcingModeLoadingCopy(mode).title;
  $("#sourcing-content").innerHTML = '<div class="sourcing-loading"><span class="spinner"></span><b>Запускаем серверный подбор</b></div>';
  const isCurrent = () => state.excelTender.workspace?.tender_id === tenderId
    && state.excelTender.pollGeneration === generation
    && state.excelTender.sourcingActive;
  try {
    const job = await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}/sourcing`, {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({source_row_ids:selectedIds,source_mode:mode,limit:20,...(multiProvider ? {providers} : {})}),
    });
    if (!isCurrent()) return;
    state.excelTender.jobId = job.id;
    await pollExcelTenderJob(job.id, tenderId, generation, selectedIds.length);
  } catch (error) {
    if (!isCurrent() || !isSourcingUiCurrent()) return;
    $("#sourcing-subtitle").textContent = "Подбор не выполнен";
    $("#sourcing-content").innerHTML = `<div class="sourcing-warning">${escapeHtml(error.message || "Подбор не выполнен")}</div>`;
    if ($("#sourcing-modal").open) setSourcingModalPhase("failed", "excel_tender");
    if (error.message.includes("перезапуском сервера")) void refreshExcelTenderRuns(tenderId);
  } finally {
    modeSelect.disabled = state.excelTender.sourcingActive ? true : wasModeDisabled;
    if (isCurrent()) {
      state.excelTender.sourcingActive = false;
      state.excelTender.jobId = null;
      modeSelect.disabled = wasModeDisabled;
      if (typeof renderExcelMultiProviderPanel === "function") renderExcelMultiProviderPanel();
      renderExcelTenderRows();
    }
  }
}

function parseManualPaste(text) {
  const lines = String(text || "").split(/\r?\n/).filter((line) => line.trim());
  if (!lines.length) return [];
  const tsv = lines.some((line) => line.includes("\t"));
  return lines.map((line) => {
    if (!tsv) return manualRow({name: line.trim()});
    const cells = line.split("\t").map((cell) => cell.trim());
    if (cells.length > MANUAL_FIELDS.length) throw new Error("TSV должен содержать не более шести столбцов в фиксированном порядке");
    return manualRow(Object.fromEntries(MANUAL_FIELDS.map((key, index) => [key, cells[index] || ""])));
  });
}

function applyManualPaste() {
  try {
    const rows = parseManualPaste($("#manual-paste-input").value);
    if (!rows.length) { toast("Вставьте хотя бы одну непустую строку", "error"); return; }
    if (state.manual.rows.length === 1 && isBlankManualPlaceholder(state.manual.rows[0])) state.manual.rows = rows;
    else state.manual.rows.push(...rows);
    saveManualDraft();
    renderManualRows();
    $("#manual-paste-modal").close();
    $("#manual-paste-input").value = "";
  } catch (error) { toast(error.message, "error"); }
}

function clearManualDraft() {
  if (!state.manual.rows.length) return;
  if (!confirm("Очистить все введённые позиции?")) return;
  state.manual.rows = [];
  saveManualDraft();
  renderManualRows();
}

function manualRowsForSourcing() {
  return state.manual.rows.filter((row) => row.selected !== false).map((row) => {
    const validation = manualRowValidation(row);
    return {
      id: row.id,
      row_type: "item",
      selected: true,
      name: row.name,
      type_mark: row.type_mark,
      manufacturer: row.manufacturer,
      code: row.code,
      quantity: row.quantity,
      unit: row.unit,
      quantity_trusted: validation.quantityTrusted,
      status: "recognized",
      source_origin: "manual",
    };
  });
}

function renderManualUnderstandingWarnings(warnings) {
  const values = (warnings || []).filter((warning) => String(warning || "").trim());
  return values.length ? `<div class="manual-diagnostic-warnings"><b>Диагностические сообщения</b>${values.map((warning) => `<span>${escapeHtml(warning)}</span>`).join("")}</div>` : "";
}

async function openManualUnderstanding(row) {
  const validation = manualRowValidation(row);
  if (!validation.valid) {
    updateManualRowFeedback(row);
    toast(validation.errors[0], "error");
    const focusKey = !["name", "type_mark", "code"].some((key) => String(row[key] || "").trim()) ? "name" : "quantity";
    requestAnimationFrame(() => document.querySelector(`.manual-cell-input[data-manual-id="${CSS.escape(row.id)}"][data-key="${focusKey}"]`)?.focus());
    return;
  }
  state.sourcing.row = row;
  state.sourcing.result = null;
  state.sourcing.modeChangedAfterResult = false;
  setSourcingModalPhase("running", "manual_understanding");
  renderSourcingHistoryControls();
  $("#sourcing-subtitle").textContent = "Разбираем ручную позицию…";
  $("#sourcing-content").innerHTML = `<div class="sourcing-loading"><span class="spinner"></span><b>Product Understanding</b><small>Исходные поля останутся без изменений</small></div>`;
  openSourcingModal();
  try {
    const response = await api("/api/sourcing/understand", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({row})});
    $("#sourcing-subtitle").textContent = "Разбор ручной позиции завершён";
    $("#sourcing-content").innerHTML = `${renderSourcingNotices(response.notices)}${renderManualUnderstandingWarnings(response.warnings)}${renderProductUnderstanding(response.understanding)}`;
  } catch (error) {
    if ($("#sourcing-modal").open) setSourcingModalPhase("failed", "manual_understanding");
    $("#sourcing-subtitle").textContent = "Разбор не выполнен";
    $("#sourcing-content").innerHTML = `<div class="sourcing-warning">${escapeHtml(error.message)}</div>`;
  }
}

async function resumeLastDocument() {
  const documentId = localStorage.getItem("averonCurrentDocument");
  if (!documentId) return;
  const navigation = beginDocumentNavigation({automaticRestore: true});
  try {
    await openExistingDocument(documentId, {announce: false, navigation});
    if (isCurrentDocumentNavigation(navigation.generation)) {
      toast("Последний документ восстановлен", "success");
    }
  } catch (error) {
    if (isCurrentDocumentNavigation(navigation.generation)
      && localStorage.getItem("averonCurrentDocument") === documentId
      && error?.name !== "AbortError") {
      localStorage.removeItem("averonCurrentDocument");
      toast(error?.message || "Не удалось открыть предыдущий документ", "error");
    }
  } finally {
    if (isCurrentDocumentNavigation(navigation.generation)) {
      const restoreStatus = $("#restore-document-status");
      if (restoreStatus) restoreStatus.hidden = true;
      state.documentNavigationController = null;
      state.documentNavigationKind = null;
    }
  }
}

async function loadRecentDocuments() {
  const payload = await api("/api/documents?limit=50");
  state.recentDocuments = Array.isArray(payload?.documents) ? payload.documents : [];
  renderRecentDocuments();
}

async function loadRecentExcelTenders() {
  const request = ++state.recentExcelTendersRequest;
  const generation = state.authGeneration;
  const userId = String(state.currentUser?.user_id || state.currentUser?.username || "");
  try {
    const payload = await api("/api/manual-tenders?limit=10");
    if (request !== state.recentExcelTendersRequest || generation !== state.authGeneration
      || state.authState !== "authenticated"
      || userId !== String(state.currentUser?.user_id || state.currentUser?.username || "")) return;
    state.recentExcelTenders = Array.isArray(payload?.tenders) ? payload.tenders : [];
    state.recentExcelTendersActiveCount = Number.isInteger(payload?.active_count) ? payload.active_count : state.recentExcelTenders.length;
    state.recentExcelTendersLimit = Number.isInteger(payload?.limit) ? payload.limit : null;
    state.recentExcelTendersError = null;
    renderRecentExcelTenders();
  } catch (error) {
    if (request === state.recentExcelTendersRequest && generation === state.authGeneration
      && state.authState === "authenticated"
      && userId === String(state.currentUser?.user_id || state.currentUser?.username || "")) {
      state.recentExcelTendersError = "Не удалось загрузить недавние тендеры. Нажмите «Обновить».";
      renderRecentExcelTenders();
    }
    throw error;
  }
}

function removeRecentExcelTenderFromState(tenderId) {
  const before = state.recentExcelTenders.length;
  state.recentExcelTenders = state.recentExcelTenders.filter((item) => item.tender_id !== tenderId);
  if (state.recentExcelTenders.length !== before) {
    state.recentExcelTendersActiveCount = Math.max(0, state.recentExcelTendersActiveCount - 1);
  }
  renderRecentExcelTenders();
}

function recentTenderErrorMessage(error, fallback = "Операция с тендером не выполнена.") {
  if (error?.code === "TENDER_WORKSPACE_BUSY") {
    return "Тендер сейчас используется. Повторите удаление после завершения операции.";
  }
  return error?.message || fallback;
}

function renderRecentExcelTenders() {
  const panel = $("#recent-tenders-panel");
  const list = $("#recent-tenders-list");
  const count = $("#recent-tenders-count");
  if (!panel || !list || !count) return;
  panel.hidden = state.authState !== "authenticated";
  const limit = Number.isInteger(state.recentExcelTendersLimit) ? state.recentExcelTendersLimit : "—";
  count.textContent = `Активные тендеры: ${state.recentExcelTendersActiveCount} из ${limit}`;
  if (state.recentExcelTendersError) {
    list.innerHTML = `<p class="recent-tender-empty">${escapeHtml(state.recentExcelTendersError)}</p>`;
    return;
  }
  if (!state.recentExcelTenders.length) {
    list.innerHTML = '<p class="recent-tender-empty">Сохранённых тендеров пока нет.</p>';
    return;
  }
  list.innerHTML = state.recentExcelTenders.map((item) => {
    const tenderId = escapeHtml(item.tender_id);
    const filename = item.filename || "Тендер из Excel";
    const sheet = item.sheet_name ? ` · лист ${item.sheet_name}` : "";
    const meta = `${Number(item.item_count) || 0} позиций · ${formatRecentTimestamp(item.last_access_at)}${sheet}`;
    return `<div class="recent-tender-item"><div class="recent-tender-copy"><b>${escapeHtml(filename)}</b><small>${escapeHtml(meta)}</small></div><div class="recent-tender-actions"><button class="button ghost recent-tender-open" type="button" data-tender-id="${tenderId}">Открыть</button><button class="button ghost recent-tender-delete" type="button" data-tender-id="${tenderId}" data-tender-name="${escapeHtml(filename)}">Удалить</button></div></div>`;
  }).join("");
  list.querySelectorAll(".recent-tender-open").forEach((button) => button.addEventListener("click", () => {
    openRecentExcelTender(button.dataset.tenderId);
  }));
  list.querySelectorAll(".recent-tender-delete").forEach((button) => button.addEventListener("click", () => {
    void deleteRecentExcelTender(button.dataset.tenderId, button.dataset.tenderName || "Тендер из Excel");
  }));
}

async function openRecentExcelTender(tenderId) {
  const generation = state.authGeneration;
  const userId = String(state.currentUser?.user_id || state.currentUser?.username || "");
  try {
    const workspace = await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}`);
    if (generation !== state.authGeneration || state.authState !== "authenticated"
      || userId !== String(state.currentUser?.user_id || state.currentUser?.username || "")) return;
    openExcelTenderWorkspace(workspace);
  } catch (error) {
    toast(recentTenderErrorMessage(error, "Не удалось открыть тендер"), "error");
  }
}

async function deleteRecentExcelTender(tenderId, filename) {
  if (!tenderId || !confirm(`Удалить тендер «${filename}»? Исходный Excel, запуски подбора, подтверждения и готовые экспорты этого тендера будут удалены.`)) return;
  try {
    await api(`/api/manual-tenders/${encodeURIComponent(tenderId)}`, {method:"DELETE"});
    if (state.excelTender.workspace?.tender_id === tenderId) clearExcelTenderState();
    removeRecentExcelTenderFromState(tenderId);
    await loadRecentExcelTenders().catch(() => {});
  } catch (error) {
    toast(recentTenderErrorMessage(error), "error");
  }
}

function returnToStartFromExcelTender() {
  setView("upload");
  void loadRecentExcelTenders().catch(() => {});
}

function formatRecentTimestamp(value) {
  if (!value) return "Дата неизвестна";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "Дата неизвестна";
  return new Intl.DateTimeFormat("ru-RU", {dateStyle:"short", timeStyle:"short"}).format(parsed);
}

function renderRecentDocuments() {
  const panel = $("#recent-documents-panel");
  const list = $("#recent-documents-list");
  if (!panel || !list) return;
  panel.hidden = !state.recentDocuments.length;
  const canDelete = state.authState === "authenticated"
    && state.currentUser?.capabilities?.document_management === true;
  list.innerHTML = state.recentDocuments.map((item) => {
    const unavailable = item.available === false;
    const meta = `${item.page_count || 0} стр. · ${item.has_result ? "результат сохранён" : "без результата"} · ${formatRecentTimestamp(item.updated_at)}`;
    const documentId = escapeHtml(item.document_id);
    const deleteButton = canDelete ? `<button class="button ghost recent-document-trash" type="button" data-document-id="${documentId}" data-document-name="${escapeHtml(item.filename || item.title || "Документ")}" aria-label="Удалить документ" title="Удалить документ"><svg viewBox="0 0 20 20" aria-hidden="true" focusable="false"><path d="M4.5 6h11m-9.5 0 .65 10h7.7L15 6M8 6V4h4v2m-3 3v4m2-4v4" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5"/></svg></button>` : "";
    return `<div class="recent-document-item${unavailable ? " unavailable" : ""}"><div><b>${escapeHtml(item.filename || item.title || "Документ")}</b><small>${escapeHtml(meta)}${unavailable ? ` · ${escapeHtml(item.availability_error || "недоступен")}` : ""}</small></div><div class="recent-document-actions"><button class="button ghost recent-document-open" type="button" data-document-id="${documentId}"${unavailable ? " disabled" : ""}>${unavailable ? "Недоступен" : "Открыть"}</button>${deleteButton}</div></div>`;
  }).join("");
  list.querySelectorAll(".recent-document-open").forEach((button) => button.addEventListener("click", () => {
    openExistingDocument(button.dataset.documentId).catch((error) => {
      if (error?.name !== "AbortError") toast(error.message, "error");
    });
  }));
  list.querySelectorAll(".recent-document-trash").forEach((button) => button.addEventListener("click", () => {
    openDeleteDocumentDialog(button.dataset.documentId, button.dataset.documentName || "Документ");
  }));
}

function openDeleteDocumentDialog(documentId, documentName) {
  if (state.currentUser?.capabilities?.document_management !== true || state.authState !== "authenticated") return;
  state.pendingDocumentDelete = {documentId, documentName};
  $("#delete-document-name").textContent = documentName;
  const status = $("#delete-document-status");
  status.textContent = "";
  status.hidden = true;
  const confirmButton = $("#confirm-delete-document");
  confirmButton.disabled = false;
  confirmButton.textContent = "Удалить документ";
  $("#delete-document-modal").showModal();
}

async function deleteSelectedDocument() {
  const target = state.pendingDocumentDelete;
  if (!target || state.currentUser?.capabilities?.document_management !== true) return;
  const confirmButton = $("#confirm-delete-document");
  const status = $("#delete-document-status");
  confirmButton.disabled = true;
  confirmButton.textContent = "Удаляем…";
  status.hidden = true;
  try {
    const result = await api(`/api/admin/documents/${encodeURIComponent(target.documentId)}`, {method:"DELETE"});
    clearDeletedCurrentDocument(target.documentId, {notify:false});
    $("#delete-document-modal").close();
    state.pendingDocumentDelete = null;
    await loadRecentDocuments().catch(() => {
      state.recentDocuments = state.recentDocuments.filter((item) => item.document_id !== target.documentId);
      renderRecentDocuments();
    });
    const size = bytes(result?.freed_bytes);
    toast(`Документ удалён · освобождено ${size || "размер неизвестен"}`, "success");
  } catch (error) {
    if (error?.code === "DOCUMENT_REMOVED_CLEANUP_PENDING") {
      clearDeletedCurrentDocument(target.documentId, {notify:false});
      $("#delete-document-modal").close();
      state.pendingDocumentDelete = null;
      await loadRecentDocuments().catch(() => {
        state.recentDocuments = state.recentDocuments.filter((item) => item.document_id !== target.documentId);
        renderRecentDocuments();
      });
      toast("Документ удалён, но часть файлов не удалось очистить. Сообщите администратору.", "warning");
      return;
    }
    if (error?.documentDeleted) {
      $("#delete-document-modal").close();
      state.pendingDocumentDelete = null;
      void loadRecentDocuments().catch(() => {});
      toast(error.message, "error");
      return;
    }
    status.textContent = error.message || "Не удалось удалить документ.";
    status.hidden = false;
  } finally {
    confirmButton.disabled = false;
    confirmButton.textContent = "Удалить документ";
  }
}

function clearDeletedCurrentDocument(documentId, {notify = true} = {}) {
  if (state.document?.document_id !== documentId) return false;
  cancelDocumentNavigation();
  clearExportError();
  Object.assign(state, {
    document:null,
    selectedPages:new Set(),
    previewPage:null,
    crop:null,
    cropSelecting:false,
    rows:[],
    result:null,
    activeRowId:null,
    zoom:1,
    dirty:false,
  });
  state.sourcing.row = null;
  state.sourcing.result = null;
  state.sourcing.projectFilter = state.sourcing.projectFilter || "all";
  state.sourcing.modeChangedAfterResult = false;
  state.sourcing.requestGeneration = (state.sourcing.requestGeneration || 0) + 1;
  const sourcingNote = $("#sourcing-mode-change-note");
  if (sourcingNote) sourcingNote.hidden = true;
  rebuildResultIndexes();
  if (state.tableSearchTimer) clearTimeout(state.tableSearchTimer);
  state.tableSearchTimer = null;
  if (localStorage.getItem("averonCurrentDocument") === documentId) localStorage.removeItem("averonCurrentDocument");
  $("#thumbnail-grid").innerHTML = "";
  $("#result-body").innerHTML = "";
  $("#result-head").innerHTML = "";
  $("#empty-table").hidden = true;
  $("#result-table-scroll").scrollTop = 0;
  $("#summary-total").textContent = "0";
  $("#summary-ready").textContent = "0";
  $("#summary-critical").textContent = "0";
  $("#summary-review").textContent = "0";
  $("#summary-selected").textContent = "0";
  $("#document-name").textContent = "Документ";
  $("#document-meta").textContent = "";
  $("#new-document-button").hidden = true;
  const cropImage = $("#crop-image");
  cropImage.removeAttribute("src");
  cropImage.hidden = true;
  $("#crop-box").hidden = true;
  $("#crop-box").removeAttribute("style");
  $("#crop-placeholder").hidden = false;
  const pdfPreview = $("#pdf-preview");
  pdfPreview.removeAttribute("src");
  $("#row-highlight").hidden = true;
  $("#preview-page-label").textContent = "Страница —";
  setZoom(1);
  $("#sourcing-content").innerHTML = '<p class="hint">Выберите позицию, чтобы начать поиск.</p>';
  $("#sourcing-subtitle").textContent = "Сопоставление по распознанным характеристикам";
  resetPageInspection();
  for (const selector of ["#export-modal", "#sourcing-modal"]) {
    const dialog = $(selector);
    if (dialog?.open) dialog.close();
  }
  updatePageInspectionOpenButton();
  setView("upload");
  if (notify) toast("Документ был удалён администратором.", "error");
  return true;
}

async function openExistingDocument(documentId, {announce = true, navigation = null} = {}) {
  if (!documentId) throw new Error("Документ не выбран");
  if (typeof prepareAIFirstDocumentNavigation === "function" && !(await prepareAIFirstDocumentNavigation())) return;
  navigation = navigation || beginDocumentNavigation();
  const encodedId = encodeURIComponent(documentId);
  const documentData = await api(`/api/documents/${encodedId}`, {signal:navigation.signal});
  if (!isCurrentDocumentNavigation(navigation.generation)) return;
  let result = null;
  if (documentData.has_result) {
    result = await api(`/api/documents/${encodedId}/results`, {signal:navigation.signal});
    if (!isCurrentDocumentNavigation(navigation.generation)) return;
  }
  clearExportError();
  state.document = documentData;
  if (typeof resetAIFirstDocumentState === "function") resetAIFirstDocumentState(documentData.document_id);
  $("#ai-first-open-saved").hidden = documentData.has_ai_first_result !== true || state.config?.ai_first_experimental?.enabled !== true;
  state.selectedPages = new Set();
  state.previewPage = null;
  updatePageInspectionOpenButton();
  state.crop = null;
  state.rows = [];
  rebuildResultIndexes();
  if (state.tableSearchTimer) clearTimeout(state.tableSearchTimer);
  state.tableSearchTimer = null;
  state.result = null;
  state.activeRowId = null;
  state.dirty = false;
  localStorage.setItem("averonCurrentDocument", documentData.document_id);
  $("#document-name").textContent = documentData.filename;
  $("#document-meta").textContent = `${documentData.page_count} стр. · ${bytes(documentData.size)}`;
  $("#new-document-button").hidden = false;
  if (documentData.has_result) {
    loadResult(result, {announce});
  } else {
    setView("pages");
    if (state.aiFirst.mode !== "standard") selectAllPagesForAIFirst();
    renderThumbnails();
  }
  if (announce && !documentData.has_result) toast("Документ открыт", "success");
}

async function uploadFile(file) {
  if (!file || !file.name.toLowerCase().endsWith(".pdf")) {
    toast("Выберите PDF-файл", "error");
    return;
  }
  if (typeof prepareAIFirstDocumentNavigation === "function" && !(await prepareAIFirstDocumentNavigation())) return;
  const form = new FormData();
  form.append("file", file);
  const navigation = beginDocumentNavigation();
  const card = $("#drop-zone");
  card.classList.add("drag");
  try {
    const documentData = await api("/api/documents", {method:"POST", body:form, signal:navigation.signal});
    if (!isCurrentDocumentNavigation(navigation.generation)) return;
    clearExportError();
    state.document = documentData;
    if (typeof resetAIFirstDocumentState === "function") resetAIFirstDocumentState(documentData.document_id);
    $("#ai-first-open-saved").hidden = true;
    localStorage.setItem("averonCurrentDocument", documentData.document_id);
    state.selectedPages.clear();
    if (state.aiFirst.mode !== "standard") {
      state.selectedPages = new Set(Array.from({length:documentData.page_count}, (_, index) => index + 1));
    }
    state.previewPage = null;
    updatePageInspectionOpenButton();
    state.crop = null;
    $("#document-name").textContent = documentData.filename;
    $("#document-meta").textContent = `${documentData.page_count} стр. · ${bytes(documentData.size)}`;
    $("#new-document-button").hidden = false;
    setView("pages");
    renderThumbnails();
    loadRecentDocuments().catch(() => {});
  } catch (error) {
    if (error?.name !== "AbortError") toast(error.message, "error");
  } finally {
    card.classList.remove("drag");
    $("#pdf-file").value = "";
  }
}

function renderThumbnails() {
  const grid = $("#thumbnail-grid");
  grid.innerHTML = "";
  for (let page = 1; page <= state.document.page_count; page += 1) {
    const node = document.createElement("div");
    node.className = "thumbnail";
    node.dataset.page = page;
    node.innerHTML = `
      <img loading="lazy" src="${documentPageImageUrl(state.document.document_id, page, 72)}" alt="Страница ${page}">
      <div class="thumbnail-footer"><span>Страница ${page}</span><input type="checkbox" aria-label="Выбрать страницу ${page}"></div>`;
    node.addEventListener("click", (event) => {
      event.preventDefault();
      togglePage(page);
      showCropPreview(page);
    });
    grid.appendChild(node);
  }
  updatePageSelection();
}

function togglePage(page, force) {
  const selected = force === undefined ? !state.selectedPages.has(page) : force;
  if (selected) state.selectedPages.add(page); else state.selectedPages.delete(page);
  updatePageSelection();
}

function updatePageSelection() {
  $$(".thumbnail").forEach((node) => {
    const page = Number(node.dataset.page);
    const selected = state.selectedPages.has(page);
    node.classList.toggle("selected", selected);
    node.querySelector("input").checked = selected;
    node.classList.toggle("previewing", state.previewPage === page);
  });
  $("#selected-pages-badge").textContent = `${state.selectedPages.size} выбрано`;
  const recognizeButton = $("#recognize-button");
  if (recognizeButton) recognizeButton.disabled = state.selectedPages.size === 0 || (state.aiFirst.mode === "qwen" && !$("#ai-first-live-confirm").checked);
  if (state.selectedPages.size) {
    $("#page-range").value = compactRanges([...state.selectedPages].sort((a,b)=>a-b));
  }
  updatePageInspectionOpenButton();
}

function compactRanges(pages) {
  if (!pages.length) return "";
  const groups = [];
  let start = pages[0], previous = pages[0];
  for (const page of pages.slice(1)) {
    if (page === previous + 1) previous = page;
    else { groups.push(start === previous ? `${start}` : `${start}-${previous}`); start = previous = page; }
  }
  groups.push(start === previous ? `${start}` : `${start}-${previous}`);
  return groups.join(", ");
}

function parseRanges(value) {
  const pages = new Set();
  const tokens = value.trim().split(/[,;\s]+/).filter(Boolean);
  for (const token of tokens) {
    if (/\d+[-–—]\d+/.test(token)) {
      let [start, end] = token.split(/[-–—]/).map(Number);
      if (start > end) [start,end] = [end,start];
      for (let page=start; page<=end; page++) pages.add(page);
    } else if (/^\d+$/.test(token)) pages.add(Number(token));
    else throw new Error(`Некорректный диапазон: ${token}`);
  }
  const invalid = [...pages].filter((page) => page < 1 || page > state.document.page_count);
  if (invalid.length) throw new Error(`Страницы вне документа: ${invalid.join(", ")}`);
  return pages;
}

function documentPageImageUrl(documentId, page, dpi) {
  return `/api/documents/${encodeURIComponent(documentId)}/page/${encodeURIComponent(page)}?dpi=${encodeURIComponent(dpi)}`;
}

function updatePageInspectionOpenButton() {
  const button = $("#page-inspection-open");
  if (!button) return;
  const page = Number(state.previewPage);
  button.disabled = !state.document?.document_id || !Number.isInteger(page) || page < 1;
}

async function showCropPreview(page) {
  if (state.aiFirst.mode !== "standard" && state.crop && state.aiFirst.cropPage !== page) {
    state.crop = null;
    $("#crop-box").hidden = true;
    $("#clear-crop").hidden = true;
    toast("При смене страницы область сброшена. При необходимости выделите её на этой странице.", "warning");
  }
  if (!state.document?.document_id || !Number.isInteger(Number(page)) || Number(page) < 1) return;
  page = Number(page);
  state.previewPage = page;
  updatePageSelection();
  const image = $("#crop-image");
  $("#crop-placeholder").hidden = true;
  image.hidden = false;
  image.alt = `Предпросмотр страницы ${page}`;
  image.src = documentPageImageUrl(state.document.document_id, page, 120);
  if (state.crop) positionCropBox();
}

function resetPageInspection({closeDialog = true} = {}) {
  const requestId = (state.pageInspection?.requestId || 0) + 1;
  state.pageInspection = {documentId:null,page:null,zoom:1,fitWidth:true,requestId};
  const image = $("#page-inspection-image");
  if (image) {
    image.onload = null;
    image.onerror = null;
    image.removeAttribute("src");
    image.style.removeProperty("width");
    image.style.removeProperty("height");
    image.alt = "Страница";
  }
  const canvas = $("#page-inspection-canvas");
  if (canvas) {
    canvas.style.removeProperty("width");
    canvas.style.removeProperty("height");
  }
  const crop = $("#page-inspection-crop");
  if (crop) {
    crop.hidden = true;
    crop.removeAttribute("style");
  }
  const status = $("#page-inspection-status");
  if (status) {
    status.hidden = false;
    status.classList.remove("failed");
  }
  const statusText = $("#page-inspection-status-text");
  if (statusText) statusText.textContent = "Загружаем изображение страницы…";
  const title = $("#page-inspection-title");
  if (title) title.textContent = "Страница —";
  const zoomLabel = $("#page-inspection-zoom-label");
  if (zoomLabel) zoomLabel.textContent = "По ширине";
  updatePageInspectionOpenButton();
  const dialog = $("#page-inspection-modal");
  if (closeDialog && dialog?.open) dialog.close();
}

function renderPageInspectionImage() {
  const image = $("#page-inspection-image");
  if (!image?.naturalWidth || !image.naturalHeight) return;
  const width = Math.max(1, Math.round(image.naturalWidth * state.pageInspection.zoom));
  const height = Math.max(1, Math.round(image.naturalHeight * state.pageInspection.zoom));
  image.style.width = `${width}px`;
  image.style.height = `${height}px`;
  const canvas = $("#page-inspection-canvas");
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;
  syncPageInspectionCropOverlay();
}

function setPageInspectionZoom(value, {fitWidth = false} = {}) {
  const zoom = Math.max(
    PAGE_INSPECTION_MIN_ZOOM,
    Math.min(PAGE_INSPECTION_MAX_ZOOM, Number(value) || 1),
  );
  state.pageInspection.zoom = zoom;
  state.pageInspection.fitWidth = fitWidth;
  $("#page-inspection-zoom-label").textContent = fitWidth ? "По ширине" : `${Math.round(zoom * 100)}%`;
  renderPageInspectionImage();
}

function fitPageInspectionToWidth() {
  const image = $("#page-inspection-image");
  const viewport = $("#page-inspection-viewport");
  if (!image?.naturalWidth || !viewport) return;
  const style = window.getComputedStyle(viewport);
  const horizontalPadding = Number.parseFloat(style.paddingLeft) + Number.parseFloat(style.paddingRight);
  const availableWidth = Math.max(1, viewport.clientWidth - horizontalPadding);
  const fitZoom = availableWidth / image.naturalWidth;
  setPageInspectionZoom(fitZoom, {fitWidth:true});
}

function syncPageInspectionCropOverlay() {
  const overlay = $("#page-inspection-crop");
  if (!overlay) return;
  const inspection = state.pageInspection;
  const visible = Boolean(
    inspection?.documentId
      && inspection.documentId === state.document?.document_id
      && Number.isInteger(inspection.page)
      && state.crop
  );
  overlay.hidden = !visible;
  if (!visible) return;
  overlay.style.left = `${state.crop.x * 100}%`;
  overlay.style.top = `${state.crop.y * 100}%`;
  overlay.style.width = `${state.crop.width * 100}%`;
  overlay.style.height = `${state.crop.height * 100}%`;
}

function openPageInspection() {
  const documentId = state.document?.document_id;
  const page = Number(state.previewPage);
  if (!documentId || !Number.isInteger(page) || page < 1) return;
  const dialog = $("#page-inspection-modal");
  if (dialog.open) return;
  resetPageInspection({closeDialog:false});
  const requestId = state.pageInspection.requestId + 1;
  state.pageInspection = {documentId,page,zoom:1,fitWidth:true,requestId};
  const image = $("#page-inspection-image");
  const status = $("#page-inspection-status");
  const statusText = $("#page-inspection-status-text");
  $("#page-inspection-title").textContent = `Страница ${page}`;
  image.alt = `Страница ${page}`;
  status.hidden = false;
  status.classList.remove("failed");
  statusText.textContent = "Загружаем изображение страницы…";
  $("#page-inspection-zoom-label").textContent = "По ширине";
  dialog.showModal();
  image.onload = () => {
    if (state.pageInspection.requestId !== requestId || !dialog.open) return;
    status.hidden = true;
    if (state.pageInspection.fitWidth) fitPageInspectionToWidth();
    else renderPageInspectionImage();
  };
  image.onerror = () => {
    if (state.pageInspection.requestId !== requestId || !dialog.open) return;
    status.classList.add("failed");
    statusText.textContent = "Не удалось загрузить страницу. Закройте просмотр и попробуйте снова.";
  };
  image.src = documentPageImageUrl(documentId, page, 200);
  syncPageInspectionCropOverlay();
}

function closePageInspection() {
  const dialog = $("#page-inspection-modal");
  if (dialog.open) dialog.close();
  else resetPageInspection({closeDialog:false});
}

function positionCropBox() {
  const box = $("#crop-box");
  if (!state.crop) { box.hidden = true; return; }
  const container = $("#crop-preview").getBoundingClientRect();
  const image = $("#crop-image").getBoundingClientRect();
  box.hidden = false;
  box.style.left = `${image.left - container.left + state.crop.x * image.width}px`;
  box.style.top = `${image.top - container.top + state.crop.y * image.height}px`;
  box.style.width = `${state.crop.width * image.width}px`;
  box.style.height = `${state.crop.height * image.height}px`;
  $("#clear-crop").hidden = false;
}

async function startRecognition() {
  if (state.aiFirst.mode !== "standard") return startAIFirstRecognition();
  const pages = [...state.selectedPages].sort((a,b)=>a-b);
  if (!pages.length) return;
  const button = $("#recognize-button");
  const previousLabel = button.textContent;
  const previousDisabled = button.disabled;
  button.disabled = true;
  button.textContent = "Запускаем OCR…";
  setView("processing");
  $("#processing-progress").style.width = "0%";
  $("#processing-title").textContent = "Облачное распознавание";
  $("#processing-message").textContent = "Подготовка страниц для Yandex Vision OCR…";
  try {
    const job = await api(`/api/documents/${state.document.document_id}/recognize`, {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({
        pages,
        crop:state.crop,
        dpi:300,
        ocr_mode:"standard",
        ai_provider:"off",
        processing_mode:"cloud",
      }),
    });
    await pollJob(job.id);
  } catch (error) {
    toast(error.message, "error");
    setView("pages");
  } finally {
    button.disabled = previousDisabled;
    button.textContent = previousLabel;
  }
}

const JOB_RESTART_MESSAGE = "Задание было прервано перезапуском сервера. Запустите его повторно.";

async function getJobForPolling(jobId) {
  try {
    return await api(`/api/jobs/${jobId}`);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      throw new Error(JOB_RESTART_MESSAGE);
    }
    throw error;
  }
}

async function pollJob(jobId) {
  let queuedPoll = 0;
  while (true) {
    const job = await getJobForPolling(jobId);
    const total = job.total || state.selectedPages.size;
    const percent = total ? Math.round(job.current / total * 100) : 0;
    $("#processing-progress").style.width = `${percent}%`;
    $("#processing-count").textContent = `${job.current} / ${total}`;
    $("#processing-message").textContent = job.message;
    if (job.status === "completed") {
      loadResult(job.result);
      return;
    }
    if (job.status === "failed") throw new Error(job.error || "Ошибка распознавания");
    if (job.status === "expired") throw new Error(job.error || "Задание истекло в очереди. Запустите его повторно.");
    if (job.status === "queued") {
      queuedPoll += 1;
      await new Promise((resolve) => setTimeout(resolve, Math.min(2000 * (2 ** (queuedPoll - 1)), 8000)));
    } else {
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
}

function isYandexCriticalRow(row) {
  const metadata = row?.ocr_metadata || {};
  const semanticAuthoritative = Boolean(row?.semantic_authoritative || metadata.semantic_authoritative);
  const rowType = row?.row_type || metadata.semantic_row_type
    || (metadata.semantic_role === "ITEM_ROOT" ? "item" : "");
  const itemLikeTypes = ["item", "component", "item_candidate"];
  if (semanticAuthoritative) return itemLikeTypes.includes(rowType);
  if (metadata.provider !== "yandex_vision") return false;

  const reasons = new Set(row?.review_reasons || []);
  const structuralReasons = [
    "structural_ambiguity",
    "structural_disagreement",
    "structural_boundary_conflict",
    "word_assignment_ambiguity",
    "identity_cell_missing",
  ];
  const structuralImpact = String(row?.semantic_structural_impact || metadata.semantic_structural_impact || "").trim().toUpperCase();
  if (structuralImpact === "INFORMATIONAL") {
    for (const reason of ["structural_ambiguity", "structural_disagreement", "structural_boundary_conflict", "word_assignment_ambiguity"]) {
      structuralReasons.splice(structuralReasons.indexOf(reason), 1);
    }
  }
  const identityFields = ["name", "position", "type_mark", "code", "manufacturer"];
  if (row?.structured_table && structuralReasons.some((reason) => reasons.has(reason))) {
    return [...identityFields, "note"].some((key) => String(row[key] ?? "").trim());
  }
  if (!itemLikeTypes.includes(rowType)) return false;
  return identityFields.some((key) => String(row[key] ?? "").trim())
    || ["unit", "quantity", "mass"].some((key) => String(row[key] ?? "").trim());
}

function missingCriticalFields(row) {
  if (!isYandexCriticalRow(row)) return [];
  const semantic = row?.semantic_authoritative || row?.ocr_metadata?.semantic_authoritative;
  const declared = row?.ocr_metadata?.semantic_required_critical_fields;
  const fields = semantic
    ? (Array.isArray(declared) ? CRITICAL_FIELDS.filter((key) => declared.includes(key)) : CRITICAL_FIELDS)
    : CRITICAL_FIELDS;
  return fields.filter((key) => !String(row[key] ?? "").trim()
    && !humanAbsenceConfirmationMatches(row, key));
}

function humanValueConfirmationMatches(row, key) {
  const records = row?.human_verified_field_values;
  const record = records?.[key];
  return !record?.invalidated
    && record?.provenance === "human"
    && Boolean(record.decision_key && record.evidence_fingerprint)
    && String(record.value ?? "") === String(row?.[key] ?? "");
}

function humanAbsenceConfirmationMatches(row, key) {
  const record = row?.human_confirmed_absent_fields?.[key];
  return !String(row?.[key] ?? "").trim()
    && !record?.invalidated
    && record?.decision === "CONFIRM_FIELD_ABSENT"
    && record?.provenance === "human"
    && Boolean(record.decision_key && record.decision_id && record.evidence_fingerprint);
}

function numericSuspectFields(row) {
  if (row.status === "verified" && !missingCriticalFields(row).length) return [];
  const normalization = row?.ocr_metadata?.normalization || {};
  const edited = new Set(row?.edited_fields || []);
  return CRITICAL_FIELDS.filter((key) => {
    if (!["quantity", "mass"].includes(key)) return false;
    if (humanValueConfirmationMatches(row, key)) return false;
    const hasPriorConfirmation = Object.prototype.hasOwnProperty.call(
      row?.human_verified_field_values || {}, key,
    );
    const details = normalization[key];
    const shapeSuspect = key === "quantity" && details?.integer_like_decimal;
    if (!details?.numeric_suspect && !shapeSuspect) return false;
    if (shapeSuspect && numericShapeAgreed(row)) return false;
    if (!edited.has(key)) return true;
    if (hasPriorConfirmation) return true;
    if (shapeSuspect && key === "quantity") {
      return /^-?\d+[.,]0$/.test(String(row[key] ?? "").trim());
    }
    return !/^-?\d+(?:[.,]\d+)?$/.test(String(row[key] ?? "").trim());
  });
}

function numericShapeAgreed(row) {
  const candidate = row?.value_candidates?.quantity
    || row?.ocr_metadata?.value_candidates?.quantity;
  const safety = row?.ocr_metadata?.target_cell_structural_safety?.quantity;
  return candidate?.agreement_with_primary === true
    && candidate?.verified_by_exact_cell_ocr === true
    && String(candidate?.candidate_source || "").startsWith("yandex_exact_cell")
    && safety?.safe === true
    && String(row?.quantity ?? "").trim() === String(candidate?.value_candidate ?? "").trim();
}

function criticalBlockers(row) {
  const canonical = row?.canonical_critical_blockers ?? row?.critical_blockers ?? [];
  const canonicalBlockers = Array.isArray(canonical)
    ? canonical.map((item) => String(item)).filter(Boolean)
    : [];
  if (!row?.edited) return [...new Set(canonicalBlockers)];
  const missing = missingCriticalFields(row);
  const suspect = numericSuspectFields(row);
  const explicitlyVerified = row.status === "verified" && !missing.length;
  const reasons = new Set([
    ...(row?.provisional_review_reasons || row?.review_reasons || []),
    ...(row?.provisional_critical_blockers || []),
  ]);
  const conflictFields = new Set(row?.ocr_metadata?.secondary_conflict_fields || []);
  const edited = new Set(row?.edited_fields || []);
  const conflictActive = reasons.has("secondary_conflict")
    && ![...conflictFields].some((field) => edited.has(field));
  const blockers = [];
  if (missing.length) blockers.push("critical_value_missing");
  if (suspect.length && !explicitlyVerified) blockers.push("numeric_suspect");
  if (reasons.has("ambiguous_columns") && !explicitlyVerified) blockers.push("ambiguous_columns");
  if (conflictActive && !explicitlyVerified) blockers.push("secondary_conflict");
  return [...new Set([...canonicalBlockers, ...blockers])];
}

function provisionalFieldBlockerResolved(row, reason) {
  if (!state.dirty || !row?.edited) return false;
  const provisionalBlockers = new Set(row.provisional_critical_blockers || []);
  const provisionalReasons = new Set(row.provisional_review_reasons || []);
  if (provisionalBlockers.has(reason)
    || (reason !== "numeric_non_scalar" && provisionalReasons.has(reason))) return false;

  const edited = new Set(row.edited_fields || []);
  const normalization = row?.ocr_metadata?.normalization || {};
  const scalarValue = (key) => /^-?\d+(?:[.,]\d+)?$/.test(String(row?.[key] ?? "").trim());
  if (reason === "critical_value_missing") {
    return isYandexCriticalRow(row) && missingCriticalFields(row).length === 0;
  }
  if (reason === "numeric_suspect") {
    const fields = ["quantity", "mass"]
      .filter((key) => normalization[key]?.numeric_suspect);
    return fields.length > 0
      && fields.every((key) => edited.has(key)
        && scalarValue(key)
        && !numericSuspectFields(row).includes(key));
  }
  if (reason === "numeric_non_scalar") {
    const fields = ["quantity", "mass"].filter((key) => (
      normalization[key]?.non_scalar
      || normalization[key]?.numeric_shape === "NON_SCALAR_SLASH"
    ));
    return fields.length > 0
      && fields.every((key) => edited.has(key) && scalarValue(key));
  }
  if (reason === "numeric_shape_suspect") {
    return Boolean(normalization.quantity?.integer_like_decimal)
      && edited.has("quantity")
      && scalarValue("quantity")
      && !/^-?\d+[.,]0$/.test(String(row.quantity ?? "").trim());
  }
  return false;
}

function effectiveDisplayBlockers(row) {
  const canonical = row?.canonical_critical_blockers ?? row?.critical_blockers ?? [];
  const blockers = Array.isArray(canonical)
    ? canonical.map((item) => String(item)).filter(Boolean)
    : [];
  if (!state.dirty || !row?.edited) return criticalBlockers(row);

  const keptCanonical = blockers.filter((reason) => !provisionalFieldBlockerResolved(row, reason));
  return [...new Set([
    ...keptCanonical,
    ...(row.provisional_critical_blockers || []).map((item) => String(item)).filter(Boolean),
  ])];
}

function displayReviewState(row) {
  const blockers = effectiveDisplayBlockers(row);
  return {
    critical: blockers.length > 0,
    dirtyResolved: Boolean(state.dirty && row?.edited && blockers.length === 0),
  };
}

function updateDisplayReviewClasses(tableRow, row) {
  const display = displayReviewState(row);
  tableRow.classList.toggle("critical-review", display.critical);
  tableRow.classList.toggle("dirty-resolved", display.dirtyResolved);
}

function criticalFieldCount(row) {
  const missing = missingCriticalFields(row);
  const suspect = row.status === "verified" && !missing.length
    ? []
    : numericSuspectFields(row).filter((field) => !missing.includes(field));
  const blockers = effectiveDisplayBlockers(row);
  return missing.length + suspect.length
    || (blockers.some((reason) => ["ambiguous_columns", "secondary_conflict"].includes(reason)) ? 1 : 0)
    || (blockers.includes("numeric_suspect") ? 1 : 0);
}

function refreshClientReview(row) {
  const missing = missingCriticalFields(row);
  const suspect = numericSuspectFields(row);
  const canonicalBlockers = row.canonical_critical_blockers ?? row.critical_blockers ?? [];
  const reasons = new Set(row.provisional_review_reasons || row.review_reasons || []);
  const previousBlockers = new Set(canonicalBlockers || []);
  const edited = new Set(row.edited_fields || []);
  const conflicts = new Set(row.ocr_metadata?.secondary_conflict_fields || []);
  reasons.delete("critical_value_missing");
  reasons.delete("numeric_suspect");
  reasons.delete("numeric_shape_suspect");
  if (missing.length) reasons.add("critical_value_missing");
  if (suspect.length) reasons.add("numeric_suspect");
  if (numericSuspectFields(row).includes("quantity") && !numericShapeAgreed(row)) {
    reasons.add("numeric_shape_suspect");
  }
  if (!(conflicts.size && [...conflicts].some((field) => edited.has(field)))) {
    if (previousBlockers.has("secondary_conflict")) reasons.add("secondary_conflict");
  } else {
    reasons.delete("secondary_conflict");
  }
  if (row.status === "verified" && !missing.length) {
    reasons.delete("ambiguous_columns");
    reasons.delete("secondary_conflict");
  }
  row.provisional_critical_fields = missing;
  row.provisional_review_reasons = [...reasons];
  const preview = {
    ...row,
    canonical_critical_blockers: [],
    critical_blockers: [],
    provisional_critical_blockers: [],
    provisional_review_reasons: [...reasons],
  };
  row.provisional_critical_blockers = criticalBlockers(preview);
  if (criticalBlockers(row).length && ["recognized", "verified"].includes(row.status)) row.status = "review";
  return row;
}

function resultTableScrollPosition() {
  const scroller = $("#result-table-scroll");
  return {top: scroller.scrollTop, left: scroller.scrollLeft};
}

function restoreResultTableScroll(position) {
  const scroller = $("#result-table-scroll");
  scroller.scrollTop = position.top;
  scroller.scrollLeft = position.left;
}

function loadResult(result, options = {}) {
  const preservedView = options.preserveView ? {
    previewPage: state.previewPage,
    activeRowId: state.activeRowId,
    zoom: state.zoom,
    tableScroll: resultTableScrollPosition(),
  } : null;
  if (state.tableSearchTimer) clearTimeout(state.tableSearchTimer);
  state.tableSearchTimer = null;
  state.result = result;
  if (!preservedView) {
    state.previewPage = null;
    updatePageInspectionOpenButton();
    setZoom(1);
  }
  state.rows = result.rows.map((row) => ({
    ...row,
    canonical_critical_blockers: Array.isArray(row.critical_blockers) ? [...row.critical_blockers] : [],
    provisional_critical_blockers: [],
    edited: false,
    selected: row.selected ?? (
      ["item", "component"].includes(row.row_type)
      || (row.row_type === "note" && row.structured_table)
    ),
  }));
  rebuildResultIndexes();
  if (!preservedView) state.reviewFilter = "";
  state.dirty = false;
  buildResultHeader();
  renderRows();
  updateSummary();
  setView("review");
  const preservedActiveRow = preservedView
    ? state.rows.find((row) => row.id === preservedView.activeRowId)
    : null;
  if (preservedActiveRow) {
    state.activeRowId = preservedActiveRow.id;
    state.previewPage = preservedView.previewPage;
    state.zoom = preservedView.zoom;
  } else {
    const first = state.rows.find((row) => row.selected) || state.rows[0];
    if (first) selectRow(first.id);
  }
  if (preservedView) restoreResultTableScroll(preservedView.tableScroll);
  if (options.announce === false) return;
  if (result.errors?.length) {
    const pages = result.errors.map((error) => error.page).join(", ");
    const details = [...new Set(result.errors.map((error) => error.error).filter(Boolean))]
      .slice(0, 2)
      .join("; ");
    toast(`Не удалось обработать страницы: ${pages}${details ? `. Причина: ${details}` : ""}`, "error");
  } else if (result.ai?.enabled && ["failed", "partial"].includes(result.ai.status)) {
    const warning = result.ai.warnings?.[0] || "AI-проверка завершилась с ошибкой";
    toast(`OCR сохранён. ${warning}`, "error");
  } else if (result.ai?.enabled) {
    toast(`OCR и AI завершены · исправлено строк: ${result.ai.changed_rows || 0}`, "success");
  } else {
    toast("Распознавание завершено", "success");
  }
}

const displayColumns = [
  "position", "name", "type_mark", "code", "manufacturer", "unit", "quantity", "mass", "note",
  "section", "system", "row_type", "page", "confidence", "status",
];

function buildResultHeader() {
  const head = $("#result-head");
  head.innerHTML = `<tr><th class="selector"><input type="checkbox" id="select-all-rows" title="Выбрать все позиции"></th>${displayColumns.map((key) => {
    const column = state.config.columns.find((item) => item.key === key);
    return `<th style="min-width:${columnWidth(key)}px">${escapeHtml(column?.title || key)}</th>`;
  }).join("")}<th class="sourcing-column">Подбор</th></tr>`;
  $("#select-all-rows").addEventListener("change", (event) => {
    filteredRows().forEach((row) => row.selected = event.target.checked);
    renderRows(); updateSummary(); markDirty();
  });
}

function columnWidth(key) {
  const widths = {position:85,name:350,type_mark:220,code:150,manufacturer:180,unit:105,quantity:100,mass:110,note:260,section:145,system:100,row_type:155,page:90,confidence:120,status:155};
  return widths[key] || 130;
}

function filteredRows() {
  const query = $("#table-search").value.trim().toLowerCase();
  const type = $("#type-filter").value;
  const status = $("#status-filter").value;
  const reviewFilter = $("#review-filter").value;
  return state.rows.filter((row) => {
    if (type && row.row_type !== type) return false;
    if (status && row.status !== status) return false;
    const missing = missingCriticalFields(row);
    const blockers = effectiveDisplayBlockers(row);
    if (reviewFilter === "critical" && !blockers.length) return false;
    if (reviewFilter === "quantity-missing" && !missing.includes("quantity")) return false;
    if (reviewFilter === "unit-missing" && !missing.includes("unit")) return false;
    if (reviewFilter === "numeric-suspect" && !blockers.includes("numeric_suspect")) return false;
    if (reviewFilter === "verified" && row.status !== "verified") return false;
    if (query && !displayColumns.some((key) => String(row[key] ?? "").toLowerCase().includes(query))) return false;
    return true;
  });
}

function renderRows() {
  state.performanceCounters.fullTableRenders = Math.min(2147483647, state.performanceCounters.fullTableRenders + 1);
  const body = $("#result-body");
  ensureResultTableEvents();
  const rows = filteredRows();
  body.innerHTML = rows.map((row) => rowHtml(row)).join("");
  state.renderedRowById = new Map(
    [...body.querySelectorAll("tr[data-id]")].map((element) => [String(element.dataset.id), element]),
  );
  $("#empty-table").hidden = rows.length > 0;
  fitTextareas(body.querySelectorAll(".cell-input"));
}

function ensureResultTableEvents() {
  const body = $("#result-body");
  if (body.dataset.resultEventsBound === "true") return;
  body.dataset.resultEventsBound = "true";
  body.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : event.target.parentElement;
    const button = target.closest("button");
    if (button && body.contains(button)) {
      const row = rowById(button.dataset.id);
      if (button.matches(".candidate-accept")) {
        const candidate = row?.value_candidates?.[button.dataset.key];
        if (!row || !candidate?.value_candidate) return;
        submitHumanDecision(row, {
          decision: "ACCEPT_FIELD_CANDIDATE",
          field: button.dataset.key,
          candidate_value: String(candidate.value_candidate),
        }, `${CRITICAL_LABELS[button.dataset.key]} подтверждено пользователем`);
        return;
      }
      if (button.matches(".candidate-reject")) {
        const candidate = row?.value_candidates?.[button.dataset.key];
        if (!row || !candidate?.value_candidate) return;
        submitHumanDecision(row, {
          decision: "REJECT_CANDIDATE",
          field: button.dataset.key,
          candidate_value: String(candidate.value_candidate),
        }, "Кандидат отклонён и оставлен на проверке");
        return;
      }
      if (button.matches(".continuation-accept")) {
        const parent = row && continuationParent(row);
        if (!row || !parent) return;
        submitHumanDecision(row, {
          decision: "ACCEPT_CONTINUATION_RELATION",
          relation: "human_confirmed_continuation",
          candidate_value: continuationFragment(row),
          target: {parent_physical_refs: physicalRefs(parent)},
        }, "Продолжение привязано пользователем");
        return;
      }
      if (button.matches(".candidate-edit")) {
        if (!row) return;
        selectRow(row.id);
        const input = button.closest("tr")?.querySelector(
          `.cell-input[data-id="${row.id}"][data-key="${button.dataset.key}"]`,
        );
        if (input) { input.focus(); input.select(); }
        return;
      }
      if (button.matches(".field-confirm-value")) {
        if (!row) return;
        const key = button.dataset.key;
        submitHumanDecision(row, {
          decision: "CONFIRM_FIELD_VALUE",
          field: key,
          confirmed_value: String(row[key] ?? ""),
        }, `${CRITICAL_LABELS[key]} подтверждено`);
        return;
      }
      if (button.matches(".field-confirm-absent")) {
        if (!row) return;
        const key = button.dataset.key;
        submitHumanDecision(row, {
          decision: "CONFIRM_FIELD_ABSENT",
          field: key,
        }, "Отсутствие поля подтверждено");
        return;
      }
      if (button.matches(".sourcing-row-button") && row) {
        openSourcingForRow(row);
        return;
      }
    }
    const tableRow = target.closest("tr[data-id]");
    if (tableRow && !target.matches("input,textarea,select,option") && !target.closest("button")) {
      selectRow(tableRow.dataset.id);
    }
  });
  body.addEventListener("change", (event) => {
    const control = event.target;
    if (control.matches(".row-select")) {
      const row = rowById(control.dataset.id);
      if (row) { row.selected = control.checked; updateSummary(); markDirty(); }
      return;
    }
    if (!control.matches(".cell-select")) return;
    const row = rowById(control.dataset.id);
    if (!row) return;
    const valueRecord = row.human_verified_field_values?.[control.dataset.key];
    if (valueRecord && String(valueRecord.value ?? "") !== String(control.value ?? "")) {
      valueRecord.invalidated = true;
    }
    const absenceRecord = row.human_confirmed_absent_fields?.[control.dataset.key];
    if (absenceRecord && String(control.value ?? "").trim()) {
      absenceRecord.invalidated = true;
    }
    row[control.dataset.key] = control.value;
    row.edited_fields = [...new Set([...(row.edited_fields || []), control.dataset.key])];
    row.edited = true;
    if (valueRecord?.invalidated) row.status = "edited";
    else if (control.dataset.key !== "status" && row.status !== "verified") row.status = "edited";
    refreshClientReview(row);
    markDirty();
    renderPatchedReviewRows([row]);
    updateSummary();
  });
  body.addEventListener("input", (event) => {
    const input = event.target;
    if (!input.matches(".cell-input")) return;
    const row = rowById(input.dataset.id);
    if (!row) return;
    const valueRecord = row.human_verified_field_values?.[input.dataset.key];
    if (valueRecord && String(valueRecord.value ?? "") !== String(input.value ?? "")) {
      valueRecord.invalidated = true;
    }
    const absenceRecord = row.human_confirmed_absent_fields?.[input.dataset.key];
    if (absenceRecord && String(input.value ?? "").trim()) {
      absenceRecord.invalidated = true;
    }
    row[input.dataset.key] = input.value;
    row.edited_fields = [...new Set([...(row.edited_fields || []), input.dataset.key])];
    if (valueRecord?.invalidated) row.status = "edited";
    else if (row.status !== "verified") row.status = "edited";
    row.edited = true;
    refreshClientReview(row);
    markDirty();
    const tableRow = input.closest("tr");
    tableRow.classList.toggle("review", ["review", "unrecognized"].includes(row.status));
    updateDisplayReviewClasses(tableRow, row);
    const statusControl = tableRow.querySelector('.cell-select[data-key="status"]');
    if (statusControl) statusControl.value = row.status;
    autoHeight(input);
    updateSummary();
  });
  body.addEventListener("focusin", (event) => {
    const input = event.target;
    if (input.matches(".cell-input")) selectRow(input.dataset.id);
  });
}

function renderPatchedReviewRows(changedRows) {
  const body = $("#result-body");
  const tableScroll = resultTableScrollPosition();
  for (const row of changedRows) {
    state.renderedRowById.get(String(row.id))?.remove();
    state.renderedRowById.delete(String(row.id));
  }
  const visible = filteredRows();
  for (const row of changedRows) {
    const visibleIndex = visible.findIndex((item) => item.id === row.id);
    if (visibleIndex < 0) continue;
    const template = document.createElement("template");
    template.innerHTML = rowHtml(row).trim();
    const element = template.content.firstElementChild;
    let anchor = null;
    for (let index = visibleIndex + 1; index < visible.length; index += 1) {
      anchor = state.renderedRowById.get(String(visible[index].id));
      if (anchor) break;
    }
    body.insertBefore(element, anchor);
    state.renderedRowById.set(String(row.id), element);
    fitTextareas(element.querySelectorAll(".cell-input"));
    state.performanceCounters.rowPatches = Math.min(2147483647, state.performanceCounters.rowPatches + 1);
  }
  $("#empty-table").hidden = body.children.length > 0;
  restoreResultTableScroll(tableScroll);
}

function mergeHumanReviewPatch(patch) {
  if (!state.result || !Array.isArray(patch?.rows)) return false;
  const resultRows = state.result.rows || [];
  const changedRows = [];
  for (const serverRow of patch.rows) {
    const index = state.rows.findIndex((row) => row.id === serverRow.id);
    const resultIndex = resultRows.findIndex((row) => row.id === serverRow.id);
    if (index < 0 || resultIndex < 0) return false;
    const localRow = state.rows[index];
    const localEdits = state.dirty && localRow.edited
      ? [...new Set(localRow.edited_fields || [])]
      : [];
    const merged = {
      ...serverRow,
      canonical_critical_blockers: Array.isArray(serverRow.critical_blockers)
        ? [...serverRow.critical_blockers]
        : [],
      provisional_critical_blockers: [],
      selected: localRow.selected,
    };
    for (const field of localEdits) {
      if (Object.prototype.hasOwnProperty.call(localRow, field)) merged[field] = localRow[field];
    }
    merged.edited_fields = [...new Set([...(serverRow.edited_fields || []), ...localEdits])];
    merged.edited = Boolean(localRow.edited);
    if (state.dirty && merged.edited) refreshClientReview(merged);
    state.rows[index] = merged;
    replaceResultIndex(localRow, merged);
    resultRows[resultIndex] = serverRow;
    changedRows.push(merged);
  }
  state.result.page_statuses = {
    ...(state.result.page_statuses || {}),
    ...(patch.page_statuses || {}),
  };
  state.result.summary = patch.summary || state.result.summary || {};
  state.result.revision = Number(patch.revision || state.result.revision || 0);
  state.result.review_ledger_revision = Number(
    patch.review_ledger_revision || state.result.review_ledger_revision || 0,
  );
  renderPatchedReviewRows(changedRows);
  updateSummary();
  return true;
}

function submitHumanDecision(row, payload, successMessage) {
  if (!state.document) return Promise.resolve();
  const refs = physicalRefs(row);
  if (!refs.length) return Promise.resolve();
  const documentId = state.document.document_id;
  const navigationGeneration = state.documentNavigationGeneration;
  const request = JSON.parse(JSON.stringify({
    page: row.page,
    physical_refs: refs,
    ...payload,
  }));
  const send = async () => {
    if (state.document?.document_id !== documentId
      || !isCurrentDocumentNavigation(navigationGeneration)) return;
    try {
      const response = await api(`/api/documents/${documentId}/review/decision`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(request),
      });
      const patch = response.result_patch;
      if (state.document?.document_id !== documentId
        || !isCurrentDocumentNavigation(navigationGeneration)
        || Number(patch?.revision || 0) < Number(state.result?.revision || 0)) return;
      if (!mergeHumanReviewPatch(patch)) {
        throw new Error("Не удалось применить обновление проверки. Обновите результат документа.");
      }
      toast(`${successMessage} · Проверено пользователем ✓`, "success");
    } catch (error) {
      if (state.document?.document_id === documentId
        && isCurrentDocumentNavigation(navigationGeneration)) {
        toast(error.message, "error");
      }
    }
  };
  const previous = state.reviewMutationQueues.get(documentId) || Promise.resolve();
  const queued = previous.then(send, send);
  const settled = queued.catch(() => {});
  state.reviewMutationQueues.set(documentId, settled);
  settled.then(() => {
    if (state.reviewMutationQueues.get(documentId) === settled) {
      state.reviewMutationQueues.delete(documentId);
    }
  });
  return queued;
}

async function waitForReviewMutations(documentId) {
  const pending = state.reviewMutationQueues.get(documentId);
  if (pending) await pending;
}

function physicalRefs(row) {
  const metadataRefs = row?.ocr_metadata?.physical_row_refs;
  if (Array.isArray(metadataRefs) && metadataRefs.length > 0) return metadataRefs;
  const rowRefs = row?.physical_row_refs;
  if (Array.isArray(rowRefs) && rowRefs.length > 0) return rowRefs;
  return [];
}

function hasPhysicalRefs(row) {
  return physicalRefs(row).length > 0;
}

function sourceRowIndex(row) {
  const refs = physicalRefs(row);
  const values = refs.map((ref) => Number(ref.row_index)).filter(Number.isFinite);
  return values.length ? Math.min(...values) : Number.MAX_SAFE_INTEGER;
}

function continuationParentRefs(row) {
  const asRefSets = (value) => {
    if (!Array.isArray(value) || !value.length) return [];
    const isRef = (item) => item && typeof item === "object" && !Array.isArray(item)
      && (Object.prototype.hasOwnProperty.call(item, "table") || Object.prototype.hasOwnProperty.call(item, "row_index"));
    return value.every(isRef) ? [value] : value.filter(Array.isArray);
  };
  const sources = [
    row?.continuation_evidence,
    row?.ocr_metadata?.continuation_evidence,
    row?.candidate_parent_physical_refs,
    row?.ocr_metadata?.candidate_parent_physical_refs,
  ];
  for (const source of sources) {
    if (Array.isArray(source)) {
      const refSets = asRefSets(source);
      if (refSets.length) return refSets;
    }
    if (!source || typeof source !== "object") continue;
    for (const key of ["candidate_parent_physical_refs", "candidate_parent_refs", "parent_physical_refs", "candidate_target_refs"]) {
      const refSets = asRefSets(source[key]);
      if (refSets.length) return refSets;
    }
  }
  return [];
}

function continuationParent(row) {
  const candidates = continuationParentRefs(row);
  if (!candidates.length) return null;
  const index = state.rowIndexes.byPageRefs;
  for (const refs of candidates) {
    const ids = index.get(rowRefsIndexKey(row.page, refs)) || [];
    for (const id of ids) {
      const candidate = rowById(id);
      if (candidate && ["item", "component", "item_candidate"].includes(candidate.row_type)) {
        return candidate;
      }
    }
  }
  return null;
}

function continuationFragment(row) {
  const preview = String(row.semantic_review_preview || row.ocr_metadata?.semantic_review_preview || "").trim();
  const candidates = row.value_candidates || {};
  for (const key of ["name", "type_mark", "manufacturer", "note"]) {
    const value = candidates[key]?.value_candidate;
    if (value) return String(value).trim();
  }
  return preview;
}

function rowHtml(row) {
  const active = row.id === state.activeRowId ? "active" : "";
  const review = ["review","unrecognized"].includes(row.status) ? "review" : "";
  const display = displayReviewState(row);
  const critical = display.critical ? "critical-review" : "";
  const dirtyResolved = display.dirtyResolved ? "dirty-resolved" : "";
  const human = row.verification_state === "HUMAN_VERIFIED" || row.human_review ? `<span class="human-verified">Проверено пользователем ✓</span>` : "";
  const ocrVerified = !human && (row.status === "verified" || row.ocr_metadata?.semantic_state === "VERIFIED") ? `<span class="ocr-verified">Подтверждено OCR</span>` : "";
  return `<tr data-id="${row.id}" class="${active} ${review} ${critical} ${dirtyResolved}">
    <td class="selector"><input class="row-select" data-id="${row.id}" type="checkbox" ${row.selected ? "checked" : ""}></td>
    ${displayColumns.map((key) => cellHtml(row,key)).join("")}
    <td class="sourcing-cell">${human || ocrVerified}${sourcingEligible(row) ? `<button type="button" class="button text sourcing-row-button" data-id="${row.id}">Найти предложения</button>` : ""}</td>
  </tr>`;
}

function sourcingEligible(row) {
  return ["item", "component", "item_candidate"].includes(row.row_type)
    && Boolean(String(row.name || row.type_mark || row.code || "").trim());
}

function formatMoney(value, currency = "") {
  if (value === null || value === undefined || value === "") return "Цена не указана";
  return `${escapeHtml(String(value))}${currency ? ` ${escapeHtml(currency)}` : ""}`;
}

const SOURCING_DECISION_LABELS = Object.freeze({
  MATCH: "Совпадение",
  HISTORY_SAFE_MATCH: "Совпадение в истории 1С",
  LIKELY_MATCH: "Вероятное совпадение",
  ALTERNATIVE: "Альтернатива",
  REVIEW: "Требует проверки",
  REJECT: "Не подходит",
  WITHOUT_OFFERS: "Нет предложений",
});

const SOURCING_DECISION_CLASSES = Object.freeze({
  MATCH: "match",
  HISTORY_SAFE_MATCH: "match",
  LIKELY_MATCH: "likely-match",
  ALTERNATIVE: "alternative",
  REVIEW: "review",
  REJECT: "reject",
  WITHOUT_OFFERS: "without-offers",
});

const SOURCING_FILTERS = Object.freeze([
  {key: "all", label: "Все"},
  {key: "matches", label: "Совпадения", decisions: ["MATCH", "LIKELY_MATCH", "HISTORY_SAFE_MATCH"]},
  {key: "review", label: "Требуют проверки", decisions: ["REVIEW", "REJECT"]},
  {key: "alternative", label: "Альтернативы", decisions: ["ALTERNATIVE"]},
  {key: "without-offers", label: "Без предложений", decisions: ["WITHOUT_OFFERS"]},
]);

function sourcingDecisionLabel(decision) {
  return SOURCING_DECISION_LABELS[String(decision || "").toUpperCase()] || "Требует проверки";
}

function sourcingDecisionClass(decision) {
  const normalized = String(decision || "").toUpperCase();
  return SOURCING_DECISION_CLASSES[normalized] || "unknown";
}

function renderSourcingDecision(decision, reason = "") {
  return `<span class="sourcing-decision sourcing-decision-${sourcingDecisionClass(decision)}"><span class="sourcing-decision-label">${escapeHtml(sourcingDecisionLabel(decision))}</span>${reason ? `<small class="sourcing-decision-reason">${escapeHtml(reason)}</small>` : ""}</span>`;
}

function renderSourcingNotices(notices) {
  if (!Array.isArray(notices)) return "";
  const rendered = notices.map((notice) => {
    if (!notice || notice.user_visible === false) return "";
    const message = String(notice.message ?? "").trim();
    if (!message) return "";
    const severity = ["info", "warning", "error"].includes(notice.severity)
      ? notice.severity : "warning";
    const role = severity === "error" ? "alert" : "status";
    return `<div class="sourcing-notice sourcing-notice-${severity}" role="${role}">${escapeHtml(message)}</div>`;
  }).join("");
  return rendered ? `<div class="sourcing-notices">${rendered}</div>` : "";
}

function safeOfferUrl(value) {
  if (value === null || value === undefined || value === "") return null;
  try {
    const url = new URL(String(value));
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch (_) {
    return null;
  }
}

function offerTitleHtml(offer) {
  const title = escapeHtml(offer?.title || "Без названия");
  const url = safeOfferUrl(offer?.url);
  return url
    ? `<a class="project-offer-link" target="_blank" rel="noopener noreferrer" href="${escapeHtml(url)}">${title} ↗</a>`
    : title;
}

function nonNegativeSourcingNumber(value) {
  if (value === null || value === undefined || (typeof value === "string" && !value.trim())) return null;
  if (!(["number", "string"].includes(typeof value))) return null;
  const numeric = typeof value === "number" ? value : Number(value.trim().replace(",", "."));
  return Number.isFinite(numeric) && numeric >= 0 ? numeric : null;
}

function sourcingProviderLabel(offer) {
  const source = offer?.data_provenance?.source || offer?.provider || "";
  return {
    averon_demo_store: "Averon Demo Store",
    demo_store_http: "Averon Demo Store",
    local_catalog: "Локальный каталог",
    etm_ipro: "ЭТМ iPRO",
    vseinstrumenti: "ВсеИнструменты.ru",
    tstn: "ТЕХНОНИКОЛЬ",
    lemana_b2b: "Лемана ПРО",
  }[source] || "Поставщик";
}

const PRICE_UNIT_FAMILIES = {
  "шт": "piece", "штука": "piece", "штуки": "piece", "штук": "piece",
  "м": "meter", "m": "meter", "м2": "square_meter", "m2": "square_meter",
  "м3": "cubic_meter", "m3": "cubic_meter", "кг": "kilogram", "kg": "kilogram",
  "т": "tonne", "ton": "tonne", "tonne": "tonne", "тонна": "tonne", "тонны": "tonne", "тонн": "tonne",
  "компл": "set", "комплект": "set", "упак": "pack", "упаковка": "pack",
  "л": "litre", "l": "litre", "litre": "litre", "литр": "litre", "литра": "litre", "литров": "litre",
};

function priceUnitFamily(value) {
  let normalized = String(value ?? "").trim().toLowerCase().replace(/\s+/g, " ");
  if (!normalized) return null;
  normalized = normalized.replaceAll("²", "2").replaceAll("³", "3").replace(/\.$/, "");
  return PRICE_UNIT_FAMILIES[normalized] || null;
}

function priceUnitsCompatible(sourceUnit, priceUnit) {
  const sourceFamily = priceUnitFamily(sourceUnit);
  const priceFamily = priceUnitFamily(priceUnit);
  return sourceFamily !== null && sourceFamily === priceFamily;
}

function estimatedOfferTotal(offer, intent) {
  const quantity = nonNegativeSourcingNumber(intent?.quantity);
  const price = nonNegativeSourcingNumber(offer?.price);
  if (quantity === null || price === null || !priceUnitsCompatible(intent?.unit, offer?.price_unit)) return null;
  return (quantity * price).toFixed(2);
}

function sourcingCount(value) {
  const count = Number(value);
  return Number.isFinite(count) && count > 0 ? Math.floor(count) : 0;
}

function russianPlural(count, one, few, many) {
  const value = Math.abs(Math.trunc(Number(count) || 0));
  const mod100 = value % 100;
  if (mod100 >= 11 && mod100 <= 14) return many;
  const mod10 = value % 10;
  if (mod10 === 1) return one;
  if ([2, 3, 4].includes(mod10)) return few;
  return many;
}

function formatUnpricedSummary(matchedCount, alternativeCount) {
  const parts = [];
  if (matchedCount > 0) parts.push(`${matchedCount} ${russianPlural(matchedCount, "совпадение", "совпадения", "совпадений")}`);
  if (alternativeCount > 0) parts.push(`${alternativeCount} ${russianPlural(alternativeCount, "альтернатива", "альтернативы", "альтернатив")}`);
  return parts.join(" · ");
}

function renderOfferCard(result, compact = false, intent = null) {
  const offer = result.offer || result;
  const decision = result.decision || "";
  const explanation = result.explanation || "";
  const total = estimatedOfferTotal(offer, intent);
  const supplier = sourcingProviderLabel(offer);
  const offerUrl = safeOfferUrl(offer?.url);
  const matched = (result.matched_attributes || []).map((key) => `<span class="matched">Совпало: ${escapeHtml(key)}</span>`).join("");
  const conflicts = (result.conflicting_attributes || []).map((key) => `<span class="conflict">Конфликт: ${escapeHtml(key)}</span>`).join("");
  return `<article class="offer-card ${compact ? "compact" : "recommended"}">
    <div class="offer-card-heading">${renderSourcingDecision(decision)}<b>${offerTitleHtml(offer)}</b></div>
    <div class="offer-price">${formatMoney(offer.price, offer.currency)} <small>${offer.price_unit ? `/ ${escapeHtml(offer.price_unit)}` : "Единица цены не указана"}</small></div>
    <div class="offer-meta"><span>Поставщик: ${escapeHtml(supplier)}</span><span>${escapeHtml(offer.manufacturer || offer.brand || "Производитель не указан")}</span><span>${escapeHtml(offer.article || "Артикул не указан")}</span><span>${escapeHtml(offer.availability_text || (offer.availability === true ? "В наличии" : "Наличие уточняется"))}</span></div>
    ${intent?.quantity ? `<div class="offer-total"><span>Количество: <b>${escapeHtml(String(intent.quantity))} ${escapeHtml(intent.unit || "")}</b></span><span>Расчётная стоимость: <b>${total === null ? "Требует проверки" : formatMoney(total, offer.currency)}</b></span></div>` : ""}
    ${matched || conflicts ? `<div class="offer-evidence">${matched}${conflicts}</div>` : ""}
    ${explanation ? `<p class="offer-explanation">${escapeHtml(explanation)}</p>` : ""}
    ${offerUrl ? `<a class="button text" target="_blank" rel="noopener noreferrer" href="${escapeHtml(offerUrl)}">Открыть у поставщика ↗</a>` : ""}
  </article>`;
}

function historicalOfferPrice(offer, provenance = null) {
  const source = provenance && typeof provenance === "object" ? provenance : (offer?.data_provenance || {});
  const amount = offer?.price ?? source?.effective_unit_price_gross;
  if (amount === null || amount === undefined || amount === "") {
    return "Цена в истории не указана" + (offer?.price_unit ? " / " + escapeHtml(offer.price_unit) : "");
  }
  const currency = String(offer?.currency || "").trim();
  const value = formatMoney(amount, currency);
  const unit = offer?.price_unit ? ` / ${escapeHtml(offer.price_unit)}` : "";
  const blocked = offer?.price === null || offer?.price === undefined
    || source?.offer_price_suppressed === true;
  if (blocked) {
    return `${value}${unit} · ${escapeHtml(historicalPriceBlockReason(source))}`;
  }
  const currencyNote = currency ? "" : " · Валюта в истории не указана";
  const organizationNote = source?.currency_default_applied === true || source?.currency_basis === "company_default"
    ? " · Валюта организации" : "";
  return `${value}${unit}${currencyNote}${organizationNote}`;
}

function historicalPriceBlockReason(provenance) {
  const basis = String(provenance?.currency_basis || "");
  if (provenance?.tax_basis_status && provenance.tax_basis_status !== "confirmed") {
    return "налоговая база не подтверждена — цена не используется в расчёте";
  }
  if (!provenance?.currency_code || provenance?.currency_status !== "confirmed") {
    return "валюта не подтверждена — цена не используется в расчёте";
  }
  if (basis && !["source", "company_default"].includes(basis)) {
    return "основание валюты не подтверждено — цена не используется в расчёте";
  }
  return "цена показана для сравнения и не используется в расчёте";
}

function manualHistoryCommercialReason(code) {
  return ({
    HISTORY_CANDIDATE_PRICE_INVALID: "в источнике нет подтверждённой положительной цены",
    HISTORY_CANDIDATE_CURRENCY_INVALID: "валюта не подтверждена как RUB",
    HISTORY_CANDIDATE_PRICE_BASIS_INVALID: "налоговая база цены не подтверждена",
    HISTORY_CANDIDATE_UNIT_CONFLICT: "единица измерения несовместима с исходной строкой",
  })[code] || "финансовая проверка записи не пройдена";
}

function historicalOfferDate(offer, route = null) {
  const provenance = historicalOfferProvenance(offer);
  const value = route?.history_purchase_date || provenance.purchase_date || "";
  return formatSourcingHistoryDate(value) || String(value || "Дата закупки не указана");
}

function historicalOfferProvenance(value) {
  if (!value || typeof value !== "object") return {};
  const offer = value.offer && typeof value.offer === "object" ? value.offer : value;
  const provenance = offer.data_provenance || value.price_provenance || offer.price_provenance;
  return provenance && typeof provenance === "object" ? provenance : {};
}

function historicalOfferCounterparty(offer) {
  const provenance = historicalOfferProvenance(offer);
  const value = typeof provenance.counterparty === "string" ? provenance.counterparty.trim() : "";
  return value ? `${value}${provenance.counterparty_truncated === true ? "… (значение сокращено)" : ""}` : "не указан";
}

function historicalOfferWarehouse(offer) {
  const provenance = historicalOfferProvenance(offer);
  const evidence = offer?.warehouse_evidence;
  const raw = evidence && typeof evidence.warehouse === "string" ? evidence.warehouse : provenance.warehouse;
  const value = typeof raw === "string" ? raw.trim() : "";
  const truncated = evidence ? evidence.truncated === true : provenance.warehouse_truncated === true;
  return value ? `${value}${truncated ? "… (значение сокращено)" : ""}` : "не указан";
}

function renderHistoricalOfferCard(result, {compact = false, route = null} = {}) {
  const offer = result?.offer || result || {};
  const decision = result?.decision || "";
  const classification = offer.history_retrieval_classification || "";
  const isReview = route?.final_source_kind === "history_review" || decision === "REVIEW" || decision === "ALTERNATIVE";
  const exact = ["EXACT_ARTICLE", "EXACT_NAME_UNIT", "STRUCTURED"].includes(classification);
  const normalized = classification === "NORMALIZED_NAME_UNIT";
  const presentation = historyReviewPresentation([result], route);
  const explanation = result?.explanation || (isReview ? presentation.explanation : "");
  const retrievalBadge = normalized && isReview
    ? `<span class="history-normalized-badge">Сильное совпадение</span>`
    : exact && isReview
    ? `<span class="history-evidence-badge">Требуется подтверждение</span>`
    : classification === "FUZZY"
      ? `<span class="history-fuzzy-badge">Похожее название · не подтверждено</span>`
      : "";
  const decisionBadge = retrievalBadge ? "" : decision ? renderSourcingDecision(decision) : "";
  const retrievalClass = normalized ? "normalized-retrieval" : exact ? "exact-retrieval" : classification === "FUZZY" ? "fuzzy-discovery" : "";
  return `<article class="offer-card historical-offer-card ${compact ? "compact" : "recommended"} ${retrievalClass}">
    <div class="offer-card-heading"><span class="technical-badge">История 1С</span>${retrievalBadge}${decisionBadge}<b>${offerTitleHtml(offer)}</b></div>
    <div class="offer-price">${historicalOfferPrice(offer, result?.price_provenance || result?.offer?.data_provenance)}</div>
    <div class="offer-meta"><span>Дата закупки: ${escapeHtml(historicalOfferDate(result, route))}</span><span>Контрагент: ${escapeHtml(historicalOfferCounterparty(result))}</span><span>Склад: ${escapeHtml(historicalOfferWarehouse(result))}</span><span>Текущая доступность не подтверждена.</span></div>
    ${explanation ? `<p class="offer-explanation">${escapeHtml(explanation)}</p>` : ""}
  </article>`;
}

function sourcingRouteExplanation(route) {
  if (!route || typeof route !== "object") return "";
  if (route.final_source_kind === "none" && route.fallback_status === "error") {
    return "В истории 1С нет безопасно подтверждённого совпадения, а поиск у поставщика завершился ошибкой.";
  }
  if (route.final_source_kind !== "provider" || route.source_mode !== "one_c_then_provider") return "";
  if (route.history_outcome === "REVIEW") return "В истории 1С были варианты, требующие проверки; показан результат поставщика.";
  if (route.history_outcome === "UNAVAILABLE") return "История 1С недоступна; показан результат поставщика.";
  return "В истории 1С не найдено безопасного совпадения; показан результат поставщика.";
}

function renderSourcingRouteExplanation(route) {
  const message = sourcingRouteExplanation(route);
  return message ? `<p class="sourcing-route-explanation" role="status">${escapeHtml(message)}</p>` : "";
}

const understandingAttributeLabels = {
  power:"Мощность, кВт", voltage:"Напряжение, В", current:"Ток, А",
  diameter:"Диаметр, мм", pressure:"Давление, PN", cores:"Число жил",
  cable_section:"Сечение, мм²", protection_class:"Степень защиты",
  dimensions:"Размеры, мм", material:"Материал", mounting_type:"Монтаж",
  features:"Особенности",
};

const understandingFieldLabels = {
  manufacturer:"Производитель", brand:"Бренд", model:"Модель", article:"Артикул",
  product_class:"Категория", normalized_name:"Наименование",
};

function understandingValue(value) {
  if (Array.isArray(value)) return value.join(", ");
  if (value && typeof value === "object") return Object.values(value).join(" ");
  return String(value ?? "");
}

function renderProductUnderstanding(understanding) {
  if (!understanding) return "";
  const baseline = understanding.baseline_intent || {};
  const resolved = understanding.resolved_intent || {};
  const status = understanding.mode === "qwen" ? "AI Studio · Qwen" : "Локальный разбор · Qwen недоступен";
  const resolvedFacts = [
    ["Категория", resolved.product_class],
    ["Производитель", resolved.manufacturer || resolved.brand],
    ["Модель", resolved.model],
    ["Артикул", resolved.article],
    ...Object.entries(resolved.attributes || {}).map(([key, value]) => [understandingAttributeLabels[key] || key, understandingValue(value)]),
  ].filter(([, value]) => String(value ?? "").trim());
  const proposals = (understanding.suggestions || []).filter((item) =>
    ["PREFERRED_AI_INFERENCE", "REJECTED_UNGROUNDED", "SOURCE_LOCKED"].includes(item.resolution)
    && String(item.proposed_value ?? "").trim()
  );
  return `<section class="understanding-panel">
    <div class="understanding-heading"><div><small>Исходные данные</small><b>${escapeHtml(baseline.source_text || "Нет исходного текста")}</b></div><span class="technical-badge">${escapeHtml(status)}</span></div>
    <div class="understanding-source-meta">${baseline.manufacturer ? `<span>${escapeHtml(baseline.manufacturer)}</span>` : ""}${baseline.model ? `<span>${escapeHtml(baseline.model)}</span>` : ""}${baseline.article ? `<span>${escapeHtml(baseline.article)}</span>` : ""}</div>
    <div class="understanding-resolved"><small>Разбор позиции</small>${resolvedFacts.length ? resolvedFacts.map(([label, value]) => `<div><span>${escapeHtml(label)}</span><b>${escapeHtml(String(value))}</b></div>`).join("") : `<p>Характеристики не определены.</p>`}</div>
    ${proposals.length ? `<div class="understanding-suggestions"><small>Предположение AI</small>${proposals.slice(0, 5).map((item) => { const key = String(item.field || "").replace(/^attributes\./, ""); const label = understandingFieldLabels[key] || understandingAttributeLabels[key] || "Характеристика"; return `<span><b>${escapeHtml(label)}:</b> ${escapeHtml(understandingValue(item.proposed_value))}</span>`; }).join("")}</div>` : ""}
  </section>`;
}

function projectRecommendedMatch(item) {
  const offer = item.recommended_offer;
  return offer ? (item.match_results || []).find((match) =>
    match.offer?.offer_id === offer.offer_id && match.offer?.provider === offer.provider
  ) || null : null;
}

function projectMatch(item) {
  const recommended = projectRecommendedMatch(item);
  if (recommended && ["MATCH", "LIKELY_MATCH"].includes(recommended.decision)) return recommended;
  if (item.review_candidate) return item.review_candidate;
  return recommended
    || (item.match_results || []).find((match) => match.decision === "REVIEW")
    || (item.match_results || []).find((match) => match.decision === "REJECT")
    || null;
}

function projectDecision(item) {
  if (item?.route?.final_source_kind === "historical_purchase") return "HISTORY_SAFE_MATCH";
  if (item?.route?.final_source_kind === "history_review") return "REVIEW";
  const match = projectMatch(item);
  if (match?.decision) return match.decision;
  return item.offers?.length ? "REVIEW" : "WITHOUT_OFFERS";
}

function providerOutcomeStateLabel(state) {
  return ({
    success:"поиск завершён",
    empty:"предложения не найдены",
    partial_success:"частичный результат",
    failure:"ошибка поставщика",
    suppressed:"запрос заблокирован",
    not_attempted:"запрос не выполнялся",
  })[state] || "статус неизвестен";
}

function commercialEvidenceNote(offer, evidence) {
  if (!evidence) return "Коммерческие условия требуют проверки.";
  if (evidence.state !== "COMPLETE") return "Предварительная цена: НДС и единица цены не подтверждены.";
  const vat = ({
    GROSS_INCLUDING_VAT:"цена с НДС",
    NET_EXCLUDING_VAT:"цена без НДС",
    UNKNOWN:"основание НДС требует проверки",
  })[evidence.vat_basis] || "основание НДС требует проверки";
  return `Коммерческие сведения проверены: ${vat}.`;
}

function renderOutcomeNativeSummary(result) {
  const outcomes = Array.isArray(result.provider_outcomes) ? result.provider_outcomes : [];
  const labels = outcomes.map((outcome) => `<li><b>${escapeHtml(sourcingProviderLabel({provider:outcome.provider_key}))}</b>: ${escapeHtml(providerOutcomeStateLabel(outcome.state))}${outcome.offers_returned_count ? ` · предложений: ${Number(outcome.offers_returned_count)}` : ""}</li>`).join("");
  const evidence = new Map((result.commercial_evidence || []).map((item) => [JSON.stringify([item.provider_key, item.offer_id]), item]));
  const matches = new Map((result.match_results || []).map((item) => [JSON.stringify([item.offer?.provider, item.offer?.offer_id]), item]));
  const offers = [];
  const seen = new Set();
  for (const offer of result.offers || []) {
    const ref = JSON.stringify([offer?.provider, offer?.offer_id]);
    if (!offer?.offer_id || seen.has(ref)) continue;
    seen.add(ref);
    const match = matches.get(ref);
    if (!match || match.decision === "REJECT") continue;
    offers.push({offer, match, evidence:evidence.get(ref)});
  }
  const safeWinnerRef = result.recommended_offer
    ? JSON.stringify([result.recommended_offer.provider, result.recommended_offer.offer_id])
    : "";
  const selected = offers.find((item) => JSON.stringify([item.offer.provider, item.offer.offer_id]) === safeWinnerRef);
  const candidates = offers.filter((item) => !selected || item !== selected).slice(0, 8);
  const offerCard = ({offer, match, evidence:proof}, recommended) => `<div class="outcome-native-candidate">${renderOfferCard({...match, offer}, !recommended, result.intent)}<p class="multi-provider-commercial-note">${escapeHtml(commercialEvidenceNote(offer, proof))}</p></div>`;
  return `<section class="outcome-native-summary"><h3>Результаты по поставщикам</h3><ul class="multi-provider-outcomes">${labels || "<li>Статус поставщика не получен.</li>"}</ul>${selected ? `<h3>Безопасно выбранное предложение</h3>${offerCard(selected, true)}` : ""}${candidates.length ? `<h3>${selected ? "Другие варианты" : "Предложения для проверки"}</h3><div class="offer-grid">${candidates.map((item) => offerCard(item, false)).join("")}</div>` : ""}${!selected && !candidates.length ? `<p class="sourcing-warning">Подтверждённого коммерческого предложения нет.</p>` : ""}</section>`;
}

function projectReason(item) {
  const route = item?.route;
  if (route?.final_source_kind === "historical_purchase") return "Найдено безопасное совпадение в истории закупок 1С";
  if (route?.final_source_kind === "history_review") return historyReviewPresentation(projectReviewCandidates(item), route).title;
  const match = projectMatch(item);
  if (!item.offers?.length) return "Точное предложение не найдено";
  if (match?.decision === "MATCH" || match?.decision === "LIKELY_MATCH") {
    const matched = match.matched_attributes || [];
    return matched.length ? `Совпали: ${matched.join(", ")}` : "Совпали обязательные характеристики";
  }
  if (match?.missing_attributes?.length) return `Не подтверждено: ${match.missing_attributes.join(", ")}`;
  if (match?.conflicting_attributes?.length) return `Конфликт: ${match.conflicting_attributes.join(", ")}`;
  const differences = match?.deterministic_evidence?.preferred_differences || [];
  if (projectDecision(item) === "ALTERNATIVE" && differences.length) return `Альтернатива; отличается: ${differences.join(", ")}`;
  if (projectDecision(item) === "ALTERNATIVE") return "Найдена другая модель или производитель";
  return "Предложение требует проверки";
}

function formatProjectTotals(value, totals, currency) {
  if (value !== null && value !== undefined && value !== "") return formatMoney(value, currency);
  const entries = Object.entries(totals || {});
  return entries.length
    ? entries.map(([code, amount]) => formatMoney(amount, code)).join(", ")
    : "Требует проверки";
}

function sourcingFilterMatches(decision, filterKey) {
  const filter = SOURCING_FILTERS.find((item) => item.key === filterKey);
  return !filter?.decisions || filter.decisions.includes(decision);
}

function renderSourcingFilters(activeFilter) {
  return `<div class="sourcing-filters" role="group" aria-label="Фильтр по статусу">${SOURCING_FILTERS.map((filter) => `<button type="button" class="sourcing-filter ${filter.key === activeFilter ? "active" : ""}" data-filter="${filter.key}" aria-pressed="${filter.key === activeFilter}">${escapeHtml(filter.label)}</button>`).join("")}</div>`;
}

function projectResultView(item) {
  const route = item?.route || null;
  const match = projectMatch(item);
  const offer = match?.offer || item.recommended_offer;
  const decision = match?.decision || projectDecision(item);
  const historical = route?.final_source_kind === "historical_purchase" || route?.final_source_kind === "history_review";
  const total = offer && !historical && ["MATCH", "LIKELY_MATCH", "ALTERNATIVE"].includes(decision)
    ? estimatedOfferTotal(offer, item.intent)
    : null;
  return {item, offer, decision, total, reason: projectReason(item), route, historical};
}

function projectReviewCandidates(item) {
  const historicalCandidateKey = (candidate) => {
    const offer = candidate?.offer || {};
    const provenance = candidate?.price_provenance || offer?.data_provenance || {};
    const provider = String(offer?.provider || "").trim();
    const source = String(provenance?.source || "").trim();
    if (provider !== "one_c_history" && source !== "one_c_history") return null;
    const historyItemId = String(provenance?.history_item_id || offer?.source_item_id || "").trim();
    const selectedEventId = String(provenance?.selected_event_id || "").trim();
    if (!historyItemId || !selectedEventId) return null;
    return JSON.stringify(["one_c_history", historyItemId, selectedEventId]);
  };
  if (item?.route?.final_source_kind === "history_review" && Array.isArray(item.offers)) {
    const offerMatches = new Map((item.match_results || []).map((match) => [match.offer?.offer_id, match]));
    const normalized = item.offers.filter((offer) => offer?.history_retrieval_classification === "NORMALIZED_NAME_UNIT");
    const exact = item.offers.filter((offer) => offer?.history_retrieval_classification
      && ["EXACT_ARTICLE", "EXACT_NAME_UNIT", "STRUCTURED"].includes(offer.history_retrieval_classification));
    const candidates = normalized.length ? normalized : exact.length ? exact : item.offers.filter((offer) => offer?.history_retrieval_classification === "FUZZY");
    if (candidates.length) {
      const projected = candidates.slice(0, 5).flatMap((offer, index) => {
        const match = offerMatches.get(offer.offer_id);
        if (match?.decision === "REJECT") return [];
        return [match || {offer, decision:"REVIEW", rank:index + 1}];
      });
      if (!normalized.length && !exact.length) {
        const seenOfferIds = new Set(projected.map((candidate) => String(candidate.offer?.offer_id || "")));
        for (const durable of item.historyDecisionCandidates || []) {
          const offer = durable?.offer;
          const offerId = String(offer?.offer_id || "");
          if (
            offer?.retrieval_classification !== "FUZZY"
            || !offerId
            || seenOfferIds.has(offerId)
          ) continue;
          seenOfferIds.add(offerId);
          projected.push({
            ...durable,
            offer: {
              ...offer,
              history_retrieval_classification:"FUZZY",
              data_provenance:durable.price_provenance || {},
            },
            decision:durable.match?.decision || "REVIEW",
            rank:durable.retrieval_rank,
          });
        }
      }
      for (const durable of item.historyDecisionCandidates || []) {
        const offer = durable?.offer;
        if (offer?.retrieval_classification !== "MANUAL_HISTORY_SEARCH" || !offer.offer_id) continue;
        if (projected.some((candidate) => candidate.offer?.history_retrieval_classification === "MANUAL_HISTORY_SEARCH"
          && candidate.manual_variant_id === durable.manual_variant_id)) continue;
        const durableKey = historicalCandidateKey(durable);
        if (durableKey && projected.some((candidate) => historicalCandidateKey(candidate) === durableKey)) continue;
        projected.push({
          ...durable,
          offer:{...offer, history_retrieval_classification:"MANUAL_HISTORY_SEARCH", data_provenance:durable.price_provenance || {}},
          decision:durable.match?.decision || "REVIEW",
        });
      }
      return projected;
    }
  }
  const candidates = [];
  const seenOfferReferences = new Set();
  const seenHistorical = new Set();
  const add = (candidate) => {
    if (!candidate || candidate.decision === "REJECT" || !candidate.offer) return;
    const offerId = String(candidate.offer.offer_id || "").trim();
    const provider = String(candidate.offer.provider || "").trim();
    const identity = JSON.stringify([provider, offerId]);
    if (offerId && seenOfferReferences.has(identity)) return;
    const historicalKey = historicalCandidateKey(candidate);
    if (historicalKey && seenHistorical.has(historicalKey)) return;
    if (offerId) seenOfferReferences.add(identity);
    if (historicalKey) seenHistorical.add(historicalKey);
    candidates.push(candidate);
  };
  add(item.review_candidate);
  (item.match_results || [])
    .slice()
    .sort((left, right) => Number(left.rank ?? Number.MAX_SAFE_INTEGER) - Number(right.rank ?? Number.MAX_SAFE_INTEGER))
    .forEach(add);
  for (const durable of item.historyDecisionCandidates || []) {
    const offer = durable?.offer;
    const offerId = String(offer?.offer_id || "");
    if (offer?.retrieval_classification !== "MANUAL_HISTORY_SEARCH" || !offerId) continue;
    if (candidates.some((candidate) => candidate.offer?.history_retrieval_classification === "MANUAL_HISTORY_SEARCH"
      && candidate.manual_variant_id === durable.manual_variant_id)) continue;
    const historicalKey = historicalCandidateKey(durable);
    if (historicalKey && seenHistorical.has(historicalKey)) continue;
    if (historicalKey) seenHistorical.add(historicalKey);
    candidates.push({
      ...durable,
      offer: {...offer, history_retrieval_classification:"MANUAL_HISTORY_SEARCH", data_provenance:durable.price_provenance || {}},
      decision:durable.match?.decision || "REVIEW",
    });
  }
  return candidates.slice(0, 5);
}

function historyReviewPresentation(candidates, route = null) {
  const normalized = candidates.filter((candidate) => candidate.offer?.history_retrieval_classification === "NORMALIZED_NAME_UNIT");
  const exactNameUnit = candidates.filter((candidate) => candidate.offer?.history_retrieval_classification === "EXACT_NAME_UNIT");
  const exact = candidates.filter((candidate) => ["EXACT_ARTICLE", "EXACT_NAME_UNIT", "STRUCTURED"].includes(candidate.offer?.history_retrieval_classification));
  const ambiguousRoute = ["ambiguous_exact_name_identity", "ambiguous_or_non_strict_evidence"].includes(route?.history_reason_code);
  if (normalized.length) {
    const ambiguous = normalized.length > 1 || route?.history_reason_code === "ambiguous_normalized_name_identity";
    return {
      kind: ambiguous ? "ambiguous_normalized_name_unit" : "normalized_name_unit",
      title: ambiguous ? "Несколько совпадений после нормализации — требуется выбор" : "Совпадает после нормализации названия и единицы",
      explanation: ambiguous
        ? "Несколько записей имеют совместимые нормализованные названия и единицы. Проверьте характеристики и выберите нужную запись."
        : "Формулировка отличается, но нормализованное название и единица измерения совпадают. Проверьте запись перед подтверждением.",
    };
  }
  if (exactNameUnit.length) {
    const ambiguous = exactNameUnit.length > 1 || ambiguousRoute;
    const withoutPrice = exactNameUnit.some((candidate) => candidate.offer?.price === null || candidate.offer?.price === undefined);
    return {
      kind: ambiguous ? "ambiguous_exact" : "exact_name_unit",
      title: ambiguous ? "Несколько точных вариантов — требуется выбор" : "Найдено точное название и единица измерения в истории 1С",
      explanation: ambiguous
        ? "Несколько записей совпадают по исходному названию и единице; идентичность каждой записи требует проверки." + (withoutPrice ? " В части записей нет цены, пригодной для расчёта." : "")
        : "Автоматического подтверждения недостаточно: нужна дополнительная проверка идентичности товара." + (withoutPrice ? " Для этой исторической записи нет цены, пригодной для расчёта." : ""),
    };
  }
  if (exact.length) {
    const withoutPrice = exact.some((candidate) => candidate.offer?.price === null || candidate.offer?.price === undefined);
    return {
      kind: "exact_structured",
      title: exact.length > 1 || ambiguousRoute ? "Несколько точных вариантов — требуется выбор" : "Точное основание в истории 1С требует проверки",
      explanation: withoutPrice
        ? "Для этой исторической записи нет цены, пригодной для расчёта."
        : route?.history_reason_code === "ambiguous_or_non_strict_evidence"
          ? "Несколько записей соответствуют исходному артикулу либо данных недостаточно для безопасного подтверждения."
          : "Проверьте идентичность товара и детерминированные характеристики перед использованием исторической записи.",
    };
  }
  return {
    kind: "fuzzy",
    title: "Похожие позиции в истории 1С — требуется ручное сравнение",
    explanation: "Автоматически подтвердить совпадение нельзя. Сравните исходную позицию с записью истории.",
  };
}

function projectHasReviewCandidates(item) {
  return projectDecision(item) === "REVIEW" && projectReviewCandidates(item).length > 0;
}

function renderProjectPriceCell(offer, historical) {
  if (!historical) return formatMoney(offer?.price, offer?.currency);
  const provenance = offer?.data_provenance && typeof offer.data_provenance === "object" ? offer.data_provenance : {};
  const amount = offer?.price ?? provenance.effective_unit_price_gross;
  if (amount === null || amount === undefined || amount === "") {
    return `<span class="project-result-price-primary">Цена в истории не указана</span>`;
  }
  const currency = String(offer.currency || "").trim();
  const unit = offer.price_unit ? ` / ${escapeHtml(offer.price_unit)}` : "";
  const blocked = offer?.price === null || offer?.price === undefined || provenance.offer_price_suppressed === true;
  const note = blocked
    ? `<small class="project-result-secondary">${escapeHtml(historicalPriceBlockReason(provenance))}</small>`
    : currency ? "" : `<small class="project-result-secondary">Валюта в истории не указана</small>`;
  return `<span class="project-result-price-primary">${formatMoney(amount, currency)}${unit}</span>${note}`;
}

function renderProjectResultRow(view, itemIndex) {
  const {item, offer, decision, total, reason, route, historical} = view;
  const providerOutcomes = Array.isArray(item.provider_outcomes) ? item.provider_outcomes : [];
  const providerSummary = providerOutcomes.map((outcome) => {
    const label = sourcingProviderLabel({provider:outcome.provider_key});
    const stateLabel = ({success:"поиск завершён", empty:"без предложений", partial_success:"частичный результат", failure:"ошибка", suppressed:"не запущен", not_attempted:"не запущен"})[outcome.state] || "статус неизвестен";
    return `${label}: ${stateLabel}`;
  }).join(" · ");
  const alternative = item.review_candidate
    && item.recommended_offer
    && (item.recommended_offer.offer_id !== offer?.offer_id || item.recommended_offer.provider !== offer?.provider)
    ? `<small class="project-result-secondary">Альтернатива: ${offerTitleHtml(item.recommended_offer)}</small>`
    : "";
  const selectedEvidence = offer ? (item.commercial_evidence || []).find((proof) =>
    proof.provider_key === offer.provider && proof.offer_id === offer.offer_id
  ) : null;
  const commercialNote = selectedEvidence
    ? `<small class="project-result-secondary">${escapeHtml(commercialEvidenceNote(offer, selectedEvidence))}</small>`
    : "";
  const inspectCandidates = projectHasReviewCandidates(item)
    ? `<button type="button" class="button text project-review-candidates" data-project-source-row-id="${escapeHtml(item.intent?.source_row_id || "")}">Посмотреть варианты</button>`
    : "";
  const historicalReview = route?.final_source_kind === "history_review";
  const offerCell = !offer ? (item.offers?.length ? "Предложения требуют проверки" : "Нет предложения")
    : historicalReview ? `Вариант истории 1С для проверки: ${offerTitleHtml(offer)}`
    : offerTitleHtml(offer);
  const sourceCell = providerSummary
    ? `<span>${escapeHtml(providerSummary)}</span>`
    : route?.final_source_kind === "historical_purchase" || historicalReview
    ? `<span>История 1С${historicalReview ? " · требуется проверка" : ""}</span><small class="project-result-secondary">Дата закупки: ${escapeHtml(historicalOfferDate(offer, route))}</small><small class="project-result-secondary">Поставщик в истории: ${escapeHtml(historicalOfferCounterparty(offer))}</small><small class="project-result-secondary">Склад: ${escapeHtml(historicalOfferWarehouse(offer))}</small>`
    : offer ? `<span>${escapeHtml(sourcingProviderLabel(offer))}</span>${route?.fallback_called ? `<small class="project-result-secondary">После проверки истории 1С</small>` : ""}`
    : "—";
  const exportBadge = item.historyEffectiveDecision
    ? (item.historyEffectiveDecision.commercial_usable === false
      ? `<small class="history-export-badge history-status-blocked">Без цены для экспорта</small>`
      : `<small class="history-export-badge history-status-ready">Цена к экспорту</small>`)
    : "";
  const priceCell = `${offer ? renderProjectPriceCell(offer, historical) : "—"}${exportBadge}`;
  const totalCell = historical ? `<span>Не рассчитывается</span><small class="project-result-secondary">для истории</small>`
    : total === null ? (offer ? "Требует проверки" : "—") : formatMoney(total, offer.currency);
  return `<div class="project-result-row" role="row">
    <span class="project-result-position">${escapeHtml(item.intent.normalized_name || item.intent.source_text)}</span>
    <span class="project-result-quantity">${escapeHtml(item.intent.quantity || "—")}</span>
    <span class="project-result-offer">${offerCell}${commercialNote}${alternative}${providerSummary && inspectCandidates ? `<small class="project-result-secondary">${item.offers.length} предложений · ${escapeHtml(providerSummary)}</small>` : ""}${inspectCandidates}${renderSourcingRouteExplanation(route)}</span>
    <span class="project-result-price">${priceCell}</span>
    <span class="project-result-total">${totalCell}</span>
    <span class="project-result-status">${renderSourcingDecision(decision, reason)}</span>
    <span class="project-result-source">${sourceCell}</span>
  </div>`;
}

function renderProjectSourcingList(result) {
  const activeFilter = SOURCING_FILTERS.some((filter) => filter.key === state.sourcing.projectFilter)
    ? state.sourcing.projectFilter
    : "all";
  state.sourcing.projectFilter = activeFilter;
  const views = (result.results || []).map((item, itemIndex) => ({...projectResultView(item), itemIndex}));
  const visible = views.filter((view) => sourcingFilterMatches(view.decision, activeFilter));
  const header = ["Позиция", "Кол-во", "Предложение", "Цена", "Сумма", "Статус", "Поставщик"]
    .map((label) => `<span>${label}</span>`)
    .join("");
  const body = visible.length
    ? visible.map((view) => renderProjectResultRow(view, view.itemIndex)).join("")
    : `<div class="project-result-empty">В этой категории позиций нет.</div>`;
  return `${renderSourcingFilters(activeFilter)}<div class="sourcing-project-list" role="table"><div class="project-result-grid"><div class="project-result-header" role="row">${header}</div>${body}</div></div>`;
}

function renderProjectItemDetails(projectResult, item) {
  const content = $("#sourcing-content");
  setSourcingModalPhase("position_detail");
  const intent = item.intent || {};
  const sourceRowId = intent.source_row_id || "";
  const excelTenderProject = isExcelTenderProjectResult(projectResult);
  const hasNextReview = excelTenderProject && Boolean(nextActionableHistoryReviewItem(projectResult, sourceRowId, {includeManualSearch:true}));
  if (excelTenderProject) {
    const detail = state.sourcing.reviewDetailNavigation || (state.sourcing.reviewDetailNavigation = {sourceRowId:null, showCompletion:false, showEarlierActionableHint:false, requestPending:false});
    if (detail.sourceRowId !== sourceRowId) {
      detail.sourceRowId = sourceRowId;
      detail.showCompletion = false;
      detail.showEarlierActionableHint = false;
      if (state.sourcing.fuzzyConfirmation?.sourceRowId !== sourceRowId) state.sourcing.fuzzyConfirmation = null;
      if (state.sourcing.manualHistorySearch?.sourceRowId !== sourceRowId) state.sourcing.manualHistorySearch = null;
      if (state.sourcing.manualHistoryConfirmation?.sourceRowId !== sourceRowId) state.sourcing.manualHistoryConfirmation = null;
    }
  }
  const candidates = projectReviewCandidates(item);
  const route = item.route || null;
  const historical = route?.source_mode === "one_c_only" || route?.final_source_kind === "history_review" || route?.final_source_kind === "historical_purchase";
  const historyPresentation = historyReviewPresentation(candidates, route);
  const sourceLabel = intent.normalized_name || intent.source_text || "Позиция без исходного текста";
  $("#sourcing-subtitle").textContent = "Проверка позиции";
  const title = route?.source_mode === "one_c_only" && route?.final_source_kind === "history_review"
    ? historyPresentation.title
    : "Варианты для проверки";
  const evidenceByReference = new Map((item.commercial_evidence || []).map((proof) => [JSON.stringify([proof.provider_key, proof.offer_id]), proof]));
  content.innerHTML = `<button type="button" class="button text project-results-back">← К результатам подбора</button>
    <h3>Проверка позиции</h3>
    <p class="project-item-source">${escapeHtml(sourceLabel)}</p>
    ${renderProductUnderstanding(item.understanding)}
    ${renderSourcingRouteExplanation(route)}
    <h3>${escapeHtml(title)}</h3>
    ${route?.final_source_kind === "history_review" ? `<p class="history-review-explanation" role="status">${escapeHtml(historyPresentation.explanation)}</p>` : ""}
    ${excelTenderProject ? renderProjectReviewNavigation(projectResult, sourceRowId) : ""}
    <div class="offer-grid">${candidates.map((candidate) => {
      if (historical) {
        const action = renderHumanHistoryDecisionAction(item, candidate, {hasNext: hasNextReview});
        return `<div class="history-candidate-wrapper">${action || renderHistoricalOfferCard(candidate, {compact:true, route})}</div>`;
      }
      const reference = JSON.stringify([candidate.offer?.provider, candidate.offer?.offer_id]);
      const proof = evidenceByReference.get(reference);
      const note = proof ? `<p class="multi-provider-commercial-note">${escapeHtml(commercialEvidenceNote(candidate.offer, proof))}</p>` : "";
      return `<div class="outcome-native-candidate">${renderOfferCard(candidate, true, intent)}${note}</div>`;
    }).join("")}</div>
    ${manualHistorySearchAllowed(item) ? renderManualHistorySearch(item, {hasNext: hasNextReview}) : ""}`;
  for (const button of $$("#sourcing-content .project-results-back")) {
    button.addEventListener("click", () => {
      if (excelTenderProject && state.sourcing.reviewDetailNavigation?.requestPending) return;
      if (excelTenderProject) state.sourcing.reviewDetailNavigation.showCompletion = false;
      renderSourcingResult(projectResult);
    });
  }
  if (excelTenderProject) bindProjectReviewNavigation(projectResult, sourceRowId);
  bindHumanHistoryDecisionActions(projectResult, item);
}

function historyPriceCurrency(offer = null, provenance = null) {
  const source = provenance && typeof provenance === "object" ? provenance : (offer?.data_provenance || {});
  const code = String(offer?.currency || source?.currency_code || "").trim().toUpperCase();
  const status = String(source?.currency_status || "").trim();
  const basis = String(source?.currency_basis || "").trim();
  const confirmed = status === "confirmed" || ["source", "company_default"].includes(basis);
  if (!code) return {symbol: "", note: "валюта не указана"};
  if (code === "RUB") {
    if (confirmed || (!status && !basis)) {
      return {symbol: "₽", note: ""};
    }
    return {symbol: "", note: "валюта не подтверждена"};
  }
  const symbols = {USD: "$", EUR: "€", CNY: "¥", KZT: "₸", BYN: "Br"};
  return {symbol: symbols[code] || code, note: confirmed || (!status && !basis) ? "" : "валюта не подтверждена"};
}

function formatHistoryPrice(amount, unit, offer = null, provenance = null) {
  if (amount === null || amount === undefined || String(amount).trim() === "") return "Цена не указана";
  const value = Number(amount);
  if (!Number.isFinite(value)) return "Цена не указана";
  const formatted = new Intl.NumberFormat("ru-RU", {minimumFractionDigits:2, maximumFractionDigits:2}).format(value);
  const currency = historyPriceCurrency(offer, provenance);
  const amountText = currency.symbol ? `${formatted} ${currency.symbol}` : formatted;
  const unitText = unit ? ` / ${String(unit).trim()}` : "";
  return `${amountText}${unitText}${currency.note ? ` · ${currency.note}` : ""}`;
}

function formatHistoryDate(value) {
  const raw = String(value || "").trim();
  const match = raw.match(/^(\d{4})-(\d{2})-(\d{2})/);
  return match ? `${match[3]}.${match[2]}.${match[1]}` : raw;
}

function historyCurrencyDetail(offer = null, provenance = null) {
  const source = provenance && typeof provenance === "object" ? provenance : (offer?.data_provenance || {});
  const code = String(offer?.currency || source?.currency_code || "").trim().toUpperCase();
  const status = String(source?.currency_status || "").trim();
  const basis = String(source?.currency_basis || "").trim();
  if (!code) return "Валюта: не указана";
  if (code === "RUB" && (status === "confirmed" || ["source", "company_default"].includes(basis))) {
    return basis === "company_default" ? "Валюта: RUB · валюта организации" : "Валюта: RUB · источник";
  }
  return status === "confirmed" || basis ? `Валюта: ${code}` : `Валюта: ${code} · не подтверждена`;
}

function historySourceUnitOptions(priceUnit, currentUnit = "") {
  const current = String(currentUnit || "").trim();
  if (current) return [current];
  const price = String(priceUnit || "").trim();
  const family = priceUnitFamily(price);
  if (!family) return price ? [price] : [];
  return [...new Set([price, ...Object.keys(PRICE_UNIT_FAMILIES).filter((unit) => PRICE_UNIT_FAMILIES[unit] === family)].filter(Boolean))];
}

function renderHistorySourceUnitField(item, offer, {selectorClass = "history-source-unit", offerId = "", variantId = ""} = {}) {
  if (String(item.intent?.unit || "").trim()) return "";
  const options = historySourceUnitOptions(offer?.price_unit);
  if (!options.length) return "";
  const identity = `data-offer-id="${escapeHtml(offerId)}"${variantId ? ` data-variant-id="${escapeHtml(variantId)}"` : ""}`;
  return `<label class="history-source-unit-field"><span>Единица исходной позиции не указана. Подтвердите единицу, чтобы цена участвовала в расчёте:</span><select class="${selectorClass}" ${identity} data-price-unit="${escapeHtml(options[0] || "")}"><option value="">Выберите единицу</option>${options.map((unit) => `<option value="${escapeHtml(unit)}">${escapeHtml(unit)}</option>`).join("")}</select></label>`;
}

function historyDifferenceItems(item, offer, matchDecision = "") {
  const norm = (raw) => String(raw || "").trim().toLowerCase();
  const differences = [];
  if (offer?.article && item.intent?.article && norm(offer.article) !== norm(item.intent.article)) differences.push("артикул");
  if (offer?.manufacturer && item.intent?.manufacturer && norm(offer.manufacturer) !== norm(item.intent.manufacturer)) differences.push("производитель");
  const characteristic = offer?.history_characteristic || offer?.attributes?.characteristic || "";
  if (characteristic && item.intent?.model && norm(characteristic) !== norm(item.intent.model)) differences.push("характеристика/модель");
  if (matchDecision === "REJECT") differences.push("автоматическая оценка считает запись неподходящей");
  else if (matchDecision === "REVIEW" || matchDecision === "ALTERNATIVE") differences.push(`автоматическая оценка: ${matchDecision === "REVIEW" ? "требуется проверка" : "альтернатива"}`);
  return differences;
}

function historyStatusBadge(kind, label) {
  const className = kind === "ready" ? "history-status-ready" : kind === "blocked" ? "history-status-blocked" : "history-status-review";
  return `<span class="history-status-badge ${className}">${escapeHtml(label)}</span>`;
}

function renderManualHistorySearch(item, options = {}) {
  const hasNext = options.hasNext !== false;
  const sourceRowId = item.intent?.source_row_id || "";
  let search = state.sourcing.manualHistorySearch;
  if (!search || search.sourceRowId !== sourceRowId) {
    search = {
      sourceRowId, open:false,
      query:String(item.intent?.normalized_name || item.intent?.source_text || "").slice(0, 200),
      results:null, busy:false, error:"",
    };
    state.sourcing.manualHistorySearch = search;
  }
  const escape = escapeHtml;
  const compare = state.sourcing.manualHistoryConfirmation;
  const results = Array.isArray(search.results) ? search.results : [];
  const resultCards = search.results === null ? "" : results.length === 0
    ? `<p class="manual-history-empty" role="status">В истории 1С ничего не найдено по этому запросу. Попробуйте изменить формулировку.</p>`
    : `<div class="manual-history-results">${results.map((result) => {
      const selected = compare?.sourceRowId === sourceRowId
        && compare.historyItemId === result.history_item_id
        && compare.variantId === result.variant_id;
      const priceAmount = result.price ?? result.effective_price;
      const priceText = formatHistoryPrice(priceAmount, result.price_unit, {currency: result.currency}, {
        currency_code: result.currency_code || result.currency,
        currency_status: result.currency_status,
        currency_basis: result.currency_basis,
        currency_default_applied: result.currency_default_applied,
      });
      const counterparty = result.counterparty
        ? `${result.counterparty}${result.counterparty_truncated === true ? "… (значение сокращено)" : ""}`
        : "";
      const warehouse = result.warehouse
        ? `Склад: ${result.warehouse}${result.warehouse_truncated === true ? "… (значение сокращено)" : ""}`
        : "";
      const meta = [formatHistoryDate(result.purchase_date), counterparty, warehouse].filter(Boolean);
      const matchLabel = result.match_decision ? `Оценка: ${result.match_decision}` : "";
      const diffItems = historyDifferenceItems(item, {
        article: result.article,
        manufacturer: result.manufacturer,
        history_characteristic: result.characteristic,
        price_unit: result.price_unit,
      }, result.match_decision);
      const unitField = selected ? renderHistorySourceUnitField(item, {price_unit: result.price_unit}, {
        selectorClass: "history-source-unit manual-history-source-unit",
        offerId: `one_c_history:${result.history_item_id}`,
        variantId: result.variant_id,
      }) : "";
      const status = result.commercial_usable === false
        ? historyStatusBadge("blocked", "Цена недоступна для расчёта")
        : result.confirmable_for_manual_search === true
          ? historyStatusBadge("review", "Требуется проверка")
          : historyStatusBadge("blocked", "Недоступна");
      const comparison = `<div class="history-compare-compact">
        <section><h5>Исходная позиция</h5><b>${escape(item.intent?.normalized_name || item.intent?.source_text || "—")}</b><small>${escape([item.intent?.article, item.intent?.manufacturer, item.intent?.model, item.intent?.unit].filter(Boolean).join(" · ") || "Без дополнительных характеристик")}</small></section>
        <section><h5>История 1С</h5><b>${escape(result.title || "—")}</b><small>${escape([result.article, result.manufacturer, result.characteristic, result.price_unit].filter(Boolean).join(" · ") || "Без дополнительных характеристик")}</small></section>
      </div>`;
      const blocked = result.confirmable_for_manual_search !== true
        ? `<p class="history-confirmation-blocked" role="status">${escape(result.reason || "Запись показана для сравнения, но не может быть подтверждена.")}</p>`
        : selected ? `<section class="manual-history-comparison history-decision-card" aria-label="Сравнение позиции с историей 1С">
            <div class="history-decision-head"><span class="history-source-badge">История 1С</span>${status}</div>
            <h4>${escape(result.title || "Историческая позиция")}</h4>
            <div class="history-price-large">${escape(priceText)}</div>
            ${meta.length ? `<p class="history-meta-secondary">${escape(meta.join(" · "))}</p>` : ""}
            ${comparison}
            ${diffItems.length ? `<p class="history-differences" role="status">Существенные отличия: ${escape(diffItems.join(", "))}.</p>` : ""}
            ${unitField}
            ${result.commercial_usable === false ? `<p class="history-short-warning" role="status">Цена не будет использована: ${escape(manualHistoryCommercialReason(result.commercial_reason_code))}.</p>` : ""}
            <label class="manual-history-assertion-label"><input type="checkbox" class="manual-history-assertion" data-variant-id="${escape(result.variant_id)}"> Я ознакомился с выбранной позицией</label>
            <div class="history-confirmation-actions"><button type="button" class="button secondary manual-history-cancel">Отмена</button><button type="button" class="button secondary manual-history-confirm" data-row-id="${escape(sourceRowId)}" data-history-item-id="${escape(result.history_item_id)}" data-variant-id="${escape(result.variant_id)}" data-offer-id="one_c_history:${escape(result.history_item_id)}" disabled>Применить цену</button><button type="button" class="button primary manual-history-confirm-and-next" data-row-id="${escape(sourceRowId)}" data-history-item-id="${escape(result.history_item_id)}" data-variant-id="${escape(result.variant_id)}" data-offer-id="one_c_history:${escape(result.history_item_id)}" disabled>${hasNext ? "Применить и далее" : "Применить и завершить"}</button></div>
            <details class="history-tech-details"><summary>Подробнее о записи</summary><p>${escape([matchLabel, historyCurrencyDetail({currency: result.currency}, {currency_code: result.currency_code, currency_status: result.currency_status, currency_basis: result.currency_basis}), result.unit_compatible === false ? "единица несовместима" : "", result.commercial_reason_code ? manualHistoryCommercialReason(result.commercial_reason_code) : "", result.warehouse ? `Склад: ${result.warehouse}${result.warehouse_truncated === true ? "… (значение сокращено)" : ""}` : ""].filter(Boolean).join(" · ") || "Дополнительных сведений нет.")}</p></details>
          </section>`
        : `<button type="button" class="button secondary manual-history-compare" data-row-id="${escape(sourceRowId)}" data-history-item-id="${escape(result.history_item_id)}" data-variant-id="${escape(result.variant_id)}" data-offer-id="one_c_history:${escape(result.history_item_id)}">Сравнить и подтвердить</button>${result.commercial_usable === false ? `<p class="history-short-warning" role="status">Цена не будет использована: ${escape(manualHistoryCommercialReason(result.commercial_reason_code))}.</p>` : ""}`;
      return `<article class="manual-history-result-card history-result-compact"><div class="history-decision-head"><span class="history-fuzzy-badge">Найдено вручную в истории 1С</span>${status}</div><h4>${escape(result.title || "Историческая позиция")}</h4><div class="history-price-large">${escape(priceText)}</div>${meta.length ? `<p class="history-meta-secondary">${escape(meta.join(" · "))}</p>` : ""}<span class="manual-history-decision">${escape(matchLabel)}</span>${blocked}</article>`;
    }).join("")}</div>`;
  return `<section class="manual-history-search" aria-label="Ручной поиск в истории 1С">
    <p class="manual-history-search-prompt">Нужной записи нет?</p>
    <button type="button" class="button secondary manual-history-open">${search.open ? "Скрыть ручной поиск" : "Найти другую запись в истории 1С"}</button>
    ${search.open ? `<form class="manual-history-search-form"><label for="manual-history-query">Поиск по загруженной истории 1С</label><div class="manual-history-search-controls"><input id="manual-history-query" class="manual-history-query" type="search" minlength="2" maxlength="200" required value="${escape(search.query)}" ${search.busy ? "disabled" : ""}><button type="submit" class="button primary" ${search.busy ? "disabled" : ""}>${search.busy ? "Ищем…" : "Искать"}</button></div><small>Поиск выполняется только по загруженной истории 1С. Результаты не сохраняются до подтверждения.</small>${search.error ? `<p class="sourcing-warning" role="alert">${escape(search.error)}</p>` : ""}${resultCards}</form>` : ""}
  </section>`;
}

function bindSourcingFilters(result) {
  $("#sourcing-content").querySelectorAll(".sourcing-filter").forEach((button) => button.addEventListener("click", () => {
    state.sourcing.projectFilter = button.dataset.filter || "all";
    renderSourcingResult(result);
  }));
}

function bindProjectCandidateActions(result) {
  $("#sourcing-content").querySelectorAll(".project-review-candidates").forEach((button) => button.addEventListener("click", () => {
    const sourceRowId = button.dataset.projectSourceRowId;
    const item = result.results?.find((candidate) => candidate.intent?.source_row_id === sourceRowId);
    if (item) renderProjectItemDetails(result, item);
  }));
}

function isExcelTenderProjectResult(result) {
  return state.sourcing?.modalContext === "excel_tender"
    && Boolean(result?.run_id)
    && Array.isArray(result?.results);
}

function projectReviewSequence(result) {
  const sequence = [];
  for (const item of result?.results || []) {
    const route = item?.route || {};
    const decision = projectDecision(item);
    if (route.final_source_kind === "historical_purchase" || route.history_outcome === "SAFE_MATCH" || decision === "HISTORY_SAFE_MATCH") continue;
    const manualHistorySearch = route.source_mode === "one_c_only"
      && route.history_safe_basis == null
      && ["REVIEW", "NO_MATCH"].includes(route.history_outcome)
      && ["history_review", "none"].includes(route.final_source_kind);
    if (route.final_source_kind !== "history_review" && decision !== "REVIEW" && !manualHistorySearch) continue;
    const sourceRowId = item?.intent?.source_row_id;
    if (!sourceRowId) continue;
    sequence.push({sourceRowId, item});
  }
  return sequence;
}

function projectReviewPosition(result, sourceRowId) {
  return projectReviewSequence(result).findIndex((entry) => entry.sourceRowId === sourceRowId);
}

function nextProjectReviewItem(result, sourceRowId, direction) {
  const sequence = projectReviewSequence(result);
  const position = sequence.findIndex((entry) => entry.sourceRowId === sourceRowId);
  if (position < 0 || ![-1, 1].includes(direction)) return null;
  return sequence[position + direction]?.item || null;
}

function nextActionableHistoryReviewItem(result, sourceRowId, {includeManualSearch = false} = {}) {
  const sequence = projectReviewSequence(result);
  const currentPosition = sequence.findIndex((entry) => entry.sourceRowId === sourceRowId);
  const ordered = currentPosition < 0 ? sequence : sequence.slice(currentPosition + 1);
  return ordered.find(({item}) => !item.historyEffectiveDecision && (
    includeManualSearch && manualHistorySearchAllowed(item)
    || item.route?.final_source_kind === "history_review"
      && (item.historyDecisionCandidates || []).some((candidate) => candidate.confirmable || candidate.confirmable_for_explicit_fuzzy)
  ))?.item || null;
}

function hasActionableHistoryReviewItem(result, {includeManualSearch = false} = {}) {
  return projectReviewSequence(result).some(({item}) => !item.historyEffectiveDecision && (
    includeManualSearch && manualHistorySearchAllowed(item)
    || item.route?.final_source_kind === "history_review"
      && (item.historyDecisionCandidates || []).some((candidate) => candidate.confirmable || candidate.confirmable_for_explicit_fuzzy)
  ));
}

function manualHistorySearchAllowed(item) {
  const route = item?.route || {};
  return !item?.historyEffectiveDecision
    && route.source_mode === "one_c_only"
    && route.history_safe_basis == null
    && ["REVIEW", "NO_MATCH"].includes(route.history_outcome)
    && ["history_review", "none"].includes(route.final_source_kind);
}

function renderProjectReviewNavigation(result, sourceRowId) {
  const sequence = projectReviewSequence(result);
  const position = sequence.findIndex((entry) => entry.sourceRowId === sourceRowId);
  if (position < 0) return "";
  const detail = state.sourcing.reviewDetailNavigation;
  const busy = Boolean(detail?.requestPending && detail.sourceRowId === sourceRowId);
  const complete = Boolean(detail?.showCompletion && detail.sourceRowId === sourceRowId);
  const appliedPrices = (result.results || []).filter((entry) =>
    entry.historyEffectiveDecision && entry.historyEffectiveDecision.commercial_usable !== false).length;
  const withoutPrice = (result.results || []).filter((entry) =>
    !entry.historyEffectiveDecision || entry.historyEffectiveDecision.commercial_usable === false).length;
  const exportReady = appliedPrices > 0;
  const completion = complete
    ? `<div class="project-review-completion" role="status"><b>Проверка завершена.</b><span>Применено цен: ${appliedPrices}. Осталось без цены: ${withoutPrice}. Экспорт: ${exportReady ? "доступен" : "недоступен"}.</span></div><button type="button" class="button text project-results-back">← К результатам подбора</button>`
    : detail?.showEarlierActionableHint && detail.sourceRowId === sourceRowId
      ? `<div class="project-review-completion" role="status">Дальше доступных для подтверждения позиций нет. Используйте «Предыдущая», чтобы вернуться к оставшимся.</div>`
      : "";
  return `<nav class="project-review-navigation" aria-label="Навигация по позициям на проверке"><button type="button" class="button text project-review-previous"${position === 0 || busy ? " disabled" : ""}>← Предыдущая</button><span>Проверка позиции ${position + 1} из ${sequence.length}</span><button type="button" class="button text project-review-next"${position === sequence.length - 1 || busy ? " disabled" : ""}>Следующая →</button></nav>${completion}`;
}

function bindProjectReviewNavigation(result, sourceRowId) {
  const detail = state.sourcing.reviewDetailNavigation;
  if (!detail || detail.sourceRowId !== sourceRowId || detail.requestPending) return;
  for (const [selector, direction] of [[".project-review-previous", -1], [".project-review-next", 1]]) {
    for (const button of $$("#sourcing-content " + selector)) {
      button.addEventListener("click", () => {
        if (detail.requestPending || detail.sourceRowId !== sourceRowId || button.disabled) return;
        const target = nextProjectReviewItem(result, sourceRowId, direction);
        if (target) renderProjectItemDetails(result, target);
      });
    }
  }
}

function renderHistoryCardSummary(item, offer, candidate, {statusKind = "review", statusLabel = "Требуется проверка", commercialReason = null} = {}) {
  const characteristic = offer.history_characteristic || offer.attributes?.characteristic || "";
  const provenance = offer.data_provenance || candidate?.price_provenance || {};
  const priceAmount = offer.price ?? provenance.effective_unit_price_gross ?? null;
  const priceText = formatHistoryPrice(priceAmount, offer.price_unit, offer, provenance);
  const meta = [formatHistoryDate(provenance.purchase_date), provenance.counterparty].filter(Boolean);
  const differences = historyDifferenceItems(item, offer, candidate?.decision || candidate?.match?.decision || "");
  const conflicts = (candidate?.match?.conflicting_attributes || candidate?.conflicting_attributes || []);
  if (conflicts.length) differences.push(`отличаются признаки: ${conflicts.join(", ")}`);
  const financialWarning = commercialReason
    ? `<p class="history-short-warning" role="status">Цена не будет использована: ${escapeHtml(manualHistoryCommercialReason(commercialReason))}.</p>`
    : "";
  const comparison = `<div class="history-compare-compact">
    <section><h5>Исходная позиция</h5><b>${escapeHtml(item.intent?.normalized_name || item.intent?.source_text || "—")}</b><small>${escapeHtml([item.intent?.article, item.intent?.manufacturer, item.intent?.model, item.intent?.unit].filter(Boolean).join(" · ") || "Без дополнительных характеристик")}</small></section>
    <section><h5>История 1С</h5><b>${escapeHtml(offer.title || "—")}</b><small>${escapeHtml([offer.article, offer.manufacturer, characteristic, offer.price_unit].filter(Boolean).join(" · ") || "Без дополнительных характеристик")}</small></section>
  </div>`;
  return `<div class="history-decision-head"><span class="history-source-badge">История 1С</span>${historyStatusBadge(statusKind, statusLabel)}</div>
    <h4>${escapeHtml(offer.title || "Историческая позиция")}</h4>
    <div class="history-price-large">${escapeHtml(priceText)}</div>
    ${meta.length ? `<p class="history-meta-secondary">${escapeHtml(meta.join(" · "))}</p>` : ""}
    ${comparison}
    ${differences.length ? `<p class="history-differences" role="status">Существенные отличия: ${escapeHtml(differences.join(", "))}.</p>` : ""}
    ${financialWarning}`;
}

function renderDirectHistoryChoice(item, offer, candidate, {open = false, commercialReason = null, hasNext = true, note = "", statusKind = null, statusLabel = null, embedded = false} = {}) {
  if (offer.provider !== "one_c_history" || !offer.source_item_id) return "";
  const characteristic = offer.history_characteristic || offer.attributes?.characteristic || "";
  const unitField = renderHistorySourceUnitField(item, offer, {
    selectorClass: "history-source-unit history-direct-source-unit",
    offerId: offer.offer_id || "",
  });
  const summary = renderHistoryCardSummary(item, offer, candidate, {
    statusKind: statusKind || (commercialReason ? "blocked" : "review"),
    statusLabel: statusLabel || (commercialReason ? "Цена недоступна для расчёта" : "Требуется проверка"),
    commercialReason,
  });
  const actions = `${note}
      ${unitField}
      <label class="manual-history-assertion-label"><input type="checkbox" class="history-direct-assertion" data-offer-id="${escapeHtml(offer.offer_id || "")}"> Я ознакомился с выбранной позицией</label>
      <div class="history-confirmation-actions"><button type="button" class="button secondary history-direct-cancel">Отмена</button><button type="button" class="button secondary history-direct-select" data-row-id="${escapeHtml(item.intent?.source_row_id || "")}" data-offer-id="${escapeHtml(offer.offer_id || "")}" data-history-item-id="${escapeHtml(offer.source_item_id || "")}" data-title="${escapeHtml(offer.title || "")}" data-article="${escapeHtml(offer.article || "")}" data-manufacturer="${escapeHtml(offer.manufacturer || "")}" data-characteristic="${escapeHtml(characteristic)}" disabled>Применить цену</button><button type="button" class="button primary history-direct-select-and-next" data-row-id="${escapeHtml(item.intent?.source_row_id || "")}" data-offer-id="${escapeHtml(offer.offer_id || "")}" data-history-item-id="${escapeHtml(offer.source_item_id || "")}" data-title="${escapeHtml(offer.title || "")}" data-article="${escapeHtml(offer.article || "")}" data-manufacturer="${escapeHtml(offer.manufacturer || "")}" data-characteristic="${escapeHtml(characteristic)}" disabled>${hasNext ? "Применить и далее" : "Применить и завершить"}</button></div>
      <details class="history-tech-details"><summary>Подробнее о записи</summary><p>${escapeHtml([candidate?.decision ? `Оценка: ${candidate.decision}` : "", historyCurrencyDetail(offer, offer.data_provenance || candidate?.price_provenance), commercialReason ? manualHistoryCommercialReason(commercialReason) : "", offer.data_provenance?.warehouse ? `Склад: ${offer.data_provenance.warehouse}${offer.data_provenance.warehouse_truncated === true ? "… (значение сокращено)" : ""}` : ""].filter(Boolean).join(" · ") || "Дополнительных сведений нет.")}</p></details>`;
  if (embedded) {
    return `<details class="history-direct-choice-details"><summary>Применить как альтернативную историческую закупку</summary><section class="history-direct-choice history-direct-choice-embedded" aria-label="Альтернативное применение цены">${actions}</section></details>`;
  }
  const section = `<section class="history-direct-choice history-decision-card" aria-label="Выбор исторической записи">${summary}${actions}</section>`;
  if (open) return section;
  return `<details class="history-direct-choice-details"><summary>Применить как альтернативную историческую закупку</summary>${section}</details>`;
}

function renderHumanHistoryDecisionAction(item, candidate, options = {}) {
  const hasNext = options.hasNext !== false;
  const offer = candidate?.offer || {};
  const manualOffer = offer.history_retrieval_classification === "MANUAL_HISTORY_SEARCH";
  const stateForCandidate = (item.historyDecisionCandidates || []).find((entry) => entry.candidate_offer_id === offer.offer_id
    && (!manualOffer || entry.manual_variant_id === candidate.manual_variant_id));
  const fuzzy = offer.history_retrieval_classification === "FUZZY";
  if (!stateForCandidate) {
    return renderDirectHistoryChoice(item, offer, candidate, {open: true, hasNext});
  }
  const effective = item.historyEffectiveDecision;
  const sourceRowId = item.intent?.source_row_id || "";
  if (effective?.candidate_offer_id === offer.offer_id) {
    const chosenAmount = offer.price ?? candidate.price_provenance?.effective_unit_price_gross ?? null;
    const ready = effective.commercial_usable !== false;
    const status = ready
      ? historyStatusBadge("ready", "Цена готова к экспорту")
      : historyStatusBadge("blocked", "Цена недоступна для расчёта");
    const commercialNote = ready
      ? ""
      : `<p class="history-short-warning" role="status">Цена не используется: ${escapeHtml(manualHistoryCommercialReason(effective.commercial_reason_code))}.</p>`;
    return `<div class="history-human-confirmation history-applied-state" role="status"><div class="history-decision-head"><span class="history-source-badge">История 1С</span>${status}</div><b>${ready ? "Цена применена" : "Запись выбрана, цена недоступна"}</b><div class="history-price-large">${escapeHtml(formatHistoryPrice(chosenAmount, offer.price_unit, offer, candidate.price_provenance))}</div><p class="history-meta-secondary">${escapeHtml(formatHistoryDate(historicalOfferDate(candidate)))} · Склад: ${escapeHtml(historicalOfferWarehouse({...candidate, warehouse_evidence: effective.warehouse_evidence}))}</p>${commercialNote}<details class="history-tech-details"><summary>Подробнее о записи</summary><p>${escapeHtml(historyCurrencyDetail(offer, candidate.price_provenance))}</p></details><button type="button" class="button text history-revoke-confirmation" data-decision-id="${escapeHtml(effective.decision_id)}">Отменить подтверждение</button></div>`;
  }
  if (fuzzy) {
    if (!stateForCandidate.confirmable_for_explicit_fuzzy) {
      const blocked = `<p class="history-confirmation-blocked" role="status">${escapeHtml(stateForCandidate.reason_code === "HISTORY_CANDIDATE_SOURCE_CONFLICT" ? "Кандидат противоречит исходным данным и не может быть подтверждён как идентичный." : "Кандидат не прошёл проверку идентичности и не может быть подтверждён как идентичный.")}</p>`;
      const note = stateForCandidate.reason_code === "HISTORY_CANDIDATE_UNIT_CONFLICT" && stateForCandidate.reason_code_commercial ? "" : blocked;
      return renderDirectHistoryChoice(item, offer, candidate, {
        open: true,
        commercialReason: stateForCandidate.reason_code_commercial,
        hasNext,
        note,
        statusKind: stateForCandidate.reason_code_commercial ? "blocked" : "review",
        statusLabel: stateForCandidate.reason_code_commercial ? "Цена недоступна для расчёта" : "Можно применить как альтернативу",
      });
    }
    const summary = renderHistoryCardSummary(item, offer, candidate, {
      commercialReason: stateForCandidate.commercial_usable === false ? stateForCandidate.reason_code_commercial : null,
    });
    const pending = state.sourcing.fuzzyConfirmation;
    const selected = pending?.sourceRowId === sourceRowId && pending?.offerId === offer.offer_id;
    const identity = `data-row-id="${escapeHtml(sourceRowId)}" data-offer-id="${escapeHtml(offer.offer_id || "")}"`;
    if (!selected) {
      return `<section class="history-decision-card">${summary}<p class="history-meta-secondary">Название отличается; автоматическое совпадение не подтверждено.</p><button type="button" class="button secondary history-fuzzy-compare" ${identity}>Сравнить и подтвердить</button>${renderDirectHistoryChoice(item, offer, candidate, {commercialReason: stateForCandidate.reason_code_commercial, hasNext, embedded:true})}</section>`;
    }
    return `<section class="history-decision-card">${summary}<p class="history-meta-secondary">Название отличается; автоматическое совпадение не подтверждено.</p><p class="history-meta-secondary">Подтвердите применение цены после проверки характеристик.</p><label class="history-fuzzy-assertion-label"><input type="checkbox" class="history-fuzzy-assertion" data-offer-id="${escapeHtml(offer.offer_id || "")}"> Я ознакомился с выбранной позицией</label><div class="history-confirmation-actions"><button type="button" class="button secondary history-fuzzy-cancel" ${identity}>Отмена</button><button type="button" class="button secondary history-fuzzy-confirm" ${identity} disabled>Подтвердить совпадение</button><button type="button" class="button primary history-fuzzy-confirm-and-next" ${identity} disabled>Подтвердить и далее</button></div>${renderDirectHistoryChoice(item, offer, candidate, {commercialReason: stateForCandidate.reason_code_commercial, hasNext, embedded:true})}</section>`;
  }
  if (!stateForCandidate.confirmable) {
    const explanations = {
      HISTORY_CANDIDATE_SOURCE_CONFLICT: "Кандидат нельзя подтвердить как идентичный из-за противоречия с исходными данными.",
      HISTORY_CANDIDATE_UNIT_CONFLICT: "Единица измерения истории несовместима с исходной строкой.",
      HISTORY_CANDIDATE_PRICE_INVALID: "В записи нет проверенной положительной исторической цены.",
      HISTORY_CANDIDATE_CURRENCY_INVALID: "Валюта исторической цены не подтверждена как RUB.",
      HISTORY_CANDIDATE_DATE_INVALID: "Дата покупки отсутствует или не прошла проверку.",
    };
    const blocked = `<p class="history-confirmation-blocked" role="status">${escapeHtml(explanations[stateForCandidate.reason_code] || "Кандидат не прошёл проверку и не может быть подтверждён как идентичный.")}</p>`;
    const note = stateForCandidate.reason_code === "HISTORY_CANDIDATE_UNIT_CONFLICT" && stateForCandidate.reason_code_commercial ? "" : blocked;
    return renderDirectHistoryChoice(item, offer, candidate, {
      open: true,
      commercialReason: stateForCandidate.reason_code_commercial,
      hasNext,
      note,
      statusKind: stateForCandidate.reason_code_commercial ? "blocked" : "review",
      statusLabel: stateForCandidate.reason_code_commercial ? "Цена недоступна для расчёта" : "Можно применить как альтернативу",
    });
  }
  const summary = renderHistoryCardSummary(item, offer, candidate, {
    commercialReason: stateForCandidate.commercial_usable === false ? stateForCandidate.reason_code_commercial : null,
  });
  const identity = `data-row-id="${escapeHtml(sourceRowId)}" data-offer-id="${escapeHtml(offer.offer_id || "")}"`;
  return `<section class="history-decision-card">${summary}<p class="history-meta-secondary">Подтверждение удостоверяет идентичность позиции; дата и цена остаются историческими.</p><div class="history-confirmation-actions"><button type="button" class="button secondary history-confirm-candidate" ${identity}>Подтвердить эту запись</button><button type="button" class="button primary history-confirm-and-next" ${identity}>Подтвердить и далее</button></div>${renderDirectHistoryChoice(item, offer, candidate, {commercialReason: stateForCandidate.reason_code_commercial, hasNext, embedded:true})}</section>`;
}

function bindHumanHistoryDecisionActions(projectResult, item) {
  const sourceRowId = item.intent?.source_row_id || "";
  for (const button of $$("#sourcing-content .manual-history-open")) {
    button.addEventListener("click", () => {
      let search = state.sourcing.manualHistorySearch;
      if (!search || search.sourceRowId !== sourceRowId) {
        search = {sourceRowId, open:false, query:String(item.intent?.normalized_name || item.intent?.source_text || "").slice(0, 200), results:null, busy:false, error:""};
        state.sourcing.manualHistorySearch = search;
      }
      search.open = !search.open;
      renderProjectItemDetails(projectResult, item);
    });
  }
  const manualSearch = state.sourcing.manualHistorySearch;
  const manualForm = $("#sourcing-content .manual-history-search-form");
  const manualInput = $("#sourcing-content .manual-history-query");
  if (manualForm && manualSearch?.sourceRowId === sourceRowId) {
    manualInput?.addEventListener("input", () => {
      if (state.sourcing.manualHistorySearch === manualSearch) manualSearch.query = manualInput.value.slice(0, 200);
    });
    manualForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const query = String(manualInput?.value || "").trim();
      if (query.length < 2 || query.length > 200 || manualSearch.busy) return;
      const workspace = state.excelTender.workspace;
      const runId = projectResult.run_id;
      if (!workspace || !runId) return;
      manualSearch.query = query;
      manualSearch.busy = true;
      manualSearch.error = "";
      manualSearch.results = null;
      renderProjectItemDetails(projectResult, item);
      try {
        const response = await api(`/api/manual-tenders/${encodeURIComponent(workspace.tender_id)}/runs/${encodeURIComponent(runId)}/history-search`, {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({source_row_id:sourceRowId, query, limit:20}),
        });
        if (state.sourcing.manualHistorySearch !== manualSearch || state.sourcing.result !== projectResult) return;
        manualSearch.results = Array.isArray(response.results) ? response.results.slice(0, 20) : [];
        manualSearch.snapshotVersion = response.snapshot_version;
      } catch (error) {
        if (state.sourcing.manualHistorySearch !== manualSearch) return;
        manualSearch.error = error.message || "Не удалось выполнить поиск по истории 1С.";
        manualSearch.results = [];
      } finally {
        if (state.sourcing.manualHistorySearch === manualSearch) {
          manualSearch.busy = false;
          renderProjectItemDetails(projectResult, item);
        }
      }
    });
  }
  for (const button of $$("#sourcing-content .manual-history-compare")) {
    button.addEventListener("click", () => {
      if (button.disabled) return;
      state.sourcing.manualHistoryConfirmation = {
        sourceRowId:button.dataset.rowId,
        historyItemId:button.dataset.historyItemId,
        variantId:button.dataset.variantId,
      };
      renderProjectItemDetails(projectResult, item);
    });
  }
  for (const button of $$("#sourcing-content .manual-history-cancel")) {
    button.addEventListener("click", () => {
      state.sourcing.manualHistoryConfirmation = null;
      renderProjectItemDetails(projectResult, item);
    });
  }
  const updateManualHistoryActionState = (checkbox) => {
    const select = $$("#sourcing-content .manual-history-source-unit")
      .find((entry) => entry.dataset.variantId === checkbox.dataset.variantId);
    const ready = checkbox.checked && (!select || String(select.value || "").trim());
    for (const button of $$("#sourcing-content .manual-history-confirm, #sourcing-content .manual-history-confirm-and-next")) {
      if (button.dataset.variantId === checkbox.dataset.variantId) button.disabled = !ready;
    }
  };
  const updateDirectHistoryActionState = (checkbox) => {
    const select = $$("#sourcing-content .history-direct-source-unit")
      .find((entry) => entry.dataset.offerId === checkbox.dataset.offerId);
    const ready = checkbox.checked && (!select || String(select.value || "").trim());
    for (const button of $$("#sourcing-content .history-direct-select, #sourcing-content .history-direct-select-and-next")) {
      if (button.dataset.offerId === checkbox.dataset.offerId) button.disabled = !ready;
    }
  };
  for (const checkbox of $$("#sourcing-content .manual-history-assertion")) {
    checkbox.addEventListener("change", () => updateManualHistoryActionState(checkbox));
    updateManualHistoryActionState(checkbox);
  }
  for (const checkbox of $$("#sourcing-content .history-direct-assertion")) {
    checkbox.addEventListener("change", () => updateDirectHistoryActionState(checkbox));
    updateDirectHistoryActionState(checkbox);
  }
  for (const select of $$("#sourcing-content .history-source-unit")) {
    select.addEventListener("change", () => {
      const card = select.closest?.(".history-decision-card");
      if (card) {
        const compatible = select.value && priceUnitsCompatible(select.value, select.dataset.priceUnit);
        const warning = card.querySelector(".history-short-warning, .history-unit-note");
        if (warning) {
          warning.textContent = compatible
            ? "После применения цена будет проверена и поступит в расчёт."
            : "Цена не будет использована: укажите единицу измерения исходной позиции.";
          warning.className = compatible ? "history-unit-note" : "history-short-warning";
        }
        const status = card.querySelector(".history-status-badge");
        if (status && compatible) {
          status.className = "history-status-badge history-status-review";
          status.textContent = "Можно применить";
        }
      }
      if (select.dataset.variantId) {
        const checkbox = $$("#sourcing-content .manual-history-assertion")
          .find((entry) => entry.dataset.variantId === select.dataset.variantId);
        if (checkbox) updateManualHistoryActionState(checkbox);
      } else if (select.dataset.offerId) {
        const checkbox = $$("#sourcing-content .history-direct-assertion")
          .find((entry) => entry.dataset.offerId === select.dataset.offerId);
        if (checkbox) updateDirectHistoryActionState(checkbox);
      }
    });
  }
  for (const button of $$("#sourcing-content .history-direct-cancel")) {
    button.addEventListener("click", () => {
      const card = button.closest?.(".history-direct-choice");
      const checkbox = card?.querySelector?.(".history-direct-assertion");
      if (checkbox) checkbox.checked = false;
      const select = card?.querySelector?.(".history-source-unit");
      if (select) select.value = "";
      for (const action of card?.querySelectorAll?.(".history-direct-select, .history-direct-select-and-next") || []) {
        action.disabled = true;
      }
      const details = button.closest?.("details");
      if (details) details.open = false;
    });
  }
  for (const button of $$("#sourcing-content .history-fuzzy-compare")) {
    button.addEventListener("click", () => {
      if (button.disabled) return;
      state.sourcing.fuzzyConfirmation = {sourceRowId:button.dataset.rowId, offerId:button.dataset.offerId};
      renderProjectItemDetails(projectResult, item);
    });
  }
  for (const button of $$("#sourcing-content .history-fuzzy-cancel")) {
    button.addEventListener("click", () => {
      if (button.disabled || button.dataset.rowId !== sourceRowId) return;
      state.sourcing.fuzzyConfirmation = null;
      renderProjectItemDetails(projectResult, item);
    });
  }
  for (const checkbox of $$("#sourcing-content .history-fuzzy-assertion")) {
    checkbox.addEventListener("change", () => {
      for (const button of $$("#sourcing-content .history-fuzzy-confirm, #sourcing-content .history-fuzzy-confirm-and-next")) {
        if (button.dataset.offerId === checkbox.dataset.offerId) button.disabled = !checkbox.checked;
      }
    });
  }
  const buttons = [
    ...$$("#sourcing-content .history-confirm-candidate"),
    ...$$("#sourcing-content .history-confirm-and-next"),
    ...$$("#sourcing-content .history-fuzzy-confirm"),
    ...$$("#sourcing-content .history-fuzzy-confirm-and-next"),
    ...$$("#sourcing-content .manual-history-confirm"),
    ...$$("#sourcing-content .manual-history-confirm-and-next"),
    ...$$("#sourcing-content .history-direct-select"),
    ...$$("#sourcing-content .history-direct-select-and-next"),
    ...$$("#sourcing-content .history-revoke-confirmation"),
  ];
  for (const button of buttons) {
    button.addEventListener("click", async () => {
      const workspace = state.excelTender.workspace;
      const runId = projectResult.run_id;
      const sourceRowId = item.intent?.source_row_id || "";
      if (!workspace || !runId) return;
      if (button.disabled) return;
      const isRevoke = button.classList.contains("history-revoke-confirmation");
      const fuzzyConfirmation = button.classList.contains("history-fuzzy-confirm")
        || button.classList.contains("history-fuzzy-confirm-and-next");
      const manualConfirmation = button.classList.contains("manual-history-confirm")
        || button.classList.contains("manual-history-confirm-and-next");
      const directHistoryChoice = button.classList.contains("history-direct-select")
        || button.classList.contains("history-direct-select-and-next");
      const advanceAfterConfirm = button.classList.contains("history-confirm-and-next")
        || button.classList.contains("history-fuzzy-confirm-and-next")
        || button.classList.contains("manual-history-confirm-and-next")
        || button.classList.contains("history-direct-select-and-next");
      if (fuzzyConfirmation) {
        const assertion = $$("#sourcing-content .history-fuzzy-assertion")
          .find((checkbox) => checkbox.dataset.offerId === button.dataset.offerId);
        if (!assertion?.checked) return;
      }
      if (manualConfirmation) {
        const assertion = $$("#sourcing-content .manual-history-assertion")
          .find((checkbox) => checkbox.dataset.variantId === button.dataset.variantId);
        if (!assertion?.checked) return;
      }
      if (directHistoryChoice) {
        const assertion = $$("#sourcing-content .history-direct-assertion")
          .find((checkbox) => checkbox.dataset.offerId === button.dataset.offerId);
        if (!assertion?.checked) return;
      }
      const unitField = $$("#sourcing-content .history-source-unit").find((select) =>
        (manualConfirmation && select.dataset.variantId === button.dataset.variantId)
        || (directHistoryChoice && select.dataset.offerId === button.dataset.offerId));
      const sourceUnitOverride = unitField ? String(unitField.value || "").trim() : "";
      if (unitField && !sourceUnitOverride) return;
      const excelTenderProject = isExcelTenderProjectResult(projectResult);
      const detail = state.sourcing?.reviewDetailNavigation;
      if (excelTenderProject && (!detail || detail.sourceRowId !== sourceRowId || detail.requestPending)) return;
      if (excelTenderProject) {
        detail.requestPending = true;
        for (const pendingButton of $$("#sourcing-content .history-confirm-candidate, #sourcing-content .history-confirm-and-next, #sourcing-content .history-fuzzy-compare, #sourcing-content .history-fuzzy-cancel, #sourcing-content .history-fuzzy-confirm, #sourcing-content .history-fuzzy-confirm-and-next, #sourcing-content .manual-history-compare, #sourcing-content .manual-history-cancel, #sourcing-content .manual-history-confirm, #sourcing-content .manual-history-confirm-and-next, #sourcing-content .history-direct-select, #sourcing-content .history-direct-select-and-next, #sourcing-content .history-revoke-confirmation, #sourcing-content .project-review-previous, #sourcing-content .project-review-next, #sourcing-content .project-results-back")) {
          pendingButton.disabled = true;
        }
      }
      button.disabled = true;
      const base = `/api/manual-tenders/${encodeURIComponent(workspace.tender_id)}/runs/${encodeURIComponent(runId)}/history-decisions`;
      let shouldToast = false;
      let toastMessage = "";
      let renderedCurrent = false;
      try {
        const response = await api(isRevoke ? `${base}/${encodeURIComponent(button.dataset.decisionId)}/revoke` : base, {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify(isRevoke
            ? {decision:"REVOKE_HISTORY_CONFIRMATION", expected_revision:projectResult.historyDecisionRevision}
            : {
              decision:"CONFIRM_HISTORY_CANDIDATE", source_row_id:button.dataset.rowId,
              ...(manualConfirmation || directHistoryChoice ? {
                expected_revision:projectResult.historyDecisionRevision,
                confirmation_mode:"EXPLICIT_MANUAL_HISTORY_SEARCH",
                explicit_identity_assertion:true,
                manual_history_ref: directHistoryChoice ? {
                  history_item_id:button.dataset.historyItemId,
                  title:button.dataset.title,
                  article:button.dataset.article || "",
                  manufacturer:button.dataset.manufacturer || "",
                  characteristic:button.dataset.characteristic || "",
                } : {
                  history_item_id:button.dataset.historyItemId,
                  variant_id:button.dataset.variantId,
                },
                ...(sourceUnitOverride ? {source_unit_override:sourceUnitOverride} : {}),
              } : {
                candidate_offer_id:button.dataset.offerId, expected_revision:projectResult.historyDecisionRevision,
              }),
              ...(fuzzyConfirmation ? {confirmation_mode:"EXPLICIT_FUZZY_IDENTITY", explicit_identity_assertion:true} : {}),
            }),
        });
        applyTenderHistoryDecisionSnapshot(projectResult, response);
        const detailStillCurrent = !excelTenderProject || (
          state.sourcing?.result === projectResult
          && state.sourcing?.reviewDetailNavigation?.sourceRowId === sourceRowId
          && state.sourcing?.modalContext === "excel_tender"
          && $("#sourcing-modal")?.open !== false
        );
        if (!detailStillCurrent) return;
        if (excelTenderProject) detail.requestPending = false;
        if (fuzzyConfirmation) state.sourcing.fuzzyConfirmation = null;
        if (manualConfirmation) state.sourcing.manualHistoryConfirmation = null;
        if (isRevoke && excelTenderProject) {
          detail.showCompletion = false;
          detail.showEarlierActionableHint = false;
        }
        if (advanceAfterConfirm && !isRevoke && excelTenderProject
          && item.historyEffectiveDecision?.candidate_offer_id === button.dataset.offerId) {
          const next = nextActionableHistoryReviewItem(projectResult, sourceRowId, {includeManualSearch:manualConfirmation || directHistoryChoice});
          if (next) {
            detail.showCompletion = false;
            detail.showEarlierActionableHint = false;
            renderProjectItemDetails(projectResult, next);
            const content = $("#sourcing-content");
            if (content) content.scrollTop = 0;
          } else {
            const earlierActionableRemains = hasActionableHistoryReviewItem(projectResult, {includeManualSearch:manualConfirmation || directHistoryChoice});
            detail.showCompletion = !earlierActionableRemains;
            detail.showEarlierActionableHint = earlierActionableRemains;
            renderProjectItemDetails(projectResult, item);
          }
        } else {
          renderProjectItemDetails(projectResult, item);
        }
        renderedCurrent = true;
      } catch (error) {
        toastMessage = error.message || "Не удалось обновить подтверждение истории.";
        if (error.code === "TENDER_HISTORY_DECISIONS_STALE") {
          try {
            const snapshot = await api(base);
            applyTenderHistoryDecisionSnapshot(projectResult, snapshot);
            const detailStillCurrent = !excelTenderProject || (
              state.sourcing?.result === projectResult
              && state.sourcing?.reviewDetailNavigation?.sourceRowId === sourceRowId
              && state.sourcing?.modalContext === "excel_tender"
              && $("#sourcing-modal")?.open !== false
            );
            if (detailStillCurrent) {
              if (excelTenderProject) detail.requestPending = false;
              renderProjectItemDetails(projectResult, item);
              renderedCurrent = true;
            }
          } catch (_) {}
        }
        shouldToast = true;
        if (!renderedCurrent) {
          if (excelTenderProject && state.sourcing?.reviewDetailNavigation?.sourceRowId === sourceRowId) {
            detail.requestPending = false;
            renderProjectItemDetails(projectResult, item);
            renderedCurrent = true;
          } else if (!excelTenderProject) {
            button.disabled = false;
          }
        }
      } finally {
        if (excelTenderProject && state.sourcing?.reviewDetailNavigation?.sourceRowId === sourceRowId) {
          detail.requestPending = false;
          if (!renderedCurrent) {
            const currentItem = projectResult.results?.find((row) => row.intent?.source_row_id === sourceRowId);
            if (currentItem && state.sourcing?.result === projectResult && $("#sourcing-modal")?.open !== false) {
              renderProjectItemDetails(projectResult, currentItem);
            }
          }
        }
      }
      if (shouldToast) toast(toastMessage || "Не удалось обновить подтверждение истории.", "error");
    });
  }
}

function renderSourcingResult(result, row = null) {
  const content = $("#sourcing-content");
  if (state.sourcing.modalPhase !== "closed") setSourcingModalPhase("project_result");
  if (state.sourcing.result !== result) state.sourcing.reviewDetailNavigation = {sourceRowId:null, showCompletion:false, showEarlierActionableHint:false, requestPending:false};
  state.sourcing.result = result;
  state.sourcing.modeChangedAfterResult = state.sourcing.sourceMode !== sourcingResultMode(result);
  renderSourcingHistoryControls();
  if (result.positions_total !== undefined) {
    const resultMode = result.source_mode || "provider_only";
    const routed = resultMode !== "provider_only";
    const qwenUsed = (result.results || []).some((item) => item.ai_mode === "qwen");
    $("#sourcing-subtitle").textContent = qwenUsed ? "Интеллектуальный подбор завершён" : "Подбор по каталогу завершён";
    const confirmedTotal = result.confirmed_total ?? result.estimated_total;
    const confirmedTotals = result.confirmed_totals || result.estimated_totals || {};
    const alternativeTotal = result.alternative_total;
    const alternativeTotals = result.alternative_totals || {};
    const confirmedCurrency = result.confirmed_currency || result.currency || "";
    const alternativeCurrency = result.alternative_currency || "";
    const matchedUnpriced = sourcingCount(result.matched_unpriced_count);
    const alternativeUnpriced = sourcingCount(result.alternative_unpriced_count);
    const unitConfirmation = sourcingCount(result.unit_confirmation_count);
    const unresolved = Number(result.unresolved_count ?? ((result.positions_review || 0) + (result.positions_without_offers || 0)));
    const confirmedIncomplete = matchedUnpriced > 0 || unitConfirmation > 0 || unresolved > 0;
    const confirmedLabel = routed
      ? (confirmedIncomplete ? "Подтверждённая стоимость по поставщику с ценой" : "Подтверждённая стоимость по поставщику")
      : confirmedIncomplete ? "Подтверждённая стоимость по позициям с ценой" : "Подтверждённая стоимость";
    const historyMatched = sourcingCount(result.positions_history_matched);
    const providerMatched = sourcingCount(result.positions_provider_matched);
    const fallbackCalled = sourcingCount(result.positions_fallback_called);
    const historyReview = sourcingCount(result.positions_history_review);
    const humanConfirmed = sourcingCount(result.human_confirmed_count);
    const humanConfirmedCard = result.run_id
      ? `<div class="human-history-count"><small>Подтверждено пользователем</small><b>${humanConfirmed}</b></div>` : "";
    const routeCoverage = routed
      ? `<div class="sourcing-route-coverage"><div><small>Совпадения в истории 1С</small><b>${historyMatched}</b></div><div><small>Совпадения у поставщика</small><b>${providerMatched}</b></div><div><small>Запущен поиск у поставщика</small><b>${fallbackCalled}</b></div><div><small>История требует проверки</small><b>${historyReview}</b></div></div>`
      : "";
    const historyTotalsNote = routed && (historyMatched || historyReview)
      ? `<p class="sourcing-history-totals-note" role="note">Исторические цены 1С не включены в текущую стоимость поставщика.</p>`
      : "";
    const unpricedCard = matchedUnpriced || alternativeUnpriced
      ? `<div><small>Без цены</small><b>${escapeHtml(formatUnpricedSummary(matchedUnpriced, alternativeUnpriced))}</b></div>`
      : "";
    const unitConfirmationCard = unitConfirmation
      ? `<div><small>Проверить единицу цены</small><b>${unitConfirmation}</b></div>`
      : "";
    const runMeta = result.run_id ? `<div class="sourcing-run-meta"><span>Режим подбора: <b>${escapeHtml(sourcingModeLabel(resultMode))}</b></span><span>Поставщик: <b>${escapeHtml(result.provider_label || "Поставщик")}</b></span><span>Версия каталога: <b>${escapeHtml(result.catalog_version || "—")}</b></span><span>Запуск: <b>${escapeHtml(String(result.run_id).slice(0, 10))}</b></span><span>Время: <b>${escapeHtml(formatRecentTimestamp(result.run_completed_at || result.run_created_at))}</b></span></div>` : `<div class="sourcing-run-meta"><span>Режим подбора: <b>${escapeHtml(sourcingModeLabel(resultMode))}</b></span></div>`;
    content.innerHTML = `${runMeta}${renderSourcingNotices(result.notices)}${historyTotalsNote}<div class="sourcing-project-summary"><div><small>Позиции</small><b>${result.positions_processed}/${result.positions_total}</b></div><div><small>Автоматически подтверждены</small><b>${result.positions_matched}</b></div><div><small>Альтернативы</small><b>${result.positions_alternatives || 0}</b></div><div><small>Позиции на проверке</small><b>${result.positions_review}</b></div><div><small>Без предложений</small><b>${result.positions_without_offers}</b></div><div><small>${confirmedLabel}</small><b>${formatProjectTotals(confirmedTotal, confirmedTotals, confirmedCurrency)}</b></div><div><small>${routed ? "Стоимость альтернатив у поставщика" : "Стоимость альтернатив"}</small><b>${formatProjectTotals(alternativeTotal, alternativeTotals, alternativeCurrency)}</b></div>${unpricedCard}${unitConfirmationCard}<div><small>Требуют проверки</small><b>${unresolved}</b></div>${humanConfirmedCard}</div>${routeCoverage}${renderProjectSourcingList(result)}`;
    bindSourcingFilters(result);
    bindProjectCandidateActions(result);
    return;
  }
  if (Array.isArray(result.provider_outcomes) && result.provider_outcomes.length) {
    const intent = result.intent || {};
    const quantity = intent.quantity ? `${escapeHtml(intent.quantity)} ${escapeHtml(intent.unit || "")}` : "Количество требует проверки";
    $("#sourcing-subtitle").textContent = "Поиск по выбранным поставщикам завершён";
    content.innerHTML = `${renderSourcingNotices(result.notices)}${renderProductUnderstanding(result.understanding)}<div class="intent-summary"><div><small>Позиция</small><b>${escapeHtml(intent.normalized_name || intent.source_text || "Не определено")}</b></div><div><small>Количество</small><b>${quantity}</b></div></div>${renderOutcomeNativeSummary(result)}`;
    return;
  }
  const route = result.route || null;
  const intent = result.intent || {};
  const historyUsed = route?.final_source_kind === "historical_purchase";
  const historyReview = route?.final_source_kind === "history_review";
  const recommended = result.match_results?.find((item) => ["MATCH", "LIKELY_MATCH", "ALTERNATIVE"].includes(item.decision));
  const best = (recommended && ["MATCH", "LIKELY_MATCH"].includes(recommended.decision))
    ? recommended
    : result.review_candidate || recommended || (result.recommended_offer ? {offer:result.recommended_offer, decision:"MATCH"} : null);
  const alternatives = (result.match_results || []).filter((item) => item !== best && item.decision !== "REJECT").slice(0, 5);
  const quantity = intent.quantity ? `${escapeHtml(intent.quantity)} ${escapeHtml(intent.unit || "")}` : "Количество требует проверки";
  $("#sourcing-subtitle").textContent = result.ai_mode === "qwen" ? "Интеллектуальный подбор завершён" : "Подбор по каталогу завершён";
  const candidateList = historyReview ? projectReviewCandidates(result) : [];
  const historyPresentation = historyReviewPresentation(candidateList, route);
  const mainResult = historyUsed
    ? `<h3>Историческая цена закупки</h3>${renderHistoricalOfferCard(best || result.recommended_offer, {route})}`
    : historyReview
      ? `<h3>${escapeHtml(historyPresentation.title)}</h3><p class="history-review-explanation" role="status">${escapeHtml(historyPresentation.explanation)}</p>${candidateList.length ? `<div class="offer-grid">${candidateList.map((item) => renderHistoricalOfferCard(item, {compact:true, route})).join("")}</div>` : `<div class="sourcing-warning">Исторические варианты требуют проверки.</div>`}`
      : best ? `<h3>Рекомендуемое предложение</h3>${renderOfferCard(best, false, intent)}`
      : `<div class="sourcing-warning">${route?.final_source_kind === "none" && route?.fallback_status === "error"
        ? "Поиск у поставщика завершился ошибкой. Предложения не получены."
        : route?.source_mode === "one_c_only"
          ? (route.history_outcome === "UNAVAILABLE" ? "История закупок 1С недоступна." : "В истории 1С не найдено подходящих вариантов.")
          : result.offers?.length ? "Подтверждённого совпадения нет. Предложения требуют проверки."
          : route?.final_source_kind === "provider" ? "Поставщик не вернул предложений."
          : "Подтверждённого совпадения нет."}</div>`;
  const alternativeList = !historyUsed && !historyReview && alternatives.length
    ? `<h3>Альтернативы</h3><div class="offer-grid">${alternatives.map((item) => renderOfferCard(item, true, intent)).join("")}</div>`
    : "";
  content.innerHTML = `${renderSourcingNotices(result.notices)}${renderSourcingRouteExplanation(route)}${renderProductUnderstanding(result.understanding)}<div class="intent-summary"><div><small>Нормализованное наименование</small><b>${escapeHtml(intent.normalized_name || intent.source_text || "Не определено")}</b></div><div><small>Класс</small><b>${escapeHtml(intent.product_class || "Не определён")}</b></div><div><small>Количество</small><b>${quantity}</b></div><div class="intent-badges"><span class="technical-badge">${result.ai_mode === "qwen" ? "Qwen · AI Studio" : "Без AI · резервный режим"}</span>${Object.entries(intent.attributes || {}).map(([key, value]) => `<span class="technical-badge">${escapeHtml(key)}: ${escapeHtml(String(value))}</span>`).join("")}</div></div>${mainResult}${alternativeList}`;
}


function internetSearchUrl(row) {
  return `/api/documents/${encodeURIComponent(state.document.document_id)}/sourcing/internet/${encodeURIComponent(row.id)}`;
}

function renderInternetRun(payload, choose) {
  const {run, current} = payload;
  const content = $("#sourcing-content");
  if (!run) {
    content.innerHTML = '<p class="hint">Для этой позиции ещё нет сохранённого интернет-поиска.</p>';
    return;
  }
  const statuses = {
    queued: "Поиск в очереди",
    running: "Проверяем предложения",
    completed: "Поиск завершён",
    empty: "Проверяемых предложений не найдено",
    partial: "Поиск завершён частично. Полученные карточки сохранены.",
    failed: "Не удалось получить или проверить предложения",
    interrupted: "Поиск прерван. Полученные карточки сохранены.",
    expired: "Время ожидания в очереди истекло. Запустите поиск повторно.",
  };
  const labels = {
    name: "Изделие", sku: "Артикул", seller: "Продавец", price: "Цена",
    priceCurrency: "Валюта", unitText: "Единица цены", valueAddedTaxIncluded: "НДС включён", model: "Модель",
  };
  const canSelect = current && !["queued", "running"].includes(run.status);
  const cards = run.cards.map((card, index) => {
    const url = safeOfferUrl(card.url);
    const selected = run.selection?.card_version === card.card_version && run.selection?.card_id === card.card_id;
    const terms = card.terms || {};
    const price = card.card_version && card.price
      ? `${escapeHtml(card.price.amount)} ${escapeHtml(card.price.currency)} <small>/ ${escapeHtml(card.price.unit)}</small>`
      : terms.kind === "minimum" ? "Минимальная цена"
        : terms.kind === "conditional" ? "Цена с условиями" : "Цена не подтверждена";
    const vatLabels = {
      included: "НДС включён", excluded: "Цена без НДС",
      conflict: "Противоречивые сведения о НДС", unknown: "НДС не указан",
    };
    const commercialNotes = [vatLabels[terms.vat] || vatLabels.unknown];
    if (!terms.currency_verified) {
      commercialNotes.push(terms.currency ? `${terms.currency} — валюта не подтверждена` : "Валюта не указана");
    }
    if (!terms.unit_verified) {
      commercialNotes.push(terms.unit ? `${terms.unit} — единица не подтверждена` : "Единица цены не указана");
    }
    const match = card.match_details;
    const matchNotes = [match?.explanation];
    if (match?.observation_conflicts?.length) {
      matchNotes.push("Противоречивые сведения источника: " + match.observation_conflicts.join(", "));
    }
    if (match?.source_conflicts?.length) {
      matchNotes.push(`Противоречие в исходных требованиях: ${match.source_conflicts.join(", ")}`);
    }
    const attributes = Object.entries(card.attributes).map(([name, value]) =>
      `<span>${escapeHtml(name)}: ${escapeHtml(value)}</span>`).join("");
    const evidence = Object.entries(card.evidence).map(([key, proof]) =>
      `<li><b>${escapeHtml(labels[key] || key.replace(/^attribute:/, ""))}</b> — ${escapeHtml(proof.value)} <small>(${escapeHtml(proof.locator)})</small></li>`).join("");
    return `<article class="offer-card">
      <div class="offer-card-heading">${renderSourcingDecision(card.match)}<b>${escapeHtml(card.title)}</b></div>
      <div class="offer-price">${price}</div>
      <div class="offer-meta"><span>${escapeHtml(card.seller || "Продавец не указан")}</span>
      ${card.article ? `<span>Артикул: ${escapeHtml(card.article)}</span>` : ""}<span>${escapeHtml(new Date(card.retrieved_at).toLocaleString("ru-RU"))}</span></div>
      ${attributes ? `<div class="offer-meta">${attributes}</div>` : ""}
      <p class="offer-explanation">${escapeHtml(commercialNotes.join(" · "))}</p>
      ${matchNotes.filter(Boolean).length ? `<p class="offer-explanation">${escapeHtml(matchNotes.filter(Boolean).join(" · "))}</p>` : ""}
      <details class="offer-explanation"><summary>Доказательства</summary><ul>${evidence}</ul></details>
      ${url ? `<a class="button text" target="_blank" rel="noopener noreferrer" href="${escapeHtml(url)}">Открыть источник ↗</a>` : ""}
      ${canSelect && card.card_version || selected ? `<button type="button" class="button secondary" data-internet-card="${index}" ${selected ? "disabled" : ""}>${selected ? "Предложение сохранено" : "Сохранить предложение"}</button>` : ""}
    </article>`;
  }).join("");
  content.innerHTML = `<p class="mode-status" role="status">${escapeHtml(statuses[run.status] || "Статус неизвестен")}</p>
    ${current ? "" : '<p class="sourcing-warning">Позиция изменилась. Для нового выбора повторите поиск.</p>'}
    ${cards}`;
  if (!canSelect) return;
  const buttons = [...content.querySelectorAll("[data-internet-card]:not(:disabled)")];
  for (const button of buttons) {
    button.addEventListener("click", async () => {
      if (button.disabled) return;
      buttons.forEach((item) => { item.disabled = true; });
      const saved = await choose(run.cards[Number(button.dataset.internetCard)]);
      if (!saved) buttons.forEach((item) => { item.disabled = false; });
    });
  }
}

async function openInternetSourcing(start) {
  const sourcing = state.sourcing;
  const pending = sourcing.pendingSourcing;
  const panel = $("#internet-sourcing-actions");
  if (!panel || panel.hidden || pending?.kind !== "row" || !state.document?.document_id) return;
  if (state.dirty) {
    toast("Сохраните правки позиции перед интернет-поиском.", "warning");
    return;
  }
  const url = internetSearchUrl(pending.row);
  const generation = ++sourcing.requestGeneration;
  const isCurrent = () => state.sourcing === sourcing && sourcing.requestGeneration === generation;
  setSourcingModalPhase("running", "internet");
  renderSharedProviderSelectionPanel();
  $("#sourcing-subtitle").textContent = "Интернет";
  $("#sourcing-content").innerHTML = '<p class="mode-status" role="status">Открываем интернет-поиск…</p>';
  let payload;
  try {
    let path = url;
    if (start) {
      const queued = await api(url, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({expected_revision: Number(state.result?.revision || 0)}),
      });
      if (!isCurrent()) return;
      path = `${url}/${encodeURIComponent(queued.run_id)}`;
    }
    const show = (payload) => renderInternetRun(payload, async (card) => {
      if (!isCurrent()) return false;
      if (state.dirty) {
        toast("Сохраните правки позиции перед выбором предложения.", "warning");
        return false;
      }
      try {
        const updated = await api(`${url}/${encodeURIComponent(payload.run.run_id)}/selection`, {
          method: "PUT", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({card_id: card.card_id, variant_id: card.variant_id, card_version: card.card_version}),
        });
        if (isCurrent()) show(updated);
        return true;
      } catch (error) {
        if (isCurrent()) toast(error.message, "error");
        return false;
      }
    });
    do {
      payload = await api(path);
      if (!isCurrent()) return;
      show(payload);
      if (!["queued", "running"].includes(payload.run?.status)) break;
      path = `${url}/${encodeURIComponent(payload.run.run_id)}`;
      await new Promise((resolve) => setTimeout(resolve, 350));
    } while (isCurrent());
    if (!isCurrent()) return;
    setSourcingModalPhase("position_detail", "internet");
  } catch (error) {
    if (!isCurrent()) return;
    setSourcingModalPhase("failed", "shared");
    renderSharedProviderSelectionPanel();
    const warning = $("#sourcing-content");
    const message = `<p class="sourcing-warning" role="status">${escapeHtml(error.message)}</p>`;
    if (payload?.run?.cards.length) warning.insertAdjacentHTML("afterbegin", message);
    else warning.innerHTML = message;
  }
}


async function openSourcingForRow(row) {
  const sourcing = state.sourcing;
  invalidateSourcingOperation(sourcing);
  sourcing.row = row;
  sourcing.pendingSourcing = {kind:"row", row};
  sourcing.result = null;
  sourcing.modeChangedAfterResult = false;
  renderSourcingHistoryControls();
  setSourcingModalPhase("before_run", "shared");
  $("#sourcing-subtitle").textContent = "Выберите поставщиков и запустите подбор";
  $("#sourcing-content").innerHTML = `<div class="intent-summary"><div><small>Позиция</small><b>${escapeHtml(row.name || row.source_text || row.article || "Без названия")}</b></div><div><small>Количество</small><b>${escapeHtml(String(row.quantity || "—"))} ${escapeHtml(row.unit || "")}</b></div></div><p class="hint">Поставщики не вызываются, пока вы не нажмёте «Запустить подбор».</p>`;
  openSourcingModal();
  renderSharedProviderSelectionPanel();
}

async function executeSourcingForRow(row, providers = null) {
  const sourcing = state.sourcing;
  setSourcingModalPhase("running", "shared");
  const generation = ++sourcing.requestGeneration;
  const sourceMode = sourcing.sourceMode;
  const loading = sourcingModeLoadingCopy(sourceMode);
  $("#sourcing-subtitle").textContent = loading.title;
  $("#sourcing-content").innerHTML = `<div class="sourcing-loading"><span class="spinner"></span><b>${escapeHtml(loading.title)}</b><small>${escapeHtml(loading.detail)}</small></div>`;
  try {
    const payload = {row, limit:20, source_mode:sourceMode};
    if (providers?.length) payload.providers = providers;
    const result = await api("/api/sourcing/search", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)});
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation) return;
    sourcing.pendingSourcing = null;
    sourcing.result = result;
    $("#sourcing-subtitle").textContent = result.ai_mode === "qwen" ? "Интеллектуальный подбор завершён" : "Подбор по каталогу завершён";
    renderSourcingResult(result, row);
  } catch (error) {
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation) return;
    $("#sourcing-subtitle").textContent = "Поиск не выполнен";
    setSourcingModalPhase("failed", "shared");
    $("#sourcing-content").innerHTML = `<div class="sourcing-warning">${escapeHtml(error.message)}<br><small>Проверьте доступность выбранных источников и повторите запуск.</small></div>`;
  }
}

async function runProjectSourcing(rows, documentId = null, submitButton = null) {
  if (!rows.length) { toast("Нет выбранных позиций для подбора", "error"); return; }
  const sourcing = state.sourcing;
  invalidateSourcingOperation(sourcing);
  sourcing.pendingSourcing = {kind:"project", rows, documentId, submitButton};
  sourcing.result = null;
  sourcing.modeChangedAfterResult = false;
  sourcing.projectFilter = "all";
  renderSourcingHistoryControls();
  setSourcingModalPhase("before_run", "shared");
  $("#sourcing-subtitle").textContent = "Выберите поставщиков и запустите подбор";
  $("#sourcing-content").innerHTML = `<p class="hint">Поставщики не вызываются, пока вы не нажмёте «Запустить подбор».</p><p class="hint">Выбрано позиций: ${rows.length}.</p>`;
  openSourcingModal();
  renderSharedProviderSelectionPanel();
}

async function executeProjectSourcing(rows, documentId = null, submitButton = null, providers = null) {
  const sourcing = state.sourcing;
  const generation = ++sourcing.requestGeneration;
  const submission = submitButton ? {
    generation,
    button: submitButton,
    previousLabel: submitButton.textContent,
    previousDisabled: submitButton.disabled,
  } : null;
  if (submitButton) {
    sourcing.activeSubmission = submission;
    submitButton.disabled = true;
    submitButton.textContent = "Запускаем подбор…";
  }
  setSourcingModalPhase("running", "shared");
  const sourceMode = sourcing.sourceMode;
  const loading = sourcingModeLoadingCopy(sourceMode);
  $("#sourcing-subtitle").textContent = loading.title;
  $("#sourcing-content").innerHTML = `<div class="sourcing-loading"><span class="spinner"></span><b>${escapeHtml(loading.title)}</b><small>${escapeHtml(loading.detail)}</small></div>`;
  openSourcingModal();
  try {
    const url = documentId ? `/api/documents/${documentId}/sourcing/search-all` : "/api/sourcing/search-all";
    const payload = {rows, limit:20, source_mode:sourceMode};
    if (providers?.length) payload.providers = providers;
    const job = await api(url, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)});
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation) return;
    await pollSourcingJob(
      job.id,
      rows.length,
      () => state.sourcing === sourcing && sourcing.requestGeneration === generation,
      (status) => {
        if (!submitButton) return;
        submitButton.textContent = status === "queued" ? "В очереди…" : "Подбираем…";
      },
    );
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation) return;
    sourcing.pendingSourcing = null;
  } catch (error) {
    if (state.sourcing !== sourcing || sourcing.requestGeneration !== generation) return;
    $("#sourcing-subtitle").textContent = "Подбор не выполнен";
    if ($("#sourcing-modal").open) setSourcingModalPhase("failed", "shared");
    $("#sourcing-content").innerHTML = `<div class="sourcing-warning">${escapeHtml(error.message)}</div>`;
  } finally {
    if (state.sourcing === sourcing && sourcing.requestGeneration === generation
        && sourcing.activeSubmission === submission) restoreSourcingSubmitButton(sourcing, submission);
  }
}

async function openProjectSourcing() {
  const rows = state.rows.filter((row) => row.selected && sourcingEligible(row));
  await runProjectSourcing(rows, state.document?.document_id || null, $("#project-sourcing-button"));
}

async function openManualProjectSourcing() {
  const selected = state.manual.rows.filter((row) => row.selected !== false);
  if (!selected.length) { toast("Нет выбранных позиций для подбора", "error"); return; }
  const invalid = selected.filter((row) => !manualRowValidation(row).valid);
  renderManualRows();
  if (invalid.length) {
    toast("Исправьте ошибки в выбранных позициях перед подбором", "error");
    const first = invalid[0];
    requestAnimationFrame(() => document.querySelector(`.manual-cell-input[data-manual-id="${CSS.escape(first.id)}"]`)?.focus());
    return;
  }
  await runProjectSourcing(manualRowsForSourcing(), null, $("#manual-project-sourcing-button"));
}

async function pollSourcingJob(jobId, expectedTotal, isCurrent = () => true, onStatus = () => {}) {
  let queuedPoll = 0;
  while (true) {
    if (!isCurrent()) return;
    const job = await getJobForPolling(jobId);
    if (!isCurrent()) return;
    const total = job.total || expectedTotal;
    const current = Math.min(Number(job.current || 0), total || Number(job.current || 0));
    $("#sourcing-subtitle").textContent = job.status === "queued" ? "Задание в очереди" : "Подбираем предложения";
    if (job.status === "running" || job.status === "queued") {
      if ($("#sourcing-modal").open) setSourcingModalPhase(job.status);
      const queued = job.status === "queued";
      const statusLabel = queued ? "В очереди" : "Выполняется";
      $("#sourcing-content").innerHTML = `<div class="sourcing-loading"><span class="spinner"></span><b>${statusLabel}</b><strong>${current} из ${total}</strong><small>${queued ? "Задание начнётся, когда освободится очередь." : "Product Understanding → поиск → deterministic matching"}</small></div>`;
      onStatus(job.status);
    }
    if (job.status === "completed") {
      $("#sourcing-subtitle").textContent = "Проектный подбор завершён";
      renderSourcingResult(job.result);
      return;
    }
    if (job.status === "failed") throw new Error(job.error || "Ошибка подбора");
    if (job.status === "expired") throw new Error(job.error || "Задание истекло в очереди. Запустите его повторно.");
    if (job.status === "queued") {
      queuedPoll += 1;
      await new Promise((resolve) => setTimeout(resolve, Math.min(2000 * (2 ** (queuedPoll - 1)), 8000)));
    } else {
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
}

function cellHtml(row, key) {
  if (key === "row_type") return `<td><select class="cell-select" data-id="${row.id}" data-key="row_type">${options(state.config.row_types,row.row_type)}</select></td>`;
  if (key === "status") return `<td><select class="cell-select" data-id="${row.id}" data-key="status">${options(state.config.statuses,row.status)}</select></td>`;
  if (key === "confidence") {
    if (row.confidence === null || row.confidence === undefined || row.confidence === "") {
      return `<td><div class="confidence"><span><i style="width:0%"></i></span>—</div></td>`;
    }
    const value = Number(row.confidence);
    return `<td><div class="confidence"><span><i style="width:${Math.max(0,Math.min(100,value))}%"></i></span>${value.toFixed(0)}%</div></td>`;
  }
  if (key === "page") return `<td><span class="status-pill">${escapeHtml(String(row.page ?? ""))}</span></td>`;
  const value = String(row[key] ?? "");
  if (key === "name" && row.row_type === "semantic_review") {
    const preview = String(row.semantic_review_preview || row.ocr_metadata?.semantic_review_preview || "").trim();
    const label = preview ? `Проверить: ${preview}` : "Проверить: строка не разрешена";
    const parent = continuationParent(row);
    const fragment = continuationFragment(row);
    const parentLabel = parent ? String(parent.name || parent.type_mark || parent.code || `строка ${sourceRowIndex(parent)}`) : "";
    const hasReviewEvidence = hasPhysicalRefs(row) && hasPhysicalRefs(parent);
    const action = parent && fragment && hasReviewEvidence ? `<div class="candidate-actions"><small>Кандидат родителя: ${escapeHtml(parentLabel)}</small><button type="button" class="continuation-accept" data-id="${row.id}">Привязать продолжение</button><button type="button" class="candidate-edit" data-id="${row.id}" data-key="${key}">Оставить на проверке</button></div>` : "";
    const evidenceNotice = hasPhysicalRefs(row) ? "" : '<small class="review-evidence-unavailable">Нет связанного OCR-доказательства · Повторно распознайте страницу</small>';
    return `<td><div class="semantic-review-preview">${escapeHtml(label)}${evidenceNotice}${action}</div><textarea rows="1" class="cell-input" data-id="${row.id}" data-key="${key}">${escapeHtml(value)}</textarea></td>`;
  }
  if (!CRITICAL_FIELDS.includes(key) || !isYandexCriticalRow(row)) {
    return `<td><textarea rows="1" class="cell-input" data-id="${row.id}" data-key="${key}">${escapeHtml(value)}</textarea></td>`;
  }
  const missing = missingCriticalFields(row).includes(key);
  const suspect = numericSuspectFields(row).includes(key);
  const candidate = row.value_candidates?.[key];
  const hasReviewEvidence = hasPhysicalRefs(row);
  const evidenceNotice = hasReviewEvidence ? "" : '<small class="review-evidence-unavailable">Нет связанного OCR-доказательства · Повторно распознайте страницу</small>';
  let annotation = "";
  const humanConfirmed = humanValueConfirmationMatches(row, key);
  const humanAbsent = humanAbsenceConfirmationMatches(row, key);
  const humanRejected = (row.human_rejected_candidates || []).some((item) => item.field === key && String(item.candidate_value) === String(candidate?.value_candidate));
  if (humanConfirmed) {
    annotation = `<small class="human-verified">Проверено пользователем ✓</small>`;
  } else if (humanAbsent) {
    annotation = `<small class="human-verified">Отсутствие подтверждено ✓</small>`;
  } else if (humanRejected) {
    annotation = `<small class="critical-warning">Кандидат отклонён пользователем · оставлено на проверке</small>`;
  } else if (candidate?.auto_trusted) {
    annotation = `<small class="human-verified">Проверено локальной ячейкой ✓</small>`;
  } else if (missing) {
    const candidateAction = candidate?.value_candidate
      ? `<div class="secondary-candidate">Кандидат Yandex: <b>${escapeHtml(String(candidate.value_candidate))}</b>${hasReviewEvidence ? `<div class="candidate-actions"><button type="button" class="candidate-accept" data-id="${row.id}" data-key="${key}">Принять</button><button type="button" class="candidate-reject" data-id="${row.id}" data-key="${key}">Отклонить</button></div>` : ""}</div>`
      : "";
    annotation = `<small class="critical-warning">⚠ ${CRITICAL_LABELS[key]} не распознано</small>${evidenceNotice}<div class="candidate-actions">${hasReviewEvidence ? `<button type="button" class="field-confirm-absent" data-id="${row.id}" data-key="${key}">В исходнике отсутствует</button>` : ""}<button type="button" class="candidate-edit" data-id="${row.id}" data-key="${key}">Ввести</button></div>${candidateAction}`;
  } else if (candidate?.value_candidate) {
    annotation = `<div class="secondary-candidate">Проверить · Yandex повторно распознал: <b>${escapeHtml(String(candidate.value_candidate))}</b>
      ${hasReviewEvidence ? `<div class="candidate-actions"><button type="button" class="candidate-accept" data-id="${row.id}" data-key="${key}">Принять</button><button type="button" class="candidate-reject" data-id="${row.id}" data-key="${key}">Отклонить</button><button type="button" class="candidate-edit" data-id="${row.id}" data-key="${key}">Изменить</button></div>` : `<div class="candidate-actions"><button type="button" class="candidate-edit" data-id="${row.id}" data-key="${key}">Изменить</button></div>${evidenceNotice}`}</div>`;
  } else if (suspect) {
    const confirmLabel = value.length <= 16 ? `Подтвердить ${escapeHtml(value)}` : "Подтвердить";
    annotation = `<small class="critical-warning">⚠ Подозрительное числовое значение</small>${evidenceNotice}<div class="candidate-actions">${hasReviewEvidence ? `<button type="button" class="field-confirm-value" data-id="${row.id}" data-key="${key}">${confirmLabel}</button>` : ""}<button type="button" class="candidate-edit" data-id="${row.id}" data-key="${key}">Изменить</button></div>`;
  }
  return `<td><div class="critical-cell"><textarea rows="1" class="cell-input" data-id="${row.id}" data-key="${key}">${escapeHtml(value)}</textarea>${annotation}</div></td>`;
}

function options(map, selected) {
  return Object.entries(map).map(([value,label]) => `<option value="${value}" ${value===selected?"selected":""}>${escapeHtml(label)}</option>`).join("");
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({"&":"&amp;",">":"&gt;","<":"&lt;","'":"&#39;",'"':"&quot;"}[char]));
}

function autoHeight(element) {
  element.style.height = "auto";
  element.style.height = `${Math.max(37, element.scrollHeight)}px`;
}

function fitTextareas(elements) {
  const textareas = [...elements];
  textareas.forEach((element) => { element.style.height = "auto"; });
  const heights = textareas.map((element) => Math.max(37, element.scrollHeight));
  textareas.forEach((element, index) => { element.style.height = `${heights[index]}px`; });
}

function rowRefsIndexKey(page, refs) {
  return `${String(page ?? "")}|${JSON.stringify(refs || [])}`;
}

function rebuildResultIndexes() {
  const indexes = {byId: new Map(), byPage: new Map(), byPageRefs: new Map()};
  for (const row of state.rows) {
    const id = String(row.id);
    indexes.byId.set(id, row);
    const page = String(row.page ?? "");
    const pageRows = indexes.byPage.get(page) || [];
    pageRows.push(id);
    indexes.byPage.set(page, pageRows);
    const key = rowRefsIndexKey(row.page, physicalRefs(row));
    const matchingRefs = indexes.byPageRefs.get(key) || [];
    matchingRefs.push(id);
    indexes.byPageRefs.set(key, matchingRefs);
  }
  state.rowIndexes = indexes;
  state.renderedRowById = new Map();
}

function updateIndexBucket(index, key, id, add) {
  const values = index.get(key) || [];
  const filtered = values.filter((value) => value !== id);
  if (add) filtered.push(id);
  if (filtered.length) index.set(key, filtered);
  else index.delete(key);
}

function replaceResultIndex(previous, next) {
  const id = String(next.id);
  const previousPage = String(previous.page ?? "");
  const nextPage = String(next.page ?? "");
  const previousRefs = rowRefsIndexKey(previous.page, physicalRefs(previous));
  const nextRefs = rowRefsIndexKey(next.page, physicalRefs(next));
  if (previousPage !== nextPage) {
    updateIndexBucket(state.rowIndexes.byPage, previousPage, id, false);
    updateIndexBucket(state.rowIndexes.byPage, nextPage, id, true);
  }
  if (previousRefs !== nextRefs) {
    updateIndexBucket(state.rowIndexes.byPageRefs, previousRefs, id, false);
    updateIndexBucket(state.rowIndexes.byPageRefs, nextRefs, id, true);
  }
  state.rowIndexes.byId.set(id, next);
}

function rowById(id) { return state.rowIndexes.byId.get(String(id)) || null; }

async function selectRow(id) {
  const row = rowById(id); if (!row) return;
  state.renderedRowById.get(String(state.activeRowId))?.classList.remove("active");
  state.activeRowId = id;
  state.renderedRowById.get(String(id))?.classList.add("active");
  const pageChanged = state.previewPage !== row.page;
  if (pageChanged || !$("#pdf-preview").src) {
    if (pageChanged) setZoom(1);
    state.previewPage = row.page;
    $("#preview-page-label").textContent = `Страница ${row.page}`;
    const image = $("#pdf-preview");
    image.onload = () => positionHighlight(row);
    image.src = `/api/documents/${state.document.document_id}/page/${row.page}?dpi=160`;
  } else positionHighlight(row);
}

function positionHighlight(row, targetHighlight = null) {
  const highlight = targetHighlight || $("#row-highlight");
  const box = row?.bbox;
  if (!box || ![box.x, box.y, box.width, box.height].every(Number.isFinite)
      || box.x < 0 || box.y < 0 || box.width <= 0 || box.height <= 0
      || box.x + box.width > 1.000001 || box.y + box.height > 1.000001) {
    highlight.hidden = true;
    return;
  }
  highlight.hidden = false;
  highlight.style.left = `${box.x * 100}%`;
  highlight.style.top = `${box.y * 100}%`;
  highlight.style.width = `${box.width * 100}%`;
  highlight.style.height = `${box.height * 100}%`;
  requestAnimationFrame(() => highlight.scrollIntoView({block:"center",inline:"nearest",behavior:"smooth"}));
}

function updateSummary() {
  const serverSummary = state.result?.summary || {};
  const hasCanonicalCounts = !state.dirty
    && Number.isFinite(Number(serverSummary.review_rows))
    && Number.isFinite(Number(serverSummary.ready_rows))
    && Number.isFinite(Number(serverSummary.unresolved_critical));
  const ready = hasCanonicalCounts
    ? Number(serverSummary.ready_rows)
    : state.rows.filter((row) => ["recognized", "verified", "edited"].includes(row.status)
      && !effectiveDisplayBlockers(row).length).length;
  const review = hasCanonicalCounts
    ? Number(serverSummary.review_rows)
    : state.rows.filter((row) => ["review", "unrecognized"].includes(row.status)
      || effectiveDisplayBlockers(row).length > 0).length;
  const critical = hasCanonicalCounts
    ? Number(serverSummary.unresolved_critical)
    : state.rows.reduce((total, row) => total + criticalFieldCount(row), 0);
  const selected = state.rows.filter((r) => r.selected).length;
  $("#summary-total").textContent = state.rows.length;
  $("#summary-ready").textContent = ready;
  $("#summary-critical").textContent = critical;
  $("#summary-review").textContent = review;
  $("#summary-selected").textContent = selected;
  updateExportSafety();
}

function backendExportBlockers() {
  const result = state.result || {};
  const rows = state.rows || [];
  const statuses = Object.values(result.page_statuses || {});
  const blockers = [];
  if (rows.length && result.page_statuses && !statuses.length) {
    blockers.push("Статус страниц отсутствует");
  }
  const statusPages = new Set();
  statuses.forEach((status) => {
    if (!status || typeof status !== "object") return;
    const page = status.page ?? "?";
    statusPages.add(String(page));
    const output = String(status.output_status || "UNKNOWN").toUpperCase();
    const disposition = String(
      status.page_disposition
      || status.diagnostics?.page_disposition?.disposition
      || ""
    ).toUpperCase();
    const pageReasons = Array.isArray(status.blockers)
      ? status.blockers.map((item) => String(item)).filter(Boolean)
      : [];
    if (output !== "USABLE" && disposition !== "CONFIRMED_NON_SPEC") {
      blockers.push(`Страница ${page}: output_status=${output}${pageReasons.length ? ` · ${pageReasons.join(", ")}` : ""}`);
    } else if (output === "USABLE" && pageReasons.length) {
      blockers.push(`Страница ${page}: ${pageReasons.join(", ")}`);
    }
  });
  const rowPages = new Set(
    rows
      .map((row) => row.page)
      .filter((page) => page !== undefined && page !== null)
      .map(String)
  );
  for (const page of rowPages) {
    if (statuses.length && !statusPages.has(page)) blockers.push(`Страница ${page}: статус отсутствует`);
  }
  const unresolvedRows = rows.filter((row) => {
    if (row.selected === false || ["section", "system", "skip"].includes(row.row_type)) return false;
    if (row.row_type === "note" && !row.structured_table) return false;
    return criticalBlockers(row).length > 0;
  });
  unresolvedRows.slice(0, 3).forEach((row) => {
    const page = row.page === undefined ? "?" : row.page;
    blockers.push(`Строка ${page}: ${criticalBlockers(row).join(", ")}`);
  });
  if (unresolvedRows.length > 3) blockers.push(`Заблокировано строк: ${unresolvedRows.length}`);
  return [...new Set(blockers)];
}

function updateExportSafety() {
  const node = $("#export-safety");
  if (!node) return;
  const blockers = backendExportBlockers();
  node.classList.toggle("blocked", blockers.length > 0 || state.dirty);
  node.textContent = state.dirty
    ? blockers.length
      ? `Есть несохранённые правки. Предварительно: ${blockers.slice(0, 3).join("; ")}. Backend проверит после сохранения.`
      : "Есть несохранённые правки. Backend проверит безопасность после сохранения."
    : blockers.length
      ? `Экспорт заблокирован: ${blockers.slice(0, 3).join("; ")}`
      : "Backend подтвердил: экспорт разрешён.";
  const button = $("#download-excel");
  if (button) {
    button.disabled = blockers.length > 0 && !state.dirty;
    button.title = state.dirty
      ? "Сохранить правки и проверить экспорт на backend"
      : blockers.length ? "Экспорт заблокирован проверками backend" : "Скачать XLSX";
  }
}

function markDirty() {
  state.dirty = true;
  $("#save-button").textContent = "Сохранить правки •";
  updateExportSafety();
}

async function saveRows(showToast = true) {
  const documentId = state.document?.document_id;
  if (!documentId) return null;
  await waitForReviewMutations(documentId);
  if (state.document?.document_id !== documentId) return null;
  if (!state.document || !state.rows.length) return null;
  if (!state.dirty) return state.result;
  const response = await api(`/api/documents/${state.document.document_id}/results`, {
    method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({
      rows:state.rows.map(({canonical_critical_blockers, provisional_critical_blockers, provisional_critical_fields, provisional_review_reasons, ...row}) => row),
      expected_revision:Number(state.result?.revision || 0),
    }),
  });
  const authoritative = response?.result;
  if (!authoritative || !Array.isArray(authoritative.rows)) {
    throw new Error("Сервер не вернул сохранённый результат документа.");
  }
  loadResult(authoritative, {announce:false, preserveView:true});
  state.dirty = false; $("#save-button").textContent = "Сохранить правки";
  if (showToast) toast("Правки сохранены", "success");
  return authoritative;
}

function copyRows(rows, columns, includeHeader = true) {
  const selected = rows.filter((row) => row.selected && (
    ["item", "component"].includes(row.row_type)
    || (row.row_type === "note" && row.structured_table)
  ));
  if (!selected.length) { toast("Нет выбранных строк", "error"); return; }
  if (!columns.length) { toast("Не выбраны столбцы", "error"); return; }
  const header = columns.map((key) => state.config.columns.find((c)=>c.key===key)?.title || key).join("\t");
  const lines = selected.map((row) => columns.map((key) => String(row[key] ?? "").replace(/\t/g," ").replace(/\n/g," ")).join("\t"));
  const payload = includeHeader ? [header, ...lines] : lines;
  navigator.clipboard.writeText(payload.join("\n"))
    .then(() => toast(`Скопировано строк: ${selected.length}`, "success"))
    .catch(() => toast("Браузер не разрешил доступ к буферу обмена", "error"));
}

function selectedExportColumns() {
  return [...$("#export-columns").children]
    .filter((item) => item.querySelector("input").checked)
    .map((item) => item.dataset.key);
}

function renderExportColumns() {
  const root = $("#export-columns");
  root.innerHTML = state.exportOrder.map((key) => {
    const column = state.config.columns.find((item) => item.key === key);
    return `<div class="column-item" draggable="true" data-key="${key}"><span class="drag-handle">⋮⋮</span><label><input type="checkbox" ${state.exportSelected.has(key)?"checked":""}><span>${escapeHtml(column.title)}</span></label></div>`;
  }).join("");
  let dragging = null;
  root.querySelectorAll(".column-item").forEach((item) => {
    const checkbox = item.querySelector("input");
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) state.exportSelected.add(item.dataset.key);
      else state.exportSelected.delete(item.dataset.key);
      saveExportPreferences();
    });
    item.addEventListener("dragstart", () => { dragging = item; item.classList.add("dragging"); });
    item.addEventListener("dragend", () => {
      item.classList.remove("dragging"); dragging = null;
      state.exportOrder = [...root.children].map((node)=>node.dataset.key);
      saveExportPreferences();
    });
    item.addEventListener("dragover", (event) => {
      event.preventDefault(); if (!dragging || dragging===item) return;
      const rect=item.getBoundingClientRect(); root.insertBefore(dragging, event.clientY < rect.top+rect.height/2 ? item : item.nextSibling);
    });
  });
}

function clearExportError() {
  state.support.pendingIncident = null;
  if (state.support.reportMode === "export_failure") state.support.reportMode = null;
  const panel = $("#export-reportable-error");
  if (panel) panel.hidden = true;
}

function showExportFailure(error) {
  const incidentId = error instanceof ApiError ? error.incidentId : null;
  if (error instanceof ApiError && error.reportable && incidentId) {
    state.support.pendingIncident = {incidentId};
    state.support.reportMode = null;
    const panel = $("#export-reportable-error");
    if (panel) panel.hidden = false;
  }
  toast(error?.message || "Не удалось сформировать Excel.", "error");
}

async function exportExcelFile(payload, successMessage) {
  try {
    const response = await api(`/api/documents/${encodeURIComponent(state.document.document_id)}/export`, {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload),
    });
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    const disposition = response.headers.get("content-disposition") || "";
    const match = disposition.match(/filename\*=UTF-8''([^;]+)/i) || disposition.match(/filename="?([^";]+)"?/i);
    link.download = match ? decodeURIComponent(match[1]) : payload.filename;
    link.href = url;
    link.click();
    URL.revokeObjectURL(url);
    clearExportError();
    $("#export-modal").close();
    toast(successMessage, "success");
    return true;
  } catch (error) {
    showExportFailure(error);
    return false;
  }
}

function openSupportReportModal(mode = "export_failure") {
  const modal = $("#support-report-modal");
  if (!modal) return;
  if (mode === "export_failure" && !state.support.pendingIncident?.incidentId) return;
  if (mode === "user_reported" && !state.document?.document_id) return;
  if (!["export_failure", "user_reported"].includes(mode)) return;
  state.support.reportMode = mode;
  $("#support-report-form").reset();
  $("#support-report-title").textContent = "Сообщить о проблеме";
  $("#support-report-intro").textContent = mode === "user_reported"
    ? "Расскажите, что Averon распознал, интерпретировал или показал неверно."
    : "Опишите ошибку экспорта, чтобы администратор мог её проверить.";
  $("#support-report-description-label").textContent = "Описание проблемы *";
  $("#support-report-hint").textContent = mode === "user_reported"
    ? "Опишите, что отображается неверно и как, по вашему мнению, должно быть."
    : "Опишите, что вы ожидали получить и что произошло при экспорте.";
  $("#support-report-error").hidden = true;
  modal.showModal();
}

function clearSupportReportState() {
  const previousMode = state.support.reportMode;
  state.support.submissionGeneration += 1;
  if (previousMode === "user_reported") state.support.contextualPendingIncident = null;
  state.support.reportMode = null;
  state.support.sending = false;
  const form = $("#support-report-form");
  if (form) form.reset();
  const message = $("#support-report-error");
  if (message) {
    message.textContent = "";
    message.hidden = true;
  }
  const submit = $("#support-report-submit");
  if (submit) {
    submit.disabled = false;
    submit.textContent = "Отправить";
  }
}

async function submitSupportReport(event) {
  event.preventDefault();
  if (state.support.sending) return;
  const form = $("#support-report-form");
  if (!form.reportValidity()) return;
  const submit = $("#support-report-submit");
  const message = $("#support-report-error");
  const reporterFio = $("#support-reporter-fio").value.trim();
  const description = $("#support-report-description").value.trim();
  if (reporterFio.length < 3 || reporterFio.length > 200 || description.length < 20 || description.length > 5000) {
    message.textContent = "Проверьте ФИО и описание: заполните поля и соблюдайте указанные ограничения по длине.";
    message.hidden = false;
    return;
  }
  const mode = state.support.reportMode;
  if (mode !== "export_failure" && mode !== "user_reported") return;
  const documentId = state.document?.document_id;
  if (mode === "user_reported" && !documentId) {
    message.textContent = "Откройте документ, чтобы сообщить о проблеме.";
    message.hidden = false;
    return;
  }
  if (mode === "export_failure" && !state.support.pendingIncident?.incidentId) return;
  const generation = ++state.support.submissionGeneration;
  const isCurrentSubmission = () => generation === state.support.submissionGeneration
    && state.support.reportMode === mode
    && $("#support-report-modal").open;
  state.support.sending = true;
  submit.disabled = true;
  submit.textContent = "Отправляем…";
  message.hidden = true;
  try {
    if (mode === "user_reported" && !state.support.contextualPendingIncident?.incidentId) {
      const incident = await api("/api/support/incidents", {
        method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({document_id:documentId, stage:currentSupportStage()}),
      });
      if (!isCurrentSubmission()) return;
      if (typeof incident?.incident_id !== "string" || !incident.incident_id) {
        throw new Error("Не удалось подготовить обращение.");
      }
      state.support.contextualPendingIncident = {incidentId:incident.incident_id};
    }
    const incidentId = mode === "user_reported"
      ? state.support.contextualPendingIncident?.incidentId
      : state.support.pendingIncident?.incidentId;
    if (!incidentId) return;
    await api("/api/support/reports", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({incident_id:incidentId, reporter_fio:reporterFio, description}),
    });
    if (!isCurrentSubmission()) return;
    if (mode === "export_failure") clearExportError();
    else state.support.contextualPendingIncident = null;
    $("#support-report-modal").close();
    toast("Обращение отправлено", "success");
  } catch (error) {
    if (!isCurrentSubmission()) return;
    if (error instanceof ApiError && error.status === 409 && error.code === "SUPPORT_REPORT_EXISTS") {
      if (mode === "export_failure") clearExportError();
      else state.support.contextualPendingIncident = null;
      $("#support-report-modal").close();
      toast("Обращение уже отправлено.", "success");
    } else if (error instanceof ApiError && error.status === 422) {
      message.textContent = "Проверьте ФИО и описание: заполните поля и соблюдайте указанные ограничения по длине.";
      message.hidden = false;
    } else {
      message.textContent = "Не удалось отправить обращение. Повторите попытку.";
      message.hidden = false;
    }
  } finally {
    if (generation === state.support.submissionGeneration) {
      state.support.sending = false;
      submit.disabled = false;
      submit.textContent = "Отправить";
    }
  }
}

function currentSupportStage() {
  if ($("#export-modal")?.open) return "export";
  const activeView = $$(".view").find((view) => view.classList.contains("visible"));
  const stageByView = {
    "upload-view":"document",
    "pages-view":"pages",
    "processing-view":"recognition",
    "review-view":"review",
  };
  return stageByView[activeView?.id] || "document";
}

const SUPPORT_STATUS_LABELS = {
  OPEN:"Открыто",
  IN_PROGRESS:"В работе",
  RESOLVED:"Решено",
};

const SUPPORT_INCIDENT_KIND_LABELS = {
  export_failure:"Ошибка экспорта",
  user_reported:"Сообщение пользователя",
};

const SUPPORT_STAGE_LABELS = {
  document:"Документ",
  pages:"Страницы",
  recognition:"Распознавание",
  review:"Проверка",
  export:"Экспорт",
};

function supportIncidentKindLabel(value) {
  return SUPPORT_INCIDENT_KIND_LABELS[value] || "Обращение";
}

function supportStageLabel(value) {
  return SUPPORT_STAGE_LABELS[value] || SUPPORT_STAGE_LABELS.document;
}

function supportValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value.length > 800 ? `${value.slice(0, 800)}…` : value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    const serialized = JSON.stringify(value);
    return serialized.length > 800 ? `${serialized.slice(0, 800)}…` : serialized;
  } catch (_) {
    return "—";
  }
}

function addSupportField(container, label, value) {
  const field = document.createElement("div");
  field.className = "support-field";
  const term = document.createElement("span");
  term.textContent = label;
  const content = document.createElement("b");
  content.textContent = supportValue(value);
  field.append(term, content);
  container.appendChild(field);
}

function openAdminSupportReports() {
  if (state.currentUser?.capabilities?.admin_reports !== true) return;
  const modal = $("#admin-reports-modal");
  if (!modal) return;
  const admin = state.support.admin;
  admin.reports = [];
  admin.selectedReport = null;
  admin.selectedSnapshot = null;
  admin.offset = 0;
  admin.snapshotRequested = false;
  const detail = $("#admin-report-detail");
  if (detail) detail.textContent = "Выберите обращение, чтобы открыть его.";
  const filter = $("#admin-report-status-filter");
  if (filter) filter.value = admin.statusFilter;
  modal.showModal();
  loadAdminSupportReports();
}

function renderAdminSupportReports() {
  const admin = state.support.admin;
  const list = $("#admin-report-list");
  if (!list) return;
  list.replaceChildren();
  if (!admin.reports.length) {
    const empty = document.createElement("p");
    empty.className = "support-empty";
    empty.textContent = "Обращений на этой странице нет.";
    list.appendChild(empty);
  }
  admin.reports.forEach((report) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "support-report-item";
    button.classList.toggle("selected", admin.selectedReport?.report_id === report.report_id);
    const heading = document.createElement("span");
    heading.className = "support-report-item-heading";
    const name = document.createElement("b");
    name.textContent = supportValue(report.reporter_fio);
    const status = document.createElement("small");
    status.textContent = SUPPORT_STATUS_LABELS[report.status] || "Статус неизвестен";
    heading.append(name, status);
    const metadata = document.createElement("span");
    metadata.className = "support-report-item-meta";
    const kind = report.incident_kind;
    const errorSummary = kind === "export_failure" ? ` · ${supportValue(report.error_code)}` : "";
    metadata.textContent = `${supportIncidentKindLabel(kind)} · ${formatRecentTimestamp(report.created_at)} · документ ${supportValue(report.document_id).slice(0, 16)}${errorSummary}`;
    const error = document.createElement("span");
    error.className = "support-report-item-error";
    if (kind === "export_failure" && report.public_message) error.textContent = supportValue(report.public_message);
    button.append(heading, metadata, error);
    button.addEventListener("click", () => loadAdminSupportReport(report.report_id));
    list.appendChild(button);
  });
  const previous = $("#admin-report-previous");
  const next = $("#admin-report-next");
  const page = $("#admin-report-page");
  if (previous) previous.disabled = admin.offset <= 0;
  if (next) next.disabled = admin.reports.length < admin.limit;
  if (page) page.textContent = `Страница ${Math.floor(admin.offset / admin.limit) + 1}`;
}

async function loadAdminSupportReports() {
  if (state.currentUser?.capabilities?.admin_reports !== true) return;
  const admin = state.support.admin;
  const status = $("#admin-reports-status");
  if (status) status.textContent = "Загружаем обращения…";
  const requestId = ++admin.listRequest;
  const params = new URLSearchParams({limit:String(admin.limit), offset:String(admin.offset)});
  if (admin.statusFilter !== "ALL") params.set("status", admin.statusFilter);
  try {
    const result = await api(`/api/admin/support/reports?${params.toString()}`);
    if (requestId !== admin.listRequest) return;
    admin.reports = Array.isArray(result?.reports) ? result.reports : [];
    renderAdminSupportReports();
    if (status) status.textContent = "";
  } catch (error) {
    if (requestId === admin.listRequest && status) status.textContent = error?.message || "Не удалось загрузить обращения.";
  }
}

async function loadAdminSupportReport(reportId) {
  if (state.currentUser?.capabilities?.admin_reports !== true) return;
  const admin = state.support.admin;
  const requestId = ++admin.detailRequest;
  const root = $("#admin-report-detail");
  if (!root) return;
  admin.selectedReport = null;
  admin.selectedSnapshot = null;
  admin.snapshotRequested = false;
  admin.snapshotRowsShown = 0;
  root.textContent = "Загружаем обращение…";
  renderAdminSupportReports();
  try {
    const report = await api(`/api/admin/support/reports/${encodeURIComponent(reportId)}`);
    if (requestId !== admin.detailRequest) return;
    admin.selectedReport = report;
    renderAdminSupportReports();
    renderAdminSupportReportDetail(report);
  } catch (error) {
    if (requestId === admin.detailRequest) root.textContent = error?.message || "Не удалось открыть обращение.";
  }
}

function renderAdminSupportReportDetail(report) {
  const root = $("#admin-report-detail");
  if (!root) return;
  root.replaceChildren();
  const incident = report.incident || {};
  const title = document.createElement("h3");
  title.className = "support-detail-title";
  title.textContent = supportValue(report.reporter_fio);
  root.appendChild(title);
  const descriptionLabel = document.createElement("b");
  descriptionLabel.className = "support-description-label";
  descriptionLabel.textContent = "Подробное описание";
  const description = document.createElement("p");
  description.className = "support-description";
  description.textContent = typeof report.description === "string" ? report.description : supportValue(report.description);
  root.append(descriptionLabel, description);

  const fields = document.createElement("div");
  fields.className = "support-detail-grid";
  addSupportField(fields, "Статус", SUPPORT_STATUS_LABELS[report.status] || report.status);
  addSupportField(fields, "Тип обращения", supportIncidentKindLabel(incident.incident_kind));
  addSupportField(fields, "Создано", formatRecentTimestamp(report.created_at));
  addSupportField(fields, "Обновлено", formatRecentTimestamp(report.updated_at));
  addSupportField(fields, "Пользователь Averon", incident.username);
  addSupportField(fields, "Incident ID", report.incident_id);
  addSupportField(fields, "Document ID", incident.document_id);
  addSupportField(fields, "Этап", supportStageLabel(incident.stage));
  if (incident.incident_kind === "export_failure") {
    addSupportField(fields, "Тип экспорта", incident.export_kind);
    addSupportField(fields, "Код ошибки", incident.error_code);
    addSupportField(fields, "HTTP статус", incident.http_status);
    addSupportField(fields, "Сообщение", incident.public_message);
    addSupportField(fields, "Версия приложения", incident.app_version);
    addSupportField(fields, "Строк в экспорте", incident.row_count);
    addSupportField(fields, "Имя файла экспорта", incident.requested_filename);
  }
  addSupportField(fields, "Документ доступен", incident.document_available === true ? "Да" : "Нет");
  root.appendChild(fields);

  const actions = document.createElement("div");
  actions.className = "support-detail-actions";
  if (incident.document_available === true && incident.document_id) {
    const open = document.createElement("button");
    open.type = "button";
    open.className = "button secondary";
    open.textContent = "Открыть документ";
    open.addEventListener("click", () => openReportDocument(incident.document_id));
    actions.appendChild(open);
  } else {
    const unavailable = document.createElement("p");
    unavailable.className = "support-muted";
    unavailable.textContent = "Исходный документ больше недоступен на сервере.";
    actions.appendChild(unavailable);
  }
  const statusLabel = document.createElement("label");
  statusLabel.className = "support-status-control";
  statusLabel.textContent = "Статус обращения";
  const statusSelect = document.createElement("select");
  statusSelect.className = "select";
  statusSelect.dataset.supportDetailStatus = "true";
  Object.entries(SUPPORT_STATUS_LABELS).forEach(([value, label]) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    statusSelect.appendChild(option);
  });
  statusSelect.value = report.status;
  statusLabel.appendChild(statusSelect);
  const saveStatus = document.createElement("button");
  saveStatus.type = "button";
  saveStatus.dataset.supportStatusSave = "true";
  saveStatus.className = "button primary";
  saveStatus.textContent = "Сохранить статус";
  saveStatus.addEventListener("click", updateAdminSupportStatus);
  actions.append(statusLabel, saveStatus);
  root.appendChild(actions);

  const snapshot = document.createElement("details");
  snapshot.className = "support-snapshot";
  const summary = document.createElement("summary");
  summary.textContent = incident.incident_kind === "user_reported"
    ? "Состояние на момент отправки обращения"
    : "Состояние при ошибке";
  const snapshotStatus = document.createElement("p");
  snapshotStatus.dataset.supportSnapshotStatus = "true";
  snapshotStatus.className = "support-muted";
  const snapshotContent = document.createElement("div");
  snapshotContent.dataset.supportSnapshotContent = "true";
  snapshot.append(summary, snapshotStatus, snapshotContent);
  snapshot.addEventListener("toggle", () => {
    if (snapshot.open && !state.support.admin.snapshotRequested) loadAdminSupportSnapshot(report.report_id);
  });
  root.appendChild(snapshot);
}

async function loadAdminSupportSnapshot(reportId) {
  if (state.currentUser?.capabilities?.admin_reports !== true) return;
  const admin = state.support.admin;
  if (admin.selectedReport?.report_id !== reportId) return;
  admin.snapshotRequested = true;
  const requestId = ++admin.snapshotRequest;
  const detailRoot = $("#admin-report-detail");
  const status = detailRoot?.querySelector("[data-support-snapshot-status]");
  if (!status) return;
  status.textContent = "Загружаем снимок…";
  try {
    const snapshot = await api(`/api/admin/support/reports/${encodeURIComponent(reportId)}/snapshot`);
    if (requestId !== admin.snapshotRequest || admin.selectedReport?.report_id !== reportId) return;
    admin.selectedSnapshot = snapshot;
    status.textContent = "";
    renderAdminSupportSnapshot(snapshot);
  } catch (error) {
    if (requestId !== admin.snapshotRequest || admin.selectedReport?.report_id !== reportId) return;
    status.textContent = error instanceof ApiError && error.code === "SNAPSHOT_UNAVAILABLE"
      ? "Снимок состояния недоступен."
      : error?.message || "Не удалось загрузить снимок состояния.";
  }
}

function renderAdminSupportSnapshot(snapshot) {
  const detailRoot = $("#admin-report-detail");
  const root = detailRoot?.querySelector("[data-support-snapshot-content]");
  if (!root) return;
  root.replaceChildren();
  const documentData = snapshot.document || {};
  const request = snapshot.export_request || {};
  const summary = snapshot.result_summary || {};
  const metadata = document.createElement("div");
  metadata.className = "support-detail-grid support-snapshot-metadata";
  addSupportField(metadata, "Исходный PDF", documentData.filename || documentData.original_filename);
  addSupportField(metadata, "Страниц", documentData.page_count);
  addSupportField(metadata, "Строк в состоянии", summary.row_count ?? (Array.isArray(request.rows) ? request.rows.length : null));
  root.appendChild(metadata);

  const options = document.createElement("div");
  options.className = "support-snapshot-options";
  const optionsTitle = document.createElement("h4");
  optionsTitle.textContent = "Параметры экспорта";
  options.appendChild(optionsTitle);
  const selectedColumns = Array.isArray(request.columns)
    ? request.columns.map((column) => typeof column === "string" ? column : supportValue(column?.key ?? column))
    : [];
  const optionValues = [
    ["Заголовки", request.include_headers === true ? "Да" : "Нет"],
    ["Только экспортируемые строки", request.only_exportable === true ? "Да" : "Нет"],
    ["Экспорт для проверки", request.review_export === true ? "Да" : "Нет"],
    ["Имя файла", request.filename],
    ["Лист", request.sheet_name],
    ["Столбцы", selectedColumns.join(", ") || "—"],
  ];
  const optionGrid = document.createElement("div");
  optionGrid.className = "support-detail-grid";
  optionValues.forEach(([label, value]) => addSupportField(optionGrid, label, value));
  options.appendChild(optionGrid);
  root.appendChild(options);

  const pageStatuses = snapshot.page_statuses;
  const pageSection = document.createElement("section");
  pageSection.className = "support-snapshot-pages";
  const pagesTitle = document.createElement("h4");
  pagesTitle.textContent = "Статусы страниц";
  pageSection.appendChild(pagesTitle);
  const pagesList = document.createElement("div");
  pagesList.className = "support-page-statuses";
  const pageEntries = Array.isArray(pageStatuses)
    ? pageStatuses.map((value, index) => [String(index + 1), value])
    : Object.entries(pageStatuses || {});
  if (pageEntries.length) {
    pageEntries.forEach(([page, value]) => {
      const item = document.createElement("span");
      item.textContent = `Страница ${page}: ${supportValue(value)}`;
      pagesList.appendChild(item);
    });
  } else {
    pagesList.textContent = "Статусы страниц не сохранены.";
  }
  pageSection.appendChild(pagesList);
  root.appendChild(pageSection);

  const rows = Array.isArray(request.rows) ? request.rows : [];
  const rowHeading = document.createElement("h4");
  rowHeading.textContent = `Строки и состояние при ошибке (${rows.length})`;
  root.appendChild(rowHeading);
  if (!rows.length) {
    const empty = document.createElement("p");
    empty.className = "support-muted";
    empty.textContent = "Строки в снимке отсутствуют.";
    root.appendChild(empty);
    return;
  }
  const columns = selectedColumns.length ? selectedColumns : Object.keys(rows[0] || {});
  const start = 0;
  const end = Math.min(rows.length, Math.max(100, state.support.admin.snapshotRowsShown));
  const wrap = document.createElement("div");
  wrap.className = "support-snapshot-table-wrap";
  const table = document.createElement("table");
  table.className = "support-snapshot-table";
  const head = document.createElement("thead");
  const headerRow = document.createElement("tr");
  columns.forEach((column) => {
    const cell = document.createElement("th");
    cell.textContent = supportValue(column);
    headerRow.appendChild(cell);
  });
  head.appendChild(headerRow);
  table.appendChild(head);
  const body = document.createElement("tbody");
  rows.slice(start, end).forEach((row) => {
    const tableRow = document.createElement("tr");
    columns.forEach((column, index) => {
      const cell = document.createElement("td");
      const value = Array.isArray(row) ? row[index] : row?.[column];
      cell.textContent = supportValue(value);
      tableRow.appendChild(cell);
    });
    body.appendChild(tableRow);
  });
  table.appendChild(body);
  wrap.appendChild(table);
  root.appendChild(wrap);
  if (end < rows.length) {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "button ghost support-show-more";
    more.textContent = `Показать ещё (${Math.min(100, rows.length - end)})`;
    more.addEventListener("click", () => {
      state.support.admin.snapshotRowsShown = end + Math.min(100, rows.length - end);
      renderAdminSupportSnapshot(snapshot);
    });
    root.appendChild(more);
  }
}

async function openReportDocument(documentId) {
  if (state.currentUser?.capabilities?.admin_reports !== true) return;
  if (state.dirty && !confirm("Несохранённые правки будут потеряны. Открыть документ обращения?")) return;
  try {
    await openExistingDocument(documentId);
    $("#admin-reports-modal").close();
  } catch (error) {
    toast(error?.message || "Не удалось открыть документ.", "error");
  }
}

async function updateAdminSupportStatus() {
  if (state.currentUser?.capabilities?.admin_reports !== true) return;
  const admin = state.support.admin;
  const report = admin.selectedReport;
  const detailRoot = $("#admin-report-detail");
  const statusSelect = detailRoot?.querySelector("[data-support-detail-status]");
  const saveButton = detailRoot?.querySelector("[data-support-status-save]");
  if (!report || !statusSelect || !saveButton || saveButton.disabled) return;
  saveButton.disabled = true;
  try {
    const updated = await api(`/api/admin/support/reports/${encodeURIComponent(report.report_id)}`, {
      method:"PATCH",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({status:statusSelect.value, version:report.version}),
    });
    if (admin.selectedReport?.report_id !== report.report_id) return;
    admin.selectedReport = updated;
    admin.reports = admin.reports.map((item) => item.report_id === updated.report_id
      ? {...item, status:updated.status, updated_at:updated.updated_at, version:updated.version}
      : item);
    renderAdminSupportReports();
    renderAdminSupportReportDetail(updated);
    await loadAdminSupportReports();
  } catch (error) {
    if (error instanceof ApiError && error.status === 409 && error.code === "STALE_REPORT_VERSION") {
      toast("Обращение уже было изменено. Данные обновлены.", "error");
      await Promise.all([loadAdminSupportReport(report.report_id), loadAdminSupportReports()]);
    } else {
      toast(error?.message || "Не удалось обновить статус обращения.", "error");
    }
  } finally {
    saveButton.disabled = false;
  }
}

async function downloadExcel() {
  clearExportError();
  const columns = selectedExportColumns();
  if (!columns.length) { toast("Выберите хотя бы один столбец", "error"); return; }
  try {
    const authoritative = await saveRows(false);
    if (!authoritative) return;
    const blockers = backendExportBlockers();
    if (blockers.length) {
      updateExportSafety();
      toast(`Экспорт заблокирован: ${blockers.slice(0, 3).join("; ")}`, "error");
      return;
    }
    const payload = {
      columns, rows:state.rows,
      expected_revision:Number(authoritative.revision || 0),
      include_headers:$("#export-headers").checked,
      only_exportable:$("#export-items-only").checked,
      review_export:false,
      filename:$("#export-filename").value,
      sheet_name:$("#export-sheet").value,
    };
    await exportExcelFile(payload, "Excel сформирован");
  } catch (error) { toast(error.message,"error"); }
}

function reviewExportFilename() {
  const filename = ($("#export-filename").value || "averon_import.xlsx").trim();
  const stem = filename.replace(/\.xlsx$/i, "") || "averon_import";
  return /_review$/i.test(stem) ? `${stem}.xlsx` : `${stem}_review.xlsx`;
}

async function downloadReviewExcel() {
  const button = $("#download-review-excel");
  if (button.disabled) return;
  clearExportError();
  button.disabled = true;
  button.textContent = "Формируем Excel…";
  try {
    if (!state.document) { toast("Сначала откройте документ", "error"); return; }
    const documentId = state.document.document_id;
    await waitForReviewMutations(documentId);
    if (state.document?.document_id !== documentId) return;
    if (!state.rows.length) { toast("Нет строк для экспорта", "error"); return; }
    const columns = selectedExportColumns();
    if (!columns.length) { toast("Выберите хотя бы один столбец", "error"); return; }
    const payload = {
      columns, rows:state.rows,
      expected_revision:Number(state.result?.revision || 0),
      include_headers:$("#export-headers").checked,
      only_exportable:false,
      review_export:true,
      filename:reviewExportFilename(),
      sheet_name:$("#export-sheet").value,
    };
    await exportExcelFile(payload, "Проверочный Excel сформирован");
  } catch (error) { toast(error.message,"error"); }
  finally {
    button.disabled = false;
    button.textContent = "Экспорт для проверки";
  }
}

async function resetApp() {
  if (state.aiFirst?.data && typeof prepareAIFirstDocumentNavigation === "function" && !(await prepareAIFirstDocumentNavigation())) return;
  if (state.dirty && !confirm("Несохранённые правки будут потеряны. Продолжить?")) return;
  cancelDocumentNavigation();
  clearExportError();
  Object.assign(state,{document:null,selectedPages:new Set(),previewPage:null,crop:null,rows:[],result:null,activeRowId:null,zoom:1,dirty:false});
  updatePageInspectionOpenButton();
  rebuildResultIndexes();
  if (state.tableSearchTimer) clearTimeout(state.tableSearchTimer);
  state.tableSearchTimer = null;
  localStorage.removeItem("averonCurrentDocument");
  $("#thumbnail-grid").innerHTML=""; $("#new-document-button").hidden=true; setView("upload");
}

function setupEvents() {
  $("#auth-login-form").addEventListener("submit", submitAuthLogin);
  $("#logout-button").addEventListener("click", logoutSession);
  $("#cancel-document-restore").addEventListener("click", () => {
    if (state.documentNavigationKind === "automatic_restore") cancelDocumentNavigation();
  });
  $("#users-button").addEventListener("click", openAdminUsers);
  $("#close-users").addEventListener("click", () => $("#users-modal").close());
  $("#users-modal").addEventListener("close", scrubUserCreateDialogSecrets);
  $("#user-create-form").addEventListener("submit", createAccountUser);
  $("#users-previous").addEventListener("click", () => changeAdminUsersPage(-1));
  $("#users-next").addEventListener("click", () => changeAdminUsersPage(1));
  $("#reset-user-password-form").addEventListener("submit", submitAccountPasswordReset);
  const closePasswordReset = () => $("#reset-user-password-modal").close();
  $("#reset-user-password-modal").addEventListener("close", scrubResetUserPasswordDialogSecrets);
  $("#close-reset-user-password").addEventListener("click", closePasswordReset);
  $("#cancel-reset-user-password").addEventListener("click", closePasswordReset);
  $("#pdf-file").addEventListener("change", (event) => uploadFile(event.target.files[0]));
  $("#open-manual-entry").addEventListener("click", openManualWorkspace);
  $("#open-tender-xlsx").addEventListener("click", openExcelTenderImport);
  $("#download-tender-template").addEventListener("click", () => { void downloadExcelTenderTemplate(); });
  $("#tender-retry-upload").addEventListener("click", () => $("#tender-xlsx-file").click());
  $("#tender-xlsx-file").addEventListener("change", (event) => { void uploadExcelTender(event.target.files?.[0]); });
  $("#tender-back-to-start").addEventListener("click", returnToStartFromExcelTender);
  $("#tender-map-submit").addEventListener("click", () => { void submitExcelTenderMapping(); });
  $("#tender-mapping-controls").addEventListener("change", (event) => {
    if (event.target.id !== "tender-map-header") return;
    const candidate = state.excelTender.preview?.analysis?.header_candidates?.[Number(event.target.value)];
    renderTenderMappingFields(candidate);
  });
  $("#tender-confirm-import").addEventListener("click", () => { void confirmExcelTenderImport(); });
  $("#tender-delete-workspace").addEventListener("click", () => { void deleteExcelTenderWorkspace(); });
  $("#tender-sourcing-button").addEventListener("click", openExcelTenderSourcing);
  $("#tender-open-latest-run").addEventListener("click", (event) => { void openExcelTenderRunDetail(event.currentTarget.dataset.runId); });
  $("#tender-run-history").addEventListener("change", () => {
    $("#tender-open-selected-run").disabled = !$("#tender-run-history").value;
  });
  $("#tender-open-selected-run").addEventListener("click", () => { void openExcelTenderRunDetail($("#tender-run-history").value); });
  $("#tender-sourcing-submit").addEventListener("click", () => { void startExcelTenderSourcing(); });
  $("#multi-provider-toggle").addEventListener("change", (event) => { void handleExcelMultiProviderToggle(event); });
  $("#multi-provider-options").addEventListener("change", handleExcelMultiProviderSelection);
  $("#internet-sourcing-start")?.addEventListener("click", () => { void openInternetSourcing(true); });
  $("#internet-sourcing-latest")?.addEventListener("click", () => { void openInternetSourcing(false); });

  $("#shared-provider-selection-toggle").addEventListener("click", () => { void handleSharedProviderSelectionToggle(); });
  $("#shared-provider-selection-options").addEventListener("change", handleSharedProviderSelection);
  $("#shared-sourcing-start").addEventListener("click", () => { void startSharedSourcing(); });
  $("#tender-export-run").addEventListener("change", (event) => {
    clearTenderExportFailure();
    state.excelTender.selectedExportRunId = event.target.value || null;
    renderExcelTenderExportControls();
  });
  $("#tender-export-artifact").addEventListener("change", (event) => {
    state.excelTender.selectedExportId = event.target.value || null;
    renderExcelTenderExportControls();
  });
  $("#tender-export-button").addEventListener("click", () => { void startExcelTenderPriceExport(); });
  $("#tender-export-retry").addEventListener("click", () => { void startExcelTenderPriceExport(); });
  $("#tender-export-download").addEventListener("click", () => { void downloadExcelTenderPriceExport(); });
  $("#tender-row-search").addEventListener("input", () => {
    if (state.excelTender.filterTimer) clearTimeout(state.excelTender.filterTimer);
    state.excelTender.filterTimer = setTimeout(() => { state.excelTender.filterTimer = null; renderExcelTenderRows(); }, 120);
  });
  $("#tender-rows").addEventListener("change", (event) => {
    const checkbox = event.target.closest(".tender-row-select");
    if (!checkbox) return;
    if (checkbox.checked) state.excelTender.selectedIds.add(checkbox.dataset.rowId);
    else state.excelTender.selectedIds.delete(checkbox.dataset.rowId);
    renderExcelTenderRows();
  });
  $("#tender-select-all").addEventListener("change", (event) => {
    const query = String($("#tender-row-search").value || "").trim().toLocaleLowerCase();
    for (const row of (state.excelTender.workspace?.rows || []).filter((item) => item.row_type === "item")) {
      const matches = !query || [row.name,row.resource_code,row.article,row.manufacturer,row.model].some((value) => String(value || "").toLocaleLowerCase().includes(query));
      if (!matches) continue;
      if (event.target.checked) state.excelTender.selectedIds.add(row.source_row_id);
      else state.excelTender.selectedIds.delete(row.source_row_id);
    }
    renderExcelTenderRows();
  });
  $("#manual-back-to-start").addEventListener("click", returnToStartFromManual);
  $("#manual-add-row").addEventListener("click", () => addManualRow());
  $("#manual-paste-list").addEventListener("click", () => $("#manual-paste-modal").showModal());
  $("#manual-paste-apply").addEventListener("click", applyManualPaste);
  $("#manual-clear-draft").addEventListener("click", clearManualDraft);
  $("#manual-project-sourcing-button").addEventListener("click", () => openManualProjectSourcing().catch((error) => toast(error.message, "error")));
  $("#manual-select-all").addEventListener("change", (event) => {
    state.manual.rows.forEach((row) => { row.selected = event.target.checked; });
    saveManualDraft();
    renderManualRows();
  });
  const drop=$("#drop-zone");
  ["dragenter","dragover"].forEach((name)=>drop.addEventListener(name,(e)=>{e.preventDefault();drop.classList.add("drag");}));
  ["dragleave","drop"].forEach((name)=>drop.addEventListener(name,(e)=>{e.preventDefault();drop.classList.remove("drag");}));
  drop.addEventListener("drop",(e)=>uploadFile(e.dataTransfer.files[0]));
  $("#refresh-recent-documents").addEventListener("click",()=>loadRecentDocuments().catch((e)=>toast(e.message,"error")));
  $("#refresh-recent-tenders").addEventListener("click",()=>loadRecentExcelTenders().catch(()=>{}));
  const deleteDocumentModal = $("#delete-document-modal");
  deleteDocumentModal.addEventListener("close", () => { state.pendingDocumentDelete = null; });
  $("#close-delete-document").addEventListener("click", () => deleteDocumentModal.close());
  $("#cancel-delete-document").addEventListener("click", () => deleteDocumentModal.close());
  $("#confirm-delete-document").addEventListener("click", deleteSelectedDocument);
  $("#apply-range").addEventListener("click",()=>{try{state.selectedPages=parseRanges($("#page-range").value);updatePageSelection();const p=[...state.selectedPages][0];if(p)showCropPreview(p);}catch(e){toast(e.message,"error");}});
  $("#suggest-pages").addEventListener("click",async()=>{
    const button=$("#suggest-pages"); const old=button.textContent; button.disabled=true; button.textContent="Анализируем…";
    try {
      const job=await api(`/api/documents/${state.document.document_id}/suggest-pages`,{method:"POST"});
      let queuedPoll=0;
      while(true){
        const current=await getJobForPolling(job.id);
        button.textContent=current.status==="queued"?"В очереди…":current.total?`Анализ ${current.current}/${current.total}`:"Анализируем…";
        if(current.status==="completed"){state.selectedPages=new Set(current.result.pages);updatePageSelection();const p=current.result.pages[0];if(p)showCropPreview(p);toast(`Найдено страниц: ${current.result.pages.length}`,"success");break;}
        if(current.status==="failed")throw new Error(current.error||"Ошибка анализа");
        if(current.status==="expired")throw new Error(current.error||"Задание истекло в очереди. Запустите его повторно.");
        if(current.status==="queued"){
          queuedPoll+=1;
          await new Promise(r=>setTimeout(r,Math.min(2000*(2**(queuedPoll-1)),8000)));
        }else{
          await new Promise(r=>setTimeout(r,1000));
        }
      }
    } catch(e){toast(e.message,"error");} finally {button.disabled=false;button.textContent=old;}
  });
  $("#select-all-pages").addEventListener("click",()=>{state.selectedPages=new Set(Array.from({length:state.document.page_count},(_,i)=>i+1));updatePageSelection();});
  $("#clear-pages").addEventListener("click",()=>{state.selectedPages.clear();updatePageSelection();});
  $("#recognize-button").addEventListener("click",startRecognition);
  $("#new-document-button").addEventListener("click",resetApp);
  $("#settings-button").addEventListener("click",()=>{
    const capabilities = state.currentUser?.capabilities || {};
    if (capabilities.settings !== true && capabilities.one_c_history_import !== true) return;
    const isAdmin = capabilities.settings === true;
    $$(".settings-admin-section").forEach((section) => { section.hidden = !isAdmin; });
    $(".settings-user-header").hidden = isAdmin;
    if (isAdmin) initializeSettings(state.settings || {});
    $("#settings-modal").showModal();
    void Promise.all([loadOneCHistoryStatus(), loadSourcingHistoryStatus(), ...(isAdmin ? [loadTstnReadinessStatus()] : [])]);
  });
  $("#settings-tstn-refresh").addEventListener("click", () => { void loadTstnReadinessStatus(); });
  $("#one-c-history-refresh").addEventListener("click",() => { void Promise.all([loadOneCHistoryStatus(), loadSourcingHistoryStatus()]); });
  $("#one-c-history-preview").addEventListener("click",startOneCHistoryPreview);
  $("#one-c-history-analyze").addEventListener("click",analyzeOneCHistoryMapping);
  $("#one-c-history-structure-ai-run").addEventListener("click",analyzeOneCHistoryStructureWithAI);
  $("#one-c-history-structure-ai-confirm").addEventListener("click",confirmOneCHistoryStructurePlan);
  $("#one-c-history-import").addEventListener("click",importOneCHistory);
  $("#one-c-history-sheet").addEventListener("change",() => {
    invalidateOneCHistoryStructureAIReviewForManualEdit();
    $("#one-c-history-header-row").value = "";
    $("#one-c-history-group-header-row").value = "";
    inspectOneCHistorySheet();
  });
  $("#one-c-history-header-row").addEventListener("change",() => { invalidateOneCHistoryStructureAIReviewForManualEdit(); inspectOneCHistorySheet(); });
  $("#one-c-history-group-header-row").addEventListener("change",() => { invalidateOneCHistoryStructureAIReviewForManualEdit(); inspectOneCHistorySheet(); });
  ["#one-c-history-layout", "#one-c-history-name-strategy", "#one-c-history-mappings", "#one-c-history-group-mappings"].forEach((selector) => {
    $(selector).addEventListener("change",() => {
      if (!state.oneCHistory.preview) return;
      invalidateOneCHistoryStructureAIReviewForManualEdit();
      if (selector === "#one-c-history-layout") {
        state.oneCHistory.preview.layout_type = $(selector).value;
        const grouped = $(selector).value === "hierarchical_grouped";
        $("#one-c-history-group-mappings").hidden = !grouped;
        $("#one-c-history-group-heading").hidden = !grouped;
        $("#one-c-history-group-hint").hidden = !grouped;
        renderOneCHistoryMapping(state.oneCHistory.preview.headers, state.oneCHistory.preview.event_field_mapping || state.oneCHistory.preview.field_mapping || {});
      }
      state.oneCHistory.analysisReady = false;
      $("#one-c-history-import").disabled = true;
      setOneCHistoryMessage(
        state.oneCHistory.structurePlanCandidateOnServer
          ? "Для ручного сопоставления после проверки предложения загрузите этот XLSX заново через «Предпросмотр»."
          : "Сопоставление изменено. Проверьте предпросмотр перед импортом.",
        "warning",
      );
    });
  });
  $("#save-settings").addEventListener("click",saveSettings);
  $("#settings-sourcing-provider").addEventListener("change",updateSourcingProviderFields);
  $("#settings-delete-internet-search-key").addEventListener("click",deleteInternetSearchApiKey);
  $("#table-search").addEventListener("input", () => {
    if (state.tableSearchTimer) clearTimeout(state.tableSearchTimer);
    state.tableSearchTimer = setTimeout(() => {
      state.tableSearchTimer = null;
      renderRows();
    }, 120);
  });
  $("#type-filter").addEventListener("change", renderRows);
  $("#status-filter").addEventListener("change", renderRows);
  $("#review-filter").addEventListener("change",(event)=>{state.reviewFilter=event.target.value;renderRows();});
  $("#save-button").addEventListener("click",()=>saveRows().catch((e)=>toast(e.message,"error")));
  $("#copy-selected").addEventListener("click",()=>copyRows(state.rows,state.config.default_export_columns));
  $("#open-export").addEventListener("click",()=>{renderExportColumns();updateExportSafety();$("#export-modal").showModal();});
  $("#export-items-only").addEventListener("change",updateExportSafety);
  $("#copy-export").addEventListener("click",()=>copyRows(state.rows,selectedExportColumns(),$("#export-headers").checked));
  $("#download-excel").addEventListener("click",downloadExcel);
  $("#download-review-excel").addEventListener("click",downloadReviewExcel);
  const reportsButton = $("#admin-reports-button");
  if (reportsButton) reportsButton.addEventListener("click",openAdminSupportReports);
  const supportReportButton = $("#open-support-report");
  if (supportReportButton) supportReportButton.addEventListener("click",() => openSupportReportModal("export_failure"));
  const contextualSupportReportButton = $("#contextual-support-report-button");
  if (contextualSupportReportButton) contextualSupportReportButton.addEventListener("click",() => openSupportReportModal("user_reported"));
  const supportReportForm = $("#support-report-form");
  if (supportReportForm) supportReportForm.addEventListener("submit",submitSupportReport);
  const supportReportModal = $("#support-report-modal");
  if (supportReportModal) supportReportModal.addEventListener("close",clearSupportReportState);
  const closeSupportReport = $("#close-support-report");
  if (closeSupportReport) closeSupportReport.addEventListener("click",() => $("#support-report-modal").close());
  const cancelSupportReport = $("#cancel-support-report");
  if (cancelSupportReport) cancelSupportReport.addEventListener("click",() => $("#support-report-modal").close());
  const closeAdminReports = $("#close-admin-reports");
  if (closeAdminReports) closeAdminReports.addEventListener("click",() => $("#admin-reports-modal").close());
  const statusFilter = $("#admin-report-status-filter");
  if (statusFilter) statusFilter.addEventListener("change",() => {
    state.support.admin.statusFilter = statusFilter.value;
    state.support.admin.offset = 0;
    loadAdminSupportReports();
  });
  const previousReports = $("#admin-report-previous");
  if (previousReports) previousReports.addEventListener("click",() => {
    state.support.admin.offset = Math.max(0, state.support.admin.offset - state.support.admin.limit);
    loadAdminSupportReports();
  });
  const nextReports = $("#admin-report-next");
  if (nextReports) nextReports.addEventListener("click",() => {
    state.support.admin.offset += state.support.admin.limit;
    loadAdminSupportReports();
  });
  $("#project-sourcing-button").addEventListener("click",openProjectSourcing);
  $("#sourcing-source-mode").addEventListener("change",handleSourcingModeChange);
  $("#sourcing-history-refresh").addEventListener("click",() => { void loadSourcingHistoryStatus(); });
  $("#sourcing-modal").addEventListener("close",handleSourcingModalClose);
  $("#close-sourcing").addEventListener("click",()=>$("#sourcing-modal").close());
  $("#help-button").addEventListener("click",()=>$("#help-modal").showModal()); $("#close-help").addEventListener("click",()=>$("#help-modal").close());
  $("#zoom-in").addEventListener("click",()=>setZoom(Math.min(1.8,state.zoom+.1))); $("#zoom-out").addEventListener("click",()=>setZoom(Math.max(.5,state.zoom-.1)));
  $("#clear-crop").addEventListener("click",()=>{state.crop=null;positionCropBox();$("#clear-crop").hidden=true;});
  $("#crop-button").addEventListener("click",()=>{
    if(!state.previewPage){toast("Сначала выберите страницу","error");return;}
    state.cropSelecting=!state.cropSelecting; $("#crop-preview").classList.toggle("selecting",state.cropSelecting);
    $("#crop-button").textContent=state.cropSelecting?"Выделите область на странице":"Выбрать область";
  });
  $("#page-inspection-open").addEventListener("click",openPageInspection);
  $("#page-inspection-close").addEventListener("click",closePageInspection);
  $("#page-inspection-modal").addEventListener("close",() => resetPageInspection({closeDialog:false}));
  $("#page-inspection-zoom-out").addEventListener("click",() => setPageInspectionZoom(state.pageInspection.zoom - PAGE_INSPECTION_ZOOM_STEP));
  $("#page-inspection-zoom-in").addEventListener("click",() => setPageInspectionZoom(state.pageInspection.zoom + PAGE_INSPECTION_ZOOM_STEP));
  $("#page-inspection-fit").addEventListener("click",fitPageInspectionToWidth);
  setupCropEvents();
  window.addEventListener("resize",()=>{
    if(state.crop)positionCropBox();
    if(state.pageInspection.fitWidth && $("#page-inspection-modal").open) fitPageInspectionToWidth();
  });
  window.addEventListener("beforeunload",(event)=>{if(state.dirty){event.preventDefault();event.returnValue="";}});
}

function setZoom(value) {
  state.zoom=value; $("#zoom-label").textContent=`${Math.round(value*100)}%`; $("#pdf-image-wrap").style.transform=`scale(${value})`;
}

function setupCropEvents() {
  const area=$("#crop-preview"), image=$("#crop-image"); let start=null;
  area.addEventListener("pointerdown",(event)=>{
    if(!state.cropSelecting||image.hidden)return;
    const rect=image.getBoundingClientRect(); if(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom)return;
    start={x:event.clientX,y:event.clientY,rect}; area.setPointerCapture(event.pointerId); event.preventDefault();
  });
  area.addEventListener("pointermove",(event)=>{
    if(!start)return; const {rect}=start; const x1=Math.max(rect.left,Math.min(start.x,event.clientX)); const x2=Math.min(rect.right,Math.max(start.x,event.clientX)); const y1=Math.max(rect.top,Math.min(start.y,event.clientY)); const y2=Math.min(rect.bottom,Math.max(start.y,event.clientY));
    state.aiFirst.cropDocumentId=state.document?.document_id; state.aiFirst.cropPage=state.previewPage;
    state.crop={x:(x1-rect.left)/rect.width,y:(y1-rect.top)/rect.height,width:(x2-x1)/rect.width,height:(y2-y1)/rect.height}; positionCropBox();
  });
  area.addEventListener("pointerup",()=>{
    if(!start)return; start=null; state.cropSelecting=false; area.classList.remove("selecting"); $("#crop-button").textContent="Изменить область";
    if(state.crop.width<.05||state.crop.height<.05){state.crop=null;positionCropBox();toast("Выделенная область слишком мала","error");}
  });
}

setupEvents();
boot();
