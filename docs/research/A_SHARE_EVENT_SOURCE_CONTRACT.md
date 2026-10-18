# A-share Corporate-action and Announcement Source Contract

Status: P3 offline contract baseline. This document defines admission and replay rules; it
does not claim live access, entitlement, completeness or permission to redistribute source
documents.

## 1. Accepted semantic boundary

### Announcement metadata

An exchange/CNINFO disclosure is an immutable document fact. A correction, supplement or
replacement is another document with a source-explicit relationship to an earlier document;
it never overwrites or deletes the earlier fact. Source-status observations such as an
unavailable URL are retained as separate evidence and are not tombstones.

Canonical metadata may retain the title, source-native category, disclosed symbols,
publication time/basis, official reference, byte hash, media metadata, attachment evidence,
relationship evidence and full PIT lineage. It does not retain the body in Silver and does
not contain a summary, sentiment, catalyst label, event extraction or LLM output. A content
hash is valid only for bytes actually obtained; hashing a URL/title envelope is forbidden.

### Corporate-action terms

A corporate action is a source-backed identity with an ordered, atomic history of complete
snapshots. Cash, stock/bonus and capitalization legs can coexist in a distribution snapshot;
rights issues, splits and consolidations retain their own terms. Planned dates remain fields
of the already-announced event and must not be mistaken for knowledge time.

Lifecycle state and terms are evidence only. This P3 table does not calculate adjustment
factors, tax, entitlement quantities, cost basis, cash flows or holding changes. It cannot by
itself make a record executable in a backtest.

## 2. Point-in-time rules

- An announcement is usable only when both `published_at <= decision_time` and PIT
  `available_at <= decision_time`; a corporate-action snapshot uses the equivalent
  `announced_at` and `available_at` dual cutoff.
- A trustworthy full source timestamp is normalized to UTC while retaining an explicit time
  basis.
- If the source exposes only date `D`, use Shanghai `D 23:59:59.999999` as the publication
  upper bound and no earlier than Shanghai `D+1 00:00` as availability. Do not assume the
  information was known before the open.
- `pit.event_time` describes the disclosure/state event. Future record, ex, payment, listing
  or subscription dates are planned economic dates, not availability clocks.
- A later correction, supplement, termination, postponement or source-status observation
  affects only decisions at or after its own availability. It cannot change prior as-of
  results.

## 3. Fail-closed admission rules

Reject or quarantine:

- the same source identity/reference returning different bytes without a source-backed new
  identity or explicit relationship;
- a corporate-action document ID that is not namespaced by its closed SSE/SZSE/BSE/CNINFO
  authority, a reference outside the matching official HTTPS host/source-native scheme, reuse
  of one document ID across revisions of the same action, or disagreement between one
  document's identity/reference, announcement clock and byte evidence;
- missing availability, source record ID, revision/document ID or ingestion lineage;
- self-links, relationship cycles, links to unknown/future documents, inferred links based
  only on title text, and conflicting eligible revisions;
- provider or authority drift within one source identity;
- non-Decimal numeric terms, non-finite values, ambiguous units/currency/tax basis, malformed
  or contradictory schedules, and revision-chain gaps or forks;
- any claim that a page/request is complete without an authoritative expected-count or
  pagination-completion proof.

## 4. Execution-sensitive promotion remains closed

Before a later P6 simulator may mutate cash or holdings, a separate promotion policy must
prove all of the following:

1. an implementation announcement or result, not a proposal or shareholder approval alone;
2. exact source-document bytes/hash, source reference, PIT lineage and no unresolved
   correction, postponement or termination;
3. complete applicable record/ex/payment/listing dates, positive terms, distribution base,
   total/excluded shares and explicit units/currency/tax basis;
4. an ordinary A-share, non-differential action with no source-specific special ex-right or
   ex-dividend formula;
5. validation against manifest-pinned calendars and effective-dated exchange rules; and
6. reconciliation with an independent adjustment factor and price continuity check.

Rights subscriptions, differential distributions, special formulae, repurchases and
cancellations, convertible-bond effects, mergers/exchanges, restructurings, tax by holder type,
fractional shares and actual portfolio accounting remain deferred even if metadata is stored.

## 5. Storage and replay acceptance

- Bronze, when acquisition is added, binds the exact request, observed headers, source schema,
  count and payload hash. Original bytes are hashed before any parser runs.
- Silver is exact-schema, primary-key sorted and content-addressed. Its manifest pins file
  hashes, quality evidence, provider/run lineage and schema/normalizer versions.
- Loading requires an external manifest SHA-256 and reruns typed domain validation completely
  offline. It must not use `latest`, directory globs or network fallback.
- Registry/watermark mutation happens only after exact replay succeeds. Coverage remains
  request- or supplied-scope coverage unless a source index proves the population and paging
  boundary.

## 6. Provider boundary

No undocumented private web JSON endpoint is a canonical interface. A future adapter must use
a documented/licensed interface or legally retained offline fixtures and must be injected for
network-free unit tests. Provider rows stop at the adapter/normalizer boundary.

Tushare announcement and dividend endpoints can be evaluated as offline acquisition
candidates, but their documented limits/permissions and fields do not establish a stable
official document identity, complete revision relationships, differential-distribution terms
or historical coverage. CNINFO's formal data-service portal is distinct from assuming bulk
rights over its public website.

## 7. P10 local-body and extraction boundary

P3 continues to store metadata, not document bodies. The P10 local importer separately retains
the exact original bytes under `bronze/event_evidence`, checks their P3 hash and byte size, and
records `retained_at`, `retention_basis` and `retention_reference`. Synthetic fixtures and
user-attested local research are distinct bases; neither grants redistribution. User attestation
is an input assertion, not automated legal verification or evidence of live acquisition.

The original extraction v1 still uses original `text/plain` UTF-8. A separate `event-text.v1`
contract now binds PDF original hash, `pypdf-6.19.0-plain.v1`, derived-text hash, parsing clock
and page mapping. Its extraction trace uses exact Unicode spans inside one page, not PDF byte
offsets. Replay re-extracts the retained original; malformed, encrypted and image-only files
fail closed. HTML/OCR remain unsupported. Do not substitute normalized text for the
source document hash. Source corrections, supplements and cancellations remain distinct P3
documents with explicit relations; P10 does not infer which investment interpretation survives.

An external response must obey `event-quotes.v1`. Quotes use exact half-open Unicode-code-point
offsets in the unmodified decoded source; symbols must occur in the source's P3 metadata. Schema
and quote validation do not prove semantic correctness, completeness, sentiment validity or
prompt-injection immunity. Source/response contents are never executed; source text is treated
as untrusted, policy fields are forbidden, and no current event output is a policy input.

The full original response and declared prompt/model are retained, with generation and recording
times. All source clocks, retention, generation and recording must be no later than the decision
cutoff. Newly recorded historical extractions cannot repair an earlier historical information set.
CLI retention/recording use the wall clock. The low-level import API accepts explicit clocks for
reproducible fixtures or trusted ingestion; these clocks are assertions, not signed time proofs.

### Integrated-source selection and outstanding authorization

The provisional integration plan is Tushare as primary, CSMAR as licensed historical and
cross-check evidence, and AKShare as auxiliary discovery. This is an architectural choice
based on existing Tushare adapters, not a measured claim that one provider is most stable.
No new live three-provider announcement pipeline is claimed by this plan. Do not average,
silently substitute or mix provider rows into canonical truth.

- Tushare `anns_d` requires separate announcement permission and has a documented 2,000-row
  per-call maximum. Reaching a limit must be treated as possibly incomplete, not proof of
  whole-market coverage. Metadata/URLs do not grant original-body retention or model access.
- AKShare `stock_notice_report` exposes Eastmoney-sourced announcement discovery. It is not
  direct exchange provenance; verify original documents and preserve the discovery source.
- CSMAR integration requires the user's authorized official SDK/API schema, dataset scope,
  historical coverage and retention/transmission rights. Do not invent an SDK contract or
  request a password in chat. Configure credentials privately after the official interface is known.
- Date-only disclosures keep the conservative P3 availability convention. Do not manufacture
  precise publication times or assume the timezone of undocumented provider time fields.

DeepSeek calls require separate payment and source-transmission opt-ins. The successful local
receipt binds the exact request, response, source/extraction and actual clocks without retaining
the API key. A synthetic connectivity test does not validate real announcement semantics or
permission to send licensed CSMAR/Tushare content to a model provider.

## 8. Primary references

The bounded CNINFO ingestion profile now provides an explicit exception to the
earlier offline-only implementation description: a CSMAR `ANN_Security` probe is
cross-checked against official issuer lookup and complete announcement-query IDs,
then official PDF bytes are retrieved in memory to calculate actual document
hashes. Bodies are discarded; Silver retains only P3 metadata. Actual capture
completion is canonical availability. This profile does not attest broader
population coverage, historical PIT, body-retention rights or model access. See
[the intake guide](../DAILY_DATA_INTAKE.md).

- [SSE information-disclosure processing guide](https://www.sse.com.cn/lawandrules/guide/stock/zbxxpljg/ssgszljg/c/c_20260424_10816642.shtml)
- [SSE STAR Market disclosure guide](https://www.sse.com.cn/lawandrules/guide/stock/kcbxxpljg/c/c_20250425_10777769.shtml)
- [BSE disclosure processing guide](https://www.bse.cn/uploads/6/file/public/202504/20250426145018_t2gpth04pu.pdf)
- [SSE equity-distribution processing guide](https://www.sse.com.cn/lawandrules/guide/documents/c/10789664/files/e5b78d32cce4406d9c835a354ade8396.docx)
- [SSE equity-distribution announcement format](https://www.sse.com.cn/lawandrules/guide/stock/zbxxpljg/ssgszljg/c/c_20260424_10816611.shtml)
- [BSE equity-distribution guide](https://www.bse.cn/cxjg_list/200025672.html)
- [SSE trading rules](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)
- [SZSE business-processing guide](https://www.szse.cn/lawrules/service/share/t20260130_618824.html)
- [Tushare announcement endpoint](https://tushare.pro/document/2?doc_id=176)
- [Tushare dividend endpoint](https://tushare.pro/document/2?doc_id=103)
- [CNINFO formal data-service portal](https://webapi.cninfo.com.cn/)
