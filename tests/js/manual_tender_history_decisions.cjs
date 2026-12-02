const fs = require("fs");
const vm = require("vm");
const source = fs.readFileSync(process.argv[2], "utf8");
const applyStart = source.indexOf("function applyTenderHistoryDecisionSnapshot(result, snapshot) {");
const applyEnd = source.indexOf("async function openExcelTenderRunDetail", applyStart);
const actionRenderStart = source.indexOf("function historyPriceCurrency");
const actionBindStart = source.indexOf("function bindHumanHistoryDecisionActions(projectResult, item) {");
const actionEnd = source.indexOf("function renderSourcingResult(result, row = null) {", actionBindStart);
const unitFamilyStart = source.indexOf("const PRICE_UNIT_FAMILIES = {");
const unitFamilyEnd = source.indexOf("function estimatedOfferTotal", unitFamilyStart);
const projectCandidatesStart = source.indexOf("function projectReviewCandidates(item) {");
const historyPresentationStart = source.indexOf("function historyReviewPresentation(candidates, route = null) {");
const historyPresentationEnd = source.indexOf("function projectHasReviewCandidates(item) {", historyPresentationStart);
const projectSequenceStart = source.indexOf("function projectReviewSequence(result) {");
const provenanceStart = source.indexOf("function historicalOfferProvenance(value) {");
const provenanceEnd = source.indexOf("function renderHistoricalOfferCard", provenanceStart);
const cardEnd = source.indexOf("function sourcingRouteExplanation", provenanceEnd);
if ([applyStart, applyEnd, actionRenderStart, actionBindStart, actionEnd, unitFamilyStart, unitFamilyEnd, projectCandidatesStart, historyPresentationStart, historyPresentationEnd, projectSequenceStart, provenanceStart, provenanceEnd, cardEnd].some(index => index < 0)) throw new Error("Human history decision UI functions were not found");
const snippet = [source.slice(applyStart, applyEnd), source.slice(provenanceStart, cardEnd), source.slice(unitFamilyStart, unitFamilyEnd), source.slice(actionRenderStart, actionBindStart), source.slice(projectSequenceStart, actionEnd), source.slice(projectCandidatesStart, historyPresentationStart), source.slice(historyPresentationStart, historyPresentationEnd)].join("\n");
const actionStart = source.indexOf("function bindHumanHistoryDecisionActions(projectResult, item) {");
const actionBindEnd = source.indexOf("function renderSourcingResult(result, row = null) {", actionStart);
const actionSource = source.slice(actionStart, actionBindEnd);
if (actionSource.includes("setInterval") || actionSource.includes("localStorage") || actionSource.includes("sessionStorage")) {
  throw new Error("History decisions must not add polling or persist confirmation/password state in browser storage");
}

const candidate = {offer:{offer_id:"one_c_history:item-1",title:"Плющ искусственный",price:"123.45",currency:"RUB",price_unit:"шт",history_retrieval_classification:"NORMALIZED_NAME_UNIT"},decision:null};
const eligible = {candidate_offer_id:candidate.offer.offer_id,offer:candidate.offer,confirmable:true,evidence_fingerprint:"f".repeat(64)};
const sourceRowId = "a".repeat(32);
const item = {intent:{source_row_id:sourceRowId,normalized_name:"Исходное изделие",source_text:"Исходное изделие",unit:"шт",article:"A-1",manufacturer:"Maker",model:"M-1"},historyDecisionCandidates:[eligible],historyEffectiveDecision:null};
const fuzzyOffer = {offer_id:"one_c_history:fuzzy-1",provider:"one_c_history",source_item_id:"fuzzy-1",title:"Похожее историческое изделие",price:"234.50",currency:"RUB",price_unit:"шт",article:"A-1",manufacturer:"Maker",history_characteristic:"M-1",retrieved_at:"2026-10-01T00:00:00Z",history_retrieval_classification:"FUZZY",data_provenance:{purchase_date:"2025-04-16",counterparty:"Поставщик",warehouse:"Склад fuzzy-кандидата",warehouse_truncated:true}};
const fuzzyEligible = {candidate_offer_id:fuzzyOffer.offer_id,offer:{...fuzzyOffer,retrieval_classification:"FUZZY"},price_provenance:{purchase_date:"2025-04-16",warehouse:"Склад fuzzy-кандидата",warehouse_truncated:true},match:{decision:"REVIEW",offer_id:fuzzyOffer.offer_id,conflicting_attributes:[],missing_attributes:["name"]},confirmable:false,confirmable_for_explicit_fuzzy:true,confirmation_basis:"FUZZY_MANUAL_CONFIRMATION",retrieval_rank:1,fuzzy_evidence_fingerprint:"g".repeat(64)};
const escaped = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const directOffer = {...candidate.offer, provider:"one_c_history", source_item_id:"item-1", title:"Плющ искусственный", article:"A-1", manufacturer:"Maker", history_characteristic:"M-1"};
const directEligible = {...eligible, candidate_offer_id:directOffer.offer_id, offer:directOffer};
const postBodies = [];
const makeNode = (classes, dataset={}) => {
  const node = {dataset, disabled:false, checked:false, handlers:{},
    classList:{contains:name=>classes.includes(name)},
    addEventListener:(name,handler)=>{node.handlers[name]=handler;}};
  return node;
};
const button = makeNode(["history-confirm-candidate"], {rowId:sourceRowId,offerId:candidate.offer.offer_id});
const nodes = {"#sourcing-content":{querySelectorAll:selector=>selectNodes(selector)}, "#sourcing-modal":{open:true}};
let nodePool = [button];
function selectNodes(selector) {
  const classes = [...selector.matchAll(/\.([a-z0-9-]+)/g)].map(match=>match[1]);
  return nodePool.filter(node=>classes.some(name=>node.classList.contains(name)));
}
let postCount = 0;
let getCount = 0;
let detailRenders = 0;
let toastCount = 0;
let staleFuzzy = false;
const snapshot = {
  decision_revision:1,decision_digest:"d".repeat(64),
  effective:{[sourceRowId]:{decision_id:"b".repeat(32),candidate_offer_id:candidate.offer.offer_id}},
  rows:[{source_row_id:sourceRowId,candidates:[{...eligible,decision:{decision_id:"b".repeat(32)}}],effective_decision:{decision_id:"b".repeat(32),candidate_offer_id:candidate.offer.offer_id}}],
};
const result = {run_id:"c".repeat(32),historyDecisionRevision:0,results:[item]};
result.source_mode="one_c_only";
const context = {
  state:{excelTender:{workspace:{tender_id:"tender"},historyDecisionRevision:0,historyDecisionDigest:null},sourcing:{fuzzyConfirmation:null,reviewDetailNavigation:{sourceRowId,requestPending:false,showCompletion:false,showEarlierActionableHint:false},modalContext:"excel_tender",result:null}},
  $:selector=>nodes[selector] || null,
  $$:selector=>selectNodes(selector),
  escapeHtml:escaped,
  historicalOfferDate:()=>"2025-04-16",
  historicalOfferPrice:()=>"123.45 RUB / шт",
  offerTitleHtml:offer=>String(offer?.title || ""),
  historyReviewPresentation:()=>({explanation:"Проверить историю."}),
  renderSourcingDecision:()=>"",
  isExcelTenderProjectResult:()=>true,
  projectDecision:()=>"REVIEW",
  encodeURIComponent,
  toast:()=>{toastCount+=1;},
  renderProjectItemDetails:()=>{detailRenders+=1;},
  api:async (url,options={})=>{
    if ((options.method || "GET") === "POST") {
      postCount += 1;
      const body = JSON.parse(options.body);
      postBodies.push(body);
      if (body.confirmation_mode === "EXPLICIT_MANUAL_HISTORY_SEARCH") {
        if (body.explicit_identity_assertion !== true || !body.manual_history_ref) throw new Error("Direct manual choice must carry an explicit assertion and identity reference");
        if (body.manual_history_ref.title !== directOffer.title || body.manual_history_ref.article !== directOffer.article || body.manual_history_ref.manufacturer !== directOffer.manufacturer || body.manual_history_ref.characteristic !== directOffer.history_characteristic) throw new Error("Direct manual choice did not bind the displayed historical identity");
        if ("price" in body.manual_history_ref || "price" in body) throw new Error("Direct manual choice must not send a client price");
        const effective = {decision_id:"1".repeat(32),candidate_offer_id:directOffer.offer_id,confirmation_basis:"MANUAL_SEARCH_CONFIRMATION",selection_kind:"CONSCIOUS_ALTERNATIVE_HISTORY_PURCHASE",commercial_usable:true,warehouse_evidence:{warehouse:"Склад direct",truncated:false}};
        return {
          decision_revision:4,decision_digest:"1".repeat(64),effective:{[sourceRowId]:effective},
          rows:[{source_row_id:sourceRowId,candidates:[{...directEligible,decision:{decision_id:effective.decision_id}}],effective_decision:effective}],
          events:[],
        };
      }
      if (body.confirmation_mode === "EXPLICIT_FUZZY_IDENTITY") {
        if (body.explicit_identity_assertion !== true || body.candidate_offer_id !== fuzzyOffer.offer_id) throw new Error("Fuzzy confirmation did not bind the asserted candidate");
        if (staleFuzzy) {
          staleFuzzy = false;
          const error = new Error("Stale decision revision");
          error.code = "TENDER_HISTORY_DECISIONS_STALE";
          throw error;
        }
        const effective = {decision_id:"e".repeat(32),candidate_offer_id:fuzzyOffer.offer_id,confirmation_basis:"FUZZY_MANUAL_CONFIRMATION",identity_assertion:"SAME_PRODUCT_V1",warehouse_evidence:{warehouse:"Склад из подтвержденного журнала",truncated:true}};
        return {
          decision_revision:2,decision_digest:"e".repeat(64),effective:{[sourceRowId]:effective},
          rows:[{source_row_id:sourceRowId,candidates:[{...fuzzyEligible,decision:{decision_id:effective.decision_id}}],effective_decision:effective}],
          events:[],
        };
      }
      if (body.decision === "REVOKE_HISTORY_CONFIRMATION") {
        return {decision_revision:3,decision_digest:"f".repeat(64),effective:{},rows:[{source_row_id:sourceRowId,candidates:[fuzzyEligible],effective_decision:null}],events:[]};
      }
      if (Object.keys(body).sort().join(",") !== "candidate_offer_id,decision,expected_revision,source_row_id") throw new Error("Confirmation sent non-identity authority fields");
      const error = new Error("Stale decision revision");
      error.code = "TENDER_HISTORY_DECISIONS_STALE";
      throw error;
    }
    getCount += 1;
    return getCount === 1 ? snapshot : {decision_revision:1,decision_digest:"d".repeat(64),effective:{},rows:[{source_row_id:sourceRowId,candidates:[fuzzyEligible],effective_decision:null}]};
  },
};
vm.runInNewContext(`${snippet}; globalThis.renderAction=renderHumanHistoryDecisionAction; globalThis.apply=applyTenderHistoryDecisionSnapshot; globalThis.bind=bindHumanHistoryDecisionActions; globalThis.reviewCandidates=projectReviewCandidates; globalThis.historyPresentation=historyReviewPresentation; globalThis.nextActionable=nextActionableHistoryReviewItem; globalThis.formatHistoryPrice=formatHistoryPrice; globalThis.historyCurrencyDetail=historyCurrencyDetail;`, context);
if (context.formatHistoryPrice(null, "шт") !== "Цена не указана") throw new Error("null historical price must stay unset");
if (context.formatHistoryPrice(undefined, "шт") !== "Цена не указана") throw new Error("undefined historical price must stay unset");
if (context.formatHistoryPrice("", "шт") !== "Цена не указана") throw new Error("empty historical price must stay unset");
const rubPrice = context.formatHistoryPrice("126.96", "шт", {currency:"RUB"}, {currency_status:"confirmed", currency_basis:"source"});
if (!rubPrice.includes("126,96 ₽ / шт")) throw new Error(`confirmed RUB price is malformed: ${rubPrice}`);
const companyPrice = context.formatHistoryPrice("126.96", "шт", {currency:"RUB"}, {currency_status:"confirmed", currency_basis:"company_default"});
if (!companyPrice.includes("₽") || companyPrice.includes("валюта организации")) throw new Error("company currency provenance must stay out of the main price");
const companyDetail = context.historyCurrencyDetail({currency:"RUB"}, {currency_status:"confirmed", currency_basis:"company_default"});
if (!companyDetail.includes("валюта организации")) throw new Error("company currency provenance must move to details");
const usdPrice = context.formatHistoryPrice("10", "шт", {currency:"USD"}, {currency_status:"confirmed", currency_basis:"source"});
if (!usdPrice.includes("$") || usdPrice.includes("₽")) throw new Error("explicit non-RUB currency must not become RUB");
const unknownPrice = context.formatHistoryPrice("10", "шт", {currency:"AED"}, {currency_status:"confirmed", currency_basis:"source"});
if (!unknownPrice.includes("AED") || unknownPrice.includes("₽")) throw new Error("unknown currency code must stay explicit");
const unconfirmedPrice = context.formatHistoryPrice("10", "шт", {currency:"RUB"}, {currency_status:"missing", currency_basis:"no_currency_evidence"});
if (unconfirmedPrice.includes("₽") || !unconfirmedPrice.includes("валюта не подтверждена")) throw new Error("unconfirmed currency must warn without assigning RUB");
const missingCurrencyPrice = context.formatHistoryPrice("10", "шт", {currency:""}, {});
if (missingCurrencyPrice.includes("₽") || !missingCurrencyPrice.includes("валюта не указана")) throw new Error("missing currency must warn without assigning RUB");
const escapedOffer = {...directOffer, price_unit:'<img src=x onerror=alert(1)>'};
const escapedEffective = context.renderAction({...item, historyEffectiveDecision:{decision_id:"a".repeat(32), candidate_offer_id:escapedOffer.offer_id, commercial_usable:true, warehouse_evidence:{warehouse:"", truncated:false}}, historyDecisionCandidates:[{...directEligible, offer:escapedOffer}]}, {offer:escapedOffer, decision:"REVIEW"});
if (escapedEffective.includes("<img") || !escapedEffective.includes("&lt;img")) throw new Error("historical unit must be escaped in the applied price display");
vm.runInNewContext("globalThis.renderHistoricalCard=renderHistoricalOfferCard; globalThis.offerWarehouse=historicalOfferWarehouse;", context);

const automaticCard = context.renderHistoricalCard({offer:{title:"Automatic history row",data_provenance:{warehouse:"Склад automatic"}}});
if (!automaticCard.includes("Склад: Склад automatic")) throw new Error("Automatic historical offer card must display warehouse provenance");
if (context.offerWarehouse({price_provenance:{}}) !== "не указан") throw new Error("Missing warehouse must have an explicit neutral display value");

const normalized = context.renderAction(item, {offer:candidate.offer,decision:"REVIEW"});
if (!normalized.includes("Подтвердить эту запись") || !normalized.includes("Подтвердить и далее")) throw new Error("Server-approved normalized candidate should expose both ordinary confirmation actions");
item.historyDecisionCandidates = [{...eligible,confirmable:false,reason_code:"HISTORY_CANDIDATE_SOURCE_CONFLICT"}];
if (context.renderAction(item, {offer:candidate.offer,decision:"REVIEW"}).includes("Подтвердить эту запись")) throw new Error("Non-confirmable normalized candidate must not expose confirmation");
item.historyDecisionCandidates = [eligible];
const durableOffer = {...candidate.offer, provider:"one_c_history", source_item_id:"item-1", article:"A-1", manufacturer:"Maker", history_characteristic:"M-1"};
const durableEligible = {...eligible, candidate_offer_id:durableOffer.offer_id, offer:durableOffer};
const blockedDurable = context.renderAction({...item, historyDecisionCandidates:[{...durableEligible, confirmable:false, reason_code:"HISTORY_CANDIDATE_SOURCE_CONFLICT"}]}, {offer:durableOffer, decision:"REVIEW"});
if (blockedDurable.includes("Подтвердить эту запись")) throw new Error("Blocked durable candidate must not expose identity confirmation");
if (!blockedDurable.includes("history-direct-select") || !blockedDurable.includes("Я ознакомился с выбранной позицией") || !blockedDurable.includes("Можно применить как альтернативу")) throw new Error("Blocked durable candidate must still expose conscious alternative selection");
const confirmableDurable = context.renderAction({...item, historyDecisionCandidates:[durableEligible]}, {offer:durableOffer, decision:"REVIEW"});
if (!confirmableDurable.includes("Подтвердить эту запись") || !confirmableDurable.includes("history-direct-choice-details")) throw new Error("Confirmable durable candidate must keep identity confirmation and expose alternative selection");
const matchingDurable = context.renderAction({...item, historyDecisionCandidates:[durableEligible]}, {offer:durableOffer, decision:"LIKELY_MATCH"});
if (matchingDurable.includes("Существенные отличия")) throw new Error("Matching article, manufacturer and characteristic must not warn");
const differentOffer = {...durableOffer, article:"A-2", manufacturer:"Maker B", history_characteristic:"M-2"};
const differentDurable = {...durableEligible, candidate_offer_id:differentOffer.offer_id, offer:differentOffer, confirmable:false, reason_code:"HISTORY_CANDIDATE_SOURCE_CONFLICT"};
const differentMarkup = context.renderAction({...item, historyDecisionCandidates:[differentDurable]}, {offer:differentOffer, decision:"REVIEW"});
for (const label of ["Существенные отличия", "артикул", "производитель", "характеристика/модель"]) {
  if (!differentMarkup.includes(label)) throw new Error(`Direct comparison is missing ${label}`);
}
const blockedFuzzy = context.renderAction({...item, historyDecisionCandidates:[{...fuzzyEligible, confirmable_for_explicit_fuzzy:false, reason_code:"HISTORY_CANDIDATE_SOURCE_CONFLICT"}]}, {offer:fuzzyOffer, decision:"REVIEW"});
if (!blockedFuzzy.includes("history-direct-select") || !blockedFuzzy.includes("Я ознакомился с выбранной позицией")) throw new Error("Blocked fuzzy candidate must still expose conscious alternative selection");
item.historyDecisionCandidates = [eligible];
const unprojectedFuzzyMarkup = context.renderAction(item, {offer:{...candidate.offer,provider:"one_c_history",source_item_id:"item-1",offer_id:"fuzzy",history_retrieval_classification:"FUZZY"},decision:"REVIEW"});
if (!unprojectedFuzzyMarkup.includes("history-direct-select") || !unprojectedFuzzyMarkup.includes("Я ознакомился с выбранной позицией")) throw new Error("A displayed historical record without durable state must offer a direct explicit selection");
for (const decision of ["MATCH", "LIKELY_MATCH"]) {
  const actionable = {...fuzzyEligible,match:{...fuzzyEligible.match,decision},confirmable_for_explicit_fuzzy:true};
  const markup = context.renderAction({...item,historyDecisionCandidates:[actionable]}, {offer:fuzzyOffer,decision});
  if (!markup.includes("Сравнить и подтвердить") || markup.includes("Точное совпадение") || markup.includes("Автоматически подтверждено")) {
    throw new Error(`FUZZY ${decision} must use the existing explicit compare action without automatic-match wording`);
  }
  const navigation = {results:[
    {intent:{source_row_id:"current-row"},route:{final_source_kind:"history_review",history_outcome:"REVIEW"},historyDecisionCandidates:[]},
    {intent:{source_row_id:sourceRowId},route:{final_source_kind:"history_review",history_outcome:"REVIEW"},historyDecisionCandidates:[actionable],historyEffectiveDecision:null},
  ]};
  if (context.nextActionable(navigation,"current-row") !== navigation.results[1]) {
    throw new Error(`Fast review navigation must use server-authorized FUZZY ${decision} candidates`);
  }
}

const normalizedChoices = [
  {offer:{...candidate.offer,history_retrieval_classification:"NORMALIZED_NAME_UNIT"}},
  {offer:{...candidate.offer,offer_id:"one_c_history:item-2",history_retrieval_classification:"NORMALIZED_NAME_UNIT"}},
];
const ambiguousMany = context.historyPresentation(normalizedChoices, null);
if (ambiguousMany.title !== "Несколько совпадений после нормализации — требуется выбор" || !ambiguousMany.explanation.includes("Проверьте характеристики и выберите нужную запись")) throw new Error("Multiple normalized history candidates need explicit choice wording");
const ambiguousReason = context.historyPresentation([normalizedChoices[0]], {history_reason_code:"ambiguous_normalized_name_identity"});
if (ambiguousReason.title !== "Несколько совпадений после нормализации — требуется выбор") throw new Error("Normalized ambiguity reason must use explicit choice wording");
const sharedProvenance = {source:"one_c_history", source_kind:"historical_purchase", history_item_id:"item-1", selected_event_id:"event-1", snapshot_version:"snap", purchase_date:"2025-04-16", currency_code:"RUB", currency_status:"confirmed", currency_basis:"source", unit_family:"piece"};
const exactDuplicate = {
  route:{final_source_kind:"history_review"},
  review_candidate:{offer:{...candidate.offer, provider:"one_c_history", source_item_id:"item-1", retrieval_classification:"EXACT_NAME_UNIT", history_characteristic:"M-1", price_unit:"шт"}, price_provenance:sharedProvenance, decision:"REVIEW"},
  historyDecisionCandidates:[{...eligible, offer:{...candidate.offer, provider:"one_c_history", source_item_id:"item-1", retrieval_classification:"MANUAL_HISTORY_SEARCH", history_characteristic:"M-1", price_unit:"шт"}, price_provenance:sharedProvenance, manual_variant_id:"v1", match:{decision:"REVIEW"}}],
};
if (context.reviewCandidates(exactDuplicate).length !== 1) throw new Error("The same displayed historical event must not be rendered twice");
const differentEvent = {...exactDuplicate, historyDecisionCandidates:[{...exactDuplicate.historyDecisionCandidates[0], price_provenance:{...sharedProvenance, selected_event_id:"event-2"}, offer:{...exactDuplicate.historyDecisionCandidates[0].offer, price:"200"}}]};
if (context.reviewCandidates(differentEvent).length !== 2) throw new Error("Different historical events with the same characteristics must remain visible");
const differentItem = {...exactDuplicate, historyDecisionCandidates:[{...exactDuplicate.historyDecisionCandidates[0], price_provenance:{...sharedProvenance, history_item_id:"item-2", selected_event_id:"event-3"}}]};
if (context.reviewCandidates(differentItem).length !== 2) throw new Error("Different historical items with the same characteristics must remain visible");
const supplierOffers = {route:{final_source_kind:"history_review"}, match_results:[
  {offer:{...candidate.offer, provider:"etm_ipro", offer_id:"etm:1", source_item_id:"etm:1", title:"Одинаковый товар", article:"A", manufacturer:"M", history_characteristic:"C", price_unit:"шт"}, decision:"REVIEW"},
  {offer:{...candidate.offer, provider:"lemana_b2b", offer_id:"lemana:1", source_item_id:"lemana:1", title:"Одинаковый товар", article:"A", manufacturer:"M", history_characteristic:"C", price_unit:"шт"}, decision:"REVIEW"},
]};
if (context.reviewCandidates(supplierOffers).length !== 2) throw new Error("Same products from different suppliers must not be hidden");
const rejected = {route:{final_source_kind:"history_review"},offers:[normalizedChoices[0].offer],match_results:[{offer:normalizedChoices[0].offer,decision:"REJECT"}],review_candidate:{offer:normalizedChoices[0].offer,decision:"REJECT"}};
if (context.reviewCandidates(rejected).length !== 0) throw new Error("A rejected history match must not be synthesized as a REVIEW card");
const fuzzyPresentation = context.historyPresentation([{offer:fuzzyOffer,decision:"REVIEW"}], {final_source_kind:"history_review"});
if (fuzzyPresentation.title !== "Похожие позиции в истории 1С — требуется ручное сравнение" || fuzzyPresentation.explanation !== "Автоматически подтвердить совпадение нельзя. Сравните исходную позицию с записью истории.") throw new Error("Fuzzy-only presentation must clearly require manual comparison");
const laterFuzzyOffer = {...fuzzyOffer,offer_id:"one_c_history:rank-8",source_item_id:"rank-8",title:"Поздний actionable вариант",retrieval_classification:"FUZZY"};
const transientFuzzyOffers = Array.from({length:8}, (_,index)=>({...fuzzyOffer,offer_id:`one_c_history:transient-${index+1}`,history_retrieval_classification:"FUZZY"}));
const laterFuzzyState = {...fuzzyEligible,candidate_offer_id:laterFuzzyOffer.offer_id,offer:laterFuzzyOffer,retrieval_rank:8};
const lateRankProject = {
  route:{final_source_kind:"history_review"}, offers:transientFuzzyOffers,
  match_results:transientFuzzyOffers.map((offer,index)=>({offer,decision:"REVIEW",rank:index+1})),
  historyDecisionCandidates:[laterFuzzyState],
};
const visibleLateRank = context.reviewCandidates(lateRankProject);
const lateRankCard = visibleLateRank.find(candidate=>candidate.offer.offer_id===laterFuzzyOffer.offer_id);
if (!lateRankCard || lateRankCard.rank !== 8) throw new Error("A persisted actionable fuzzy candidate beyond the first five must remain visible with its original rank");
if (!context.renderAction({...item,historyDecisionCandidates:[laterFuzzyState]},lateRankCard).includes("Сравнить и подтвердить")) throw new Error("A persisted late-rank fuzzy candidate must retain its explicit compare action");

async function runUiLifecycle() {
  context.state.sourcing.result = result;
  context.bind(result,item);
  await button.handlers.click();
  if (postCount !== 1 || getCount !== 1) throw new Error(`Expected one mutation and a stale-state refresh; got POST=${postCount}, GET=${getCount}`);
  if (result.historyDecisionRevision !== 1 || item.historyEffectiveDecision?.decision_id !== "b".repeat(32)) throw new Error("Stale response did not refresh durable decision state");
  if (detailRenders !== 1 || toastCount !== 1) throw new Error(`Stale decision UI did not re-render and explain the refresh: renders=${detailRenders}, toast=${toastCount}`);

  item.historyEffectiveDecision = null;
  item.historyDecisionCandidates = [fuzzyEligible];
  let markup = context.renderAction(item, {offer:fuzzyOffer,decision:"REVIEW"});
  if (!markup.includes("Сравнить и подтвердить") || markup.includes("Подтвердить эту запись") || markup.includes("Подтвердить и далее")) throw new Error("Fuzzy card must offer compare first and no one-click confirmation");
  const compare = makeNode(["history-fuzzy-compare"], {rowId:sourceRowId,offerId:fuzzyOffer.offer_id});
  nodePool = [compare];
  context.bind(result,item);
  await compare.handlers.click();
  if (postCount !== 1) throw new Error("Opening fuzzy comparison must not POST a confirmation");
  markup = context.renderAction(item, {offer:fuzzyOffer,decision:"REVIEW"});
  for (const label of ["Исходная позиция", "История 1С", "M-1", "M-1", "234,50 ₽ / шт", "16.04.2025", "Склад fuzzy-кандидата… (значение сокращено)", "Название отличается; автоматическое совпадение не подтверждено.", "Подтвердите применение цены после проверки характеристик.", "Я ознакомился с выбранной позицией"]) {
    if (!markup.includes(label)) throw new Error(`Fuzzy compare view is missing ${label}`);
  }
  const cancel = makeNode(["history-fuzzy-cancel"], {rowId:sourceRowId,offerId:fuzzyOffer.offer_id});
  nodePool = [cancel];
  context.bind(result,item);
  cancel.handlers.click();
  if (context.state.sourcing.fuzzyConfirmation !== null || !context.renderAction(item, {offer:fuzzyOffer,decision:"REVIEW"}).includes("Сравнить и подтвердить")) throw new Error("Cancelling comparison must return to the same candidate detail");

  const compareAgain = makeNode(["history-fuzzy-compare"], {rowId:sourceRowId,offerId:fuzzyOffer.offer_id});
  nodePool = [compareAgain];
  context.bind(result,item);
  await compareAgain.handlers.click();
  const assertion = makeNode(["history-fuzzy-assertion"], {offerId:fuzzyOffer.offer_id});
  const confirmAndNext = makeNode(["history-fuzzy-confirm-and-next"], {rowId:sourceRowId,offerId:fuzzyOffer.offer_id});
  confirmAndNext.disabled = true;
  nodePool = [assertion,confirmAndNext];
  context.bind(result,item);
  if (!confirmAndNext.disabled) throw new Error("Fuzzy final confirmation must start disabled");
  await confirmAndNext.handlers.click();
  if (postCount !== 1) throw new Error("Unchecked fuzzy assertion must not POST");
  assertion.checked = true;
  assertion.handlers.change();
  if (confirmAndNext.disabled) throw new Error("Checking the explicit identity assertion must enable confirmation");
  await confirmAndNext.handlers.click();
  if (postCount !== 2 || item.historyEffectiveDecision?.confirmation_basis !== "FUZZY_MANUAL_CONFIRMATION") throw new Error("Fuzzy confirmation must use the explicit server mode and show the human-confirmed badge");
  if (context.state.sourcing.reviewDetailNavigation.sourceRowId !== sourceRowId || !context.state.sourcing.reviewDetailNavigation.showCompletion) throw new Error("Confirm-and-next must advance only after successful POST");
  markup = context.renderAction(item, {offer:fuzzyOffer,decision:"REVIEW"});
  if (!markup.includes("Цена применена") || !markup.includes("Цена готова к экспорту") || !markup.includes("Отменить подтверждение")) throw new Error("Successful fuzzy confirmation badge/revoke action is missing");
  if (!markup.includes("Склад: Склад из подтвержденного журнала… (значение сокращено)")) throw new Error("Confirmed state must display persisted warehouse evidence");

  const revoke = makeNode(["history-revoke-confirmation"], {decisionId:"e".repeat(32)});
  nodePool = [revoke];
  context.bind(result,item);
  await revoke.handlers.click();
  if (item.historyEffectiveDecision !== null || !context.renderAction(item, {offer:fuzzyOffer,decision:"REVIEW"}).includes("Сравнить и подтвердить")) throw new Error("Revoke must restore the candidate to unconfirmed comparison state");

  const compareStale = makeNode(["history-fuzzy-compare"], {rowId:sourceRowId,offerId:fuzzyOffer.offer_id});
  nodePool = [compareStale];
  context.bind(result,item);
  await compareStale.handlers.click();
  const staleAssertion = makeNode(["history-fuzzy-assertion"], {offerId:fuzzyOffer.offer_id});
  const staleConfirm = makeNode(["history-fuzzy-confirm"], {rowId:sourceRowId,offerId:fuzzyOffer.offer_id});
  nodePool = [staleAssertion,staleConfirm];
  context.bind(result,item);
  staleAssertion.checked = true;
  staleAssertion.handlers.change();
  staleFuzzy = true;
  await staleConfirm.handlers.click();
  if (context.state.sourcing.reviewDetailNavigation.sourceRowId !== sourceRowId || item.historyEffectiveDecision !== null) throw new Error("A stale fuzzy decision must refresh but remain on the current source row");

  item.historyEffectiveDecision = null;
  item.historyDecisionCandidates = [{...directEligible, confirmable:false, reason_code:"HISTORY_CANDIDATE_SOURCE_CONFLICT"}];
  const directItem = {...item, intent:{...item.intent, unit:""}};
  context.state.sourcing.reviewDetailNavigation = {sourceRowId,requestPending:false,showCompletion:false,showEarlierActionableHint:false};
  const directAssertion = makeNode(["history-direct-assertion"], {offerId:directOffer.offer_id});
  const directUnit = makeNode(["history-source-unit","history-direct-source-unit"], {offerId:directOffer.offer_id});
  directUnit.value = "шт";
  const directSelect = makeNode(["history-direct-select"], {rowId:sourceRowId,offerId:directOffer.offer_id,historyItemId:"item-1",title:directOffer.title,article:directOffer.article,manufacturer:directOffer.manufacturer,characteristic:directOffer.history_characteristic});
  directSelect.disabled = true;
  nodePool = [directAssertion,directUnit,directSelect];
  context.bind(result,directItem);
  const beforeDirect = postCount;
  await directSelect.handlers.click();
  if (postCount !== beforeDirect) throw new Error("Conscious alternative selection must not POST before the assertion checkbox");
  directAssertion.checked = true;
  directAssertion.handlers.change();
  if (directSelect.disabled) throw new Error("Checking the direct-selection assertion must enable the apply button");
  await directSelect.handlers.click();
  if (postCount !== beforeDirect + 1) throw new Error("Conscious alternative selection must POST exactly once");
  const directBody = postBodies.at(-1);
  if (directBody.confirmation_mode !== "EXPLICIT_MANUAL_HISTORY_SEARCH" || directBody.manual_history_ref.title !== directOffer.title || directBody.manual_history_ref.article !== directOffer.article) throw new Error("Conscious alternative selection must bind the displayed historical record");
  if (directBody.source_unit_override !== "шт") throw new Error("Conscious alternative selection must send the explicitly confirmed source unit");
  if (item.historyEffectiveDecision?.confirmation_basis !== "MANUAL_SEARCH_CONFIRMATION" || item.historyEffectiveDecision?.selection_kind !== "CONSCIOUS_ALTERNATIVE_HISTORY_PURCHASE") throw new Error("Conscious alternative selection must persist the manual-search authority");
  process.stdout.write("PASS: strong confirmation unchanged; fuzzy compare/assertion/two-step, no first-click POST, cancel, next-after-success, revoke, stale refresh, ambiguity wording, REJECT exclusion, direct alternative selection, no polling/storage\n");
}

runUiLifecycle().catch(error => { process.stderr.write(`${error.stack || error}\n`); process.exitCode = 1; });
