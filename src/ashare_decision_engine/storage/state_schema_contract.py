"""Native PostgreSQL base DDL for operational schema 7; no runtime SQLite dependency.

Column/FK/unique contracts ported from catalog schema 7. Value checks are added
by state_schema using the shared versioned validation metadata.
"""

TABLE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE "schema_migrations" (
        "version" numeric NOT NULL CHECK ("version" = trunc("version") AND "version" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "name" text NOT NULL,
        "applied_at" text NOT NULL,
        PRIMARY KEY ("version")
    )
    """,
    """
    CREATE TABLE "provider_runs" (
        "run_id" text NOT NULL,
        "provider" text NOT NULL,
        "dataset" text NOT NULL,
        "request_hash" text NOT NULL,
        "started_at" text NOT NULL,
        "ended_at" text,
        "status" text NOT NULL,
        "expected_rows" numeric CHECK ("expected_rows" = trunc("expected_rows") AND "expected_rows" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "received_rows" numeric CHECK ("received_rows" = trunc("received_rows") AND "received_rows" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "accepted_rows" numeric CHECK ("accepted_rows" = trunc("accepted_rows") AND "accepted_rows" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "rejected_rows" numeric CHECK ("rejected_rows" = trunc("rejected_rows") AND "rejected_rows" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "schema_fingerprint" text,
        "warning_count" numeric NOT NULL DEFAULT 0 CHECK ("warning_count" = trunc("warning_count") AND "warning_count" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "error_category" text,
        "code_commit" text NOT NULL,
        "config_hash" text NOT NULL,
        PRIMARY KEY ("run_id")
    )
    """,
    """
    CREATE TABLE "dataset_versions" (
        "dataset_version" text NOT NULL,
        "dataset" text NOT NULL,
        "manifest_path" text NOT NULL,
        "manifest_hash" text NOT NULL,
        "created_at" text NOT NULL,
        "row_count" numeric NOT NULL CHECK ("row_count" = trunc("row_count") AND "row_count" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "min_event_time" text,
        "max_event_time" text,
        "quality_status" text NOT NULL,
        PRIMARY KEY ("dataset_version")
    )
    """,
    """
    CREATE TABLE "watermarks" (
        "dataset" text NOT NULL,
        "last_successful_event_date" text,
        "last_dataset_version" text,
        "last_run_id" text,
        "updated_at" text NOT NULL,
        PRIMARY KEY ("dataset"),
        FOREIGN KEY ("last_run_id") REFERENCES "provider_runs" ("run_id") DEFERRABLE INITIALLY IMMEDIATE,
        FOREIGN KEY ("last_dataset_version") REFERENCES "dataset_versions" ("dataset_version") DEFERRABLE INITIALLY IMMEDIATE
    )
    """,
    """
    CREATE TABLE "snapshot_registry" (
        "snapshot_id" text NOT NULL,
        "decision_time" text NOT NULL,
        "manifest_path" text NOT NULL,
        "manifest_hash" text NOT NULL,
        "code_commit" text NOT NULL,
        "config_hash" text NOT NULL,
        "policy_version" text NOT NULL,
        "model_version" text,
        "status" text NOT NULL,
        "supersedes_snapshot_id" text,
        PRIMARY KEY ("snapshot_id"),
        FOREIGN KEY ("supersedes_snapshot_id") REFERENCES "snapshot_registry" ("snapshot_id") DEFERRABLE INITIALLY IMMEDIATE
    )
    """,
    """
    CREATE TABLE "portfolio_positions" (
        "portfolio_id" text NOT NULL,
        "symbol" text NOT NULL,
        "quantity" numeric NOT NULL CHECK ("quantity" = trunc("quantity") AND "quantity" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "average_cost" double precision NOT NULL,
        "acquired_at" text NOT NULL,
        "source" text NOT NULL,
        "effective_from" text NOT NULL,
        "effective_to" text,
        PRIMARY KEY ("portfolio_id", "symbol", "effective_from")
    )
    """,
    """
    CREATE TABLE "cash_ledger" (
        "portfolio_id" text NOT NULL,
        "event_id" text NOT NULL,
        "event_time" text NOT NULL,
        "amount" double precision NOT NULL,
        "event_type" text NOT NULL,
        "note" text NOT NULL DEFAULT '',
        PRIMARY KEY ("event_id")
    )
    """,
    """
    CREATE TABLE "watchlist" (
        "symbol" text NOT NULL,
        "effective_from" text NOT NULL,
        "effective_to" text,
        "thesis" text NOT NULL DEFAULT '',
        "invalidation" text NOT NULL DEFAULT '',
        "tags" text NOT NULL DEFAULT '[]',
        PRIMARY KEY ("symbol", "effective_from")
    )
    """,
    """
    CREATE TABLE "decision_log" (
        "snapshot_id" text NOT NULL,
        "symbol" text NOT NULL,
        "action" text NOT NULL,
        "prior_action" text,
        "score" double precision,
        "probability" double precision,
        "target_weight_low" double precision,
        "target_weight_high" double precision,
        "reason_json" text NOT NULL,
        "status" text NOT NULL,
        PRIMARY KEY ("snapshot_id", "symbol"),
        FOREIGN KEY ("snapshot_id") REFERENCES "snapshot_registry" ("snapshot_id") DEFERRABLE INITIALLY IMMEDIATE
    )
    """,
    """
    CREATE TABLE "manual_overrides" (
        "override_id" text NOT NULL,
        "effective_from" text NOT NULL,
        "effective_to" text,
        "scope" text NOT NULL,
        "value_json" text NOT NULL,
        "reason" text NOT NULL,
        "created_at" text NOT NULL,
        PRIMARY KEY ("override_id")
    )
    """,
    """
    CREATE TABLE "normalization_failures" (
        "run_id" text NOT NULL,
        "manifest_path" text NOT NULL,
        "manifest_hash" text NOT NULL,
        "normalizer_version" text NOT NULL,
        "failure_kind" text NOT NULL,
        PRIMARY KEY ("run_id"),
        FOREIGN KEY ("run_id") REFERENCES "provider_runs" ("run_id") DEFERRABLE INITIALLY IMMEDIATE,
        UNIQUE ("manifest_path", "manifest_hash")
    )
    """,
    """
    CREATE TABLE "daily_runs" (
        "run_id" text NOT NULL,
        "idempotency_key" text NOT NULL,
        "portfolio_id" text NOT NULL,
        "decision_time" text NOT NULL,
        "operations_version" text NOT NULL,
        "code_commit" text NOT NULL,
        "config_hash" text NOT NULL,
        "mode" text NOT NULL,
        "status" text NOT NULL,
        "operational_health" text,
        "started_at" text NOT NULL,
        "ended_at" text,
        "attempt_count" numeric NOT NULL DEFAULT 0 CHECK ("attempt_count" = trunc("attempt_count") AND "attempt_count" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "warning_count" numeric NOT NULL DEFAULT 0 CHECK ("warning_count" = trunc("warning_count") AND "warning_count" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "failure_category" text,
        "output_manifest_path" text,
        "output_manifest_hash" text,
        PRIMARY KEY ("run_id"),
        UNIQUE ("idempotency_key")
    )
    """,
    """
    CREATE TABLE "daily_job_attempts" (
        "run_id" text NOT NULL,
        "job_name" text NOT NULL,
        "attempt_no" numeric NOT NULL CHECK ("attempt_no" = trunc("attempt_no") AND "attempt_no" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "status" text NOT NULL,
        "started_at" text NOT NULL,
        "ended_at" text,
        "warning_count" numeric NOT NULL DEFAULT 0 CHECK ("warning_count" = trunc("warning_count") AND "warning_count" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "failure_category" text,
        "output_manifest_path" text,
        "output_manifest_hash" text,
        PRIMARY KEY ("run_id", "job_name", "attempt_no"),
        FOREIGN KEY ("run_id") REFERENCES "daily_runs" ("run_id") DEFERRABLE INITIALLY IMMEDIATE
    )
    """,
    """
    CREATE TABLE "daily_decision_registry" (
        "snapshot_id" text NOT NULL,
        "run_id" text NOT NULL,
        "decision_time" text NOT NULL,
        "portfolio_id" text NOT NULL,
        "input_snapshot_id" text NOT NULL,
        "decision_id" text NOT NULL,
        "manifest_path" text NOT NULL,
        "manifest_hash" text NOT NULL,
        "code_commit" text NOT NULL,
        "config_hash" text NOT NULL,
        "portfolio_policy_version" text NOT NULL,
        "action_policy_version" text NOT NULL,
        "operational_health" text NOT NULL,
        "decision_readiness" text NOT NULL,
        "registered_at" text NOT NULL,
        "previous_snapshot_id" text,
        PRIMARY KEY ("snapshot_id"),
        FOREIGN KEY ("previous_snapshot_id") REFERENCES "daily_decision_registry" ("snapshot_id") DEFERRABLE INITIALLY IMMEDIATE,
        FOREIGN KEY ("input_snapshot_id") REFERENCES "snapshot_registry" ("snapshot_id") DEFERRABLE INITIALLY IMMEDIATE,
        FOREIGN KEY ("run_id") REFERENCES "daily_runs" ("run_id") DEFERRABLE INITIALLY IMMEDIATE,
        UNIQUE ("manifest_path", "manifest_hash"),
        UNIQUE ("run_id")
    )
    """,
    """
    CREATE TABLE "paper_decision_reviews" (
        "review_id" text NOT NULL,
        "snapshot_id" text NOT NULL,
        "status" text NOT NULL,
        "reviewed_at" text NOT NULL,
        "registered_at" text NOT NULL,
        "manifest_path" text,
        "manifest_hash" text,
        "warning_count" numeric NOT NULL DEFAULT 0 CHECK ("warning_count" = trunc("warning_count") AND "warning_count" BETWEEN -9223372036854775808 AND 9223372036854775807),
        "failure_category" text,
        PRIMARY KEY ("review_id"),
        FOREIGN KEY ("snapshot_id") REFERENCES "daily_decision_registry" ("snapshot_id") DEFERRABLE INITIALLY IMMEDIATE,
        UNIQUE ("manifest_path", "manifest_hash")
    )
    """,
)
