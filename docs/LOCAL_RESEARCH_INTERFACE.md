# Local event extraction and snapshot browser

## Installation and credentials

From the repository root:

```bash
uv sync --locked --extra lakehouse --extra events --extra api --extra postgres --no-editable
uv run ashare-decision credentials-status
```

Configure `DEEPSEEK_API_KEY` and, when authorized, `TUSHARE_TOKEN` through the process
environment or the root `.env.local`. Edit the file privately; never paste keys/passwords into
chat, commit them, pass them on a command line or include them in screenshots. The local file
must be owner-only (`chmod 600 .env.local`) and is ignored by Git. Values are read without
shell expansion. `credentials-status` prints only configured/not-configured booleans and makes
no network calls. A configured token does not prove dataset entitlement.

## PDF and explicit model calls

First retain a source through `event-source` using its exact P3 metadata and separate retention
attestation. For PDF, then run:

```bash
uv run ashare-decision event-parse-pdf \
  --source-path <source-manifest-path> --source-sha256 <source-manifest-hash>
```

This returns a derived document reference, not a replacement source identity. Text extraction
does not provide OCR or visual table interpretation. Failure requires review, not fabricated
text. The installed parser version must match the version in the artifact for replay.

The following command makes **one billed request** and sends retained text to DeepSeek. Run it
only after confirming both the cost and rights to transmit that particular document:

```bash
uv run ashare-decision deepseek-extract \
  --source-path <source-manifest-path> --source-sha256 <source-manifest-hash> \
  --model deepseek-flash --allow-paid-call --allow-source-transmission
```

For PDF, also supply both `--document-path` and `--document-sha256` from `event-parse-pdf`.
There are no automatic retries. A timeout can still have incurred a provider charge; do not
treat failure as authorization to retry. Maximum input is 32,000 Unicode characters and output
is 4,096 tokens. Oversized input is rejected, not silently truncated. Source text remains
untrusted input. The response must pass schema, exact quote/entity and time checks.

Successful output contains an invocation reference and an extraction reference. Include the
extraction in the explicit `event-evidence-request.v1` used by `event-evidence`; original/PDF
sources and the exact P3 snapshot must match. `replay-event-evidence` reconstructs evidence
offline. Python `replay_invocation(layout, reference)` additionally checks the transport receipt
without calling DeepSeek. Request/response artifacts may remain locally after a rejected
extraction, but absence of a receipt is not successful semantic acceptance.

Labels/confidence are unverified interpretations. Neither valid quote offsets nor a transport
receipt gives permission to change P8 weights, execute trades or backdate knowledge.

## Read-only dashboard

```bash
uv run ashare-decision serve --port 8765
```

Open `http://127.0.0.1:8765`. This local service has no login and must not be exposed through a
public bind, reverse proxy or tunnel. It binds loopback, rejects foreign Host/Origin headers,
disallows write methods and serves its scripts/styles from the same origin.

The five views are Market, Sector, Candidates, Portfolio and History. They show stored report
values with Shanghai decision timestamps and explicit research-only warnings. Display formatting
is not strategy recalculation. There are no automatically generated sample records. History
uses bounded pages; download returns the same validated report as JSON.

Every view includes a runtime panel with a Shanghai check time, directory/database results
and fixed local-language recovery hints. Page load, **检查运行状态** and **刷新记录** request a
fresh `/api/ready` result independently of snapshot loading. There is no periodic polling.
Each new check immediately clears the preceding result. The browser stops waiting after
20 seconds; timeout, network failure, malformed/incompatible JSON or an unexpected HTTP
status displays an unconfirmed state rather than keeping a previous ready badge. Earlier
requests cannot overwrite newer results. Database failures with the valid 503 contract show
the specific manual next step. The panel never starts/migrates storage or contacts providers.
Readiness describes its check time only; data/model/strategy acceptance remains unassessed.

Frontend behavior checks use Node.js 20 or later: `node --test tests/frontend/*.test.cjs`.

| Route | Result |
| --- | --- |
| `GET /api/health` | Process liveness only; 200 even when PostgreSQL is unavailable |
| `GET /api/ready` | Fresh runtime metadata probe; 200 ready, 503 action required |
| `GET /api/runs?limit=20&offset=0` | Terminal persisted runs; limit 1–50 |
| `GET /api/runs/{run_id}` | One exact stored snapshot/report |
| `GET /api/runs/{run_id}/report` | Validated JSON attachment |
| `GET /openapi.json` | Typed API schema |

No journal means an empty view. A damaged/incompatible journal or artifact yields 503 and an
error view, never a residual decision. A RED run displays its failure, not a successful action.
GETs cannot initialize/migrate the journal, trigger acquisition or evaluate decisions. For an
older journal, follow the explicit backup/upgrade/cutover procedure in
[PostgreSQL state operations](STATE_POSTGRES.md). `init-local` defaults to PostgreSQL and
does not implicitly overwrite legacy files. Never use migration to mask corrupted data.

API integrity is `PERSISTED_BYTES_VALIDATED_NOT_FACTORY_REPLAYED`. For full strategy replay use
`replay-run` with the exact stored manifest and hash. All views keep `actionable=false` and
`execution_authorized=false`. Real-source coverage, semantic evaluation and the paper-run
acceptance window remain separate requirements.

## Runtime diagnostics (no data acquisition)

`uv run --no-sync ashare-decision runtime-check` returns the same `runtime-readiness.v1`
contract as `/api/ready`; exit 0 means `RUNTIME_READY`, exit 2 means `ACTION_REQUIRED`.
Unlike the historical P0 `doctor`, it emits stable diagnostic codes and next-step identifiers,
not exception messages, credentials or local paths. Invalid configuration also produces JSON
and exit 2. The API's layout is loaded at service startup; restart after configuration edits.

The probe checks existing directory type/read-traverse access, the private PostgreSQL locator,
database connectivity and schema ownership/version/structure fingerprint. It does not create
directories, start the database, migrate state, verify write permissions, scan market rows,
replay artifacts, contact providers/models, or install a monitor/scheduler. PostgreSQL catalog
reads share one read-only repeatable-read transaction. Connect timeout is 5 seconds; probe
statements have a 1-second timeout each (not a total request deadline). Results are uncached.

| Code | Manual response |
| --- | --- |
| `CONFIGURATION_INVALID` | Review the chosen YAML/root locally; no config values are echoed |
| `DIRECTORIES_UNAVAILABLE` | Inspect paths and read/traverse permissions; initialize only when appropriate |
| `STATE_NOT_INITIALIZED` | Use `init-local` for a new workspace |
| `STATE_LOCATOR_INVALID` | Inspect/restore the private locator, without copying secrets into chat |
| `LEGACY_MIGRATION_REQUIRED` | Follow the explicit quiesced PostgreSQL migration procedure |
| `POSTGRES_UNAVAILABLE` | Start the existing project service with `csmar start-db`, or inspect it locally |
| `STATE_SCHEMA_INVALID` / `STATE_SCHEMA_UNVERIFIED` | Inspect schema/version or restore a verified backup; do not blindly recreate tables |

`RUNTIME_READY` is **not** a healthy-data or strategy-acceptance result. Empty initialized state
can be runtime-ready. All responses retain `data_readiness=NOT_ASSESSED`,
`investment_readiness=NOT_ASSESSED`, `actionable=false`, `execution_authorized=false`. A healthy
process with blocked readiness is therefore a valid, expected combination.

## Primary service references

- [DeepSeek API](https://api-docs.deepseek.com/) and [JSON mode](https://api-docs.deepseek.com/guides/json_mode/)
- [pypdf extraction limitations](https://pypdf.readthedocs.io/en/stable/user/extract-text.html)
- [Tushare announcement interface](https://tushare.pro/document/2?doc_id=176)
- [AKShare stock documentation](https://akshare.akfamily.xyz/data/stock/stock.html)
- [CSMAR official interface information](https://www.csmar.com/contents/8/386.html)
