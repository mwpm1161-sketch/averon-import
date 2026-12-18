# Отчёт проверки Averon Import 1.0.0-rc1

## Проверенное окружение

- Linux x86_64 (контейнер разработки);
- Python 3.13;
- Tesseract OCR 5.5.0;
- языки `rus` и `eng`;
- исходный документ: рабочая документация ОВиК, 58 страниц.

## Автоматические тесты

Запущены модульные и интеграционные тесты:

- разбор диапазонов страниц;
- нормализация размеров, единиц измерения и чисел;
- формирование Excel с выбранными столбцами;
- наличие подписи разработчика на листе сведений;
- обнаружение девяти столбцов на реальной странице спецификации.

Результат: **8 тестов пройдено**.

## Сквозной функциональный тест

Проверена цепочка:

```text
загрузка PDF → изображение страницы → OCR → сохранение результата → экспорт XLSX
```

Результаты:

- PDF принят: 58 страниц, около 5,6 МБ;
- автоматический поиск корректно предложил страницы спецификации **18-58**;
- страницы 18-20 обработаны при 300 DPI;
- найдено 52 непустые строки;
- 32 строки получили статус «Распознано»;
- 19 строк получили статус «Требует проверки»;
- 1 строка получила статус «Не распознано»;
- ошибок обработки страниц: 0;
- время обработки трёх страниц в тестовом окружении: около 10 секунд;
- сформирован корректный XLSX-архив с листами «Спецификация» и «Сведения»;
- проверена запись выбранных столбцов, числового количества и строки
  «Андриянов Степан Владимирович - НВСС».

## Что эти цифры не означают

Статусы основаны на уверенности OCR и структурных проверках. Это **не измерение фактической точности относительно вручную подготовленного эталонного Excel**. Для расчёта точности наименований, марок, количества и единиц измерения потребуется эталон, проверенный инженером-сметчиком.

## Вывод

Версия является рабочим релиз-кандидатом для пилотной эксплуатации на спецификациях текущей формы. Перед промышленным внедрением рекомендуется:

1. проверить весь диапазон 18-58;
2. подготовить эталонный Excel минимум для 3-5 документов;
3. измерить ошибки критических полей;
4. согласовать регламент обязательной проверки строк;
5. собрать Windows-версию на целевом компьютере.

---

**Разработчик: Андриянов Степан Владимирович - НВСС**


## Регрессионная проверка 1.0.0-rc5

- OCR переведён с `Output.DATAFRAME` на `Output.DICT`; библиотека pandas не требуется.
- Распознавание страницы 18 выполнено при принудительно отключённой поддержке pandas: 19 строк, ошибок страниц нет.
- Распознавание страниц 18–20: 52 строки, ошибок страниц нет.
- Автоматические тесты: 9 пройдено, 1 пропущен.


## Проверка 1.0.0-rc7

Проверены оба программных пути OCR. В тестовом Linux-окружении для точного пути использовались доступные локальные модели Tesseract через `AVERON_BEST_TESSDATA_DIR`; скачивание официальных `tessdata_best` выполняется уже на Windows скриптом установки.

Результат обработки страниц 18–20 при 350 DPI в точном конвейере:

- 52 строки;
- 46 строк со статусом «Распознано»;
- 6 строк со статусом «Требует проверки»;
- ошибок страниц: 0;
- типы: 39 позиций, 11 компонентов, 1 раздел, 1 система;
- время тестового прогона: около 19 секунд;
- создан корректный `.xlsx`;
- автоматические тесты: 13 пройдено, 1 интеграционный тест пропущен при отсутствии внешнего образца.

Сравнение с экспортом rc5 показало заметное исправление типовых строк: «приточная установка», «моноблочная», «фильтр», «гибкие вставки», «щит управления», «диф. реле давления», «датчик канальной температуры», производитель «Арктика», единицы `шт.`, `компл.`, `м²`. Короткие системные обозначения, отдельные артикулы и мелкие примечания всё ещё требуют проверки инженером.

## Проверка исправления rc7

Исправлен Windows-специфичный сбой точного режима, при котором `pytesseract`
передавал кавычки из аргумента `--tessdata-dir` как часть пути. В результате
Tesseract пытался открыть файл вида `tessdata_best"/rus.traineddata`.

Новая реализация передаёт каталог моделей через временную переменную процесса
`TESSDATA_PREFIX` без кавычек. Системные настройки Windows не изменяются, а
исходное значение окружения восстанавливается после каждого вызова OCR.

Проверки:

- 14 модульных тестов пройдено, 1 интеграционный тест пропущен без образца;
- точный OCR успешно обработал страницу 19 текущего PDF;
- распознано 22 строки, ошибок страницы — 0;
- каталог моделей намеренно размещался в пути с пробелами и кириллицей;
- первая позиция распознана как «Воздуховод 1000×700 из оцинкованной стали толщ. 0,7 мм».


## Validation — 1.0.0-rc9 pilot candidate

Проверки candidate выполнены в Windows developer environment. Production, tag и server не изменялись.

- Account/auth/capabilities: **85 passed**.
- Human Review confirmations and absence: **56 passed**.
- 1C import, ownership, activity/concurrency and UI: **59 passed**.
- 1C sourcing, sourcing UI/runtime, jobs and workspace history: **261 passed**.
- Release tooling: **4 passed**.
- Full pytest: **1314 passed, 3 failed, 2 skipped**. Единственные сбои — известные environment-dependent тесты `test_local_profile_resolves_tesseract_adapter`, `test_settings_processing_mode_influences_resolver` и `test_local_mode_rejects_cloud_llm_combination`; в этом окружении системный Tesseract намеренно отсутствует.
- `python -m compileall averon_import`: **PASS**.
- `node --check averon_import/static/app.js`: **PASS**.
- `node tests/js/one_c_history_lifecycle.cjs averon_import/static/app.js`: **PASS**; выполнен USER/ADMIN lifecycle regression на реальных функциях `app.js`.
- Release builder `--verify`: **PASS**, archive manifest и состав проверены, 141 packaged files.
- Повторная release build в отдельный output: **PASS**; ZIP SHA-256 двух архивов совпал, внешние manifests идентичны.
- `git diff --check`: **PASS**.

## Validation — 1.0.0-rc10 candidate

Candidate checks were run in the Windows developer environment with an isolated `AVERON_DATA_DIR`; production and live provider systems were not accessed.

- ETM iPRO focused tests: **77 passed**.
- Provider runtime focused tests: **24 passed**.
- Required combined ETM and provider-runtime gate: **101 passed**.
- Date-sensitive 1C routing age tests: **4 passed** with deterministic test-local dates; 1C runtime behavior was not changed.
- Release tooling tests: **4 passed**.
- Full `pytest -q`: **1328 passed, 3 failed, 2 skipped**. The only failures were the known Tesseract-dependent tests `test_local_profile_resolves_tesseract_adapter`, `test_settings_processing_mode_influences_resolver` and `test_local_mode_rejects_cloud_llm_combination`; system Tesseract is intentionally absent.
- `python -m compileall averon_import`: **PASS**.
- `node --check averon_import/static/app.js`: **PASS**.
- `git diff --check`: **PASS**.
- Release builder `--verify`: **PASS**, **141 packaged files**.
- Second deterministic build: **PASS**; the release and reproduction ZIPs and external manifests are identical.
- No live ETM requests were made during validation.

## Production deployment — 1.0.0-rc11 (2026-12-03)

Выпуск завершён владельцем вручную через SSH. Этот production closeout основан на подтверждении владельца; deployment-команды из локальной сессии Codex не выполнялись.

- Release: commit `11d7cab3248f79ccc9507e970ba1a6848ec24826`, version `1.0.0-rc11`; SHA-256 проверенного архива `BF04739D503E7EF7799792AC884F80C4EFDEB0A8563D408B690176E887391E00`.
- `averon.service` и `caddy.service` — **active**; `WorkingDirectory=/opt/averon/pilot-rc11-11d7cab3248f`.
- Преддеплойный backup сохранён и проверен: `/opt/averon/backups/averon-rc11-predeploy-20261202T121358Z/averon-predeploy.tar.gz`, SHA-256 `d16afac53f8f6b1b07095c5f0fd5f0bfb192309e5068492e52a2a29556c28f6e`. Предыдущий release сохранён.
- Все пять проверенных рабочих SQLite БД: `integrity_check` **OK**.
- Caddy: конфигурация **valid**, настроен только домен `averon.nvss-home-new.ru`, `unscoped_routes=0`; владелец подтвердил доступность внешнего сайта.
- Owner smoke: авторизация, ручной выбор исторических закупок, отображение валюты и экспорт Excel — **PASS**. Валюта организации `RUB`; `structure_ai_enabled=false`.
- Принят временный 1С snapshot: 80 номенклатур, 107 событий, 198 строк, 1 031 373,65 ₽ с НДС. Полную актуальную выгрузку загрузят сметчики позднее; повторный импорт в рамках выпуска не выполнялся.
- Smoke не выполнял платные запросы Qwen Vision и не синхронизировал каталог ETM iPRO. Проверка SQLite включала БД каталога ETM iPRO.
- Исходники не менялись, rc11 не пересобирался; полный regression suite повторно не запускался.

**Статус выпуска: завершён.** Длительность простоя владельцем не указана.
