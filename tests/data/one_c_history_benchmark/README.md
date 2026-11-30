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

## P4.3 structural-plan benchmark

P4.3 adds `structure_plan_v2.json` alongside the unchanged 12-case legacy gold
set. The combined runner reports 12 legacy import/sourcing cases plus 21
structural-plan cases. Positive cases cover merged multi-row headers,
independently mapped sequential sections, nested groups and subtotals, repeated
headers, and human-confirmed unknown labels. Adversarial cases cover source and
plan tampering, fake row roles, finance overrides, tax conflicts, uncovered
purchases, overlaps, context inheritance, side tables, and complexity limits.
Every structural-plan case uses temporary XLSX bytes and stays parse-only.
The runner checks exact event-row sequences, full significant-row ledger
coverage, row roles, section identity, group lineage, mapped source-cell
references, financial values, and repeatability. It reports unexpected and
duplicate purchases separately from lost purchases. A VAT conflict gold case
requires the financial price to remain unusable.

## Workbook interpretation plan v2

`workbook_interpretation_plan_v2.schema.json` describes an untrusted plan
candidate. It binds source SHA, selected sheet and whole-selected-sheet scope,
finite role rules, sequential full-width regions, header bands, field mappings,
and coordinate evidence. The candidate cannot contain extracted financial
values, row statuses, `human_confirmed`, or activation authority.

Inspect a candidate against its original XLSX:

```powershell
python scripts/one_c_history_qwen_suggestion.py report.xlsx plan.json
```

Inspection returns canonical `plan_sha256` and source SHA. An operator supplies
both separately for a deterministic parse-only recheck:

```powershell
python scripts/one_c_history_qwen_suggestion.py report.xlsx plan.json `
  --confirm-source-sha <source-sha256> --confirm-plan-sha <plan-sha256>
```

The confirmation hashes bind approval to the original bytes, full canonical
plan, schema/parser versions, the structural validator revision, and
selected-sheet scope. Structural validation revisions are independent of the
legacy parser version, so P0–P3 profiles and ledger identities do not change
when only this offline plan validator is corrected. The local offline
command does not authenticate a user identity; it cannot authorize import. It
creates no Offer, staging database, snapshot, sourcing projection, or
activation record. Future application integration must enforce its own user
authorization and continue through the existing service/repository lifecycle.

The first implementation supports sequential full-width regions that share one
layout family per region (`flat` or `hierarchical_grouped`), including mixed
sequential regions. It refuses side-by-side regions because the current ledger
keys one source row per sheet row and cannot safely represent multiple
independent events on that row. It also refuses unaccounted populated columns, financial header
conflicts, invalid numeric text in event columns, and incomplete selected-sheet
coverage. A single-cell preamble that has no deterministic role remains
`uncertain` in the ledger and is called out for human review. The result covers
the chosen sheet only and does not claim that other workbook sheets contain no
relevant data. The original P4.2 `qwen_suggestion_v1` and its flat-only
`--confirm` contract remain available unchanged.
