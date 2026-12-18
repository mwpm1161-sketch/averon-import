# Averon Import rc11 — сверка фактического production

Дата проверки: 2026-12-02 (Europe/Moscow). Проверка выполнена read-only. Production не изменялся; сервис не останавливался; деплой, миграции, push и платные запросы не выполнялись.

## Результат

Текущий production — чистый linked worktree коммита 7c3e873844ff1e3ae5e115b1711d7459fc3caf11 (pilot-v1.5-138-g7c3e873). Production runtime совпадает с Git tree этого коммита. Незакоммиченных или неотслеживаемых production-исходников нет.

Предупреждение о 31 из 141 checksum объясняется устаревшим RELEASE_MANIFEST.sha256, а не изменениями на сервере: все 31 фактических файла побайтно совпали с blob коммита 7c3e873. Manifest был создан коммитом 2c1d0cf013eefd5d94b2e1a529a933fdbf05fc7c 2026-09-30 для rc10, после чего Git worktree production продвинулся до 7c3e873, а manifest не обновили.

## Состав и стабильность production-снимка

- В manifest 141 запись: 141 присутствует, отсутствующих файлов — 0.
- 31 SHA manifest не совпадает с фактическим SHA файла; для каждого B (production) = A (7c3e873).
- В production Git tree есть ещё 274 tracked-файла, не перечисленных в старом manifest; это не неотслеживаемые production-изменения. Git status чистый, дополнительных файлов со стороны worktree — 0.
- Снимок содержит 202 исходных/проектных файла: averon_import/, run.py, requirements.txt, старый manifest и два документа проекта. Два удалённых инвентаря SHA-256 совпали по 202/202 файлам; изменённых/добавленных/удалённых между снимками — 0.
- Фактический runtime source (199 файлов) входит в archive manifest rc11; архив rc11 проверен ранее: 255/255 записей совпали, пропусков и лишних файлов нет. SHA-256 release archive rc11: BF04739D503E7EF7799792AC884F80C4EFDEB0A8563D408B690176E887391E00.
- Сравнение production source и Git tree 7c3e873: 0 семантических текстовых отличий. Единственная raw-byte разница — EOL manifest: на production 141 строка LF, Windows Git archive 141 строка CRLF; после нормализации текст совпадает. Это единственный newline-only diff.
- .git — служебный pointer linked worktree, не копировался. Credentials, .env, БД и пользовательские документы не копировались.
- В production-source/ сохранена локальная копия фактических runtime-исходников; её SHA повторно сверены с сервером.

## Происхождение и сравнение A/B/C

- A = 7c3e873844ff1e3ae5e115b1711d7459fc3caf11.
- B = байты файлов read-only production-снимка.
- C = 11d7cab3248f79ccc9507e970ba1a6848ec24826 (release/1.0.0-rc11).
- B=A для всех 31 строк. RC11 содержит A в своей истории: merge commit 273b25f6d3caf76f4257797fba83b650c2702a07 имеет родителя ровно 7c3e873.
- Для 19 из 31 файлов B=C — побайтное совпадение. Для оставшихся 12 файлов B=A, а C — более поздний код rc11; это не потерянный production-only patch. В CSV для всех 31 файлов приведены manifest SHA, production SHA, base SHA, rc11 SHA, вывод A/B/C, классификация и профильные тесты.
- Среди байт-идентичных файлов: services/jobs.py, services/ocr/yandex_vision.py, services/secrets.py, core/unit_normalization.py, ETM iPRO client/provider и основные sourcing-модули.
- Среди 12 изменённых rc11 файлов: AI provider (ограниченное чтение ответа), wiring main.py и app_settings.py, модель/репозиторий/сервис/импортёр истории 1С, sourcing-провайдер истории 1С и UI. Они содержат post-base функции rc11, а не production hotfix.
- Профильное покрытие кандидата: Qwen response safety — test_qwen_structured.py; auth — test_auth_roles.py; настройки/RUB — test_app_settings.py, test_one_c_history_currency_setting.py; импорт истории — test_one_c_history_import.py, test_one_c_history_structure_plan.py, test_one_c_history_activity.py, test_one_c_history_sourcing.py; UI lifecycle — файлы tests/js/one_c_history_lifecycle.cjs, manual_tender_history_decisions.cjs, manual_tender_history_search.cjs, multi_provider_ui_lifecycle.cjs. Эти тесты здесь повторно не запускались.
- В двух локальных worktree (b34a-review-fixes-2, b34b-accepted-baseline, HEAD 1e2a1b11cf56780f35298e08e8b978d6c379c435) находятся одинаковые незакоммиченные правки: coordination.py, durable_dispatch.py, durable_job_store.py, tests/test_ai_first_b33_atomic_gate.py, tests/test_ai_first_b34a_lifecycle.py; также untracked review-output/ и tests/test_ai_first_b34a_final_closure.py, tests/test_ai_first_b34a_review_fixes.py, tests/test_ai_first_b34a_terminal_integrity.py. Это отдельная локальная работа; таких правок нет в production commit 7c3e873, поэтому они не являются пропущенными production hotfix. Worktree оставлены нетронутыми и не включались в артефакты.

## Функциональные области

- **AI-first и durable lifecycle:** rc11 наследует фактическую production-базу 7c3e873; diff production source → rc11 не показывает изменений под services/ai_first/. Отдельные незакоммиченные B34 lifecycle изменения существуют только в локальных worktree, см. выше.
- **OCR:** services/ocr/yandex_vision.py побайтно совпадает с production. Никаких OCR-specific production hotfix в 31 строке нет.
- **История закупок 1С и финансовые инварианты:** rc11 включает post-base реализацию истории и UI. Профильные тесты покрывают повторный импорт/idempotency, иерархию строк, единицы, валюту, tax/VAT и review неопределённых документов. Release report сообщает успешные focused 1С/UI проверки; полный набор тестов здесь не запускался.
- **ETM iPRO:** client и provider в production и rc11 побайтно совпадают.
- **Авторизация и настройки:** production secrets/jobs остаются побайтно прежними; main.py и настройки rc11 расширены для 1С, а роли и trial-safety покрыты профильными тестами.

## Durable runtime и журнал

- AVERON_AI_FIRST_DURABLE_RUNTIME отсутствует в environment сервиса averon; durable runtime не активирован и в рамках этой проверки не включался.
- Финальный read-only запрос к общему error-level journal за последние 30 минут вернул 0 JSON-событий; к unit averon — также 0. Поэтому реальной записи, которую можно было бы связать с приложением, OCR, сетью или auth, на момент проверки нет.
- Ранее полученное wc -l = 1 соответствовало текстовому sentinel -- No entries --, а не одной записи журнала. Raw JSON-запрос подтвердил отсутствие записей.

## Тестовый статус и решение о развёртывании

По переданному отчёту rc11: полный regression — 4,445 passed, 6 skipped, 33 failed. Из 33: 28 воспроизводятся на production baseline, 3 требуют отсутствующий в локальной Windows среде Tesseract, 1 CSS failure исправлен только на уровне теста, 1 auth-health нестабилен. Переданы также focused результаты: core/auth 171 passed; 1С UI 10 passed; JS 23 passed, 1 skipped; compileall, node check, release verify и archive smoke — PASS. Эта проверка подтверждает происхождение и сохранность source, но не повторяет тесты.

Вывод: признаков уникального server-side исправления, отсутствующего в rc11, не найдено; действующий production source основан на 7c3e873 и входит в историю rc11. Проблема predeploy checksum — stale manifest. По сохранению production-кода rc11 выглядит приемлемо; однако из-за 33 известных ошибок в полном regression безусловно объявить релиз «зелёным» нельзя — перед deploy следует принять/триажировать эти известные baseline/environment/auth failures и пройти штатный authenticated smoke. В рамках текущей задачи deploy не выполнялся.

Минимальное исправление диагностики: при проверке сравнивать фактический production tree с корректным manifest конкретного release artifact (rc11), а не со старым in-place rc10 manifest. Повторно сформировать/проверить release manifest следует в release pipeline. Изменять исходники rc11 или накладывать 31 старый файл не требуется. AVERON_AI_FIRST_DURABLE_RUNTIME оставить отсутствующим/выключенным.

## Артефакты

- production-source.zip — точная read-only копия исходников production и двух необходимых project docs.
- manifest-31-mismatches.csv — полные SHA-256 и классификация всех 31 расхождений.
- production-vs-7c3e873.patch — пустой semantic source diff; EOL-only отличие manifest описано выше.
- production-vs-rc11.patch — diff направления C (rc11) → B/A (production/base), source paths.
- tracked-files-absent-from-manifest.txt — 274 tracked files вне старого manifest.
- production-source-hash-snapshot-1.tsv, production-source-hash-snapshot-2.tsv — два стабильных серверных инвентаря SHA-256.
- production-vs-7c3e873.diff-summary.txt — машинная сводка сравнения.

### Таблица 31 файлов

| Файл | SHA-256 production (B=A) | rc11 (C) | Классификация | Профильные тесты/сверка |
|---|---|---|---|---|
| averon_import/ai/provider.py | fbe160505ecf358a314992af835503514559169a92e650eaf8fc9fced650b0c7 | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_qwen_structured.py<br>tests/test_ai_pipeline.py |
| averon_import/core/unit_normalization.py | bc6760b3c3f6d6f1519e00d7fc32073cb8c859228d9fef444c5e22e317b4521b | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/main.py | d757438fe3f28a5f83d961bbbc675ed2e27534838867c7f8c83233bf42fd7b2d | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_auth_roles.py<br>tests/test_one_c_history_activity.py<br>tests/test_one_c_history_qwen_trial_safety.py |
| averon_import/services/app_settings.py | 0bcf38909476ad7c39d9ab2abde24a327a31078cfec3826940f92186c77cc3e9 | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_app_settings.py<br>tests/test_one_c_history_currency_setting.py<br>tests/test_one_c_history_qwen_trial_safety.py |
| averon_import/services/jobs.py | f6f8132e5cfcf82737ad05248be6638732bcecb3ac077db430c23e581ad3fac5 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/ocr/yandex_vision.py | 8256e419616abd8118cd7fb6c266fa25e8535ab3ec45004219f9f36276cc143e | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/one_c_history/models.py | 539109f36c6aa590d1f0b336e0f11029686b9b5b64e667f787aec3da820331da | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_one_c_history_import.py<br>tests/test_one_c_history_activity.py<br>tests/test_one_c_history_currency_setting.py<br>tests/test_one_c_history_sourcing.py<br>tests/test_one_c_history_structure_plan.py |
| averon_import/services/one_c_history/read_model.py | 8338c3796bc8bed6f36ca3c846a1f1d3c5eb9b279410f227bfbbad09d9640fba | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_one_c_history_import.py<br>tests/test_one_c_history_activity.py<br>tests/test_one_c_history_currency_setting.py<br>tests/test_one_c_history_sourcing.py<br>tests/test_one_c_history_structure_plan.py |
| averon_import/services/one_c_history/repository.py | b8eb293610f432a99c6b20bedf592533f08f1d95243dd8149a80117a70bf9859 | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_one_c_history_import.py<br>tests/test_one_c_history_activity.py<br>tests/test_one_c_history_currency_setting.py<br>tests/test_one_c_history_sourcing.py<br>tests/test_one_c_history_structure_plan.py |
| averon_import/services/one_c_history/service.py | cf84f29158a403210a13c89b4e7edb45351cf4b0052a424a07c49404b56e50f5 | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_one_c_history_import.py<br>tests/test_one_c_history_activity.py<br>tests/test_one_c_history_currency_setting.py<br>tests/test_one_c_history_sourcing.py<br>tests/test_one_c_history_structure_plan.py |
| averon_import/services/one_c_history/xlsx_import.py | 76dee2e60186c0ff15d9a9eed7dd6a28ebbd0a1ec99be276a537e6b110f28ccb | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_one_c_history_import.py<br>tests/test_one_c_history_activity.py<br>tests/test_one_c_history_currency_setting.py<br>tests/test_one_c_history_sourcing.py<br>tests/test_one_c_history_structure_plan.py |
| averon_import/services/secrets.py | 079073a66f94d8c7c3793bb81a0813e8d20d80e9773d3d875ae6ee03e19f6ffe | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/cache.py | 7b48c9b6800cfa9104ee350331fd23a0358870ed599fd45eb6927a40347b0f77 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/matching.py | 0196cbdee71582e6aa9571c3c359e5991518a579b1551c7c003211c28e623d61 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/models.py | 76a66d2dc27bccc529d5b954807015babdfd77b366fafaae32669d9f3abee5dc | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/product_understanding.py | ab5723c068545001da341406211d91c3079a762d1f45ad51713c8000c5ec0da7 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/providers/demo_store_http.py | b1bfa86f7a264c4ef8a3ec3c46b6e2cc757dfcd6a2a4820efc7755832cce3fff | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/providers/etm_ipro/client.py | 27483094af9a2ff37e07e068e03a1c3f62b18bee8188d24daa8dbdd8a655d601 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/providers/etm_ipro/provider.py | ea32daae579ece18c368358f14a8feb5eb649d5283515f4d47adce93d72eb0c5 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/providers/lemana_b2b/client.py | 2eb89e7cde9e288c78cc921357afdbf89790171844062343cd7a01177ed83575 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/providers/lemana_b2b/provider.py | d994a8a4cc88d268b472a39c44904fb9c78f21473db60a45c576c370cfaf528a | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/providers/one_c_history.py | b59612fe979ed093c191ac9f04168ecb694950e60dca155ec469ec778eb83b6e | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/test_one_c_history_sourcing.py<br>tests/test_one_c_history_currency_setting.py |
| averon_import/services/sourcing/run_history.py | c1f9e8c7734682de811f48de3997ddacf3bd4e9f563a48684769adc41e297d76 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/runtime.py | 797a5336ebb551b25f453ca8bd85926f1bc35c81942c538970d3ed61335b55de | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/service.py | 3b5cc4b4d1f87d466f12ed75f6373dee380e2d198b5e2b8301487f5450109e37 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/services/sourcing/validation.py | 08871fe8372da062d466ab053f75bc64774bb71d1b1655b02995a9ba26229983 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| averon_import/static/app.js | 15e27826b116b41564cda75934e29c91333953a2934787c9f344ba1bfe4b5fdc | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/js/one_c_history_lifecycle.cjs<br>tests/js/manual_tender_history_decisions.cjs<br>tests/js/manual_tender_history_search.cjs<br>tests/js/multi_provider_ui_lifecycle.cjs |
| averon_import/static/styles.css | 1581a95ff52c6eb0520563738833a02c5be5b645a5f2664204dfeedddf95b0d0 | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/js/one_c_history_lifecycle.cjs<br>tests/js/manual_tender_history_decisions.cjs<br>tests/js/manual_tender_history_search.cjs<br>tests/js/multi_provider_ui_lifecycle.cjs |
| averon_import/templates/index.html | 543f2c68adae44a4eacf60702e66dc269fdccefd5ffb411d8e5a71e68de21ad2 | B≠C | Production change replaced by equivalent or improved rc11 implementation | tests/js/one_c_history_lifecycle.cjs<br>tests/js/manual_tender_history_decisions.cjs<br>tests/js/manual_tender_history_search.cjs<br>tests/js/multi_provider_ui_lifecycle.cjs |
| docs/AI_CONFIGURATION.md | 8f7e8ad43df02a5481f6b07945ad44e9e18c7d2c27106316661475aa4a666d34 | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |
| docs/PERFORMANCE_REVIEW.md | bceb3c7ba20d4bc4ce31e6e3b33c79a50bc97caf625071c939d703293c0cb7bf | B=C | Production change already present in rc11 | Дифференциальные тесты не требуются: B и C побайтно идентичны. |


## Итоговое закрытие production-релиза (2026-12-03)

Этот раздел добавлен после ручного завершения выпуска владельцем через SSH. Статус «deploy не выполнялся» выше относился к моменту подготовки исходного отчёта и более не является итоговым.

- Выпущен `1.0.0-rc11`, commit `11d7cab3248f79ccc9507e970ba1a6848ec24826`; SHA-256 исходного проверенного архива `BF04739D503E7EF7799792AC884F80C4EFDEB0A8563D408B690176E887391E00`.
- Владелец подтвердил `averon.service=active`, `caddy.service=active` и `WorkingDirectory=/opt/averon/pilot-rc11-11d7cab3248f`.
- Преддеплойная резервная копия сохранена и повторно проверена владельцем: `/opt/averon/backups/averon-rc11-predeploy-20261202T121358Z/averon-predeploy.tar.gz`, SHA-256 `d16afac53f8f6b1b07095c5f0fd5f0bfb192309e5068492e52a2a29556c28f6e`. Предыдущий release сохранён.
- Все пять проверенных рабочих SQLite БД прошли `integrity_check`.
- Конфигурация Caddy прошла `validate`; единственный настроенный домен — `averon.nvss-home-new.ru`, `unscoped_routes=0`. Владелец подтвердил доступность внешнего сайта.
- Настройки истории: валюта `RUB`, `structure_ai_enabled=false`. Владелец подтвердил успешную авторизацию, ручной выбор исторических закупок, отображение валюты и экспорт Excel.
- Временно используется согласованный snapshot из 80 номенклатур и 107 закупочных событий (198 исходных строк, сумма с НДС 1 031 373,65 ₽). Полную актуальную выгрузку впоследствии загрузят сметчики; в рамках закрытия релиза повторный импорт не выполнялся.
- Платные запросы Qwen Vision во время smoke-тестов не выполнялись. ETM iPRO БД вошла в число пяти проверенных SQLite БД; синхронизация с поставщиком не запускалась.
- Исходный код не менялся, релиз не пересобирался. Дополнительных действий на сервере после подтверждения владельца не выполнялось.

**Итог:** выпуск rc11 завершён владельцем вручную; внешний доступ открыт через Caddy. Длительность простоя в подтверждении владельца не указана.



