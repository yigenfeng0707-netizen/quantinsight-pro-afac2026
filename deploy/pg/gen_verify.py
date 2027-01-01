"""Generate 03_verify.sql (PostgreSQL-side aggregates) from the table spec in 02_migrate.py."""
import importlib.util
import sys
from pathlib import Path


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod            # required before exec_module (dataclasses look up sys.modules)
    spec.loader.exec_module(mod)
    return mod


m = load(Path(__file__).with_name("02_migrate.py"), "qi_migrate")
NUM = {"f8", "i8"}
out = ["""-- ============================================================================
-- 03_verify.sql — PostgreSQL 侧迁移后校验（由 gen_verify.py 从 02_migrate.py 的表规格生成）
--   psql "$QI_ADMIN_DSN" -v ON_ERROR_STOP=1 -f 03_verify.sql
--   §1 逐表行数   §2 逐列 count / NULL / min / max / sum（数值列）   §3 结构不变量   §4 data_meta 对账
-- 跨库逐位对账（SQLite ↔ PostgreSQL，float64 按二进制位比较）见 04_reconcile.py。
-- ============================================================================
\\pset pager off
\\set ON_ERROR_STOP on

-- §1 逐表行数 -------------------------------------------------------------------------
""",
        " UNION ALL\n".join(
            f"SELECT '{t.schema}.{t.src}' AS tbl, count(*) AS n FROM {t.schema}.{t.src}" for t in m.TABLES) + ";\n",
        """
-- §2 逐列 count(*) / count(col) / min / max / sum（全部转 text 输出，便于与 SQLite 侧比对） --------
"""]
for t in m.TABLES:
    q = f"{t.schema}.{t.src}"
    parts = []
    for c, k in t.cols:
        if k == "json":
            parts.append(f"SELECT '{c}' AS col, count(*) AS n, count({c}) AS n_not_null, "
                         f"NULL::text AS min_v, NULL::text AS max_v, NULL::text AS sum_v FROM {q}")
            continue
        if k == "bool":                                   # PG has no min(boolean)/max(boolean)
            mn, mx, sg, typ = f"min({c}::int)", f"max({c}::int)", f"sum({c}::int)", "int"
        else:
            mn, mx, sg = f"min({c})", f"max({c})", (f"sum({c})" if k in NUM else "NULL")
            typ = {"text": "text", "ts": "timestamptz", "date": "date"}.get(k, "numeric")
        parts.append(f"SELECT '{c}' AS col, count(*) AS n, count({c}) AS n_not_null, "
                     f"{mn}::{typ}::text AS min_v, {mx}::{typ}::text AS max_v, {sg}::text AS sum_v FROM {q}")
    out.append(f"-- {q}\n" + " UNION ALL\n".join(parts) + ";\n")
out.append("""-- §3 结构不变量 -----------------------------------------------------------------------
-- 3.1 predictions_log 幂等键唯一（应为 0）
SELECT count(*) - count(DISTINCT (model_id, asof_date, code)) AS predictions_dup_groups
FROM qi_data.predictions_log;

-- 3.2 FK 孤儿行（应为 0；SQLite 时代 FK 声明未启用，现在由数据库保证）
SELECT (SELECT count(*) FROM auth.login_history l LEFT JOIN auth.users u ON u.id = l.user_id WHERE u.id IS NULL) AS login_orphans,
       (SELECT count(*) FROM auth.usage_log   l LEFT JOIN auth.users u ON u.id = l.user_id WHERE u.id IS NULL) AS usage_orphans;

-- 3.3 IDENTITY 序列已越过历史最大 id（seq_last_value 应 >= max_id）
SELECT 'predictions_log' AS tbl, (SELECT last_value FROM qi_data.predictions_log_id_seq) AS seq_last_value,
       (SELECT max(id) FROM qi_data.predictions_log) AS max_id;

-- §4 data_meta.row_count ↔ 实际行数（row_count 与 actual 应相等） ---------------------------
SELECT m.table_name, m.row_count, CASE m.table_name
         WHEN 'stock_history' THEN (SELECT count(*) FROM qi_data.stock_history)
         WHEN 'concept_board' THEN (SELECT count(*) FROM qi_data.concept_board) END AS actual
FROM qi_data.data_meta m ORDER BY 1;
""")
target = Path(__file__).with_name("03_verify.sql")
target.write_text("".join(out), encoding="utf-8", newline="\n")
print(f"written {target.name}: {len(m.TABLES)} tables, {len(''.join(out))} chars")
