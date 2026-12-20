/* Modes for automatic 1C alternatives and explicit internet selections. */
const tenderMaterials = (() => {
  function sync() {
    const {modalPhase,modalContext,sourceMode} = state.sourcing;
    const before = ["before_run","failed"].includes(modalPhase);
    const excel = modalContext === "excel_tender";
    if (before || modalPhase === "closed") $(".sourcing-mode-controls").hidden = false;
    if (modalPhase === "closed") $("#web-location").value = "";
    const history = before && excel && sourceMode === "one_c_only";
    const internet = before && sourceMode === "web_search" && (excel || modalContext === "shared");
    $("#history-policy").hidden = !history;
    $("#history-auto-options").hidden = !$("#history-auto").checked;
    $("#web-policy").hidden = !internet;
    if (before && excel && !history && !internet) {
      $("#tender-sourcing-submit").textContent = state.excelTender.multiProviderEnabled
        ? "Сравнить поставщиков" : "Запустить подбор по выбранным строкам";
    }
    if (history) $("#tender-sourcing-submit").textContent = $("#history-auto").checked
      ? "Подставить варианты в Excel" : "Подобрать по карточкам";
    if (internet) {
      const pending = state.sourcing.pendingSourcing;
      const count = excel ? state.excelTender.selectedIds.size : pending?.rows?.filter(row => row.selected !== false).length ?? 1;
      $("#web-disclosure").textContent = `Яндекс получит наименования, модели, артикулы и производителей. До ${count} платных поисковых запросов. Совпадающие запросы выполняются один раз.`;
      if (excel) $("#tender-sourcing-submit").textContent = "Найти в интернете";
    }
    const status = $("#sourcing-history-status");
    status.parentElement.hidden = sourceMode === "web_search";
  }

  function options(mode) {
    if (mode === "web_search") return {location:$("#web-location").value.trim()};
    if (mode !== "one_c_only" || !$("#history-auto").checked) return {};
    return {automatic:{
      order:$("#history-order").value, count:Number($("#history-count").value),
      unit:$("#history-unit").value, max_age_days:Number($("#history-age").value) || null,
    }};
  }

  function automaticResult(run) {
    const {summary,run_id} = run;
    const policy = summary.automatic;
    const tender = state.excelTender;
    tender.selectedExportRunId = run_id;
    tender.selectedExportId = summary.export_id;
    if (run.artifact) tender.latestExports = [run.artifact, ...tender.latestExports.filter(item => item.export_id !== summary.export_id)];
    setSourcingModalPhase("project_result","excel_tender");
    $(".sourcing-mode-controls").hidden = true;
    $("#sourcing-subtitle").textContent = "Автоматическая подстановка · История 1С";
    const node = $("#sourcing-content");
    const direction = policy.order === "cheapest" ? "сначала дешёвые" : "сначала дорогие";
    const issues = run.rows?.filter(row => row.count < policy.count) || [];
    node.innerHTML = `<section class="material-summary">
      <b>Заполнено ${summary.positions_matched} из ${summary.positions_total} строк</b>
      <p>До ${policy.count} вариантов · ${direction} · ${escapeHtml(policy.unit === "source" ? "единицы из файла" : policy.unit)}${policy.max_age_days ? " · до " + policy.max_age_days + " дн." : ""}</p>
      <p>Вариантов в книге — ${summary.options_count}. Без цены — ${summary.positions_without_offers}. Исходный файл сохранён.</p>
      <button class="button primary" type="button" id="auto-download">Скачать Excel с вариантами</button>
      <p class="hint" role="status" id="auto-status"></p></section>
      ${issues.length ? `<details class="material-issues"><summary>Строки, где вариантов меньше · ${issues.length}</summary>${issues.map(row => `<p>Строка ${row.physical_excel_row} · ${escapeHtml(row.message || "Найдено " + row.count)}</p>`).join("")}</details>` : ""}`;
    $("#auto-download").onclick = async () => {
      const status = $("#auto-status");
      await downloadExcelTenderPriceExport(summary.export_id, status);
    };
  }

  const errors = {
    access:"Проверьте доступ ключа AI Studio к Yandex Search и Folder ID.",
    quota:"Лимит поиска исчерпан. Повторите позже.",
    unavailable:"Поисковый сервис временно недоступен.",
    timeout:"Время подбора истекло. Повторите поиск для этой строки.",
    invalid:"Не удалось разобрать ответ поисковой системы.",
  };

  function webResult(run, jobId = null) {
    const tender = state.excelTender;
    const excel = !jobId;
    const sources = new Map((excel ? tender.workspace.rows : run.sources).map(row => [row.source_row_id,row]));
    const rows = run.rows;
    const choices = {};
    let page = 0;
    setSourcingModalPhase("project_result",excel ? "excel_tender" : "shared");
    $(".sourcing-mode-controls").hidden = true;
    $("#sourcing-subtitle").textContent = "Поиск в интернете · Проверьте предложение на сайте продавца";
    const content = $("#sourcing-content");
    content.innerHTML = `<div class="web-summary">
        <b id="web-count" aria-live="polite"></b>
        <span>С вариантами · ${run.summary.positions_review} из ${rows.length}</span>
        <button id="web-export" class="button primary" type="button" disabled>Скачать выбранное</button>
      </div>
      <p class="hint">Цены в выдаче могут устареть. Введите проверенную цену в рублях за единицу строки или сохраните только ссылку. Остальные строки останутся в книге.</p>
      ${run.summary.limited ? '<p class="sourcing-warning">Часть дополнительных карточек не поместилась в историю. Для расширенной выдачи выделите меньше строк.</p>' : ""}
      <div class="web-navigation"><button class="button secondary" type="button" id="web-prev" aria-label="Предыдущая позиция">←</button>
      <select class="select" aria-label="Перейти к позиции" id="web-row"></select>
      <button class="button secondary" type="button" id="web-next" aria-label="Следующая позиция">→</button></div>
      <div id="web-cards"></div><p class="sourcing-warning" role="status" id="web-message" hidden></p>`;
    const select = $("#web-row");
    const save = $("#web-export");
    const message = $("#web-message");
    const cards = $("#web-cards");

    function refresh() {
      const selected = Object.keys(choices).length;
      $("#web-count").textContent = `Выбрано ${selected} из ${rows.length}`;
      save.disabled = !selected;
      select.replaceChildren(...rows.map((entry,i) => {
        const id = entry.source_row_id;
        const mark = choices[id] ? "✓ " : !entry.cards.length ? "— " : "";
        return new Option(`${mark}${entry.physical_excel_row} · ${sources.get(id).name}`, String(i));
      }));
      select.value = String(page);
      $("#web-prev").disabled = page === 0;
      $("#web-next").disabled = page === rows.length - 1;
    }

    function show(i) {
      page = i;
      const entry = rows[i];
      const id = entry.source_row_id;
      const row = sources.get(id);
      const choice = choices[id];
      const unit = row.raw_unit || "ед.";
      const canPrice = !excel || (row.quantity_trusted && row.unit_basis?.trusted && !["package","set"].includes(row.unit_basis.dimension));
      refresh();
      cards.innerHTML = `<div class="material-source"><b>${escapeHtml(row.name)}</b>
        <small>${escapeHtml([row.model,row.article,row.manufacturer,row.quantity_raw || row.quantity,unit].filter(Boolean).join(" · "))}</small></div>
        ${entry.cards.map((card,index) => {
          const selected = choice?.index === index;
          let link;
          try { link = new URL(card.url); } catch { return ""; }
          if (!["https:", "http:"].includes(link.protocol)) return "";
          return `<article class="web-card ${selected ? "chosen" : ""}">
            <div><a target="_blank" rel="noopener noreferrer" href="${escapeHtml(link.href)}">${escapeHtml(card.title)} ↗</a>
            <small>${escapeHtml(link.hostname)}</small></div>
            <p>${escapeHtml(card.excerpt)}</p>
            ${card.check ? `<small class="web-check">Проверьте ${escapeHtml(card.check)} по ссылке</small>` : ""}
            <div class="web-actions"><button type="button" class="button ${selected ? "primary" : "secondary"}" data-index="${index}" aria-pressed="${selected}">${selected ? "Снять выбор" : "Выбрать"}</button>
              ${card.price_hint ? `<span>В выдаче ≈ ${escapeHtml(card.price_hint)} ₽/${escapeHtml(unit)}</span>` : ""}
              ${selected && canPrice ? `<label>Проверенная цена, ₽/${escapeHtml(unit)} <input class="input" inputmode="decimal" maxlength="16" id="web-price" value="${escapeHtml(choice.confirmed_price)}" placeholder="Без цены"></label>` : ""}
              ${selected && !canPrice ? "<span>Проверьте количество и единицу. Сохраним название и ссылку.</span>" : ""}
            </div></article>`;
        }).join("") || `<p class="sourcing-warning">${errors[entry.error] || "Нет подходящих предложений. Уточните марку или регион."}</p>`}`;
      cards.querySelectorAll("button[data-index]").forEach(button => button.onclick = () => {
        const index = Number(button.dataset.index);
        if (choice?.index === index) delete choices[id];
        else choices[id] = {index,confirmed_price:""};
        show(i);
        cards.querySelector("#web-price")?.focus({preventScroll:true});
      });
      const price = cards.querySelector("#web-price");
      if (price) price.oninput = () => { choice.confirmed_price = price.value.trim(); };
    }
    $("#web-prev").onclick = () => show(page - 1);
    $("#web-next").onclick = () => show(page + 1);
    select.onchange = () => show(Number(select.value));
    save.onclick = async () => {
      message.hidden = true;
      save.disabled = true;
      try {
        for (const [id,choice] of Object.entries(choices)) {
          const value = choice.confirmed_price;
          if (value && (!/^\d{1,9}([,.]\d{1,6})?$/.test(value) || Number(value.replace(",",".")) <= 0)) {
            show(rows.findIndex(row => row.source_row_id === id));
            throw new Error("Укажите положительную цену или оставьте поле пустым.");
          }
        }
        if (excel) {
          if (tender !== state.excelTender || tender.workspace?.tender_id !== run.tender_id) return;
          tender.selectedExportRunId = run.run_id;
          await exportTenderSelection(choices, message);
        } else {
          const response = await api(`/api/sourcing/web/${encodeURIComponent(jobId)}/export`, {
            method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(choices),
          });
          const link = document.createElement("a");
          link.href = URL.createObjectURL(await response.blob());
          link.download = "Подбор в интернете.xlsx";
          link.click();
          setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        }
      } catch (error) {
        message.hidden = false;
        message.textContent = error.message || "Не удалось создать файл.";
      } finally { save.disabled = !Object.keys(choices).length; }
    };
    show(0);
  }

  async function shared(pending) {
    const sourcing = state.sourcing;
    const generation = ++sourcing.requestGeneration;
    const current = () => sourcing === state.sourcing && generation === sourcing.requestGeneration;
    const selected = pending.kind === "row" ? [pending.row] : pending.rows.filter(row => row.selected !== false);
    const rows = selected.map(row => ({
      name:String(row.name || row.title || row.source_text || row.article || row.code || row.type_mark || row.model || ""),
      model:String(row.type_mark || row.model || ""), article:String(row.article || row.code || ""),
      manufacturer:String(row.manufacturer || ""), raw_unit:String(row.unit || ""), quantity:String(row.quantity || ""),
    }));
    setSourcingModalPhase("running","shared");
    $("#sourcing-subtitle").textContent = "Ищем в интернете";
    $("#sourcing-content").innerHTML = '<div class="sourcing-loading"><span class="spinner"></span><b id="web-progress">Запускаем поиск</b></div>';
    try {
      const job = await api("/api/sourcing/web", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({rows,...options("web_search")}),
      });
      while (current()) {
        const status = await getJobForPolling(job.id);
        if (!current()) return;
        if (status.status === "completed") return webResult(status.result,job.id);
        if (!["queued","running"].includes(status.status)) throw new Error(status.error || "Поиск прерван.");
        $("#web-progress").textContent = `Обработано ${status.current || 0} из ${rows.length}`;
        await new Promise(resolve => setTimeout(resolve,1000));
      }
    } catch (error) {
      if (!current()) return;
      setSourcingModalPhase("failed","shared");
      $("#sourcing-subtitle").textContent = "Поиск не выполнен";
      $("#sourcing-content").textContent = error.message;
    }
  }

  return {sync,options,automaticResult,webResult,shared};
})();
