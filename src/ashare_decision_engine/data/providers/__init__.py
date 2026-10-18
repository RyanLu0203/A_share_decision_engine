"""Provider adapters for source-shaped, bounded reference-data fetches."""

from ashare_decision_engine.data.providers.akshare import (
    CURRENT_IDENTITY_SCOPE,
    AKShareAdapter,
    AKShareClient,
)
from ashare_decision_engine.data.providers.baostock import (
    BAOSTOCK_DAILY_FIELDS,
    BaoStockAdapter,
    BaoStockClient,
)
from ashare_decision_engine.data.providers.common import (
    ProviderError,
    ProviderErrorCategory,
)
from ashare_decision_engine.data.providers.tushare import (
    TUSHARE_ADJUSTMENT_FACTOR_FIELDS,
    TUSHARE_DAILY_FIELDS,
    TUSHARE_DAILY_INDICATOR_FIELDS,
    TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS,
    TUSHARE_SUSPENSION_FIELDS,
    TUSHARE_TRADE_CAL_FIELDS,
    TushareAdapter,
    TushareClient,
    TushareFundamentalMetricResolver,
)

__all__ = [
    "BAOSTOCK_DAILY_FIELDS",
    "CURRENT_IDENTITY_SCOPE",
    "TUSHARE_ADJUSTMENT_FACTOR_FIELDS",
    "TUSHARE_DAILY_FIELDS",
    "TUSHARE_DAILY_INDICATOR_FIELDS",
    "TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS",
    "TUSHARE_SUSPENSION_FIELDS",
    "TUSHARE_TRADE_CAL_FIELDS",
    "AKShareAdapter",
    "AKShareClient",
    "BaoStockAdapter",
    "BaoStockClient",
    "ProviderError",
    "ProviderErrorCategory",
    "TushareAdapter",
    "TushareClient",
    "TushareFundamentalMetricResolver",
]
