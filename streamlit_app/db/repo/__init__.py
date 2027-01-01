# -*- coding: utf-8 -*-
"""仓库层（QI-DL-032）：按领域切分的 Repository，经 SQLAlchemy Core 访问数据库。

每个 Repository 持有一个 ``db.engine.Engine`` 描述，按需取 ro / rw 的 SQLAlchemy engine；``QIDataDB`` /
``UserDB`` 逐步退化为门面（方法 → 仓库），迁移期两路并存，G7 dtype 契约与金标锁保证逐位不变。

- ``base.Repository``   读 / 写上下文（ro AUTOCOMMIT；rw ``BEGIN IMMEDIATE``）
- ``meta.MetaRepository``   ``data_meta`` 新鲜度 + ``quality_log``
- ``predictions.PredictionsRepository``   ``predictions_log``（幂等键 (model_id, code, asof_date)）
- ``fundamentals.FundamentalsRepository``   ``stock_profile`` + ``financials``
- ``market_data.MarketDataRepository``   行情 / 资金流 / 宏观 / 市场宽度（stock_history 等 12 表）
- ``grounding.GroundingRepository``   601 题评测的确定性接地查询（点查 / 区间模板 / 宏观最新值）

SQL 一律 ``text()`` + ``:name`` 参数——sqlite3 原生同样认 ``:name``，同一份 SQL 字符串在迁移期
可被裸连接路径复用；方言差异（``last_insert_rowid()`` / ``DATE()`` / ``INSERT OR REPLACE`` / ``sqlite_master`` …）
在 QI-DL-033 逐仓改写。本包**不 import** ``features`` / ``auth`` / ``ai``：依赖方向只能朝 ``db/`` 内。
"""

from db.repo.base import Repository  # noqa: F401
from db.repo.fundamentals import FundamentalsRepository  # noqa: F401
from db.repo.grounding import GroundingRepository  # noqa: F401
from db.repo.market_data import MarketDataRepository  # noqa: F401
from db.repo.meta import MetaRepository  # noqa: F401
from db.repo.predictions import (PREDLOG_UNIQUE_INDEX, PredictionsRepository,  # noqa: F401
                                 has_unique_index)

__all__ = ["Repository", "MetaRepository", "PredictionsRepository", "FundamentalsRepository",
           "GroundingRepository", "MarketDataRepository", "PREDLOG_UNIQUE_INDEX",
           "has_unique_index"]
