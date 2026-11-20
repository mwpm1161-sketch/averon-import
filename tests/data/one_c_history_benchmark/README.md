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
databases. It does not contact Qwen or any other service. The Qwen suggestion
schema is intentionally inert: it permits proposed structural roles and column
references only, requires human review, and rejects additional fields. No code
applies these suggestions.

For each lookup the report includes the selected offer and candidates with
their price, currency, and the source event row resolved from the offer's event
identifier. Gold expectations pin the returned price and event for every
`SAFE_MATCH`; review cases that require price suppression pin candidate prices
to `null`.

Metrics count false positive `SAFE_MATCH` results, expected events absent from
the imported snapshot, mismatched snapshot or offer prices, and expected safe
matches that were refused by the current path. The case details retain the
separate `REVIEW`, `NO_MATCH`, and import-refusal outcomes.
