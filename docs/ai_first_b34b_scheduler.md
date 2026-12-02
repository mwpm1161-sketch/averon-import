# B3.4b: bounded fair scheduler (internal, offline review)

The accepted B3.4a patch is `d22afd098589e6d1d53db9cb76b92791c5522f0a4c33bc296c8d37314266d1c3`, applied over `1e2a1b11cf56780f35298e08e8b978d6c379c435`. Revision 3.3.1 and the accepted R-09/R-10 terminal integrity clarification remain the lifecycle authority.

The original B3.4b change was scheduler-only and had no production composition. The later B3.5a cumulative tree adds an explicit opt-in composition in `main.py` and routes the existing AI-first Qwen workflow through it. The default runtime remains unchanged while `AVERON_AI_FIRST_DURABLE_RUNTIME` is off. The default scheduler clamps admission and send width to **1**, even if its configured worker/HTTP limits are larger. The explicit `offline_testing=True` seam permits parallel synthetic transports, rejects `_HttpsTransport`, and is used only by offline tests. An injected transport is trusted test code, not a sandbox for arbitrary network code.

## Components and transaction boundary

- `TrustedDocumentResolver` binds an explicit trusted tenant allowlist and workspace service. It reads persisted job identity, the private execution artifact and ACL, verifies the original financial snapshot, rejects stale generations and escaped/reparse paths, and returns a sealed authorization context. Selection, pause and diagnostic queries are restricted to that allowlist; jobs outside it are skipped without mutation. It accepts no caller-supplied path or user session. Full source hash/page-count inspection uses the existing renderer process. Cache keys include path, inode, size, mtime and ctime; ACL is reread each time, and the cache is bounded to 256 sources.
- `SchedulerQueue` selects the least recently served user, then job, then lowest queued/quota-wait page. User ties use a stable canonical hash; job ties use job ID. Only pages without any B1 attempt can be selected. Two ordered `durable_ready_pages` index seeks find the next page; keyset scan batches and the returned candidate set are each bounded to 64. Active scope backoffs are filtered during the scan, before candidates count against that limit.
- Claim, global turn increment, user turn and job turn commit in one owner-fenced transaction. Existing schema-v2 scheduler tables are used. The existing claim helper accepts the scheduler's transaction and refuses same-epoch `claimed` pages. A no-attempt release requires the exact owner epoch, page revision, claim sequence, candidate and absence of B1 history.
- A claim carries an exact page/cancel/generation fence. Its optional job revision is left unset so B3.4a reserve reads the current revision in its transaction: progress on another page must not invalidate this page. Reserve still checks the page, cancellation, owner, run and binding and writes the exact resulting revision into the immutable receipt.
- `PageWorkerPool` uses fixed bounded batches. Every submitted worker already owns its page, memory and send capacities; there is no unbounded task/image/executor queue. Adapter registrations are removed only after the entire batch drains. A slow page can therefore delay the next batch; this is a throughput limitation, not a financial retry mechanism.

## Worker and capacity interaction

```mermaid
flowchart TD
    A[Owner + clean B3.4a startup barrier] --> B[Admission: min W, memory slots, P]
    B --> C[Global PAGE_CAPACITY acquired before claim]
    C --> D[Resolve pinned source / ACL / snapshot]
    D --> E[Atomic RR turns + page claim]
    E --> F[One renderer process, render semaphore = 1]
    F --> G[Release render slot; retain bounded image]
    G --> H[Local send cap + provider scope semaphores]
    H --> I[Start handoff + global HTTP slot]
    I --> J[One thread: call / reserve / gate / POST / finish]
    J --> K[B3.4a evidence + B1/page/job settlement]
    K --> L[Release capacities; drain batch; detach clients]
```

| Bound | Authority / lifetime |
|---|---|
| Worker count `W` | Explicit `WorkerLimits`, maximum 10; fixed executor and bounded batches |
| Page count `P` | Configured page-slot limit plus process-global `PAGE_CAPACITY=10`, held before claim through settlement |
| Resident payload slots `M` | `floor(resident_budget_bytes / peak_page_bytes)`; held before claim through settlement |
| Renderer `R` | Existing single spawned PyMuPDF process, `max_workers=1`; render slot released before HTTP |
| HTTP `H` | Scheduler limit and process-global `_HTTP_CAPACITY=10`; no executor submission before acquisition |
| B1 capacity `B` | Pool width respects persisted global capacity; B1 reserve rechecks actual available capacity atomically |
| Provider `Q` | Separate per-scope semaphores; B1 rechecks concurrency, rolling RPM/TPM and policy revision |
| User in-flight cap | At most `ceil(current_send_width / eligible_users)` per batch, floor 1 |

The payload memory preflight requires `peak_page_bytes >= max_image_bytes + 3*max_request_bytes + max_response_bytes`. Image bytes/pixels are checked before reserve; requests/responses remain capped by the existing client. No full results/images are retained after settlement. These are bounds on concurrent payloads, not a measured Python/native RSS guarantee. Target-host measurement of encoding, parsing, raster and allocator peaks remains necessary before widening live admission; live admission remains 1.

## Actual HTTP start, quota and backpressure

The process-local start pacer reserves a scope's next handoff after rendering and holds it across reserve/gate. It advances `next_start` only in the synchronous callback immediately before the transport POST. Thus a delayed gate cannot allow early admission timestamps to bunch later starts. The interval is derived from the persisted quota window/requests, and B1 is still the sole rolling RPM/TPM and budget authority. On restart, the last terminal end time supplies a conservative start-spacing bound; historical timestamps are never rewritten.

`DeferredWithoutIntent` releases only the owner's exact no-attempt claim: global capacity returns to queued, quota refusal to quota-wait. Local quota deadlines use the earliest persisted expiry, or a short wait for an in-flight request. Other users/scopes remain eligible. Local backoff resets on restart; persisted B1 quotas remain authoritative.

429 reduces the next batch's send width (floor 1) and backs off its scopes using Retry-After (seconds or HTTP date), or a quota window. Eight subsequent successful responses may increase width by one up to the original caps. This affects other free pages; the already settled page is never retried. Timeout/5xx with unknown financial outcome blocks scopes through B3.4a, with no automatic retry or unblock.

## Pause, cancel, faults and shutdown

- Cancel uses the accepted command transaction and atomic gate. Before reserve there is no B1 liability; a losing pre-gate intent is settled not-sent by B3.4a. After gate, the authorized POST drains and settles even if cancellation or shutdown arrives.
- Pause immediately stops local admission for the job, drains its workers, and persists `paused_restart` if still nonterminal and financially settled. Resume remains the existing explicit command. Startup does not auto-resume paused/blocked jobs.
- The claim-to-gate watchdog defaults to 30 seconds and starts after claim. Source verification before claim has a separate bounded timeout. Deadline expiry releases only the owning worker's still-free claim. No timer steals claims, clears permits, or converts an unknown result to not-sent.
- Ledger-busy claim retries are bounded. Integrity/owner/uncertain failures stop admission and preserve the accepted recovery inputs. New scheduler startup consumes the B3.4a adoption/publication/recovery barrier; it never repeats a paid POST for an existing attempt.
- `shutdown(grace_s=...)` stops admission and returns a bounded drain result. On timeout, it retains the dispatcher lease/lock, tasks and capacity ownership while the transport is alive; it does not let another owner race a surviving sender or invent an outcome. The caller must finish draining (and call shutdown again) or terminate the owner process, after which normal recovery applies. Once drained, remaining running jobs are paused, the executor is joined and the scheduler releases its registration on the dispatcher. The caller closes the dispatcher separately.
- Coroutine cancellation drains submitted native render/HTTP work before freeing capacity. Diagnostics include bounded claim/start traces, state counts, fairness turn, capacity high-water marks, deferrals, watchdog releases, outstanding calls and retained client registrations. They have no public route.

## Remaining integration gates

Independent GPT-6 review and B3.5/B5 composition are required. This is not a production-ready claim. There is one owner per installation, no HA, no schema v3, no scope unblock/B6 reconciliation, no paid retry, no retention/GC and no public authentication/resolver endpoint. The deployment must provide the trusted tenant/workspace/administrator attestation and credential-to-snapshot adapter factory. Filesystem durability/ACL behavior and memory/latency measurements on the target host remain deployment gates.

R-09/R-10 clarification for a future versioned Revision 3.3.1: integrity recovery may CAS-repair a terminal page projection only from complete valid final evidence and the exact immutable outcome receipt. Missing/invalid/conflicting evidence fails closed and may downgrade a successful terminal job to completed-with-errors/failed, retaining original finished_at, all B1 financial facts, receipts and attempt history. It never reopens terminal processing, retries POST or settles again; revisions/updated_at change only for an actual projection correction, and repeated stable recovery is read-only.
