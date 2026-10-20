# Upgraded unadjusted quotes and dated suspension sources v1

The investigation audit below remains immutable and cannot itself promote data.
A separate observed-source admission now replays its closure through the registered
P2 profiles, retaining actual availability and bounded AMBER scope. It stores
source bytes in PostgreSQL and keeps legacy imports unchanged. See
[daily source intake](../DAILY_DATA_INTAKE.md) for publication and P3 preparation.

This is an explicit alternative source family for scoped investigation, not a
fallback that rewrites legacy `TRD_Dalyr` batches or clears their failed audits.
Source identity is `TRDNEW_Dalyr` plus `TSR_Stkstat`. The latter is the dedicated
CSMAR suspension/resumption dataset, with dated announcement/start/resumption
fields rather than undated text from a public memo projection.

## Source projections

`TRDNEW_Dalyr` requests exactly `Stkcd`, `Trddt`, `Trdsta`, `Filling`, `Opnprc`,
`Hiprc`, `Loprc`, `Clsprc`, `Dnshrtrd`, `Dnvaltrd`, `PreClosePrice`, `LimitDown`,
`LimitUp`, `LimitStatus`. Scope is one SZSE A-share symbol and at most 31 past
civil dates within one independently observed calendar month. The query count
must equal returned rows. The actual query dictionary must declare the fixed
types and A-share CNY price/amount units.

`Filling=0` is an unfilled trading observation. `Filling=1/2` rows must have zero
turnover and are excluded from real-price bars even when their filled OHLC
values are nonzero. `Trdsta` describes normal/ST and other security labels;
it must never be interpreted as suspension status. The extra pre-close/limit
fields are retained source evidence, not a validated rule-history feed.

`TSR_Stkstat` requests exactly `Stkcd`, `Annctime`, `Type`, `Suspdate`, `Susptime`,
`Resmdate`, `Resmtime`, `Timeperd`, `Reason`. Its query dictionary identifies the
date/time fields, Type 1/2/3 meanings and duration units in trading hours. The
source history query starts at its observed vendor coverage start, 1997-03-03,
and ends on the civil date before actual capture in Shanghai. It requests the
whole history for that symbol, rather than filtering announcement dates to the
sample month and losing carry-in intervals. The bounded count is at most 200;
empty/partial dictionaries, inconsistent counts and out-of-query announcements
reject the probe. This is a vendor-history observation, not independent proof
of exchange-wide event completeness.

## Exact checks and interval semantics

The upgraded observations must match the separately retained daily-state
projection's exact filling, whole-share volume and CNY amount. No rounding,
source-value modification or silent tolerance is allowed in that comparison.
Normal rows must satisfy positive unadjusted OHLC/turnover constraints. Every
official open day needs an explicit row; closure rows must agree with the
independent calendar. Closed days absent from a source are not invented.

Dated events retain every source row and reject repeated content. For relevant
Type-1 intervals, the checker intersects the half-open start/resumption interval
with independently sourced open sessions, 09:30–11:30 and 13:00–15:00 Shanghai.
It verifies the declared trading-hour duration, distinguishes full-session from
intraday interruption and rejects overlapping intervals. Full-day interruption
must agree with suspended/filled daily states; normal daily observations may
coexist with a documented intraday interruption. Relevant cross-month,
unsupported-type or missing-boundary events are not guessed.

## Offline replay and acceptance boundary

```bash
uv run --no-sync ashare-decision csmar upgraded-source-check \
  SESSION_EVIDENCE_SHA256 UPGRADED_DAILY_PROBE_SHA256 DATED_EVENT_PROBE_SHA256
```

The checker validates the original sample's SQL/source/manual/calendar closure
first. It then hash-loads exact canonical `csmar.source-candidate-probe.v1`
envelopes and checks requests, dictionaries, row counts and actual UTC capture
clocks. It publishes only a private immutable `upgraded-source-audit-<sha256>.json`
under a read-only repeatable-read SQL transaction. No analytical or registry
rows are inserted or replaced.

`SCOPED_SOURCE_VALIDATED` means the selected source/period comparisons passed.
It does not mean complete P2 acceptance. `end_to_end_acceptance=BLOCKED` and CLI
exit 2 remain explicit. The report's `available_at` is the latest actual input
capture clock; observations acquired now cannot be used as knowledge at a
historical decision time. Original legacy amount mismatches and undated memo
audits retain their original source identities and verdicts.

Historical universe/membership, all-market and independent event-population
coverage, canonical PIT/P2 publication, corporate-action accounting, complete
P3 input closure and paper-run evidence remain separate gates. P7 is disabled;
these checks grant no policy, order, fill or execution authority.
