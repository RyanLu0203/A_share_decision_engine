"""Offline annual inputs from the research archive, in CNY.

The archive includes vendor-dated candidates, so these dates can support a
retrospective sensitivity study only. They do not certify the original vintages.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb

type Amounts = dict[str, Decimal | None]
type History = dict[tuple[str, int], list[tuple[date, Amounts]]]

# The archive's version ledger already distinguishes first filings, corrected
# editions and explicit loss of evidence. Avoid using amounts reconstructed
# backwards from a later correction or extending a review-only proof indefinitely.
# Revenue is absent from that ledger. An uncorrected consolidated FS_Comins
# observation is dated from the annual IAR_Rept announcement. A correction also
# needs its own first eligible close, strictly later than the correction date.
# A vendor export that never requested revenue supplies no evidence about it.
_EVENTS = """
WITH filings AS (
    SELECT security_id, report_period, first_usable_close
    FROM dev.statement_sources
    WHERE logical_table = 'IAR_Rept' AND source_state = '4'
      AND month(report_period) = 12 AND day(report_period) = 31
      AND report_period < publication_date AND publication_date < first_usable_close
    QUALIFY row_number() OVER (
        PARTITION BY security_id, report_period
        ORDER BY first_usable_close, publication_date
    ) = 1
), revenue AS (
    SELECT s.security_id AS code, s.report_period AS period,
           greatest(f.first_usable_close, s.first_usable_close) AS usable,
           'revenue' AS metric,
           try_cast(s.payload->>'B001101000' AS DECIMAL(32,7)) AS amount
    FROM dev.statement_sources s JOIN filings f USING (security_id, report_period)
    WHERE s.logical_table = 'FS_Comins' AND (s.payload->>'Typrep') = 'A'
      AND json_exists(s.payload, '$.B001101000')
      AND (
        (s.source_state = '0' AND s.publication_date IS NULL
          AND (s.payload->>'DeclareDate') IS NULL)
        OR (s.source_state = '1' AND s.report_period < s.publication_date
          AND s.publication_date < s.first_usable_close
          AND try_cast(s.payload->>'DeclareDate' AS DATE) = s.publication_date)
      )
), versions AS (
    SELECT csmar_id AS code, fiscal_period AS period, first_usable_close AS usable,
           CASE field WHEN 'A003100000' THEN 'equity'
                      WHEN 'B002000101' THEN 'profit' ELSE 'net_profit' END AS metric,
           value_cny AS amount
    FROM dev.statement_versions
    WHERE field IN ('A003100000', 'B002000101', 'B002000000')
      AND month(fiscal_period) = 12 AND day(fiscal_period) = 31
      AND fiscal_period < publication_date AND review_only IS NULL
      AND evidence_type <> 'correction_before'
      AND (publication_date < first_usable_close
           OR (publication_date = first_usable_close AND verified_release_time < TIME '15:00'))
    UNION ALL SELECT * FROM revenue
)
SELECT code, year(period) AS fy, usable, metric,
       CASE WHEN count(DISTINCT amount) = 1 AND count(amount) = count(*) THEN min(amount) END
FROM versions
WHERE code IS NOT NULL
GROUP BY code, fy, usable, metric ORDER BY code, fy, usable, metric
"""


def annual_history(db: duckdb.DuckDBPyConnection) -> History:
    """Return full snapshots in ascending availability order for each issuer and FY.

    Select the last snapshot at or before the review close for each required
    fiscal year. A later missing or disputed field clears its previous value.
    """
    history: History = {}
    for code, year, usable, metric, amount in db.execute(_EVENTS).fetchall():
        versions = history.setdefault((code, year), [])
        if not versions:
            versions.append((usable, dict.fromkeys(("equity", "profit", "net_profit", "revenue"))))
        elif versions[-1][0] != usable:
            versions.append((usable, versions[-1][1].copy()))
        versions[-1][1][metric] = amount
    return history
