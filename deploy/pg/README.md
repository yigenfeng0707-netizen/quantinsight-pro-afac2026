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
| `pg_export_users.py`（+ `tests/test_pg_export_users_unit.py`） | 回滚回灌：把 PG `auth` 五表（users / login_history / usage_log / activation_codes / registration_attempts）导回 SQLite `users.db`（覆盖写 + 重置 sqlite_sequence + 先备份 `.bak-<UTC>` + 行数复核；与 02 互为逆向，`04_reconcile` 可逐位对账）。见下节「回滚回灌」（QI-DL-053 遗留） | `qi_app`（auth 五表 SELECT）或管理员 |
| `backup.sh`（+ `scripts/install_pg_backup_task.ps1`） | 本地每日备份：`pg_dump -Fc` → `_archive/backups/pg/`，保留 30 份，带 sha256 manifest；计划任务每日 03:30（QI-DL-044，见下节） | `postgres`（容器内 unix socket） |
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

## 本地 vs 线上（P1-online：零成本方案 A = 魔搭容器内 PostgreSQL 17）
| | 本地（本目录） | 线上（魔搭容器内 PG 17，`QI_DB_BACKEND=postgres`） | 可选未来（RDS，未启用） |
|---|---|---|---|
| 实例 | Docker `postgres:17-alpine`，仅 `127.0.0.1:5433`，无 TLS | 与 Streamlit 同 pod 的本地实例：Debian trixie `postgresql` 17，`127.0.0.1:5432`，PGDATA 在容器本地盘 `/var/lib/postgresql/qi-data`；只回环监听、`scram-sha-256`（`--auth-local=trust` 仅 unix socket） | RDS PG 17：`sslmode=verify-full`、白名单按 E9 |
| 执行身份 | 超级用户 `postgres` | 容器内 `postgres`（`01_schema.sql` 建 5 角色；应用/ETL/只读各用各的角色连接串） | 无超级用户：执行账号需 CREATEROLE、目标库属主、`qi_owner` 成员 |
| 口令 | 本地一次性值（`.env` + `-v`） | Studio Secrets `QI_PG_ADMIN_PW` / `QI_APP_PW` / `QI_ETL_PW` / `QI_RO_PW`（首次 enable 由工作流 `openssl rand -hex 16` 生成一次，永不覆盖、不打印）；entrypoint 拼 `QI_PG_DSN`（qi_app）与 `QI_PG_RO_DSN`（qi_dataagent_ro） | 生产 secrets；全员改密（A8） |
| 数据来源 | 02_migrate 一次性灌库 | 首启：`02_migrate.py` 从本地 SQLite 迁移（`stock_history 194,145 / financials 4,680 / users 9 / predictions_log 799`）；之后每次重建：`pg_restore --clean --if-exists --single-transaction` 还原 `<snap>/pg/qi.dump` 并核对行数 | 同左 |
| 备份 | `backup.sh` 每日 `pg_dump -Fc` → 工作区 `_archive/backups/pg/`（保留 30 份）+ 计划任务 `QIPgDailyBackup`；恢复演练见上节 | 容器内 `pg_bootstrap.py --watch`：启动即拍 + 写入指纹变化拍 dirty（5s 检查）+ 每 60s periodic + SIGTERM/app_exit 末次快照 → `/mnt/workspace/qi/snap/pg/qi.dump` + manifest(sha256/bytes/reason/row_counts)（ossfs 单文件持久卷，跨重建保留） | RDS 自动备份 + PITR，每周 pg_dump 到 OSS |

相同之处：schema / 角色 / 权限 / GUC / 02–05 脚本完全复用；合并到 `main` 时 `QI_DB_BACKEND` 默认仍为 `sqlite`（线上是否走 PG 由 Studio 变量 `QI_DB_BACKEND` 决定，开关见下节）。

## 本地备份与恢复演练（QI-DL-044）

| 文件 | 作用 |
|---|---|
| `backup.sh` | 对运行中的本地 PG（默认容器 `qi-pg-local`）执行 `pg_dump -Fc -Z 6` → `pg_restore --list` 校验可读 → 原子落盘到 `<工作区>/_archive/backups/pg/qi_YYYYMMDD_HHMMSS.dump` + sidecar `.json`（file / bytes / sha256 / created_at / container / db / pg_version）+ 追加 `backup.log`；按文件名时间戳保留最近 `QI_BACKUP_KEEP`（默认 30）份并同步删 sidecar；容器未运行且存在 `deploy/pg/.env` 时先 `docker compose up -d --wait`，备份完停回原状态。任一步失败非零退出、不留半成品（`trap cleanup EXIT` 清临时文件）。 |
| `scripts/install_pg_backup_task.ps1`（仓库根 `scripts/`） | 注册 Windows 计划任务 `QIPgDailyBackup`：每日 03:30 以当前用户经 Git Bash 运行 `backup.sh`（`-At "03:30"` 可改）；卸载 `Unregister-ScheduledTask -TaskName QIPgDailyBackup -Confirm:$false`。脚本须存为 UTF-8 **带 BOM**（Windows PowerShell 5.1 才按 UTF-8 解析中文，否则路径变量解析为 `$null`）。 |

备份目录在工作区 `_archive/backups/pg/`（仓库之外，不入 git）。日常用法：

```bash
bash deploy/pg/backup.sh                                            # 立即备份一次
QI_BACKUP_KEEP=7 bash deploy/pg/backup.sh                           # 临时改保留份数
QI_BACKUP_DIR=/tmp/x QI_PG_START=0 bash deploy/pg/backup.sh         # 自定目录 / 不自动拉起容器
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_pg_backup_task.ps1   # 注册每日 03:30 任务
```

**恢复演练（发版前 / 至少每季度一次）**：

```bash
# 1) 起一个一次性 PG 17 容器（不碰源实例；端口 5434）
docker run -d --name qi-pg-restore -e POSTGRES_USER=postgres -e POSTGRES_DB=qi \
  -e POSTGRES_PASSWORD=<一次性口令> -e TZ=Asia/Shanghai -e PGTZ=Asia/Shanghai -p 5434:5432 postgres:17-alpine
# 2) 建角色 / schema（dump 只含库对象、不含集群角色）→ 还原最新 dump
docker exec -i qi-pg-restore psql -U postgres -d qi -v ON_ERROR_STOP=1 \
  -v qi_app_pw=<口令> -v qi_etl_pw=<口令> -v qi_ro_pw=<口令> < 01_schema.sql
docker exec -i qi-pg-restore pg_restore -U postgres -d qi --clean --if-exists --single-transaction \
  < ../../_archive/backups/pg/qi_YYYYMMDD_HHMMSS.dump
# 3) 校验：03_verify.sql 不变量 + 04_reconcile.py 对源 SQLite 逐行逐位
docker exec -i qi-pg-restore psql -U postgres -d qi -v ON_ERROR_STOP=1 < 03_verify.sql
$PY 04_reconcile.py --qi ../../streamlit_app/data/qi_data.db --users ../../streamlit_app/data/users.db \
  --pg-admin-dsn "postgresql://postgres:<口令>@127.0.0.1:5434/qi"     # 期望 RESULT: PASS — all tables bit-identical
docker rm -f qi-pg-restore
```

实测（2027-01-02，PG 17.12）：`qi_20270102_130513.dump`（5,094,225 B）还原到 `qi-pg-restore` 后，20 表 `04_reconcile.py` 全部 `mism=0`、行级 sha256 与源 SQLite 逐表相同、`RESULT: PASS — all tables bit-identical`；金标 `174,144,069,958.25` 按位一致；`03_verify.sql` 不变量 `predictions_dup_groups=0` / `login_orphans=0` / `usage_orphans=0`、`seq_last_value 165341 ≥ max_id 162944`。计划任务 `QIPgDailyBackup` 注册后手动触发 `LastTaskResult=0`，产出 `qi_20270102_131745.dump`（与手动备份同字节数；`pg_dump -Fc` 含生成时间头，sha256 每次不同属正常）。保留策略用假 `docker` shim 单测（`streamlit_app/tests/test_pg_backup_unit.py` ×4，含校验失败不落正式文件）。
边界：计划任务运行前提是本地 PG 容器在运行（或 `deploy/pg/.env` 存在以便脚本自动 `compose up`）；本地 PG 容器为一次性实例时，机器重启后需先按上文命令序列拉起再依赖每日备份。

## 线上容器内 PostgreSQL：切换开关与回滚（QI-DL-053 · 零成本方案 A）

线上是否走 PG 只由一个 Studio 变量决定（`deploy/modelscope/entrypoint.sh` 门控 `if [ "${QI_DB_BACKEND:-sqlite}" = "postgres" ]`）：

| Studio 配置 | 容器行为 |
|---|---|
| 不设 / `QI_DB_BACKEND=sqlite` | 默认 SQLite 路径（零变化）：`prepare_db` 快照还原 + 解压 `qi_data_db.gz` → 探针 → Streamlit；不启动 PG、无 `[pg]` 日志 |
| `QI_DB_BACKEND=postgres` + Secrets `QI_PG_ADMIN_PW`/`QI_APP_PW`/`QI_ETL_PW`/`QI_RO_PW` | `[1.5/3]` 启动容器内 PG 17：`initdb` → `01_schema.sql` → 有合法快照（`<snap>/pg/qi.dump` + manifest sha256 匹配）则 `pg_restore` 还原并核对行数，否则 `02_migrate.py` 首次迁移 → `--watch` 后台快照；entrypoint 导出 `QI_PG_DSN`（qi_app）与 `QI_PG_RO_DSN`（qi_dataagent_ro，DataAgent 护栏层 2 要求）；停服 SIGTERM/app_exit 拍末次快照后 `pg_ctl stop` |

**开关工作流**：`.github/workflows/studio-pg-switch.yml`（Actions → `Studio PG Switch (in-container PostgreSQL)` → Run workflow）。魔搭 OpenAPI 令牌只在 GitHub Actions Secrets，所以把「配 Studio Secrets / 改变量 / 触发重建 / 盯构建 / 验收」做成可审计的 `workflow_dispatch` 开关；与部署工作流同并发组 `modelscope-deploy`（`cancel-in-progress: false`，切换与重建串行）。

| action | 行为 |
|---|---|
| `status` | 只读：打印 `QI_DB_BACKEND` 当前值、4 个 `QI_PG_*` 密钥是否存在、Studio 状态 |
| `enable` | 缺的 `QI_PG_*_PW` 用 `openssl rand -hex 16` 生成（32 位 hex，满足 `[A-Za-z0-9_.-]`）POST 到 `/secrets`（已存在则保留、永不覆盖、不打印）→ `QI_DB_BACKEND=postgres`（POST/PUT `/variables`）→ POST `/deploy` → 60×30s 盯到 `Running` → 验 `/_stcore/health` 200 ok（浏览器 UA）+ 首页 200 + 解析容器 `logs/run` 当前 boot 段：必须有 `[pg] start done backend=postgres` 且出现「首次迁移完成」或「快照还原核对通过」；有 `[probe_env]` 行时还要求 `flags.QI_DB_BACKEND=postgres`、`secrets_present.QI_PG_DSN/QI_PG_RO_DSN/QI_PG_ADMIN_PW/QI_APP_PW/QI_ETL_PW/QI_RO_PW` 全为 `true` |
| `disable` | `QI_DB_BACKEND=sqlite` → `/deploy` → 盯到 `Running` → 验 health 200 + 当前 boot 段不得出现 `start done backend=postgres`（回到默认 SQLite 路径） |

```bash
gh workflow run studio-pg-switch.yml -f action=status     # 先看状态
gh workflow run studio-pg-switch.yml -f action=enable     # 切到容器内 PG（首次会生成 4 个口令并自动首次迁移）
gh workflow run studio-pg-switch.yml -f action=disable    # 回滚到 SQLite
gh run list --workflow=studio-pg-switch.yml --limit 3
```

**回滚 runbook（目标 ≤30 分钟）**
1. 回滚前先导出 PG 期间新增/修改的用户：`deploy/pg/pg_export_users.py`（见下节「回滚回灌」）把 PG `auth` 五表写回 SQLite `users.db`；不导出直接切回时，PG 期间新注册的账号会留在 PG 快照里而不会出现在 SQLite 的 `users.db`（SQLite 侧保留切换前快照）。注意：容器内 PG 方案下容器无远程 shell，本脚本可在本地 / CI / 能连到 PG 的环境运行（本地 PG、快照还原出的 PG、未来外部宿主）；线上仅当 PG 期间无新注册写入时可跳过本步直接 `disable`。
2. `gh workflow run studio-pg-switch.yml -f action=disable`，等 run 绿色（重建 + 验收，镜像层缓存命中时数分钟；冷构建约 16–18 分钟）。
3. 验收：`curl -A "Mozilla/5.0" https://gsym236998-quantinsight-pro.ms.show/_stcore/health` → `200 ok`；首页 200；容器日志无 `[pg]` 行；`/mnt/workspace/qi/snap/pg/qi.dump` 保留（PG 快照不删，便于再次 `enable` 直接还原）。
4. 再次启用：`gh workflow run studio-pg-switch.yml -f action=enable` → 日志应出现 `还原 PG 快照 … 快照还原核对通过 … start done backend=postgres restored=True`（证明快照跨重建持久）。

**实测（2027-01-02，main `3a3de53`，`studio-pg-switch.yml` 三次 dispatch）**
- 对照（合并后自动部署 run `53263148695`，新 entrypoint + 旧 env）：探针 v7 `flags` 仅 `QI_PERSIST/QI_SNAP_INTERVAL/QI_FIN_BOOTSTRAP`、无 `QI_DB_BACKEND`，无 `[pg]` 行 → SQLite 路径零变化。
- `enable` run `53263719318`：4 个 `QI_PG_*_PW` 新建（len=32，value hidden）→ `QI_DB_BACKEND: <unset> -> postgres` → Building→Deploying×3→Running（约 2 分钟，镜像层缓存）→ 新 pod `…4c0c-85cf48545-kmw7f`：`[pg] initdb` → `create database qi` → `应用 01_schema.sql` → `未发现 PG 快照 → 走首次迁移` → `首次迁移完成：{'stock_history': 194145, 'financials': 4680, 'users': 18, 'predictions_log': 799}` → `start done backend=postgres restored=False` → `snapshot reason=startup bytes=5095743 sha256=a880165d4e6a`；health 200 ok、首页 200；探针 `flags.QI_DB_BACKEND=postgres`，`secrets_present.QI_PG_DSN/QI_PG_RO_DSN/QI_PG_ADMIN_PW/QI_APP_PW/QI_ETL_PW/QI_RO_PW` 全为 `true`。（线上 `users=18`，本地 SQLite 快照为 9；以线上 `users.db` 为准。）
- `disable` 回滚 run `53264098150`（dispatch→验收通过 **2 分 49 秒**，远小于 30 分钟目标）：`QI_DB_BACKEND: postgres -> sqlite` → 新 pod `…dd9e-55687b9675-24l9f` 只走 `[1/3]` prepare_db（users/audit restored），无 `[pg]` 行；探针 `flags.QI_DB_BACKEND=sqlite`、`QI_PG_DSN/QI_PG_RO_DSN=false`（`QI_PG_*_PW` 仍为 `true`：Studio Secrets 始终注入容器 env，只是 entrypoint 不导出 DSN、不启动 PG）；health 200、首页 200。
- 再次 `enable` run `53264435293`：4 个密钥 `keep existing secret (never overwritten)`；新 pod `…a11a-547498cf46-b7h8n`：`[pg] initdb` → `还原 PG 快照（qi.dump 5095743 bytes, reason=periodic）` → `快照还原核对通过：{'stock_history': 194145, 'financials': 4680, 'users': 18, 'predictions_log': 799}` → `start done backend=postgres restored=True` —— PG 快照跨重建（且跨一次 SQLite 回滚）在 `/mnt/workspace/qi/snap/pg/` 持久并可自动还原；health 200、首页 200。
- 线上现状：`QI_DB_BACKEND=postgres`（容器内 PG 17），`/mnt/workspace/qi/snap/pg/qi.dump` + manifest 随 60s 周期/脏写更新；回滚随时可 `action=disable`。实证：`OPC参赛方案/QI-DL-053_线上切换与回滚演练_实证_2027-01-02.json`。

**边界**：单容器双进程（PG + Streamlit），pod 重建时同时重启 PG，RPO ≈ 最多 1 个周期（默认 60s 周期 + 5s 脏写检测 + SIGTERM 末次快照）；PGDATA 只在容器本地盘，`/mnt/workspace` 只放单文件 dump + manifest；`QI_AUDIT_SINK` 自 2027-01-02 起线上为 `pg`（PR #43 + run `53267270053`，审计事件落 PG `audit.event_log`；旧 `audit.db` 32 行仍随 SQLite 快照保留）；容器内 PG 仅回环监听、无 TLS，连接不跨 pod；`deploy-modelscope.yml` 的变量同步只管理 `QI_PERSIST/QI_SNAP_*`，不会覆盖 `QI_DB_BACKEND`/`QI_AUDIT_SINK`。

## 线上运行监控与影子比对（DoD 7 / QI-DL-052，2027-01-02）

两个脚本都在 `streamlit_app/scripts/`，只在 `QI_DB_BACKEND=postgres` 的 entrypoint 分支启动，默认 sqlite 路径零变化；输出均为单行 JSON 结构化日志（前缀 `[mon]` / `[shadow]`），随容器日志被平台采集（`logs/run`），不落库、不发外部请求。

**`pg_monitor.py`（DoD 7：RSS 峰值 / 连接数 / 慢查询）** — entrypoint 在 streamlit 启动后后台拉起 `--watch --app-pid "$APP_PID"`，每 `QI_MON_INTERVAL`（默认 60s）输出一条：

```json
[mon] {"seq":1,"ts":"...Z","app_pid":399,"rss":{"app_kb":..,"pg_kb":..,"pg_procs":..,
  "container_current_kb":..,"container_peak_kb":..,"mem_total_kb":..,"budget_mb":4096,"within_budget":true},
  "pg":{"connections":{"total":..,"active":..,"idle":..,"idle_in_transaction":..,"by_state":{...}},
        "max_connections":100,"slow_ms":1000,"slow_count":0,"slow":[]},"errors":[]}
```

- RSS：`/proc/<streamlit_pid>/status` VmRSS + 全部 postgres 进程 RSS 之和 + cgroup（v2 `memory.current/memory.peak`，回退 v1）峰值；预算 `QI_RSS_BUDGET_MB`（默认 4096 = 线上 16GB 容器的 25%），`within_budget = container_peak_kb <= budget_mb*1024`；
- 连接数：`pg_stat_activity WHERE datname=当前库` 按 `state` 分组（total/active/idle/idle in transaction）；`max_connections` 来自 `SHOW max_connections`；
- 慢查询：`state='active' AND clock_timestamp()-query_start > QI_SLOW_MS`（默认 1000ms）计数 + Top5（pid/state/dur_ms/query 截断 120 字符、空白折叠）；
- 信号：`SIGTERM/SIGINT` 时发 `{"final":true,"samples":N,"peaks":{...},"within_budget":..,"uptime_s":..}` 后退出；任何采集失败只进 `errors`（fail-open），绝不阻断应用。

**`pg_shadow_diff.py`（QI-DL-052 / DoD 6：双读 diff）** — entrypoint 在 `pg_bootstrap.py --start` 之后**后台**跑一次（PG 为静止状态，与探针/Streamlit 启动并行，不拖慢启动；2 vCPU 上全量 15 表比对约 70s，2027-01-02 线上实测 71.4s）：用 QI-DL-038 `db.shadow.ShadowReadRepository` + `db.shim.apply_frame_shim` 对 `qi_data` 15 表做 SQLite 副本 vs PG 全量双读（行数/列序/dtype/行多重集/规范化哈希，浮点容差 1e-9；`predictions_log` 按 D4 `MIN(id)` 去重口径对齐），输出 `[shadow] {"ok":true,"tables":15,"diffs":0,"rows":{...},"elapsed_ms":..}`，`ok=false` 退出码 1 但不阻断启动。数据访问/比对逻辑在 `streamlit_app/db/shadow_diff.py`（G8 边界），脚本只做参数解析与日志。

**开关工作流验收**：`studio-pg-switch.yml` 的 Verify 步把 `[shadow]`/`[mon]` 行一并打印；`[mon]` 采样缺失只告警、`within_budget=false` 判失败；`[shadow] ok=false` 只告警（PG 为系统记录，与本地 SQLite 副本出现差异可能是 PG 期间写入所致）。单测：`tests/test_pg_observe_unit.py`（合成输入 + CLI + 真实 PG 集成，入 `db-gates.yml`）。

## 回滚回灌：pg_export_users.py（QI-DL-053 遗留，2027-01-02）

**用途**：线上切到 PG 后若需回滚 SQLite，把 PG 里 PG 期间新注册/改密/登录/用量等 `auth` 五表写回 `users.db`，使回滚后这些用户仍然可用。与 `02_migrate.py` 互为逆向（转换逐列对齐：bigint→int、boolean→0/1、timestamptz→Asia/Shanghai 本地串（整秒 `YYYY-MM-DD HH:MM:SS`，含微秒 `YYYY-MM-DDTHH:MM:SS.ffffff`）、jsonb→JSON 文本），导出结果可被 `04_reconcile.py` 逐位对账。

**行为**：① 目标 `users.db` 存在时先用 SQLite 在线 backup API 备份为 `<users.db>.bak-<UTC>`（`--no-backup` 可关）；② 目标不存在时按 `auth/database.py` 同一份 DDL 建表；③ 单事务：按 FK 逆序 DELETE 五表 → 父先子后 INSERT → `sqlite_sequence` 重置到 `max(id)`（空表删序列行）；④ 导出后复核 SQLite 行数 == PG 行数，不等则退出码 2；DSN/口令在错误消息里脱敏，不打印。

```bash
# 本地 / 可连到 PG 的环境（qi_app 角色即可，也可传管理员 DSN；默认目标 streamlit_app/data/users.db）
python deploy/pg/pg_export_users.py --pg-dsn "postgresql://qi_app:<口令>@127.0.0.1:5433/qi" --users-db streamlit_app/data/users.db
# 输出一行 JSON：{"ok": true, "tables": {"users": {"pg": 9, "sqlite": 9}, ...}, "users_db": "...", "backup": "...bak-20270102T...Z"}
```

**实测（2027-01-02，一次性 PG 17.12 容器 `qi-pg-export-drill`：`01_schema.sql` → `02_migrate.py` 199,857 行 → 导出 → 对账）**
- 导出（qi_app DSN）：`users 9 / login_history 68 / usage_log 139 / activation_codes 0 / registration_attempts 2`，`ok=true`，首次自动备份 `.bak-<UTC>`；
- `04_reconcile.py --qi streamlit_app/data/qi_data.db --users <导出后的 users.db> --pg-admin-dsn ...` → `RESULT: PASS — all tables bit-identical`（含 `auth.users/login_history/usage_log/activation_codes/registration_attempts` 五表逐行逐位相同、`ts`/`bool`/`jsonb` 反向格式全部兼容 `02_migrate.load_table`）；
- 模拟 PG 期间新注册：PG 插入 `pg_period_user`（id=10）+ 一条 login_history → 再导出 → SQLite 出现该用户（`users=10, login_history=69`）、其登录行 1 条；回滚后 SQLite 继续注册新用户拿到 `id=11`、`sqlite_sequence=11`（AUTOINCREMENT 接续正确）。
- 单测/集成：`tests/test_pg_export_users_unit.py`（6 单测 + 1 PG 集成，本地 7 passed；已入 `db-gates.yml` pg-migration 列表与 paths）。

**边界**：容器内 PG 方案下容器无远程 shell，线上回滚若 PG 期间有新用户写入无法在容器内执行本脚本（只能 `disable` 切回切换前 SQLite 快照；新用户留在 PG 快照 `/mnt/workspace/qi/snap/pg/qi.dump`，再次 `enable` 可恢复）；本地 PG / CI / 快照还原出的 PG / 未来 RDS 均可直接运行。导出只覆盖 `auth` 五表（`qi_data` 业务表由 02/04 体系负责，不在回滚回灌范围）。

## 数据仓库刷新：8 张空表落库 + 调度器（QI-DL-060，2027-01-02）

`streamlit_app/refresh_data.py` 是数仓的唯一写入入口（跨后端：默认 SQLite，`QI_DB_BACKEND=postgres QI_PG_DSN=...` 时写 PG）。
QI-DL-060 把它修到「在开发/训练机按 cron 跑一次，8 张此前为空的表就有真实数据、`data_meta` 新鲜度真实化」：

```bash
# 开发/训练机（Windows 无 cron 用内置调度；Linux 用 cron）
cd streamlit_app && QI_DB_BACKEND=postgres QI_PG_DSN="postgresql://qi_etl:<pw>@127.0.0.1:5433/qi" python refresh_data.py
python refresh_data.py --schedule            # 内置调度：工作日 09:00–15:30 每 30min 快速 + 16:00 完整（可 --quick-minutes/--full-at/--max-runs）
# cron 等价（见文件头注释）；每次运行末行输出 [refresh] {ts, full, ok, success/total, elapsed_s, backend, steps, rows} JSON 供 grep/采集
```

**数据源与修复（2027-01-02 本机实测）**：东财 push2 直连与 `stock_zh_a_spot_em`/`stock_board_industry_name_em` 被代理断连，
依次回退 Baostock→akshare 备用接口。帧构造抽为纯函数模块 `features/refresh_frames.py`（无 IO，26 单测覆盖）：
- 北向 `stock_hsgt_hist_em("沪股通"/"深股通")` 列 `当日成交净买额`，2024-08-19 后未披露（NaN）——合并两侧、只落有披露的日期（2,264 行），不再 `fillna(0)` 写假 0；
- 大盘资金流 `stock_market_fund_flow` 按**列名**取 `主力净流入-净额`（main）、`中单+小单净流入-净额`（retail），不再按 iloc 位置取列（原实现取到的是指数价格）；
- 两融 `stock_margin_sse` 列 `信用交易日期`（`YYYYMMDD`）→ 仓库层 `norm_date_str` 统一归一为 ISO；接口无「融资偿还额」，按 余额(昨)+买入-余额(今) 反推；
- 宏观 `2008年12月份` → `2008-12-01`；`upsert_macro_snapshot` 递归把 NaN/±inf 转 None（`json.dumps` 默认写 `NaN` 字面量，PG `json` 列直接拒绝）；
- 东财路径「成功」改判据为**实际落库行数 > 0**（原 Baostock 板块兜底 0 行也报 ✅，导致 sector_flow 永远空表）；北向为追加语义，重跑 0 新增不算失败。

**实测（2027-01-02，本地 PG `qi-pg-local:5433`，stock_history 194,145 行存量、8 表从 0 起）**：
`stock_spot 800`（history 最新 K 线回填，`source=history_latest`）、`northbound_flow 2264`、`sector_flow 90`、`fund_flow 120`、
`margin_trading 43`（含反推偿还额）、`market_breadth 1`（由真实 spot 计算 279 涨/497 跌）、`macro_indices 60`、`macro_snapshot 1`；
`data_meta` 10 表全部刷新（真实 source + last_updated）。QVeris 兜底在 total_mv 全 NULL 时 `nlargest` 崩溃已修（回退 head）。

**边界**：`stock_spot` 依赖东财全量行情或 history 回填，东财被封且无 history 时为空；上交所两融只覆盖沪市；北向 2024-08-19 后交易所不再披露当日净买额（数据到 2024-08-16 为止，属数据源事实非缺陷）。测试：`tests/test_refresh_frames_unit.py`（26）+ `test_pg_repository_integration.py::test_qi_dl060_multisource_column_maps_and_date_norm_on_pg`（真实 PG）。

## 表卡/血缘自动化（QI-DL-063，2027-01-02）

`06_table_cards.py` 从**活库**读 `information_schema` + `pg_description`（COMMENT）+ 约束/索引/行数/`data_meta` 刷新指纹，
与内置血缘映射（上游管线 → 表 → 消费方）合并，生成 Data 域表卡（对接 06 号 QI-DA-007 本体 Data 域）：

```bash
# 守卫模式：qi_data 表+列、其余 schema 表级必须有 COMMENT（ci_run.sh step 06 自动执行）
python deploy/pg/06_table_cards.py --pg-admin-dsn "$QI_ADMIN_DSN" --check
#   → 期望 "RESULT: PASS — comment coverage 100%（qi_data 15 表 83 列全注释；其余 schema 表级注释齐全）"

# 生成模式：Markdown + JSON 表卡
python deploy/pg/06_table_cards.py --pg-admin-dsn "$QI_ADMIN_DSN" \
    --out-md deploy/pg/table_cards.md --out-json deploy/pg/table_cards.json
```

- **COMMENT 的权威来源在 `01_schema.sql`（§3.9）**：23 张表级 COMMENT + qi_data 83 条列级 COMMENT（含单位/反推口径/兜底链/
  幂等键等运维要点）；COMMENT 天然幂等。**新增列必须同步补 COMMENT**——`06 --check`（CI step 06）会拦，单测
  `tests/test_table_cards_unit.py` 静态解析 01_schema.sql 提前挡。
- 表卡与 schema 永不漂移：生成器只读不改，表卡读的就是活库生效的同一份 COMMENT；行数/最近刷新为生成时快照。
- 血缘映射为静态人工维护（代码标识可追溯）；新表缺映射只 WARN 不 fail，`LINEAGE` 缺项由单测硬断言。
- CI：`db-gates.yml` 的 pg-migration job 顺序为 **00→07**（06 断言 `RESULT: PASS — comment coverage 100%`，07 断言 `RESULT: PASS — metric cards lint`）。

## 口径卡编译校验（QI-DL-064，2027-01-02）

`streamlit_app/semantic/metrics/` 新增**数据域 SQL 口径卡**（`sql_cards.py`，10 张）与编译校验层：

- `sql_cards.py`：每张卡 `sql_template` 是对 qi_data 真表**完整、只读、单行**的 SQL（涨跌比/北向累计/两融余额/
  主力净流入/平均 PE/单日最大成交额/最强板块等），带执行契约字段（`expected_columns/type/nonnull`）；
- `compile_check.py`：结构校验（11 字段 + status/version 白名单 + 写语句黑名单）→ **PG `PREPARE` 真编译 +
  `EXPLAIN EXECUTE` + 执行类型契约**（三方一致之卡↔活库环）→ sqlglot 静态解析兜底（无 PG 环境）；
- `lint_metrics.py`：CLI 四层 lint（结构/编译/内部一致/三方一致抽检），`RESULT: PASS/FAIL — metric cards lint`；
  语义层 10 张卡（cards.py）source_tables 为评测/回测产物（external），本轮仅结构+内部一致校验并 WARN 缺
  sql_template（QI-DA-002b 范围），material↔runs_real 深度抽检待 QI-DA-011/012；
- CI：`ci_run.sh` step 07（qi_app 只读真编译，断言 PASS 行）。

```bash
python semantic/metrics/lint_metrics.py --pg-dsn "$QI_PG_DSN"    # 退出码非 0 即门禁红
```

## 训练管线切 PG + binary COPY（QI-DL-065，2027-01-02）

训练/监控全表读路径与预测日志写入全面 PG 化：

- **读侧 `streamlit_app/db/pg_copy.py`**：实现 PostgreSQL binary COPY 协议（`PGCOPY\n\xff\r\n\x00` + `flags/ext_len` + `n × (int32 len + bytes)`，`-1` 为 NULL/trailer；date = int32 距 2000-01-01 天数，timestamptz = int64 微秒，json/jsonb = 1B 版本 + UTF-8）的解析/编码与 `read_copy_frame` / `copy_rows_binary`；输出经 `apply_frame_shim(df, is_pg=True)` 收敛回 legacy shape。
  - `stock_history` 194,146 行实测：`read_copy_frame` 与 `SELECT *` + shim **逐位一致**（列序/dtype/数值 BIT-IDENTICAL）；纯 Python 解码 2.06 s vs psycopg3 C 二进制结果协议 0.91 s，故 `scan_history` **默认保留 psycopg3 二进制结果协议**，设 `QI_PG_COPY_BINARY=1` 可切 binary COPY 作为协议级对账路径。
  - `ml/monitor.py` 由 `get_stock_history_df` 改走 `ml.feature_store.load_history`：PG 后端走 `db.scan_history()`，SQLite 走 QI-DL-023 parquet 缓存，统一读路由。
- **写侧 `db/repo/predictions.py`**：PG 且批量 ≥50 行走 `COPY ... FROM STDIN (FORMAT binary)` → `CREATE TEMP TABLE _qi_pred_stage ... ON COMMIT DROP` → `INSERT ... ON CONFLICT(model_id, code, asof_date) DO UPDATE SET ts=excluded.ts, pred_20d=COALESCE(...)`，单事务幂等；小批量与 SQLite 沿用 executemany，缺失唯一约束时均回退追加写并告警。`naive` 时间戳按 `Asia/Shanghai` 解释，与 `db.dialect.ts_expr` 同口径；NaN/inf 浮点编码为 SQL NULL。门面 `log_predictions_batch` 透传写入行数。
- **训练闭环 `ml/train.py`**：新增 `--log-predictions` / `--pred-asof`，训练后对最新截面预测并按幂等键写入 `predictions_log`；metadata 增 `backend` / `predictions_logged` / `prediction_asof`。
- **测试**：`tests/test_pg_copy_unit.py`（协议纯函数/非法流防御/类型往返）+ `tests/test_qi_dl065_training_pg.py`（真实 PG 两读路径逐位一致、COPY 幂等与 NULL COALESCE、监控路由、SQLite 回退），均纳入 `db-gates.yml` paths。

## 备注
- 改 `02_migrate.py` 的 `TABLES` 后须重跑 `python gen_verify.py` 再生成 `03_verify.sql`；`04_reconcile.py` 与 02 共用同一份转换/去重代码。
- `05_guard_selfcheck.py` 须在 02 之后运行（用例读取迁移数据），依赖 numpy/pandas/sqlalchemy/psycopg_pool 模拟应用侧行为（G1–G5）。
- 实测记录：2027-01-01 PG 17.12 / psycopg 3.3.11，20 表 199,857 行（归档 10.52 s；本目录入库后复跑 10.87 s）；reconcile PASS，20 表行级 sha256 与归档逐一相同；selfcheck 45/45。样例 manifest 见 `examples/`。
- `03_verify.sql` §2 的 `UNION ALL` 未加 `ORDER BY`，大表列汇总行的输出顺序在并行 Append 下不稳定；比对日志请按集合比较，值应逐行相同。
- CI：Actions 的 PG service container 已接入（TodoList QI-DL-031 后半项）——`.github/workflows/db-gates.yml`，入口 `ci_run.sh`，见下节「CI（GitHub Actions）」。

## CI（GitHub Actions）

`.github/workflows/db-gates.yml`（名 `DB Gates`）在 `ubuntu-latest` 上用 `postgres:17-alpine` service container（库 `qi`、`127.0.0.1:5432`、`TZ`/`PGTZ=Asia/Shanghai`、`pg_isready` 健康检查）跑上面的命令序列 1→7：

- **触发**：`deploy/pg/**`、`streamlit_app/data/qi_data.db`、`streamlit_app/data/users.db` 或该 workflow 文件变化的 push / PR（→ `main`），以及手动 `workflow_dispatch`；`timeout-minutes: 15`、`permissions: contents: read`，仓库守卫同 quality-gate。
- **判定**：`04_reconcile.py` 必须输出 `RESULT: PASS — all tables bit-identical`、`05_guard_selfcheck.py` 必须输出 `RESULT: PASS — 45/45 cases passed`，且任一步非零退出即 job 失败（PR 检查红叉）。各步日志、`timings.tsv` 与 manifest 以 artifact `db-gates-logs` 上传（`if: always()`），汇总写入 step summary。口令为固定的一次性 CI 占位值（不是 secret）。
- **统一入口 `ci_run.sh`**：CI 与本地共用同一脚本（`deploy/pg/ci_run.sh`，参数见文件头：`PG_CONTAINER` / `QI_PG_PORT` / `QI_PG_ADMIN_PW` / `QI_APP_PW` `QI_ETL_PW` `QI_RO_PW` / `SRC_DIR` / `PY`）。01/03 经 `docker exec -i $PG_CONTAINER psql -U postgres -d qi` 执行（CI 传 `job.services.postgres.id`），02/04/05 从宿主侧连 `127.0.0.1:$QI_PG_PORT`；日志与 manifest 只写仓库外的临时目录（`${RUNNER_TEMP:-/tmp}/qi-pg-gates-logs`）。工件 01–05 零修改，平台差异（UTF-8、时区、端口）在脚本环境层处理。
- **本地验证 = 同一脚本**：对 compose 实例跑 `PG_CONTAINER=qi-pg-local QI_PG_PORT=5433 bash deploy/pg/ci_run.sh`（先 `docker compose up -d --wait`；`QI_PG_ADMIN_PW` 填 `.env` 的 `POSTGRES_PASSWORD`，三个角色口令仍只走环境变量）。
- **重跑须知**：05 会写入不可删除的审计行（`audit.audit_log` append-only）；之后在同一实例上重跑 02，`DELETE auth.users` 会被 FK RESTRICT 拦下（有意为之，脚本以非零退出）。CI 每次 job 都是新容器，不受影响；本地重跑前先 `docker compose down -v && docker compose up -d --wait`。01（幂等 + 重置角色口令）与 02（DELETE+COPY）本身可重跑——前提是库里尚无审计行。
