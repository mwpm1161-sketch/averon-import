# Internet Search Lite — package 3

## Runtime shape

```mermaid
flowchart LR
  A[Authenticated row request] --> B[Existing job admission and lifecycle]
  B --> C[ProductUnderstanding after admission]
  C --> D[Deterministic query planner]
  D --> E[Yandex Search API v2]
  E --> F[Bounded XML result parser]
  F --> G[Untrusted result URLs]
  G --> H[SSRF-safe page transport]
  H --> I[Existing local product-card parser]
  I --> J[Existing technical validator]
  J --> K[Versioned Internet source cards]
```

Internet search remains a separate source. It does not join supplier execution or the 1C history mode. The existing job admission, ownership checks, run snapshots, selection fencing, and stored card versions remain the lifecycle owners. ProductUnderstanding is advisory and runs only inside an admitted job; errors fall back to the deterministic plan. The matching intent remains the source-derived intent.

The Yandex Search client posts JSON to the fixed Search API v2 endpoint, asks for XML results, decodes the documented base64 `rawData` envelope, and passes the bounded XML into the existing parser. The API key is sent only to that fixed endpoint in the Authorization header. Page requests use a separate transport with no cookies, API credentials, proxy, JavaScript, or subresource loading.

## Threat model and controls

| Threat | Control in this package |
| --- | --- |
| Search result targets local or private infrastructure | Only HTTP/HTTPS on default ports; reject local names and all non-global DNS answers; reject a mixed public/private DNS answer set. |
| DNS rebinding between validation and connect | Resolve each hop, reject unsafe addresses, and connect the socket to the selected resolved IP. TLS still verifies the original hostname. |
| Redirect moves to a blocked host or downgrades HTTPS | Each redirect is parsed and resolved again; HTTPS-to-HTTP redirects are denied; at most three redirects. |
| Search key leaks to a supplier page | Search API uses a fixed host; page transport constructs a fresh request with only fixed public headers. No cookies, Authorization, or internal headers are forwarded. |
| Slow or oversized responses exhaust resources | Bounded connect and total timeouts; response, compressed body, and expanded body limits; JSON/XML and HTML parsing are size-bounded. |
| Malformed or unexpected API response | Require a valid bounded JSON envelope and base64 XML; map failures to value-free categories; no response body or query is added to errors. |
| Budget is bypassed by failures, retries, or concurrent jobs | No automatic retry; atomically reserve each Search API attempt before transport; unknown outcomes remain charged; SQLite `BEGIN IMMEDIATE` enforces server/day and per-run limits. Page attempts, redirects, and connection failures use one per-run counter. |
| Overlapping supplier page loads | At most three page workers per job and no concurrent fetches to the same hostname. Search API calls are serialized across jobs with a 1.1-second minimum slot interval. |

The DNS resolver uses a bounded worker pool. A timed-out resolution is treated as a failed page attempt. Downloaded pages are data only: scripts, stylesheets, images, frames, and other resources are never executed or fetched.

## Budget accounting

Search API operations are counted separately from money. The stored count is not converted into currency, because a current tariff must not be inferred by the application. An operator sets a conservative daily count only after separately agreeing the live-pilot monetary budget.

Each Search API operation first gets a pending reservation, then waits for its serialized rate slot. Immediately before sending, the operation is atomically authorized against the current UTC day and both the per-job and server quotas. A request that has started stays counted if it times out, the process exits, or recording its final diagnostic outcome fails; an unknown result is treated as consumed. Reservations that are stopped before sending are cancelled. The server hard cap is 100 started operations per UTC day, and the per-job cap is at most four across UTC days. The setting defaults to zero, which prevents paid requests. There are no automatic retries.

Page traffic is capped independently: two initial queries, up to 12 initial unique result pages, and additional discovery only while no deterministic `MATCH` candidate exists. The total is at most four Search API queries, 20 HTTP page attempts including redirects/failures, and 20 published cards. Page and card limits are configurable only within those fixed ceilings. Unused capacity can be redistributed among alternative search results.

## Settings and readiness

| Setting | Range | Default |
| --- | ---: | ---: |
| Internet Search enabled | on/off | off |
| Search API operations per job | 2–4 | 4 |
| Search API operations per UTC day | 0–100 | 0 |
| HTTP page attempts per job | 1–20 | 20 |
| Published cards per job | 1–20 | 20 |
| Parallel page downloads | 1–3 | 3 |

The existing Yandex Folder ID is used. The Search API key has a dedicated write-only secret-store entry, separate from Vision/OCR and AI Studio credentials. Only the Windows Credential Manager backend is treated as secure for runtime composition. Readiness reports categories and booleans only; it performs no network check and exposes no secret. A second server-owned gate, `AVERON_INTERNET_SEARCH_SERVER_ENABLED=1`, is required. The server gate is off unless explicitly set. The current feature setting and server gate are rechecked during an active run before understanding, each Search API send, and every page or redirect attempt. Turning the feature setting off stops new operations. The environment value is read dynamically for stopping active work, but turning it on does not compose a runtime that was omitted at startup; enabling it requires a process restart or runtime rebuild.

Internet Search Lite does not initiate Qwen or other AI-provider calls. It may reuse a compatible cached ProductUnderstanding result; on a cache miss it uses the deterministic search plan. Qwen Vision/OCR and AI-backed features in other Averon subsystems keep their existing behavior.

## Limits

- Pages requiring JavaScript, login, CAPTCHA completion, or non-HTML content are not supported.
- Public DNS answers that include any unsafe address are rejected. Some unusual but legitimate suppliers may therefore be unavailable.
- No live endpoint was contacted as part of package implementation or its tests; credentials and tariff settings were not exercised.
- Search results and extracted commercial data remain untrusted evidence requiring the existing technical checks and review flow. `Offer.price` remains `None`; Internet card prices are not projected into financial sourcing calculations.

## Controlled live-pilot plan

1. Keep the server flag and feature setting off while preparing a dedicated Search API key with the minimum required Search API scope in the configured folder.
2. Confirm that the production secret backend is the protected Windows Credential Manager. Enter the key through the admin write-only setting; never place it in `settings.json`, shell history, or a test fixture intended for production.
3. Agree the monetary ceiling outside the application. Set a small daily operation count and a per-job limit of two before the first live run. Keep the existing page/card caps bounded.
4. Enable the server flag only on the designated pilot instance, then enable the feature. Run a small, manually selected sample and review every result, URL, unit, condition, and seller. Do not copy Internet prices into a quote or financial field.
5. Review the durable operation count and unknown outcomes after each run. Stop by disabling the feature or server flag if the count, quality, latency, or source behavior is unexpected. Increase limits only after the pilot owner approves the monetary and operational change.
6. After the pilot, disable the server flag and remove the dedicated key unless a separately approved rollout follows.

## Official API references

- [Yandex Search API v2 web search method](https://aistudio.yandex.ru/ru/docs/search-api/api-ref/WebSearch/search)
- [Yandex Search API query and response formats](https://aistudio.yandex.ru/ru/docs/search-api/concepts/web-search)
- [Yandex Search API quotas and limits](https://aistudio.yandex.ru/ru/docs/search-api/concepts/limits)
- [Yandex AI Studio API authentication](https://aistudio.yandex.ru/ru/docs/ai-studio/api-ref/authentication)
- [Yandex Cloud API key authorization](https://yandex.cloud/en/docs/iam/concepts/authorization/api-key)
