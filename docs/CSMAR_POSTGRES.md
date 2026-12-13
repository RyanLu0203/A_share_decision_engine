# CSMAR + PostgreSQL

New CSMAR durable data uses PostgreSQL 17, **not SQLite**. This is the research-intake stage;
the daily engine's operational PostgreSQL migration is documented in [state operations](STATE_POSTGRES.md).

## Offline file import

For a fresh, import-only checkout with Python 3.12, `uv` and PostgreSQL 17, install
`uv sync --locked --python 3.12 --extra postgres --no-editable`. If you already installed the
full development environment, keep it. Both setups run these commands from the repository root.
Run `start-db` once after upgrading to add the two file tables to the local cluster. No login,
provider request, model or API key is needed.

```bash
uv run --no-sync ashare-decision csmar start-db
uv run --no-sync ashare-decision csmar import-file --file "/absolute/path/to/TRD_Dalyr.csv"
uv run --no-sync ashare-decision csmar replay-file SOURCE_SHA256_FROM_IMPORT
```

Use the receipt's `source_sha256` for `replay-file`. Keep exports outside Git, e.g. in
the ignored `imports/` directory. Both commands print aggregate counts and identities.
The replay runs in a read-only repeatable-read transaction and requires no local CSV.

| Input | Command | Identity and limits |
|---|---|---|
| TRD_Dalyr with `Markettype`, including mixed A/B exports | `import-file` then `replay-file` | Whole-file SHA-256. Up to 2 GiB, 25,000 rows and 8 MiB per part including its header. |
| Small A-only CSV with the eight core fields | `import-csv` then `replay` | Batch ID. Up to 16 MiB and 200,000 rows. |

`csmar.TRD_Dalyr.file.v1` accepts one UTF-8 CSV with optional BOM, LF/CRLF and one physical
line per record. Require unique headers, six-digit `Stkcd`, `Trddt`, `Opnprc`, `Hiprc`, `Loprc`,
`Clsprc`, `Dnshrtrd`, `Dnvaltrd` and `Markettype`. Additional columns remain in the source.
Export a regular file directly. Blank records, multiline fields, symlinks, malformed rows,
unsupported markets, conflicting codes or no A-share records abort the import.

| CSMAR `Markettype` | Required code prefix | Treatment |
|---|---|---|
| 1 / 32 | 60 / 688 or 689 respectively | Shanghai A observations |
| 4 / 16 | 00 / 30 respectively | Shenzhen A observations |
| 2 / 8 | 900 / 200 or 201 respectively | Retain raw B rows, exclude them from A observations |

These checks implement the supported subset of the CSMAR TRD_Dalyr field dictionary.
The Shenzhen B filter includes 201 prefixes, as illustrated by this
[SZSE-hosted issuer disclosure](https://disc.static.szse.cn/disc/disk03/finalpage/2022-08-31/ebcdc89c-4be1-4632-b0a3-4adba3c7204e.PDF#page=5).
Excluded rows are counted and byte-verified. They receive no price or date validation.
Only selected A rows receive the full observation checks below. A duplicate A-share
symbol/date anywhere in the file rejects the entire transaction, even for identical values.

The receipt reconciles `source_row_count = a_share_row_count + excluded_b_share_count`.
Symbol count, date range and distinct trading dates describe only selected observations.
An import uses one transaction. A changed file gets a new identity. An identical file
replays the existing evidence, preserving the original observation clock. Corrections can
reuse unchanged batches across files. Select exactly one file digest for each audit.

```sql
SELECT p.part_no, p.batch_id, b.row_count AS a_share_rows,
       p.original_bytes IS NOT NULL AS contains_excluded_rows
FROM csmar.daily_file_part AS p
LEFT JOIN csmar.import_batch AS b USING (batch_id)
WHERE p.source_sha256 = 'SOURCE_SHA256_FROM_IMPORT'
ORDER BY p.part_no;
```

File verification reconstructs the original export from ordered parts, including excluded
rows and exact line endings. A separate `manifest_sha256` binds the file identity, profile,
ordered batch IDs and observation clocks. Keep both hashes in your records. The manifest
detects inconsistent edits, but cannot authenticate a database owner who rewrites all evidence.
Replay also compares SQL rows with the selected batches and checks cross-part uniqueness.
A corrupt import fails verification on retry.
Preserve the original export and investigate before restoring into a separate database.
An ingestion clock does not establish historical availability. This path never sets
`available_at`, writes to the decision registry or promotes a P2 dataset.

## Optional online setup and local login

Run from the repository containing `pyproject.toml`:

```bash
brew install postgresql@17
uv sync --locked --extra dev --extra lakehouse --extra etl --extra ml --extra events --extra api --extra postgres --no-editable
uv run --no-sync ashare-decision csmar start-db
uv run --no-sync ashare-decision csmar login
```

Only the last command prompts for CSMAR account/password. Both prompts are hidden. Do not put
credentials in command arguments, shell history, chat or Git. The password is never persisted;
the session token is atomically saved in `.local/csmar/token` with mode `600`, inside a `700`
directory. A new CSMAR session may replace an old session. No SDK logging code is executed.
No request is made merely by importing modules. Session expiration stops the query: log in
again manually. The adapter does not automatically retry or bypass entitlement restrictions.

The protocol is based on the user's locally supplied CSMAR SDK 1.0.2, not a newly verified
vendor API contract. Login/access availability must still be checked with the actual account.
To make one explicit access-list request:

```bash
uv run --no-sync ashare-decision csmar check-access --allow-network
```

This checks session access, not announcement entitlement. No DeepSeek call is involved.

## Single-batch import and verification

```bash
uv run --no-sync ashare-decision csmar import-csv --file "/absolute/path/to/TRD_Dalyr.csv"
uv run --no-sync ashare-decision csmar replay BATCH_ID_FROM_IMPORT
```

`import-csv` does not modify the original file. UTF-8/BOM CSV is supported, up to 16 MiB and
200,000 rows. All original columns are retained in the stored source bytes; eight required
fields are projected into canonical SQL columns. Stock codes remain identifiers with leading
zeros. Duplicate symbol/date keys, missing/invalid values, negative amounts, fractional share
volume, excessive numeric precision, future dates and invalid OHLC relationships reject the
entire import. No filling, rounding or silently dropped rows. Zero/missing OHLC on suspended
days require a future explicit profile and currently fail closed.

One bounded live request (one symbol, at most 31 past civil dates):

```bash
uv run --no-sync ashare-decision csmar fetch-daily 000001.SZ 2026-09-01 2026-09-10 --allow-network
```

Only the fixed CSMAR HTTPS API is used, without redirects, environment proxies, automatic
retries or pagination. A returned subset is not proof of complete trading-session coverage.
Canonical API result-row JSON is retained; it is not a capture of exact wire-response bytes.

## Tables and semantics

Database: `ashare_decision_engine`, schema: `csmar`.

| Table | Stored contents | Key |
|---|---|---|
| `import_batch` | Source bytes/hash, profile, import clock, non-secret query scope, quality JSON, research-only flag | Content/profile/request batch ID |
| `daily_observation` | Symbol, date, unadjusted OHLC, volume, amount | Batch ID + symbol + trade date |
| `daily_file` | Profile, manifest digest, byte/part/row counts, excluded count, first observation time and research restriction | Original file SHA-256 |
| `daily_file_part` | Ordered link to the selected batch. Mixed and B-only parts retain original bytes. A-only parts reuse the batch bytes. B-only parts have no batch. | File SHA-256 + part number |

Batch and observation rows are committed together. Failure rolls back the whole batch. Exact duplicate input
is idempotent and retains its first observation clock; a changed source/request is a separate
batch. Select one explicit batch when querying overlapping histories. Do not aggregate all
batches as if they were independent trading observations.

```sql
SELECT batch_id, row_count, observed_at, quality ->> 'status' AS status
FROM csmar.import_batch ORDER BY observed_at DESC;

SELECT symbol, count(*) AS rows, min(trade_date), max(trade_date)
FROM csmar.daily_observation
WHERE batch_id = 'BATCH_ID_FROM_IMPORT'
GROUP BY symbol ORDER BY symbol;
```

These records deliberately lack an invented historical `available_at`. Their status remains
`RESEARCH_ONLY_UNACCEPTED`, `policy_use_authorized=false`. The separate core-contract audit
can check the eight selected units against a hash-pinned official dictionary; original batch
quality bytes and limitations remain immutable. Full universe/calendar coverage, adjustment factors,
corporate actions, publication clocks and the P2 accepted-source contract are separate gates.
This data therefore does not yet feed current P4/P8 decisions or prove announcement access.

## Core-contract preflight

```bash
uv run --no-sync ashare-decision csmar probe-contract BATCH_ID --allow-network
uv run --no-sync ashare-decision csmar contract-check BATCH_ID EVIDENCE_SHA256
```

The first command captures bounded field/count observations and the pinned official PDF into
owner-only ignored local evidence files. It does not import new market rows. The second is
zero-provider-network, uses a read-only repeatable-read SQL snapshot, verifies evidence/batch
binding and source replay, and saves an immutable audit JSON in the same private directory.
Exit 2 means formal acceptance is blocked, including when applicable core checks pass;
exit 1 means the audit could not be verified. No statement updates batches or policy flags.
The source count is a vendor-query observation, not independent calendar completeness.
See [the v1 contract](research/CSMAR_DAILY_SOURCE_CONTRACT.md) and the runnable companion
`notebooks/csmar_contract_audit.ipynb` for checks, source versions and outstanding gates.

For a private executed notebook copy, set `CSMAR_AUDIT_BATCH` and `CSMAR_AUDIT_EVIDENCE`
to the exact non-secret references, then run from the repository root:

```bash
uv run --no-sync --with nbformat --with nbclient --with ipykernel python - <<'PY'
import os
from pathlib import Path
import nbformat
from nbclient import NotebookClient

root = Path.cwd()
notebook = nbformat.read(root / "notebooks/csmar_contract_audit.ipynb", as_version=4)
nbformat.validate(notebook)
NotebookClient(notebook, timeout=120, kernel_name="python3",
               resources={"metadata": {"path": str(root)}}).execute()
nbformat.validate(notebook)
output = root / ".local/csmar/contract-evidence" / (
    "notebook-" + os.environ["CSMAR_AUDIT_EVIDENCE"] + ".ipynb")
with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
    nbformat.write(notebook, stream)
print(output)
PY
```

The runner explicitly keeps the kernel's working directory at the repository root and creates
owner-only output without overwriting a prior execution. Choose a new output name when rerunning;
keep the template unexecuted in Git.

## Independent session/event coverage

```bash
uv run --no-sync ashare-decision csmar probe-coverage BATCH_ID --allow-network
uv run --no-sync ashare-decision csmar coverage-check BATCH_ID EVIDENCE_SHA256
```

This public, token-free profile supports one SZSE A-share symbol and one past month only.
It captures the full natural-month calendar plus every published symbol-event page, bounded
to 100 events / 10 pages. It does not rewrite SQL data, attest historical daily negative
suspension states or grant P2/policy authority. See the
[coverage contract](research/CSMAR_SESSION_COVERAGE_CONTRACT.md) and
`notebooks/csmar_session_coverage.ipynb` (parameters `CSMAR_AUDIT_BATCH`,
`CSMAR_COVERAGE_EVIDENCE`). The offline checker has the same exit-2 blocked / exit-1 unverifiable
semantics as the core audit. Executed notebook and JSON outputs stay private and ignored.

## Historical daily-state candidate

```bash
uv run --no-sync ashare-decision csmar probe-status BATCH_ID COVERAGE_EVIDENCE_SHA256 --allow-network
uv run --no-sync ashare-decision csmar status-check BATCH_ID STATUS_EVIDENCE_SHA256
```

This six-field `TRD_BwardQuotation` projection excludes all adjusted prices. Three bounded
authenticated requests capture metadata, count and decoded query response. Offline replay
cross-checks normal/closed states with the pinned independent calendar and exact stored
unadjusted volume/amount. It never rewrites SQL rows or promotes full-day/negative-state/PIT
acceptance. See [the source contract](research/CSMAR_DAILY_STATE_CONTRACT.md).
The companion `notebooks/csmar_daily_state.ipynb` uses `CSMAR_AUDIT_BATCH` and
`CSMAR_STATUS_EVIDENCE`; use the private nbclient recipe above with those substitutions.
Exit 2 means verified but formally blocked; exit 1 means unverifiable.

## Versioned historical sample replay

```bash
uv run --no-sync ashare-decision csmar session-status-check BATCH_ID SESSION_EVIDENCE_SHA256
```

The separate v2 profile requires explicit states on official open sessions. Absent closed-day
rows remain unknown; the earlier v1 civil-day checker is unchanged. Selected memo samples
can corroborate a suspension/resumption relationship or demonstrate a normal-state intraday
counterexample without creating canonical events. Exact amount mismatches and global memo
duplicates remain failures. This command is offline, SQL read-only and formally BLOCKED.
See [the sample contract](research/CSMAR_SUSPENSION_SAMPLE_CONTRACT.md).
`notebooks/csmar_suspension_samples.ipynb` uses non-secret `CSMAR_SESSION_CASES`, a JSON array
of at most three exact batch/evidence pairs. Jupyter is a companion only, not a production
service or runtime requirement. Use the private execution recipe above with these substitutions.

To explain amount mismatches and repeated memo content in a verified v2 sample:

```bash
uv run --no-sync ashare-decision csmar reconciliation-check BATCH_ID SESSION_EVIDENCE_SHA256
```

This read-only replay preserves exact comparisons and every acceptance blocker.
Whole-CNY rounding patterns remain hypotheses; undated repeated text cannot
identify an actual event. Its v2 profile can resolve the source-type gate through
the exact query-attached `fieldQueryVos` dictionary, retaining the original
listFields-only verdict separately. See [source reconciliation](research/CSMAR_RECONCILIATION.md).
An expired session reports `CSMAR_AUTH_REQUIRED`; run `csmar login` locally before
another explicit request. Provider response text and secrets are never echoed.

After login, `csmar probe-reconciliation BATCH_ID SESSION_EVIDENCE_SHA256 --allow-network`
can explicitly recapture that verified sample with five bounded CSMAR requests.
It preserves the exact prior historical calendar/memo context and creates new
immutable source evidence rather than replacing old reports.

## Local server, backups and migration

The independent `csmar upgraded-source-check` additionally audits explicit
`TRDNEW_Dalyr` and dated `TSR_Stkstat` candidate probes. It keeps legacy source
identities intact, excludes filled prices and distinguishes full-day/intraday
intervals using the official calendar. Scoped consistency is separate from
end-to-end acceptance. See [the upgraded source contract](research/CSMAR_TRADING_SOURCE_CONTRACT.md).

The dedicated cluster is `.local/postgres` (mode `700`). The short socket path is
`~/.ashare-postgres/<hash-of-repository-path>` (mode `700`); `storage.postgres.socket_dir`
returns the exact path. TCP is disabled and local authentication is OS-user `peer`.
`start-db` is idempotent; it does not install a login/background scheduler. After a restart,
run `start-db` again. Stop only this project's server, keeping all data:

```bash
uv run --no-sync ashare-decision csmar stop-db
```

Back up with PostgreSQL `pg_dump --format=custom`, specifying the private socket with `--host`
and database `ashare_decision_engine`; store backups only inside a private ignored directory.
Restore with `pg_restore --no-owner` into a **new empty database**, then compare table counts
and run application replay for every imported batch. Never restore over the active database
without explicit authorization. Do not copy live PGDATA as a backup. No automatic backup
schedule has been installed. These procedures follow the
[PostgreSQL backup documentation](https://www.postgresql.org/docs/17/backup-dump.html).

The operational `state` schema is separate from CSMAR intake. Explicit migration preserves a
consistent old SQLite backup and replaces the configured state path with a private PostgreSQL
locator only after all-table parity. Neither backend falls back to SQLite on a PG error.
See [state operations](STATE_POSTGRES.md); Parquet/DuckDB analytical storage remains unchanged.

## Tests

`tests/test_csmar.py`, `tests/test_csmar_file.py` and `tests/test_csmar_file_storage.py`
use synthetic CSVs and provider responses, private temporary tokens and a real
disposable PostgreSQL database. Unit tests never call CSMAR or DeepSeek. Integration tests
create/drop only their own `ashare_csmar_test_<uuid>` database. They do not mutate real imports.
Missing PostgreSQL is an explicit failure, not a SQLite substitution or silent skip.
CI uses a PostgreSQL 17 service and a synthetic CI-only connection string. Locally run
`csmar start-db` before tests; `CSMAR_TEST_ADMIN_DSN` is only an override for the test server.
