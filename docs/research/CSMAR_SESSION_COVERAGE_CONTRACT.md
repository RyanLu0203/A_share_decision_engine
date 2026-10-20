# CSMAR independent SZSE session/event coverage v1

This source-bound audit compares one explicitly requested CSMAR API batch with independent
exchange observations. Scope is one supported SZSE A-share symbol, one calendar month, at most
31 past civil dates, since 2005. CSV dates, an SSE symbol or all-market membership cannot be
inferred into this scope. The executable checker, immutable source evidence and offline
companion notebook are the primary artifacts; no strategy authority is granted.

## Sources and grain

The [official exchange calendar page](https://www.szse.cn/aboutus/calendar/) loads
`https://res.szse.cn/modules/tradeCalendar/js/tradeCanledar_new.min.js`. Its monthly endpoint
is `https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month=YYYY-MM`.
The profile requires one exact `jyrq` per natural day and string `jybz` equal to `0` or `1`.
It never fills missing days, substitutes weekday rules or treats an unpublished month as closed.
This is SZSE evidence only; matching holiday schedules do not attest SSE/BSE sessions.

The [official trading-memo page](https://www.szse.cn/disclosure/memo/index.html) declares
catalog `1798`, “停复牌提示”, at `https://www.szse.cn/api/report/ShowReport/data`.
Requests pin `SHOWTYPE=JSON`, `CATALOGID=1798`, `txtDmorjc=<exact symbol code>` and `PAGENO`.
No start/end event filter is used: filtering starts inside the requested bar window can hide
a suspension that began earlier. Every published symbol-event page is retained, bounded to
100 rows / 10 pages; each page's echoed scope, exact projection, count, page index and size
must agree. Missing pages, wrong symbols, filtered echoes or count drift reject the source.
Repeated exact source-row content is retained and counted as a failing uniqueness check;
the audit never deduplicates it or lets duplicate event evidence explain missing bars.
An oversized history fails closed instead of silently truncating or increasing the budget.

The calendar-widget's separate `.../onepersistenthour/tfp` endpoint is not used. It can return
the current date despite a historical `day` parameter; current observations must never be
relabeled as historical suspension evidence. The `1799_jyrl` calendar-event list, intraday
notice searches and empty search results are not accepted as complete daily suspension states.

## Temporal and suspension semantics

Capture start/end are real UTC observations. The exact original batch clock is preserved.
Pages are sequential observations, not a vendor-transactional snapshot. Stable pagination
counts cannot detect every same-count revision; source-state acceptance remains ungranted.
Currently fetched event histories may include later information; they are audit evidence at
capture time, not proof of what was available at an earlier backtest/decision cutoff.

Explicit “1天” entries with opening-time start and resumption dates can support an observed
full-day interval `[start, resume)` only when the complete monthly calendar resolves exactly
one open session and both endpoints are open sessions within that month. Cross-month,
unknown, indefinite or intraday entries remain ineligible to explain a missing daily bar.
Resumption events are never treated as suspensions. A positive-volume bar conflicting with
a qualifying full-day interval fails; a closed-session bar also fails.

All requested open sessions must have a stored bar or qualifying observed full-day interval.
Unexplained missing sessions fail the scoped check. An observed interval explanation still
has no historical PIT or source-acceptance authority. No missing bars means a suspension
explanation is `NOT_REQUIRED`, not a fabricated proof of “never suspended”.

## Replay and remaining gates

The capture stores original public-source bytes (SHA-256, mode 600) and a canonical manifest
under `.local/csmar/contract-evidence` (mode 700). The offline checker replays source parsing,
complete pagination and the original CSMAR SQL batch in a read-only repeatable-read snapshot.
It saves a separate immutable audit, without updating old quality reports or analytical rows.
Hashes protect local integrity, not owner forgery or a vendor-authenticated signature.

`scoped_checks_passed=true` proves only this profile's observed checks. The status remains
`BLOCKED`, `policy_use_authorized=false`, `actionable=false`: published event-list coverage is
not an attested full-day/negative daily-state feed, historical legal universe is not established,
historical publication/availability and P2 materialization remain unaccepted. This audit does
not change the earlier combined core-contract gate or promote P4/P8/P7 inputs.

The scope can distinguish a genuine unexplained open-session gap from an official closure,
but cannot establish full-market breadth, survivorship-safe history or trading eligibility.
Next acceptance work needs an explicit daily-state/interval source contract including carry-in,
unknown and empty-result semantics, effective historical membership, and conservative PIT clocks.

## Commands and reproducibility

```bash
uv run --no-sync ashare-decision csmar probe-coverage BATCH_ID --allow-network
uv run --no-sync ashare-decision csmar coverage-check BATCH_ID EVIDENCE_SHA256
```

The first command performs one public monthly request plus at most 10 symbol-event requests,
without CSMAR/DeepSeek credentials, redirects, retries or proxies. The second makes no provider
requests and exits 2 for a valid but formally blocked audit; unverifiable evidence exits 1.
Use `notebooks/csmar_session_coverage.ipynb` with non-secret `CSMAR_AUDIT_BATCH` and
`CSMAR_COVERAGE_EVIDENCE`, from the repository root. Execute via the `nbclient` recipe in
`docs/CSMAR_POSTGRES.md`, substituting this notebook and evidence variable/output name.
Keep executed outputs private and ignored, and preserve the unexecuted template in Git.
