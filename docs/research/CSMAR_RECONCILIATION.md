# CSMAR source reconciliation diagnostics v2

`csmar.source-reconciliation.v2` explains source disagreements retained by the
v2 suspension-sample audit. It does not change v1/v2 comparisons, normalize source
values, deduplicate published rows or promote a dataset.

## Offline command

```bash
uv run --no-sync ashare-decision csmar reconciliation-check BATCH_ID SESSION_EVIDENCE_SHA256
```

The command reconstructs the complete v2 audit first, using a read-only,
repeatable-read PostgreSQL transaction. It verifies the SQL batch against its
source bytes, state projection, independent calendar, full memo pagination and
pinned vendor manual. It publishes a private immutable
`reconciliation-<sha256>.json`, binding the reconstructed audit and original
evidence. Exit 2 means verified but blocked; exit 1 means replay failed.

## Turnover disagreement

Normal states retain exact share-volume and CNY-amount comparison with unadjusted
bars. Missing bars/states and bars on non-normal states remain failures. Each
disagreement includes original amounts and their signed difference.

The diagnostic checks whether the state amount equals the daily amount rounded
to whole CNY with decimal `ROUND_HALF_UP`. A match is an **observed pattern**,
with `rounding_rule_attested=false`. The vendor manual documents three decimals
for both `TRD_Dalyr.Dnvaltrd` (physical page 24) and
`TRD_BwardQuotation.Amount` (physical page 43); it does not authorize whole-CNY
rounding. This pattern cannot clear the exact-match failure. Volume discrepancies
cannot be explained by an amount-rounding pattern.

Resolving this gate requires vendor documentation or an independently verified
correction with a versioned reconciliation rule. Fitting a tolerance or
overwriting the old batch is not evidence. Adjusted-table prices never enter
execution or unadjusted bars.

## Memo content and event identity

All published rows are preserved, with page/row locations for each repeated
content digest. Blank suspension and resumption dates produce an
`UNDATED_IDENTITY_COLLISION`; repeated dated content produces a
`DATED_CONTENT_COLLISION`. The six-column projection has no independent event
identifier. Matching text cannot establish whether occurrences are the same
event. Both cases retain `event_identity_attested=false` and `rows_removed=0`.

Resolving this gate requires official stable event identifiers or dated
announcements sufficient to distinguish actual events. Removing repeated text,
inventing dates or choosing an arbitrary occurrence cannot establish coverage.
Original v1/v2 uniqueness failures stay intact.

## Acceptance and daily operations

The source query's `fieldQueryVos` dictionary can supply field types even when
the separate `listFields` result has null types. The explicit
`csmar.TRD_BwardQuotation.query-dictionary.v1` profile checks all six unique
fields, exact vendor types, labels and explanations. Missing query dictionaries
remain UNATTESTED; changed types, fields or meanings fail. Types are never
inferred from sample values. This attests source-declared field types only, not
numeric scale or full-day/intraday coverage.

Every original non-PASS check remains visible in `original_blockers`. Only the
`LIVE_DICTIONARY_TYPES` item may move to `resolved_blockers`, with the exact
verified query-dictionary profile as evidence; other items remain in `blockers`.
The original v1/v2 audits and reconciliation v1 artifacts are not rewritten.
Positive samples do not establish population-wide negative states,
historical membership, full-day/intraday semantics, publication clocks or an
accepted P2 commit. Every diagnostic remains `BLOCKED`, non-actionable and
non-execution-authorized.

P9 still requires its complete P3 closure and portfolio evidence; these source
diagnostics cannot substitute for missing inputs or count as a successful daily
run. P8's premarket clock and P6's close-signal/next-open clock remain distinct.
No returns, fills or paper-review records are manufactured from source checks.

## Live access recovery

HTTP 401 and HTTP-200 envelopes with CSMAR code `-3004` produce
`CSMAR_AUTH_REQUIRED` and a local `csmar login` recovery instruction. HTTP 403,
429 and server failures have separate fixed codes. Server messages, credentials
and response bodies are never echoed; there are no automatic retries.
Authentication recovery does not attest table entitlement or acceptance.

## Explicit source recapture

```bash
uv run --no-sync ashare-decision csmar probe-reconciliation BATCH_ID SESSION_EVIDENCE_SHA256 --allow-network
```

Before any network call this command replays the original sample closure in a
read-only transaction. It then makes exactly five bounded CSMAR requests: state
metadata, state count, state projection, unadjusted daily count and unadjusted
daily projection. It performs no automatic retries. Count disagreement rejects
the capture before SQL intake. Normal intake remains immutable/idempotent and
research-only; revised daily bytes create a separate batch.

The new evidence preserves actual capture/import clocks and the exact previous
independent historical calendar/memo context, which is explicitly **not refreshed**.
A private immutable recapture receipt binds old/new evidence and distinguishes
changes to daily source bytes from changes to the state snapshot. Neither stable
counts nor identical snapshots attest historical publication times, a
transactional vendor snapshot or a precision rule. Use the returned new pair
with `reconciliation-check`; the recapture itself does not grant acceptance.
