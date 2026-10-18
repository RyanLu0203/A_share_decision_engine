# CSMAR daily core-contract audit v1

The audit is a source-bound preflight for the eight-field `TRD_Dalyr` research intake.
It is not an accepted P2 `DailyBar` factory, dataset commit or policy promotion.
The primary artifacts are the executable checker, private immutable evidence and JSON audit;
the companion notebook exposes the SQL/Python path without making provider requests.

## Grain, units and dictionary version

Grain is one supported A-share symbol and trade date within one immutable intake batch.
Shanghai dates are economic dates; the actual intake/capture clocks remain separate.
Supported symbol prefixes retain the intake's SSE/SZSE scope. BSE, B shares and historical
security identity/tradability are not inferred from an identifier prefix.

The [vendor trading-database manual](https://file.csmar.com/group1/M00/AA/99/CuIKV2XAnKiABeLbAB4nDGC5Ano840.pdf),
PDF page 24, table `TRD_Dalyr`, documents these selected units and decimal places:

| Fields | A-share unit | Decimal places |
| --- | --- | --- |
| `Opnprc`, `Hiprc`, `Loprc`, `Clsprc` | CNY per share | 3 |
| `Dnshrtrd` | shares | 0 |
| `Dnvaltrd` | CNY | 3 |

The pinned document SHA-256 is
`3f880576c95b033f01075c27783c658fc993788d3350ba31f193acdcb55c7c14`.
A changed document fails capture and requires explicit contract-version review. The live
field endpoint is projected to the exact eight field/type pairs (`varchar` identifiers/date,
`decimal` measures). Its labels alone do not attest currency, scale or query semantics.
The manual is a pinned specification, not a promise that every later server revision matches it.

## Executable checks

- Source/SQL replay verifies identity, every stored observation and the old immutable quality report.
- Field/type pairs must match the v1 requested projection. Ambiguous duplicate metadata is rejected.
- Values must have the documented precision; the checker never rounds or changes a value.
- Zero volume and zero amount must agree. Positive-turnover amount must lie between
  low × shares − 10 CNY and high × shares + 10 CNY, retaining `daily_bar.v1`'s tolerance.
- API source count is compared with the batch count. These are separate observations;
  a mismatch may mean incompleteness or source revision and fails this core check.
- The requested end's presence and an optional end+1 source count are reported as facts.
  Neither proves inclusive/exclusive semantics or an official trading-session gap.

The probe makes one field request, at most two one-symbol/past-date count requests (each
at most 31 civil dates), and one fixed public-document download. It has no automatic retries,
redirects or environment proxies. No API credential goes to the document host. Capture spans
sequential observations, not a server-side transactional snapshot. Raw dictionary/PDF evidence
is private local material; no credentials, paid raw rows or generated outputs belong in Git.

## Evidence and replay

Evidence binds an exact batch ID, source SHA, request scope, capture start/end clocks,
field/type projection, source counts and pinned document hash. Files are immutable,
content-addressed and mode 600 under `.local/csmar/contract-evidence` (mode 700).
The offline checker verifies digests/canonical encoding, owner permissions, source binding,
clock order, and the complete SQL replay before calculating the checks. It saves a separate
audit JSON; old batches and their research-only limitations are never rewritten.
Hashes are local integrity evidence, not vendor signatures or protection from owner forgery.

## Formal acceptance still blocked

`core_checks_passed=true` says only the applicable observed core checks passed. The v1 audit
always retains `status=BLOCKED`, `actionable=false`, `policy_use_authorized=false`. CSV imports
have no API request-count claim. API evidence without a source count cannot pass core checks.

The unresolved gates are query endpoint documentation; independent hash-pinned exchange
calendar, historical universe and full-day suspension coverage; attested historical publication
and conservative availability clocks; pre-close, adjustment/corporate-action/reference closure;
and actual P2 materialization, registration and source acceptance. A matched vendor count or
weekday sequence cannot replace those inputs. These gaps can bias breadth, returns or backtests.
Nothing in this audit changes P4/P8 authority or executes P7 models.

A separate [independent SZSE session/event audit](CSMAR_SESSION_COVERAGE_CONTRACT.md)
now captures a complete official calendar month and all bounded published symbol-event pages.
It distinguishes scoped session coverage from an attested daily suspension-state feed;
the combined v1 core gate remains unaccepted until universe, state and temporal closure exist.

Run the companion `notebooks/csmar_contract_audit.ipynb` with an exact batch/evidence pair to
inspect bounded SQL and reproduce the offline audit. Keep executed outputs in the private
ignored evidence directory. Do not run live probes from the notebook.
