# CSMAR open-session and suspension sample replay v2

This is the next explicitly versioned observation profile, not a migration or weakening of
the earlier civil-day audit. Its primary artifacts are the executable checker, tests, private
immutable source evidence and offline companion notebook. Formal acceptance remains BLOCKED.

## Scope and evidence

Scope is one SZSE A-share symbol, one complete independently sourced calendar month since
2005, and at most 31 requested past civil days. Every requested official open session requires
an explicit candidate state. Missing open days fail. Missing closed-day state rows are recorded
as `unobserved_closed_dates`, never filled as holidays or normal states. A supplied closed-day
state still must agree with the exact official calendar. v1 retains its original every-civil-day
requirement and all old immutable reports.

The CSMAR projection and pinned manual remain those in
[the v1 source contract](CSMAR_DAILY_STATE_CONTRACT.md). All adjusted price fields are excluded.
The source probe binds the exact decoded six-field query, metadata, source count, independent
month-calendar bytes, unadjusted daily query/count, scope and actual UTC capture start/end.
The private `suspension-probe-<sha256>.json` has format `csmar.suspension-sample-probe.v1`.
Only actual unadjusted bars are appended through the existing PostgreSQL intake; filled
suspension rows never become bars. SQL source identity, all mapped rows and the immutable
original request replay before sample checking. Exact reimports are idempotent.

Capture and SQL intake clocks remain distinct: a source captured before import retains its
actual capture clock, while SQL records its later conservative observation/import time.
Neither clock is backdated to the historical trade date. The pinned memo-history coverage
manifest is used only for complete symbol-event pagination, not for its unrelated calendar
or as proof that this new SQL batch existed when that history was fetched. The sample has
its own independently fetched month-calendar SHA. All hashes protect local integrity only;
decoded API snapshots and current event histories are not vendor signatures or historical
publication/availability attestation. Sequential queries are not a transactional snapshot.

## Three narrow positive comparisons

The exact public memo source is the same official
[SZSE trading-memo catalog](https://www.szse.cn/disclosure/memo/index.html), `1798`, described
in [the calendar/event contract](CSMAR_SESSION_COVERAGE_CONTRACT.md). The additional adapter
leaves v1 normalization unchanged and does not silently deduplicate published rows.

1. `ONE_DAY_INTERVAL`: exactly one selected memo has opening start/resumption, a `1天`
   label and exactly one official open session in `[start, resume)`. Candidate states must
   be suspended/zero-turnover inside the scoped intersection, and normal/positive-turnover
   at the explicitly observed resumption boundary.
2. `NOTICE_PAIR`: exactly one opening suspension notice (`停牌` or `特停`) and one explicit
   opening `今起复牌` notice are selected. Every scoped official session in `[start, resume)`
   is compared with observed suspended/zero-turnover states. This is observation-only
   corroboration, not a vendor-attested interval or automatically reconstructed event.
   `取消停牌` is not reinterpreted as an actual resumption. Same-month carry-in can be
   checked from the real earlier start; cross-month calendar evidence remains unsupported.
3. `INTRADAY_COUNTEREXAMPLE`: exactly one `1小时` memo states opening suspension and
   same-date `10:30:00` resumption. A normal/positive-turnover candidate state on that date
   establishes an observed counterexample to “normal means no intraday stop”. Other clock,
   duration, missing-date or indefinite semantics remain unresolved; this deliberately
   narrow profile is not a complete intraday event adapter.

Every selected source-row digest must occur exactly once in the complete published history.
Missing or duplicate selected events reject comparison. Global event duplicates remain counted
and fail their own uniqueness check even when they are outside the selected sample. Thus
`selected_sample_match=true` can coexist with `scoped_checks_passed=false`; it never clears
the earlier full-source event audit. Unknown or incomplete notices are not coverage proofs.

## Consistency and quality implications

State/filling/domain checks and exact normal-day unadjusted volume/amount comparison are
retained without tolerance changes. v2 separately exposes `volume_mismatch_dates`,
`amount_mismatch_dates` and `max_absolute_amount_difference_cny` so a small monetary mismatch
does not get confused with a quantity mismatch. No average, rounding, source substitution,
correction of old rows or silent tolerance is introduced. Establishing whether a discrepancy
comes from source precision, revisions or another cause requires additional documentary
evidence and a separately reviewed reconciliation profile.

A positive sample corroborates its historical event/state relationship at capture time only.
It does not establish complete negative suspension states, all-market historical listing
membership, BSE/SSE coverage, PIT eligibility, accepted P2 materialization or any decision
authority. `status=BLOCKED`, `policy_use_authorized=false`, `actionable=false` remain fixed.
P7 stays disabled and P8 rules-only/degraded.

## Reproduction

```bash
uv run --no-sync ashare-decision csmar session-status-check BATCH_ID SESSION_EVIDENCE_SHA256
```

This command makes no provider calls and uses a read-only repeatable-read PostgreSQL
transaction. It replays private probe, SQL, pinned manual, month calendar and complete memo
pages, then publishes a new immutable audit only. Exit 2 means a verifiable formally blocked
audit, including a valid report with failing comparisons; exit 1 means unverifiable evidence.
Raw licensed snapshots and executed notebooks stay mode 600 in the ignored private folder.

`notebooks/csmar_suspension_samples.ipynb` accepts the non-secret `CSMAR_SESSION_CASES`
environment variable: a JSON array of at most three `{batch_id, evidence_sha256}` objects.
Use the nbclient recipe in `docs/CSMAR_POSTGRES.md`, changing notebook, parameter and private
output name. Notebook execution is optional for everyday operations: runtime verification
is owned by the Python checker and CLI, not by Jupyter.
