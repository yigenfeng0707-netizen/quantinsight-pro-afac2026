# -*- coding: utf-8 -*-
"""
QuantInsight Pro - SQLite 数据缓存层
======================================

轻量级 SQLite 数据层, 将金融数据本地缓存, 解决 ECS 服务器上 akshare 被封禁的问题.

设计原则:
- 单例模式, 全局共享一个数据库连接
- WAL 模式, 支持并发读写
- 自动建表, 零配置启动
- 数据过期检测, 过期返回 None 由调用方降级

QI-DL-015 / 019: 新增 ``connection()`` / ``transaction()``（委托 ``db.session``，每次操作开关连接），
外部调用点请改用它们；``_get_conn()``（线程本地长连接）已标 ``DeprecationWarning``，仅为 ml 目录等
历史调用点保留。A6 / A7 / A3 的写路径已切到 ``transaction()``。

版本: 1.0
日期: 2026-06-16
License: MIT
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import warnings
from dataclasses import replace
from pathlib import Path
from typing import Optional

import pandas as pd

from db.config import BACKEND_POSTGRES, BACKEND_SQLITE, BACKENDS, DBSettings
from db.engine import Engine
from db.errors import PermanentDBError
from db.repo.fundamentals import FundamentalsRepository
from db.repo.grounding import GroundingRepository
from db.repo.market_data import MarketDataRepository
from db.repo.meta import UPSERT_META_SQL, MetaRepository, meta_params
from db.repo.predictions import PREDLOG_UNIQUE_INDEX, PredictionsRepository
from db.session import connection as _session_connection

logger = logging.getLogger(__name__)

# ============================================================================
# 数据库路径
# ============================================================================

# 数据目录候选：模块相对优先（防 cwd 漂移拿到空库），cwd 相对兜底（兼容旧部署布局）
# QI-DL-020：原 _ECS_DATA_DIR=/opt/quantinsight/data 分支随阿里云 ECS 退役删除；
# 魔搭创空间 cwd=/app，走模块相对候选 → /app/data/qi_data.db，行为与此前一致。
_LOCAL_DATA_DIR_CANDIDATES = [
    Path(__file__).resolve().parent.parent / "data",   # streamlit_app/data
    Path("./data"),
]

def resolve_db_path() -> Path:
    """根据运行环境决定数据库路径（统一入口：app.py / persistence / prepare_db 共用）

    QI-DL-011：此前 app.py 自行拼接 data/qi_data.db，与本函数重复；现统一由此解析。
    QI-DL-015：新增 ``QI_DATA_DB`` 环境变量覆盖（与 ``QI_USERS_DB`` 对称），未设置时行为不变——
    供部署把行情库指到别处 / 本地验证把库重定向到临时副本，不触碰仓库内已跟踪的数据文件。
    QI-DL-020：ECS（/opt/quantinsight/data）分支已随阿里云 ECS 退役删除，未设环境变量时
    一律走本地候选（模块相对优先 → cwd 相对兜底）。
    注意：只解析路径并确保目录存在，**不会**创建数据库文件本身。
    """
    env = os.environ.get("QI_DATA_DB", "").strip()
    if env:
        p = Path(os.path.abspath(os.path.expanduser(env)))
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    db_dir = next((d for d in _LOCAL_DATA_DIR_CANDIDATES
                   if (d / "qi_data.db").exists()),
                  _LOCAL_DATA_DIR_CANDIDATES[0])
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "qi_data.db"


# 历史私有名，保留为别名以免破坏既有引用
_resolve_db_path = resolve_db_path


# ============================================================================
# 建表 SQL
# ============================================================================

_CREATE_TABLES_SQL = """
-- 全A股实时行情
CREATE TABLE IF NOT EXISTS stock_spot (
    code        TEXT PRIMARY KEY,
    name        TEXT,
    latest_price REAL,
    change_pct  REAL,
    pe_ttm      REAL,
    pb          REAL,
    total_mv    REAL,
    turnover_rate REAL,
    amount      REAL,
    change_pct_60d REAL,
    updated_at  TEXT
);

-- 个股历史行情
CREATE TABLE IF NOT EXISTS stock_history (
    code        TEXT NOT NULL,
    date        TEXT NOT NULL,
    open        REAL,
    close       REAL,
    high        REAL,
    low         REAL,
    volume      REAL,
    amount      REAL,
    pct_change  REAL,
    turnover    REAL,
    PRIMARY KEY (code, date)
);

-- 个股基本信息
CREATE TABLE IF NOT EXISTS stock_profile (
    code        TEXT PRIMARY KEY,
    data_json   TEXT,
    updated_at  TEXT
);

-- 北向资金
CREATE TABLE IF NOT EXISTS northbound_flow (
    date        TEXT PRIMARY KEY,
    net_flow    REAL,
    sh_flow     REAL,
    sz_flow     REAL
);

-- 板块资金流
CREATE TABLE IF NOT EXISTS sector_flow (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT NOT NULL,
    sector_name TEXT NOT NULL,
    change_pct  REAL,
    net_flow    REAL,
    lead_stock  TEXT
);
CREATE INDEX IF NOT EXISTS idx_sector_flow_date ON sector_flow(date);

-- 宏观指数
CREATE TABLE IF NOT EXISTS macro_indices (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date            TEXT NOT NULL,
    indicator_name  TEXT NOT NULL,
    value           REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_macro_indices_uniq ON macro_indices(date, indicator_name);

-- 资金流向
CREATE TABLE IF NOT EXISTS fund_flow (
    date        TEXT PRIMARY KEY,
    main_flow   REAL,
    retail_flow REAL,
    north_flow  REAL
);

-- 融资融券
CREATE TABLE IF NOT EXISTS margin_trading (
    date        TEXT PRIMARY KEY,
    buy_amount  REAL,
    sell_amount REAL,
    balance     REAL
);

-- 概念板块
CREATE TABLE IF NOT EXISTS concept_board (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT NOT NULL,
    board_name  TEXT NOT NULL,
    change_pct  REAL,
    net_flow    REAL,
    lead_stock  TEXT
);
CREATE INDEX IF NOT EXISTS idx_concept_board_date ON concept_board(date);

-- 市场宽度 (涨跌停/涨跌家数)
CREATE TABLE IF NOT EXISTS market_breadth (
    date        TEXT PRIMARY KEY,
    limit_up    INTEGER,
    limit_down  INTEGER,
    up_count    INTEGER,
    down_count  INTEGER,
    flat_count  INTEGER,
    total       INTEGER
);

-- 宏观快照 (JSON 汇总)
CREATE TABLE IF NOT EXISTS macro_snapshot (
    date        TEXT PRIMARY KEY,
    data_json   TEXT,
    updated_at  TEXT
);

-- 财务指标（语义层 financials 绑定表）
-- 指标 key 与 semantic/metrics.ttl 的 bindingColumn 对应：
-- revenue(营业收入) / net_profit_parent(归母净利润) / net_profit(净利润) / gross_margin(毛利率)
CREATE TABLE IF NOT EXISTS financials (
    code        TEXT NOT NULL,
    period      TEXT NOT NULL,          -- 报告期，如 2025-12-31（年报）
    metric_key  TEXT NOT NULL,
    value       REAL,
    unit        TEXT DEFAULT '元',
    source      TEXT DEFAULT 'akshare.stock_financial_abstract',
    updated_at  TEXT,
    PRIMARY KEY (code, period, metric_key)
);
CREATE INDEX IF NOT EXISTS idx_financials_code ON financials(code);

-- 数据质量门禁留痕（production_check / data_quality 每次跑写一条）
CREATE TABLE IF NOT EXISTS quality_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    overall     TEXT NOT NULL,          -- PASS / WARN / FAIL
    details_json TEXT
);

-- 模型预测日志（ml 闭环：注册模型推理留痕 → 监控页算命中率/IC 衰减）
CREATE TABLE IF NOT EXISTS predictions_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    model_id    TEXT NOT NULL,
    code        TEXT NOT NULL,
    asof_date   TEXT NOT NULL,          -- 特征日（该行行情最后日期）
    pred_20d    REAL
);
CREATE INDEX IF NOT EXISTS idx_predlog_model ON predictions_log(model_id, asof_date);

-- 数据元信息
CREATE TABLE IF NOT EXISTS data_meta (
    table_name  TEXT PRIMARY KEY,
    last_updated TEXT,
    row_count   INTEGER,
    source      TEXT
);
"""

# ============================================================================
# predictions_log 幂等迁移（QI-DL-014 / A3）
# ============================================================================
# 历史缺陷：log_predictions 是裸 INSERT 且无唯一键，每次渲染追加 800–3200 行不去重
# （生产库 3,196 行实为 799 组 × 4 重复）。迁移：重复组按 min(id) 去重后建唯一索引；
# 若某重复组内 pred_20d 不一致（含 NULL 与非 NULL 混合）→ 中止迁移、记 ERROR、保持原状。
# （PREDLOG_UNIQUE_INDEX 定义在 db.repo.predictions，本层 import 复用）

_MIG_PREDLOG_CONFLICT_GROUPS = """
SELECT COUNT(*) FROM (
    SELECT model_id, code, asof_date
    FROM predictions_log
    GROUP BY model_id, code, asof_date
    HAVING COUNT(DISTINCT pred_20d) > 1
        OR (SUM(pred_20d IS NULL) > 0 AND SUM(pred_20d IS NULL) < COUNT(*))
)
"""

_MIG_PREDLOG_DUP_GROUPS = """
SELECT COUNT(*) FROM (
    SELECT 1 FROM predictions_log GROUP BY model_id, code, asof_date HAVING COUNT(*) > 1
)
"""

_MIG_PREDLOG_DEDUP = """
DELETE FROM predictions_log
WHERE id NOT IN (
    SELECT MIN(id) FROM predictions_log GROUP BY model_id, code, asof_date
)
"""

_MIG_PREDLOG_CREATE_UX = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {PREDLOG_UNIQUE_INDEX} "
    "ON predictions_log(model_id, code, asof_date)"
)

# ============================================================================
# 数据新鲜度阈值 (分钟)
# ============================================================================

_STALE_MINUTES = {
    "stock_spot": 60,
    "stock_history": 1440,       # 24h
    "stock_profile": 1440,
    "northbound_flow": 120,
    "sector_flow": 120,
    "macro_indices": 1440,
    "fund_flow": 120,
    "margin_trading": 1440,
    "concept_board": 120,
    "market_breadth": 60,
    "macro_snapshot": 1440,
}


# ============================================================================
# QIDataDB - 单例 SQLite 数据库管理器
# ============================================================================

class QIDataDB:
    """
    QuantInsight SQLite 数据层 (单例)

    用法:
        db = QIDataDB()
        df = db.get_stock_spot()        # 读取缓存
        db.upsert_stock_spot(df)        # 写入缓存
        freshness = db.get_freshness("stock_spot")
    """

    _instance: Optional["QIDataDB"] = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self, db_path: Optional[str] = None, *, backend: Optional[str] = None,
                 pg_dsn: Optional[str] = None, pg_ro_dsn: Optional[str] = None):
        if self._initialized:
            return

        # QI-DL-015：connection()/transaction() 的配置载体。busy_timeout 沿用本层历史的 30s
        # （QI_DB_BUSY_TIMEOUT_MS 可覆盖），保证写路径在锁等待上的既有行为不变。
        # 配置异常只记日志并退回默认，不阻断 sqlite 数据层初始化。
        try:
            env_settings = DBSettings.from_env(busy_timeout_default=30_000)
        except Exception as e:
            logger.error("读取 DBSettings 失败，退回默认配置: %s", e)
            env_settings = DBSettings(busy_timeout_ms=30_000)
        resolved_backend = (backend or env_settings.backend or BACKEND_SQLITE).lower()
        if resolved_backend not in BACKENDS:
            raise PermanentDBError(
                f"未知 backend={resolved_backend!r}（支持: {', '.join(BACKENDS)}）")

        self._local = threading.local()
        if resolved_backend == BACKEND_POSTGRES:
            # QI-DL-040：PG 后端只做门面 + 仓库层（schema 由 deploy/pg/01_schema.sql 管理，
            # 不建表、不跑 sqlite 迁移；裸 connection()/transaction() 是 sqlite3 语义，PG 下拒绝）。
            self._db_path = Path(db_path) if db_path else None
            settings = replace(
                env_settings,
                backend=BACKEND_POSTGRES,
                pg_dsn=pg_dsn or env_settings.pg_dsn,
                pg_ro_dsn=pg_ro_dsn or env_settings.pg_ro_dsn,
            )
            if not settings.pg_dsn:
                raise PermanentDBError("backend=postgres 需要 QI_PG_DSN 或 pg_dsn 参数")
            self._settings = settings
        else:
            if db_path:
                self._db_path = Path(db_path)
            else:
                self._db_path = resolve_db_path()
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            # 本层历史路径就是 sqlite：backend 强制 sqlite；配置异常只记日志并退回默认。
            self._settings = replace(env_settings, backend=BACKEND_SQLITE,
                                     sqlite_path=self._db_path)

        # QI-DL-032：仓库层绑定到**本实例**的配置（显式 db_path / 测试 tmp 路径都能正确跟随），不读 env；
        # 所有仓库共享同一个 Engine 描述 → 共享其懒建的 ro / rw SQLAlchemy engine
        self._engine = Engine(settings=self._settings)
        self._meta = MetaRepository(engine=self._engine)
        self._predictions = PredictionsRepository(engine=self._engine)
        self._fundamentals = FundamentalsRepository(engine=self._engine)
        self._market = MarketDataRepository(engine=self._engine)
        self._grounding = GroundingRepository(engine=self._engine)
        if self._settings.backend == BACKEND_SQLITE:
            self._init_db()
        else:
            logger.info("QIDataDB 初始化完成（backend=postgres；schema 由 deploy/pg 管理，不建表）")
        self._initialized = True

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------

    def connection(self, *, write: bool = False, read_only: bool = False,
                   timeout_ms: Optional[int] = None, stmt_budget_ms: Optional[int] = None):
        """按操作开关的连接（QI-DL-015 / 019）：委托 ``db.session.connection``。

        每次打开新连接并设 PRAGMA（WAL / synchronous=NORMAL / busy_timeout / **foreign_keys=ON**，
        read_only 时 ``mode=ro`` + ``query_only``），退出时 commit/rollback 并 **close**。
        ``stmt_budget_ms`` 仅供已知有界的分析读放宽语句预算（如 Parquet 缓存全表物化）。

        用法::

            with db.connection(read_only=True) as conn:      # 读路径
                rows = conn.execute(...).fetchall()
            with db.transaction() as conn:                   # 单个写事务（BEGIN IMMEDIATE）
                conn.execute(...)
        """
        if self._settings.backend != BACKEND_SQLITE:
            raise PermanentDBError(
                "backend=postgres 不支持 sqlite3 风格的 connection()/transaction()；"
                "请走仓库层门面（如 grounding() / get_financials()）")
        return _session_connection(path=self._db_path, settings=self._settings, write=write,
                                   read_only=read_only, timeout_ms=timeout_ms,
                                   stmt_budget_ms=stmt_budget_ms)

    def transaction(self, *, timeout_ms: Optional[int] = None):
        """单个写事务：``connection(write=True)`` 的别名语义。"""
        return self.connection(write=True, timeout_ms=timeout_ms)

    def _thread_conn(self) -> sqlite3.Connection:
        """线程本地长连接（历史实现，供本类内部未迁移的读写方法使用）。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=30,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        """获取当前线程的数据库连接 (每线程一个)

        .. deprecated:: QI-DL-015
            线程本地长连接不关闭、不设 foreign_keys，且单例重置后旧线程仍握旧连接（A5）。
            请改用 ``with db.connection(read_only=True) as conn:`` / ``with db.transaction() as conn:``。
            仅为 ml 目录等历史调用点保留。
        """
        warnings.warn(
            "QIDataDB._get_conn() 已弃用（QI-DL-015）：请改用 db.connection(read_only=True) / "
            "db.transaction()；该线程本地连接将在后续清理中移除。",
            DeprecationWarning,
            stacklevel=2,
        )
        return self._thread_conn()

    def _init_db(self):
        """初始化数据库, 创建所有表"""
        conn = self._thread_conn()
        conn.executescript(_CREATE_TABLES_SQL)
        conn.commit()
        self._migrate_predictions_log()
        logger.info(f"QIDataDB 初始化完成: {self._db_path}")

    def _migrate_predictions_log(self):
        """A3 幂等迁移：重复组按 min(id) 去重 → 建唯一索引 ``(model_id, code, asof_date)``。

        - 组内 ``pred_20d`` 不一致 → 记 ERROR、中止、保持原状（不建索引；log_predictions 回退追加写）
        - 任何异常只记日志，绝不阻断启动
        """
        try:
            with self.transaction() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                    (PREDLOG_UNIQUE_INDEX,),
                ).fetchone()
                if exists:
                    return
                n_conflict = conn.execute(_MIG_PREDLOG_CONFLICT_GROUPS).fetchone()[0]
                if n_conflict:
                    logger.error(
                        "[A3] predictions_log 存在 %d 组重复键且组内 pred_20d 不一致，"
                        "中止迁移并保持原状（不建唯一索引）", int(n_conflict))
                    return
                n_dup = int(conn.execute(_MIG_PREDLOG_DUP_GROUPS).fetchone()[0])
                if n_dup:
                    before = conn.execute("SELECT COUNT(*) FROM predictions_log").fetchone()[0]
                    conn.execute(_MIG_PREDLOG_DEDUP)
                    after = conn.execute("SELECT COUNT(*) FROM predictions_log").fetchone()[0]
                    logger.warning("[A3] predictions_log 去重：%d 组重复键，删除 %d 行（保留 min(id)），"
                                   "%d → %d 行", n_dup, before - after, before, after)
                conn.execute(_MIG_PREDLOG_CREATE_UX)
                logger.info("[A3] predictions_log 唯一索引就绪: %s", PREDLOG_UNIQUE_INDEX)
        except Exception as e:
            logger.error("[A3] predictions_log 迁移失败（保持原状）: %s", e)

    def close(self):
        """关闭当前线程的连接（PG 后端释放引擎连接池）"""
        if self._settings.backend != BACKEND_SQLITE:
            self._engine.dispose()
            return
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ------------------------------------------------------------------
    # 通用工具
    # ------------------------------------------------------------------

    @staticmethod
    def _write_meta(conn: sqlite3.Connection, table_name: str, row_count: int, source: str = "akshare"):
        """在 **给定裸连接的当前事务内** upsert data_meta（不 commit）。

        生产写路径自 QI-DL-032 起全部走 ``MetaRepository`` / ``MarketDataRepository``（事务内调 ``db.repo.meta.upsert``）；
        本助手保留给仍持有裸 sqlite3 连接的调用方（A6 原子性测试用），与仓库共用 ``UPSERT_META_SQL``（``:name`` 参数）。
        """
        conn.execute(UPSERT_META_SQL, meta_params(table_name, row_count, source))

    def refresh_meta(self, table_name: str, source: str = "akshare") -> int:
        """按表级 ``COUNT(*)`` 刷新 data_meta.row_count（A2：row_count 必须是表级总数，不能用单只股票行数）

        门面 → ``MetaRepository.refresh``（QI-DL-032）。
        """
        return self._meta.refresh(table_name, source)

    def grounding(self) -> GroundingRepository:
        """确定性接地仓库（QI-DL-040）：DataGrounder 的点查 / 区间模板 / 宏观最新值读路径。"""
        return self._grounding

    # ==================================================================
    # Read 方法 (供 app.py 调用)
    # ==================================================================

    def get_stock_spot(self) -> Optional[pd.DataFrame]:
        """读取全A股实时行情缓存（门面 → ``MarketDataRepository``）。DataFrame 或 None（V3.13 起不做表级新鲜度检查）"""
        return self._market.get_stock_spot()

    def get_stock_history(self, code: str, days: int = 365) -> Optional[pd.DataFrame]:
        """读取个股历史行情（门面 → ``MarketDataRepository``）；DataFrame 或 None"""
        return self._market.get_stock_history(code, days)

    @property
    def is_pg(self) -> bool:
        """当前后端是否 PostgreSQL（QI-DL-061 特征层按后端路由读路径）。"""
        return self._settings.backend == BACKEND_POSTGRES

    def scan_history(self) -> Optional[pd.DataFrame]:
        """全表历史 K 线（ORDER BY code, date，跨后端含 shim；QI-DL-061 特征层读路径；空 → None）"""
        return self._market.scan_history()

    def scan_financials(self) -> Optional[pd.DataFrame]:
        """全表财务指标建模列（跨后端含 shim；QI-DL-061 特征层读路径；空 → None）"""
        return self._fundamentals.scan_financials()

    def get_history_stats(self) -> dict:
        """历史 K 线库统计（门面 → ``MarketDataRepository``）"""
        return self._market.get_history_stats()

    def history_has_code(self, code: str) -> bool:
        return self._market.history_has_code(code)

    def get_spot_from_history_latest(self) -> Optional[pd.DataFrame]:
        """用每只股票的最新一根 K 线构造行情快照（stock_spot 为空时的 UI 兜底；门面 → ``MarketDataRepository``）"""
        return self._market.get_spot_from_history_latest()

    def get_stock_profile(self, code: str) -> Optional[dict]:
        """读取个股基本信息（门面 → ``FundamentalsRepository.get_profile``）。dict 或 None"""
        return self._fundamentals.get_profile(code)

    def get_northbound_flow(self, days: int = 30) -> Optional[pd.DataFrame]:
        """读取北向资金数据（门面 → ``MarketDataRepository``）；DataFrame 或 None"""
        return self._market.get_northbound_flow(days)

    def get_sector_flow(self) -> Optional[pd.DataFrame]:
        """读取板块资金流数据（门面 → ``MarketDataRepository``）；DataFrame 或 None"""
        return self._market.get_sector_flow()

    def get_macro_indices(self) -> Optional[dict]:
        """读取宏观指数数据（门面 → ``MarketDataRepository``）：{indicator_name: {date: value, ...}, ...} 或 None"""
        return self._market.get_macro_indices()

    def get_fund_flow(self) -> Optional[dict]:
        """读取资金流向数据（门面 → ``MarketDataRepository``）：{date: {main_flow, retail_flow, north_flow}, ...} 或 None"""
        return self._market.get_fund_flow()

    def get_concept_board(self) -> Optional[pd.DataFrame]:
        """读取最新概念板块缓存（门面 → ``MarketDataRepository``）"""
        return self._market.get_concept_board()

    def get_market_breadth(self) -> Optional[dict]:
        """读取最新市场宽度统计（门面 → ``MarketDataRepository``）"""
        return self._market.get_market_breadth()

    def get_macro_snapshot(self) -> Optional[dict]:
        """读取宏观快照 JSON（门面 → ``MarketDataRepository``）"""
        return self._market.get_macro_snapshot()

    def get_margin_trading(self) -> Optional[pd.DataFrame]:
        """读取融资融券数据（门面 → ``MarketDataRepository``）；DataFrame 或 None"""
        return self._market.get_margin_trading()

    def get_freshness(self, table_name: str) -> dict:
        """查询数据新鲜度（门面 → ``MetaRepository.get_freshness``，QI-DL-032）

        Args:
            table_name: 表名

        Returns:
            {"last_updated": str|None, "row_count": int|None, "age_minutes": float|None}
        """
        return self._meta.get_freshness(table_name)

    # ==================================================================
    # Write 方法 (供 refresh_data.py 调用)
    # ==================================================================

    def upsert_stock_spot(self, df: pd.DataFrame, source: str = "akshare"):
        """批量写入全A股实时行情（**全量替换**；门面 → ``MarketDataRepository.upsert_stock_spot``；失败抛出）

        Args:
            df: 包含 akshare stock_zh_a_spot_em 原始列的 DataFrame
            source: data_meta 来源标签（默认 akshare；eastmoney_direct 传 eastmoney / baostock）
        """
        return self._market.upsert_stock_spot(df, source=source)

    def upsert_stock_spot_rows(self, df: pd.DataFrame, source: str = "qveris"):
        """按行 upsert 实时行情 (不清空全表), 供 QVeris 等重点标的增量更新（门面 → ``MarketDataRepository``）"""
        return self._market.upsert_stock_spot_rows(df, source)

    def upsert_stock_history(self, code: str, df: pd.DataFrame):
        """写入个股历史行情（A7：executemany 真正 upsert，COALESCE 不擦旧值；门面 → ``MarketDataRepository``）

        Args:
            code: 股票代码
            df: 包含 OHLCV 数据的 DataFrame
        """
        return self._market.upsert_stock_history(code, df)

    def upsert_stock_profile(self, code: str, data_json: str):
        """写入/更新个股基本信息（门面 → ``FundamentalsRepository.upsert_profile``；失败抛出）"""
        return self._fundamentals.upsert_profile(code, data_json)

    # ==================================================================
    # 财务指标（语义层 financials 绑定表）
    # ==================================================================

    # ==================================================================
    # 数据质量门禁留痕（quality_log）
    # ==================================================================

    def log_quality(self, overall: str, details: dict):
        """写一条质量门禁结果（production_check / data_quality 调用）。门面 → ``MetaRepository.log_quality``。"""
        self._meta.log_quality(overall, details)

    def get_quality_log(self, limit: int = 10) -> Optional[pd.DataFrame]:
        """读取最近 N 条质量门禁结果（治理页展示用）。门面 → ``MetaRepository.get_quality_log``。"""
        return self._meta.get_quality_log(limit)

    # ==================================================================
    # 模型预测日志（predictions_log）—— 门面 → PredictionsRepository（QI-DL-032）
    # ==================================================================

    def log_predictions(self, model_id: str, rows: list[tuple]):
        """批量落预测（同 model+code+asof 覆盖）。等价于 ``log_predictions_batch``（A3）。"""
        self.log_predictions_batch(model_id, rows)

    def log_predictions_batch(self, model_id: str, rows: list[tuple]) -> int:
        """批量落预测（A3 幂等 upsert；QI-DL-065 PG 大批量走 binary COPY）。

        门面 → ``PredictionsRepository.log_batch``，返回尝试写入的行数（供 train.py
        写 metadata.predictions_logged）。
        """
        return self._predictions.log_batch(model_id, rows)

    def get_predictions(self, model_id: Optional[str] = None,
                        limit: int = 50000) -> Optional[pd.DataFrame]:
        """读取预测日志（监控页对齐实现收益用）。门面 → ``PredictionsRepository.get``。"""
        return self._predictions.get(model_id, limit)

    def upsert_financials(self, rows: list[dict]):
        """批量写入财务指标行（主键冲突即覆盖）。门面 → ``FundamentalsRepository.upsert_financials``；失败抛出

        Args:
            rows: [{code, period, metric_key, value, unit?, source?}, ...]
        """
        return self._fundamentals.upsert_financials(rows)

    def get_financials(
        self, code: str, metric_keys: Optional[list[str]] = None, limit: int = 8
    ) -> Optional[pd.DataFrame]:
        """读取个股财务指标（按报告期倒序）。门面 → ``FundamentalsRepository.get_financials``

        Args:
            code: 股票代码
            metric_keys: 指标 key 过滤（revenue / net_profit_parent / ...）
            limit: 每个指标最多返回的期间数
        """
        return self._fundamentals.get_financials(code, metric_keys, limit)

    def upsert_northbound_flow(self, df: pd.DataFrame):
        """追加写入北向资金数据 (跳过重复日期；门面 → ``MarketDataRepository``；失败抛出)

        Args:
            df: 包含北向资金数据的 DataFrame
        """
        return self._market.upsert_northbound_flow(df)

    def upsert_sector_flow(self, df: pd.DataFrame):
        """替换今日板块资金流数据（A6 同事务；门面 → ``MarketDataRepository``）

        Args:
            df: 包含板块资金流数据的 DataFrame
        """
        return self._market.upsert_sector_flow(df)

    def upsert_fund_flow(self, data: dict):
        """写入/更新资金流向数据（门面 → ``MarketDataRepository``）

        Args:
            data: {date: {main_flow, retail_flow, north_flow}, ...}
        """
        return self._market.upsert_fund_flow(data)

    def upsert_margin_trading(self, df: pd.DataFrame):
        """写入融资融券数据（``ON CONFLICT(date)`` 覆盖；门面 → ``MarketDataRepository``）

        Args:
            df: 包含融资融券数据的 DataFrame
        """
        return self._market.upsert_margin_trading(df)

    def upsert_concept_board(self, df: pd.DataFrame, source: str = "akshare"):
        """替换今日概念板块数据（A6 同事务；门面 → ``MarketDataRepository``）"""
        return self._market.upsert_concept_board(df, source)

    def upsert_market_breadth(self, stats: dict, source: str = "computed"):
        """写入/更新当日市场宽度统计（门面 → ``MarketDataRepository``）"""
        return self._market.upsert_market_breadth(stats, source)

    def upsert_macro_snapshot(self, data: dict, source: str = "akshare"):
        """写入宏观快照 JSON（门面 → ``MarketDataRepository``）"""
        return self._market.upsert_macro_snapshot(data, source)

    def upsert_macro_indices(self, data: dict):
        """写入/更新宏观指数数据（V3.11；门面 → ``MarketDataRepository``）

        Args:
            data: {indicator_name: {date: value, ...}, ...} 或 {date: {indicator_name: value, ...}, ...}
        """
        return self._market.upsert_macro_indices(data)


# ============================================================================
# 懒实例化访问器（QI-DL-011 / A12）
# ============================================================================

def get_qi_db() -> QIDataDB:
    """进程级访问器：首次调用时才建连建表（懒实例化）。

    背景（A12 启动顺序缺陷）：此前 app.py 在模块导入期执行 ``QIDataDB()``，
    ``__init__`` 会立即建连建表，发生在 ``qi_data_db.gz`` 被解压覆盖
    ``data/qi_data.db`` **之前**——空库先被创建、再被原地覆盖，主线程持有陈旧连接。
    改为懒实例化后，首个真正的读写请求才建连，此时库已由 entrypoint / ensure_qi_data_db
    准备就绪。

    ``QIDataDB`` 自身是线程安全单例，这里不做额外缓存；请勿在模块导入期调用。
    """
    return QIDataDB()
