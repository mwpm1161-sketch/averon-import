# 1C history offline benchmark

`gold_v1.json` is the versioned gold dataset. It describes compact synthetic
workbooks as worksheet grids plus expected imported events, source row roles,
reason codes, and history lookup outcomes. The runner creates `.xlsx` files in
temporary directories; binary workbook fixtures are not duplicated in the repo.

Run from the repository root:

```powershell
python scripts/one_c_history_benchmark.py
```

The runner uses only local parser/import/sourcing code and temporary SQLite
databases. It does not contact Qwen or any other service. The `qwen_suggestion_v1`
schema is intentionally inert: it permits proposed structural roles and
field-to-column references only, requires human review, and rejects additional
fields. It carries no source values or financial overrides. The offline
validator resolves every evidence coordinate and mapped header against the
exact XLSX bytes after checking the source SHA-256. Unknown headers and
non-header roles remain in human review.

To inspect a saved suggestion against its original XLSX:

```powershell
python scripts/one_c_history_qwen_suggestion.py report.xlsx suggestion.json
```

After a person has reviewed and confirmed a single-header flat mapping, the
optional `--confirm` mode re-runs it through the deterministic parser and
returns its row-ledger result. This is parse-only: it creates no snapshot and
cannot activate anything. Grouped, multi-section, and non-header proposals stay
in manual review in this substage. No Qwen API or other network call is used.

The gold set retains the original ten P4.1 cases and adds two unfamiliar report
structures. The runner expects both unfamiliar imports to fail with a
diagnostic instead of publishing a partial snapshot.

For each lookup the report includes the selected offer and candidates with
their price, currency, and the source event row resolved from the offer's event
identifier. Gold expectations pin the returned price and event for every
`SAFE_MATCH`; review cases that require price suppression pin candidate prices
to `null`.

Metrics count false positive `SAFE_MATCH` results, expected events absent from
the imported snapshot, mismatched snapshot or offer prices, and expected safe
matches that were refused by the current path. The case details retain the
separate `REVIEW`, `NO_MATCH`, and import-refusal outcomes.
