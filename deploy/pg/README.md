# deploy/pg — QuantInsight Pro · SQLite → PostgreSQL 17 迁移工件（P1-local）

**用途**：把 `streamlit_app/data/qi_data.db` + `users.db` 一次性迁入 PostgreSQL 17，并提供迁移验收门禁
（结构校验 → 逐行逐位对账 → 权限/护栏自检）。本地库由本目录 compose 拉起；线上（P1-online）复用同一套脚本。

**与 Spec 的对应**（`OPC参赛方案/09_数据层演进_SQLite加固与PG迁移_Spec_V1.1.md`）：§五 阶段二 P1-local（宿主 /
schema·角色 / 迁移 / 验证）；§7.0 宿主与分期；§7.1 类型映射；§7.2 权限与护栏；§九 DoD 第 2、5 条；附 A。
TodoList V1.1：QI-DL-030（本地 PG + 5 角色 + selfcheck 45/45）、QI-DL-031（工件入库）。

脚本源自 2027-01-01 Docker PG 17.12 实测（归档 `_archive/pg_migration_tested_20270101/`），**入库零修改**（仅 `03_verify.sql` 为重新生成）。

| 文件 | 作用 | 连接身份 |
|---|---|---|
| `docker-compose.yml` / `.env.example` | 本地 PG 17：`postgres:17-alpine`，`127.0.0.1:5433`，库 `qi`，命名卷，`pg_isready` 健康检查 | — |
| `01_schema.sql` | 5 角色、3 schema、21 表、append-only 触发器、最小权限、角色级 GUC；幂等 | `postgres`（或 `qi_owner` 成员） |
| `02_migrate.py` | 只读快照 → 显式逐列转换 → 单事务 DELETE+COPY+序列续号；可重跑 | 同上（脚本内 `SET ROLE qi_owner`） |
| `gen_verify.py` → `03_verify.sql` | 由 02 的表规格生成 PG 侧校验：§1 行数 §2 逐列 count/null/min/max/sum §3 不变量 §4 data_meta | psql |
| `04_reconcile.py` | SQLite↔PG 逐行逐位对账（float64 按二进制位）+ 金标接地值；`RESULT: PASS` 才算过 | 同 02 |
| `05_guard_selfcheck.py` | 45 条用例：A 只读角色 / B 应用角色 / C ETL / D 属主 vs append-only·FK / E 类型 / F 连接池 / G pandas | 四个角色各一连接 |
| `examples/migrate_manifest_20270101_local.json` | 上次实测 manifest 样例：各表行数、去重数、`identity_next` | — |

## 命令序列（Git Bash；Python ≥ 3.10）

```bash
pip install "psycopg[binary]" psycopg_pool numpy pandas sqlalchemy tzdata   # 临时 venv 即可；Windows 必装 tzdata
cd deploy/pg && [ -f .env ] || cp .env.example .env      # 编辑 .env：POSTGRES_PASSWORD 填本地一次性口令
docker compose up -d --wait                               # 等 healthcheck 通过
docker compose exec postgres psql -U postgres -d qi -Atc "select version(), current_setting('TimeZone')"   # 17.x / Asia/Shanghai
export QI_APP_PW='<本地口令>' QI_ETL_PW='<本地口令>' QI_RO_PW='<本地口令>'   # 三个角色口令只走环境变量 → psql -v，不落盘
export QI_ADMIN_DSN="postgresql://postgres:<POSTGRES_PASSWORD>@127.0.0.1:5433/qi"
SRC=../../streamlit_app/data; PY=python                   # PY = 装好依赖的解释器

# 1) 建 5 角色 + 3 schema（幂等；重跑只把三个 LOGIN 角色口令重置为本次传入值）
docker compose exec -T postgres psql -U postgres -d qi -v ON_ERROR_STOP=1 \
  -v qi_app_pw="$QI_APP_PW" -v qi_etl_pw="$QI_ETL_PW" -v qi_ro_pw="$QI_RO_PW" < 01_schema.sql
# 2) 迁移（源库只读快照；全部目标表单事务，失败整体回滚；--manifest 可选，产物含本机路径，勿入库）
$PY 02_migrate.py --qi $SRC/qi_data.db --users $SRC/users.db --pg-admin-dsn "$QI_ADMIN_DSN" --manifest /tmp/migrate_manifest.json
# 3) PG 侧校验：predictions_dup_groups / login_orphans / usage_orphans 应为 0，seq_last_value ≥ max_id，row_count = actual
docker compose exec -T postgres psql -U postgres -d qi -v ON_ERROR_STOP=1 < 03_verify.sql
# 4) 逐行逐位对账 → 期望 "RESULT: PASS — all tables bit-identical"
$PY 04_reconcile.py --qi $SRC/qi_data.db --users $SRC/users.db --pg-admin-dsn "$QI_ADMIN_DSN"
# 5) 权限/护栏自检 → 期望 "RESULT: PASS — 45/45 cases passed"（脚本默认端口 5432，本地必须覆盖为 5433）
QI_PG_PORT=5433 QI_ADMIN_DSN="$QI_ADMIN_DSN" $PY 05_guard_selfcheck.py
docker compose down -v                                    # 收尾：删除容器与数据卷
```

## 角色与权限（5 角色 · 3 schema · 21 表；`public` 留空，库与 public 的 PUBLIC 权限已回收）

| 角色 | 登录 / 连接上限 | `qi_data`（15 表） | `auth`（5 表） | `audit.audit_log` | 角色级 GUC |
|---|---|---|---|---|---|
| `qi_owner` | 否 | 属主（全部对象、序列、schema） | 属主 | 属主；但 UPDATE/DELETE/TRUNCATE 被触发器拦 | — |
| `qi_audit_writer` | 否 | — | — | 仅列级 INSERT（除 id 外）+ `SELECT(id)` | — |
| `qi_app` | 是 / 20 | S/I/U；DELETE 仅 `stock_spot` `sector_flow` `concept_board`；无 TRUNCATE | `users` S/I/U（无 DELETE）；`login_history` `usage_log` S/I；`activation_codes` S/I/U；`registration_attempts` S/I/D | 经 `qi_audit_writer` 成员资格 INSERT … RETURNING id；不可读/改/删 | search_path=qi_data,auth；stmt 30s；lock 5s；idle-in-txn 30s |
| `qi_etl` | 是 / 5 | S/I/U/D/TRUNCATE + 序列 | 无 USAGE | 无 USAGE | search_path=qi_data；stmt 15min；lock 30s；idle-in-txn 10min |
| `qi_dataagent_ro` | 是 / 4 | SELECT（含默认权限，未来新表自动继承） | 无 USAGE | 无 USAGE；库级无 TEMPORARY | read_only=on；stmt 5s；lock 2s；idle-in-txn 10s；temp_file_limit 256MB；work_mem 16MB |

S/I/U/D = SELECT/INSERT/UPDATE/DELETE。库级：`CONNECT` 授三个 LOGIN 角色，`TEMPORARY` 仅 `qi_app` `qi_etl`。日志表（`login_history` `usage_log` `audit_log`）对 users 为 `ON DELETE RESTRICT`：有记录的用户只能软删。

## 类型映射要点（镜像 SQLite 二进制语义）
- **全部 REAL → `double precision`**（与源逐位一致）。**禁 NUMERIC(p,s)**：pandas 返 Decimal，6 位小数被截断；**禁 pgloader**：默认把 REAL 映成 float4，金标 174,144,069,958.25 会变 174,144,077,824.00（自检 E2/E3 演示）。
- `volume` → `bigint`（整数，单位手）；`code` → `text` + 6 位数字 CHECK（保留前导零）；0/1 → `boolean`；列序镜像源物理列序（open, close, high, low），`SELECT *` 形状不变。
- 日期 `date`；时间戳 `timestamptz`，三种 naive 格式按 `Asia/Shanghai` 解释，库级 `timezone=Asia/Shanghai`。
- JSON：日志类（`quality_log.details_json` `usage_log.details_json` `audit_log.result_sample`）用 `jsonb`；展示型（`stock_profile.data_json` `macro_snapshot.data_json`）用 `json`，因 jsonb 重排键序会打乱渲染。源值 `''` → NULL，非法 JSON 直接中止。

## `predictions_log` 去重与序列续号
- 幂等键 `(model_id, asof_date, code)`（UNIQUE）。迁移按键去重、保留**最小 id**；组内 `pred_20d` 按位不一致则整体中止。实测 3,196 → 799，丢 2,397。
- IDENTITY 序列取 `max(sqlite_sequence.seq, max(id))` 做 `setval`，**不复用**历史已删 id（`predictions_log` 续号 165,342）；`setval` 不随事务回滚，失败只会跳号。
- `02_migrate.py` 可重跑：同一事务内按 FK 逆序 DELETE 全部 20 张目标表再 COPY；`audit.audit_log` 不在范围内——若已有审计引用 users，`DELETE auth.users` 被 FK RESTRICT 拦下（有意为之）。

## 本地 vs 线上（P1-online）
| | 本地（本目录） | 线上（待宿主 H0） |
|---|---|---|
| 实例 | Docker `postgres:17-alpine`，仅 `127.0.0.1:5433`，无 TLS | RDS PG 17：`sslmode=verify-full`、`scram-sha-256`、白名单按 E9；DSN 经 Studio Secrets 注入 |
| 执行身份 | 超级用户 `postgres` | 无超级用户：执行账号需 CREATEROLE、目标库属主、且为 `qi_owner` 成员（`GRANT qi_owner TO <账号>`）；01/02 内部已 `SET ROLE qi_owner` |
| 口令 | 本地一次性值（`.env` + `-v`） | 生产 secrets；切换日全员改密（A8），不搬旧哈希 |
| 备份 | 不需要（`down -v` 即销毁） | RDS 自动备份 + PITR，每周 pg_dump 到 OSS |

相同之处：schema / 角色 / 权限 / GUC / 02–05 脚本完全复用；合并到 `main` 时 `QI_DB_BACKEND` 默认仍为 `sqlite`。

## 备注
- 改 `02_migrate.py` 的 `TABLES` 后须重跑 `python gen_verify.py` 再生成 `03_verify.sql`；`04_reconcile.py` 与 02 共用同一份转换/去重代码。
- `05_guard_selfcheck.py` 须在 02 之后运行（用例读取迁移数据），依赖 numpy/pandas/sqlalchemy/psycopg_pool 模拟应用侧行为（G1–G5）。
- 实测记录：2027-01-01 PG 17.12 / psycopg 3.3.11，20 表 199,857 行（归档 10.52 s；本目录入库后复跑 10.87 s）；reconcile PASS，20 表行级 sha256 与归档逐一相同；selfcheck 45/45。样例 manifest 见 `examples/`。
- `03_verify.sql` §2 的 `UNION ALL` 未加 `ORDER BY`，大表列汇总行的输出顺序在并行 Append 下不稳定；比对日志请按集合比较，值应逐行相同。
- CI：Actions 的 PG service container 已接入（TodoList QI-DL-031 后半项）——`.github/workflows/db-gates.yml`，入口 `ci_run.sh`，见下节「CI（GitHub Actions）」。

## CI（GitHub Actions）

`.github/workflows/db-gates.yml`（名 `DB Gates`）在 `ubuntu-latest` 上用 `postgres:17-alpine` service container（库 `qi`、`127.0.0.1:5432`、`TZ`/`PGTZ=Asia/Shanghai`、`pg_isready` 健康检查）跑上面的命令序列 1→5：

- **触发**：`deploy/pg/**`、`streamlit_app/data/qi_data.db`、`streamlit_app/data/users.db` 或该 workflow 文件变化的 push / PR（→ `main`），以及手动 `workflow_dispatch`；`timeout-minutes: 15`、`permissions: contents: read`，仓库守卫同 quality-gate。
- **判定**：`04_reconcile.py` 必须输出 `RESULT: PASS — all tables bit-identical`、`05_guard_selfcheck.py` 必须输出 `RESULT: PASS — 45/45 cases passed`，且任一步非零退出即 job 失败（PR 检查红叉）。各步日志、`timings.tsv` 与 manifest 以 artifact `db-gates-logs` 上传（`if: always()`），汇总写入 step summary。口令为固定的一次性 CI 占位值（不是 secret）。
- **统一入口 `ci_run.sh`**：CI 与本地共用同一脚本（`deploy/pg/ci_run.sh`，参数见文件头：`PG_CONTAINER` / `QI_PG_PORT` / `QI_PG_ADMIN_PW` / `QI_APP_PW` `QI_ETL_PW` `QI_RO_PW` / `SRC_DIR` / `PY`）。01/03 经 `docker exec -i $PG_CONTAINER psql -U postgres -d qi` 执行（CI 传 `job.services.postgres.id`），02/04/05 从宿主侧连 `127.0.0.1:$QI_PG_PORT`；日志与 manifest 只写仓库外的临时目录（`${RUNNER_TEMP:-/tmp}/qi-pg-gates-logs`）。工件 01–05 零修改，平台差异（UTF-8、时区、端口）在脚本环境层处理。
- **本地验证 = 同一脚本**：对 compose 实例跑 `PG_CONTAINER=qi-pg-local QI_PG_PORT=5433 bash deploy/pg/ci_run.sh`（先 `docker compose up -d --wait`；`QI_PG_ADMIN_PW` 填 `.env` 的 `POSTGRES_PASSWORD`，三个角色口令仍只走环境变量）。
- **重跑须知**：05 会写入不可删除的审计行（`audit.audit_log` append-only）；之后在同一实例上重跑 02，`DELETE auth.users` 会被 FK RESTRICT 拦下（有意为之，脚本以非零退出）。CI 每次 job 都是新容器，不受影响；本地重跑前先 `docker compose down -v && docker compose up -d --wait`。01（幂等 + 重置角色口令）与 02（DELETE+COPY）本身可重跑——前提是库里尚无审计行。
