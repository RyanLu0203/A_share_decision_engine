# CSMAR historical daily-state observation contract v1

The executable adapter, immutable private evidence and offline notebook are the primary
artifacts. This is a bounded source-contract investigation, not formal P2 acceptance.
Grain is one SZSE A-share symbol/date, one past calendar month since 2005, at most 31 civil days.
The exact existing API batch and independent SZSE calendar evidence must be supplied.
No CSV-inferred scope, all-market query, fallback or automatic retry is permitted.

## Source and projection

The pinned [CSMAR vendor manual](https://file.csmar.com/group1/M00/AA/99/CuIKV2XAnKiABeLbAB4nDGC5Ano840.pdf),
SHA-256 `3f880576c95b033f01075c27783c658fc993788d3350ba31f193acdcb55c7c14`,
physical page 43 (printed page 39), table 20, describes `TRD_BwardQuotation`.
Only these fields are requested:

| Field | Manual meaning | Runtime profile |
| --- | --- | --- |
| TradingDate | YYYY-MM-DD, C10 | exact ISO civil date |
| Symbol | C6 security code | exact six-character scoped string |
| Filling | 0 unfilled, 1 non-holiday filled, 2 holiday filled | strings 0/1/2 only |
| StateCode | 0 normal, 1 trading-day suspension, 2 holiday closure | strings 0/1/2 only |
| Volume | N16,0, shares | finite nonnegative whole shares |
| Amount | N20,3, CNY for A-shares | finite nonnegative, at most three decimals |

Adjusted OHLC and other fields are prohibited. Filled observations are never imported as
execution prices or real unadjusted bars. The adapter requests field metadata, a bounded
source count and the six-field query: three authenticated fixed-host calls. All use the
existing classic API protocol, with no redirects, proxies, retries or external model calls.
The field-name labels must agree with the selected dictionary; null or changed type metadata
is `UNATTESTED`, not a type inferred from one sample. Empty/oversized counts, count-preview
disagreement, missing fields, unknown states, duplicate dates, wrong scope, nonfinite values
or precision violations reject replay. No rows are silently deduplicated or filled.

## Observed consistency versus formal meaning

The checker requires explicit state coverage for every requested civil day in this narrow
profile; absent days fail, never default to normal or closed. Holiday states must agree with
the independently observed official SZSE calendar. Normal rows must be unfilled; suspension
rows may be unfilled or non-holiday filled; closure rows must be holiday filled. Non-normal
states must have zero volume and amount; zero/nonzero volume and amount must agree.
These are conservative consistency requirements, not vendor attestation of all state/filling
combinations. Exceptions need a separately reviewed profile rather than silent coercion.

Every normal-state day must match an existing unadjusted batch bar's exact volume and amount;
a bar on a suspended/closed day fails. A positive normal-state observation is not proof that
no intraday suspension occurred. State 1 remains a declared suspension candidate, not a
canonical `FULL_DAY` event. State transitions never manufacture a resumption announcement.
Real suspension/resumption samples, carry-in intervals, full-day versus intraday semantics,
negative-state completeness and vendor type attestation remain separate open gates.
Published exchange event duplicates from the previous audit remain unresolved; matching
daily candidate data does not clear or rewrite that older event-list audit.

## Evidence, clocks and replay

The saved source is a canonical snapshot of decoded API data, not exact original HTTP bytes
or a vendor-authenticated signature. Request, metadata, count and query response are retained
in owner-only files under `.local/csmar/contract-evidence`, never Git. SHA-256 identifies
local immutable content but cannot prove what a vendor supplied against owner forgery.
Sequential metadata/count/query calls are not a transactional source snapshot; stable counts
do not detect every same-count revision. Capture start/end are actual UTC clocks, not dates
backfilled from historical rows. Historical publication/availability cannot be inferred.

Offline replay binds the exact SQL batch, its raw source/observed time, complete independent
calendar/event evidence, pinned PDF and candidate snapshot. It uses a PostgreSQL read-only
repeatable-read transaction and publishes only a new private audit; existing SQL observations,
quality results, state registrations and watermarks remain unchanged. No new SQLite is used.
The prior event-list uniqueness failure is not used as calendar proof and remains visible
in its own audit; the calendar is parsed independently from its exact source.

`scoped_checks_passed` includes observed consistency checks only. Missing metadata attestation
and untested semantic/PIT gates do not become PASS. Overall status always remains `BLOCKED`,
`policy_use_authorized=false`, `actionable=false`. This path does not publish P2 Silver/commits,
P4 features or P8 actions; P7 remains disabled. Single-symbol observations do not establish a
historical universe, listing eligibility or full-market suspension coverage.

## Commands

```bash
uv run --no-sync ashare-decision csmar probe-status BATCH_ID COVERAGE_EVIDENCE_SHA256 --allow-network
uv run --no-sync ashare-decision csmar status-check BATCH_ID STATUS_EVIDENCE_SHA256
```

The first command captures three CSMAR requests without SQL intake. The second makes no
provider calls, exits 2 for a verified but formally blocked audit, or 1 for unverifiable evidence.
Run `notebooks/csmar_daily_state.ipynb` from the repository root with non-secret
`CSMAR_AUDIT_BATCH` and `CSMAR_STATUS_EVIDENCE`. Use the nbclient recipe in
`docs/CSMAR_POSTGRES.md`, changing template, evidence variable and private output name.
Keep the template unexecuted in Git and executed outputs mode 600 in the ignored directory.
