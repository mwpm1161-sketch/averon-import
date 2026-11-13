# B3.5b: первый изолированный VPS-пилот

Краткий чек-лист для включения уже интегрированного B3.5a runtime. Это однопроцессный пилот с live send width **1**. Документ не заменяет B1 provisioning и не разрешает запуск платных запросов сам по себе.

## До включения

- Зафиксировать текущую версию приложения, unit запуска, service user, AVERON_DATA_DIR, auth/proxy config и secret backend.
- Остановить запись на время согласованной резервной копии. Сохранить приложение/config и согласованный набор data, B1 ledger, result-evidence и execution storage. Проверить restore только на изолированной копии. Не копировать SQLite-файл во время записи и не подменять рабочий ledger старой копией после платного запуска.
- Использовать выделенного непривилегированного service user. Создавать/проверять защищённые каталоги от его имени; umask 077, directories 0700, files 0600. Проверить POSIX owner и mode через stat; код проверяет mode и symlink/reparse, но не подтверждает UID владельца.
- Разместить AVERON_DATA_DIR, AVERON_AI_DURABLE_LEDGER_ROOT, AVERON_AI_DURABLE_EVIDENCE_ROOT и AVERON_AI_DURABLE_EXECUTION_ROOT в отдельных выделенных каталогах. Канонизировать пути, исключить symlink и вложение друг в друга. Runtime явно отвергает overlap ledger/evidence; execution/data overlap проверяется оператором.
- Для первого пилота применять проверенную локальную Linux FS. В репозитории нет матрицы поддерживаемых FS; NFS/SMB и непроверенные сетевые/overlay mounts не считать поддержанными. На целевой FS проверить SQLite journal_mode=DELETE, synchronous=EXTRA, directory fsync и POSIX flock.
- Подготовить существующий B1 schema-v2 ledger утверждённой [B1 процедурой](ai_first_durable_coordination_b1.md) и [B2 dispatch setup](ai_first_durable_dispatch_b2.md). Не создавать его при старте приложения и не запускать миграцию автоматически. Проверить budget, quota scopes, provider RPM/TPM limits, B1 global concurrency и активный credential binding на нужные endpoint/model/project/credential generation. Секрет должен оставаться в существующем secret store.

## Переменные и запуск

Передать через защищённый service environment:

| Переменная | Назначение |
|---|---|
| AVERON_DATA_DIR | Workspace, review и существующие настройки приложения |
| AVERON_AI_FIRST_DURABLE_RUNTIME=1 | Явно открыть B3.5a lifespan composition |
| AVERON_AI_FIRST_UI_ENABLED=1 | Показать текущий AI-first интерфейс/API |
| AVERON_AI_FIRST_LIVE_ENABLED=1 | Разрешить Qwen mode; runtime требует этот флаг при старте |
| AVERON_AI_DURABLE_DISPATCH=1 | Обязательный B1 durable dispatch guard |
| AVERON_AI_DURABLE_LEDGER_ROOT | Существующий schema-v2 B1 ledger |
| AVERON_AI_DURABLE_EVIDENCE_ROOT | Выделенный private receipt/evidence root |
| AVERON_AI_DURABLE_EXECUTION_ROOT | Ранее provisioned private execution store |
| AVERON_AI_DURABLE_INSTALLATION_ID | Точный installation binding ledger и execution store |
| AVERON_AI_DURABLE_TENANT_ID | Tenant, для которого resolver допускает обработку |
| AVERON_AI_DURABLE_MAINTENANCE_ROOT | Опциональный B1 maintenance root, если он используется |

Проверить AVERON_AUTH_MODE, доверенные proxy headers, AVERON_ADMIN_USERS/учётные записи и секреты существующей production-конфигурации; этот этап их не переопределяет.

Запускать **один экземпляр приложения и один Uvicorn worker**. Сначала развернуть код с durable/UI/live flags выключенными. После проверки roots, B1 binding, восстановленной копии и startup barrier включить четыре обязательных feature/dispatch flags одним контролируемым изменением service environment и перезапустить процесс. Любая ошибка provisioning или recovery должна остановить startup; не обходить barrier. Fake OCR несовместим с включённой durable composition.

После разрешённого включения выполнить первый реальный запрос на одном небольшом проверенном PDF/странице от авторизованного внутреннего пользователя с явным подтверждением тарификации в существующем UI. Убедиться, что B1 reserve помещается в budget/quota. Контролировать расход по B1; ширину отправки оставить 1. В рамках согласованного пилотного лимита отдельное подтверждение для каждой страницы не требуется.

## Операторская проверка и остановка

- Вызвать существующий GET /api/admin/health как ADMIN. Поле durable_ai_first показывает только enabled, active, scheduler_active, admission_open и безопасный fatal_code; ledger, credential и суммы не раскрываются.
- Если scheduler_active=false, admission_open=false или fatal_code задан, прекратить новые OCR запуски. При _fatal не перезапускать job и не снимать owner fencing вручную; сохранить логи, B1 состояние, receipts и evidence для разбора.
- needs_reconciliation означает закрытые B1 scopes: остановить отправку и использовать утверждённую процедуру финансовой сверки. Не разблокировать scope вручную и не превращать unknown outcome в not-sent.
- storage_unverified: остановить rollout, сохранить исходное исключение/errno и состояние файлов; проверить права/владельца roots, SQLite journal, свободное место, FS и flock. ACL/storage guard не ослаблять.
- Для плановой остановки послать SIGTERM и ждать завершения lifespan drain. Stop timeout systemd должен превышать максимальную длительность активного request/settlement и запас на fsync/закрытие. Не убивать процесс и не освобождать lock вручную. При hard-kill сохранить storage и дождаться штатного B1/evidence startup recovery перед повторным admission.

## Backup и rollback

Для отката остановить admission, дождаться drain, сохранить текущие финансовые roots и отчёты, затем вернуть предыдущий проверенный артефакт приложения/config. Не откатывать ledger, receipts или evidence поверх последствий платных запросов. Если runtime уже создавал durable финансовые факты, приложение без совместимого B2 legacy-POST guard запускать нельзя. Для временного fail-closed rollback оставить AVERON_AI_DURABLE_DISPATCH=1, выключить AVERON_AI_FIRST_DURABLE_RUNTIME, UI и live Qwen; это сохраняет приложение доступным без разрешения legacy paid POST. Для возврата OCR сначала проверить ownership/fencing, receipts и startup recovery.

## Native Linux regression

Выполнять на native Linux runner/хосте с установленными зависимостями проекта и временными каталогами. Эти команды не отправляют Qwen запросы; не использовать production roots.

~~~bash
python -m pytest -q \
  tests/test_ai_first_b35a_runtime.py::test_fastapi_lifespan_durable_pdf_review_xlsx_acl_cancel_offline \
  tests/test_ai_first_b35a_runtime.py::test_runtime_live_composition_keeps_send_clamp_at_one \
  tests/test_ai_first_b35a_runtime.py::test_restart_resumes_persisted_safe_job_and_preserves_owner_fence \
  tests/test_ai_first_b35a_runtime.py::test_shutdown_retains_owner_lease_until_active_post_settles \
  tests/test_ai_first_b34b_crash.py::test_hard_killed_scheduler_recovers_without_another_post
~~~

~~~bash
python -m pytest -q \
  tests/test_ai_first_coordination.py::test_linux_fork_cannot_reuse_or_unlock_parent_lease \
  tests/test_ai_first_coordination_migrations.py::test_linux_fork_cannot_release_parent_maintenance_guard
~~~

Первый блок проверяет fake API/lifespan integration, runtime restart/recovery, owner fencing, live send clamp 1, hard-kill и shutdown. Второй блок выполняет реальные Linux fork/flock проверки. Результаты фиксировать только после выполнения на Linux; Windows skip не является Linux pass.

## Границы

Этот пилот использует текущий тестово маркированный AI-first XLSX export, а не production workbook-export contract. B5 old-binary egress gate, HA/multi-worker, scope-unblock/B6, retention/GC и увеличение concurrency сюда не входят.
