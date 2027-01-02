#!/usr/bin/env bash
# ci_run.sh — QuantInsight Pro · SQLite → PostgreSQL 迁移门禁的统一入口（CI 与本地共用同一脚本，QI-DL-031）
#
# 按 deploy/pg/README.md 的命令序列 1→5，对一个【已在运行】的 PG 实例依次执行：
#   00                 等待实例就绪（最多 ~60 s）并打印 version() / TimeZone
#   01 01_schema.sql          建 5 角色 / 4 schema / 23 表（幂等；重跑会把三个 LOGIN 角色口令重置为本次传入值）
#   02 02_migrate.py          迁移：源库只读快照 → 单事务 DELETE+COPY（可重跑）；manifest 写到仓库之外
#   03 03_verify.sql          PG 侧校验：行数 / 逐列汇总 / 不变量 / data_meta
#   04 04_reconcile.py        SQLite↔PG 逐行逐位对账 → 断言行 "RESULT: PASS — all tables bit-identical"
#   05 05_guard_selfcheck.py  权限 / 护栏自检 45 条 → 断言行 "RESULT: PASS — 45/45 cases passed"
#   06 06_table_cards.py      表卡注释覆盖率守卫（QI-DL-063）→ 断言行 "RESULT: PASS — comment coverage 100%"
#   07 lint_metrics.py        口径卡编译校验（QI-DL-064）：数据域 SQL 卡对活库 PREPARE 真编译+执行+类型契约
#                             → 断言行 "RESULT: PASS — metric cards lint"
# 任一步非零退出、或 04/05/06/07 的 RESULT 行不符 → 本脚本非零退出（CI 红叉）。每步耗时打印并写入 $LOG_DIR/timings.tsv。
# 01–05 工件零修改：平台差异（时区、编码、路径、端口）一律在本脚本 / workflow 的环境层处理。
#
# 环境变量（口令只走环境变量：不落盘、不打印）：
#   PG_CONTAINER     docker 容器名或 ID。非空时 01/03 经 `docker exec -i $PG_CONTAINER psql -U postgres -d qi`
#                    执行（容器内 unix socket，无需口令）：GitHub Actions 传 job.services.postgres.id，
#                    本地 compose 传 qi-pg-local。留空 → 用本机 psql，连接参数取 PGHOST/PGPORT/PGPASSWORD
#                    （后两者缺省 = QI_PG_PORT / QI_PG_ADMIN_PW）。
#   QI_PG_PORT       宿主侧连接端口（02/04/05 用），默认 5432；本地 compose 为 5433。QI_PG_HOST 默认 127.0.0.1，QI_PG_DB 默认 qi
#   QI_PG_ADMIN_PW   postgres 超级用户口令 → 管理连接串 postgresql://postgres:<pw>@$QI_PG_HOST:$QI_PG_PORT/$QI_PG_DB
#                    （或直接给 QI_ADMIN_DSN 覆盖整个连接串；PG_CONTAINER 非空时 01/03 仍不需要它）
#   QI_APP_PW / QI_ETL_PW / QI_RO_PW   三个 LOGIN 角色口令 → 01 的 psql -v 与 05 的角色连接
#                    四个口令只用 [A-Za-z0-9_.-]：它们会被直接拼进 URI 连接串
#   SRC_DIR          源 SQLite 目录（qi_data.db、users.db），默认 <repo>/streamlit_app/data；工件只以只读方式打开
#   PY               装好依赖的解释器，默认 python（依赖见 README：psycopg[binary] psycopg_pool numpy pandas sqlalchemy tzdata）
#   QI_PG_LOG_DIR    日志 / manifest 输出目录，默认 ${RUNNER_TEMP:-/tmp}/qi-pg-gates-logs；禁止放进仓库
#
# 用法：
#   bash deploy/pg/ci_run.sh                                              # GitHub Actions（.github/workflows/db-gates.yml）
#   PG_CONTAINER=qi-pg-local QI_PG_PORT=5433 bash deploy/pg/ci_run.sh    # 本地 compose 实例（先 docker compose up -d --wait）
#   重跑须知：05 会写入不可删除的审计行（audit.audit_log 为 append-only），之后在同一实例上重跑 02，
#   其 DELETE auth.users 会被 FK RESTRICT 拦下（有意为之）。CI 每次 job 都是新容器；本地重跑前先
#   `docker compose down -v && docker compose up -d --wait`。

set -euo pipefail

# ---------------------------------------------------------------- 参数
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PG_CONTAINER="${PG_CONTAINER:-}"
QI_PG_HOST="${QI_PG_HOST:-127.0.0.1}"
QI_PG_PORT="${QI_PG_PORT:-5432}"
PG_DB="${QI_PG_DB:-qi}"
PY="${PY:-python}"
SRC_DIR="${SRC_DIR:-$REPO_ROOT/streamlit_app/data}"
LOG_DIR="${QI_PG_LOG_DIR:-${RUNNER_TEMP:-/tmp}/qi-pg-gates-logs}"

die() { echo "FATAL: $*" >&2; exit 2; }

# 口令必填，且必须是 URI 安全字符（会被原样拼进 postgresql://user:pw@host:port/db）
for v in QI_APP_PW QI_ETL_PW QI_RO_PW; do
  [[ -n "${!v:-}" ]] || die "缺少环境变量 $v（口令只走环境变量，不落盘）"
  [[ "${!v}" =~ ^[A-Za-z0-9_.-]+$ ]] || die "$v 含 URI 保留字符，请只用字母数字 _ . -"
done
if [[ -n "${QI_ADMIN_DSN:-}" ]]; then
  ADMIN_DSN="$QI_ADMIN_DSN"
else
  [[ -n "${QI_PG_ADMIN_PW:-}" ]] || die "缺少 QI_PG_ADMIN_PW（或改用 QI_ADMIN_DSN 直接给出管理连接串）"
  [[ "$QI_PG_ADMIN_PW" =~ ^[A-Za-z0-9_.-]+$ ]] || die "QI_PG_ADMIN_PW 含 URI 保留字符，请只用字母数字 _ . -"
  ADMIN_DSN="postgresql://postgres:${QI_PG_ADMIN_PW}@${QI_PG_HOST}:${QI_PG_PORT}/${PG_DB}"
fi

# 02 / 04 / 05 共用的环境：05 直接读 QI_ADMIN_DSN / QI_PG_HOST / QI_PG_PORT / QI_PG_DB 与三个角色口令
export QI_ADMIN_DSN="$ADMIN_DSN" QI_PG_HOST QI_PG_PORT QI_PG_DB="$PG_DB" QI_APP_PW QI_ETL_PW QI_RO_PW
# 环境层兜底（工件不改）：Windows 控制台默认非 UTF-8 → 强制 UTF-8 模式；管道下不缓冲，日志实时落盘
export PYTHONUTF8="${PYTHONUTF8:-1}" PYTHONUNBUFFERED=1
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"

# ---------------------------------------------------------------- 路径
# Windows Git Bash 下 /d/...、/tmp 是 MSYS 路径，交给原生 python 之前转成 D:/...（Linux 无 cygpath → 原样）
to_native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }
PG_DIR="$(to_native "$SCRIPT_DIR")"

[[ -f "$SRC_DIR/qi_data.db" && -f "$SRC_DIR/users.db" ]] || die "源库不存在：$SRC_DIR/{qi_data.db,users.db}（请检查 SRC_DIR）"
SRC_DIR="$(to_native "$(cd "$SRC_DIR" && pwd)")"

mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
case "$LOG_DIR/" in "$REPO_ROOT"/*) die "日志 / manifest 不能写在仓库内：$LOG_DIR（请改 QI_PG_LOG_DIR）" ;; esac
MANIFEST="$(to_native "$LOG_DIR")/migrate_manifest.json"     # 含本机路径，只放临时目录
TIMINGS="$LOG_DIR/timings.tsv"
printf 'step\tstatus\tname\tseconds\n' > "$TIMINGS"

# ---------------------------------------------------------------- psql 执行器（00 / 01 / 03）
# PG_CONTAINER 非空 → docker exec -i（不带 -t 即无 TTY，等价于 compose exec -T）；留空 → 本机 psql
run_psql() {
  if [[ -n "$PG_CONTAINER" ]]; then
    docker exec -i "$PG_CONTAINER" psql -U postgres -d "$PG_DB" "$@"
  else
    psql -U postgres -d "$PG_DB" "$@"
  fi
}
if [[ -n "$PG_CONTAINER" ]]; then
  [[ "$(docker container inspect -f '{{.State.Running}}' "$PG_CONTAINER" 2>/dev/null || true)" == "true" ]] \
    || die "PG_CONTAINER 未在运行：$PG_CONTAINER"
else
  command -v psql >/dev/null 2>&1 || die "PG_CONTAINER 为空且本机无 psql；请装 PostgreSQL 客户端或改用 PG_CONTAINER"
  export PGHOST="${PGHOST:-$QI_PG_HOST}" PGPORT="${PGPORT:-$QI_PG_PORT}" PGPASSWORD="${PGPASSWORD:-${QI_PG_ADMIN_PW:-}}"
fi

# ---------------------------------------------------------------- 计时（纯 bash，不依赖 date/awk）
now_us() {
  local t="${EPOCHREALTIME:-}"
  if [[ -n $t ]]; then
    local frac="${t#*.}000000"
    printf '%s%s' "${t%%.*}" "${frac:0:6}"
  else
    printf '%s' "$((SECONDS * 1000000))"
  fi
}
fmt_s() { printf '%d.%03d' $(( $1 / 1000000 )) $(( $1 % 1000000 / 1000 )); }

# run_step <编号> <名称> <日志文件> <步骤函数>：输出同时进终端与日志文件；记录耗时；非零即终止
run_step() {
  local id="$1" name="$2" logf="$3" fn="$4" rc=0 t0 dt
  echo; echo "=== [$id] $name ==="
  t0=$(now_us)
  "$fn" 2>&1 | tee "$logf" || rc=$?
  dt=$(( $(now_us) - t0 ))
  if [[ $rc -ne 0 ]]; then
    printf '%s\tFAIL\t%s\t%s\n' "$id" "$name" "$(fmt_s "$dt")" >> "$TIMINGS"
    die "步骤 [$id] $name 失败（exit=$rc），日志：$logf"
  fi
  printf '%s\tPASS\t%s\t%s\n' "$id" "$name" "$(fmt_s "$dt")" >> "$TIMINGS"
  echo "--- [$id] 耗时 $(fmt_s "$dt") s"
}

# assert_line <日志文件> <期望的单行文本>：bash 内建子串匹配，不依赖 grep
assert_line() {
  local text; text="$(< "$1")"
  [[ "$text" == *"$2"* ]] || die "$1 未出现期望行：$2"
}

# ---------------------------------------------------------------- 0) 等待实例就绪（最多 ~60 s）
step_00() {
  local i
  for ((i = 0; i < 30; i++)); do
    if run_psql -Atc "select 1" >/dev/null 2>&1; then
      run_psql -Atc "select version() || '  TimeZone=' || current_setting('TimeZone')"
      return 0
    fi
    sleep 2
  done
  echo "PostgreSQL 未在 60 s 内就绪：container=${PG_CONTAINER:-<本机 psql>} host=$QI_PG_HOST port=$QI_PG_PORT" >&2
  return 1
}

# ---------------------------------------------------------------- 1→5（README 命令序列）
# 1) 建 5 角色 + 4 schema（幂等；-v ON_ERROR_STOP=1 + 三个口令变量，口令不落盘）
step_01() {
  run_psql -v ON_ERROR_STOP=1 -v qi_app_pw="$QI_APP_PW" -v qi_etl_pw="$QI_ETL_PW" -v qi_ro_pw="$QI_RO_PW" \
    < "$SCRIPT_DIR/01_schema.sql"
}
# 2) 迁移（源库只读快照；全部目标表单事务，失败整体回滚；manifest 写临时目录）
step_02() {
  "$PY" "$PG_DIR/02_migrate.py" --qi "$SRC_DIR/qi_data.db" --users "$SRC_DIR/users.db" \
    --pg-admin-dsn "$ADMIN_DSN" --manifest "$MANIFEST"
}
# 3) PG 侧校验：predictions_dup_groups / login_orphans / usage_orphans 应为 0，seq_last_value ≥ max_id，row_count = actual
step_03() { run_psql -v ON_ERROR_STOP=1 < "$SCRIPT_DIR/03_verify.sql"; }
# 4) 逐行逐位对账 → 期望 "RESULT: PASS — all tables bit-identical"
step_04() {
  "$PY" "$PG_DIR/04_reconcile.py" --qi "$SRC_DIR/qi_data.db" --users "$SRC_DIR/users.db" --pg-admin-dsn "$ADMIN_DSN"
}
# 5) 权限 / 护栏自检 → 期望 "RESULT: PASS — 45/45 cases passed"（QI_PG_PORT / QI_ADMIN_DSN 由上方 export 传入）
step_05() { "$PY" "$PG_DIR/05_guard_selfcheck.py"; }
# 6) 表卡注释覆盖率守卫（QI-DL-063）→ 期望 "RESULT: PASS — comment coverage 100%（qi_data …）"
step_06() { "$PY" "$PG_DIR/06_table_cards.py" --pg-admin-dsn "$ADMIN_DSN" --check; }
# 7) 口径卡编译校验（QI-DL-064）：数据域 SQL 卡以 qi_app 只读真编译（streamlit_app 语义层）
step_07() {
  ( cd "$REPO_ROOT/streamlit_app" && \
    "$PY" semantic/metrics/lint_metrics.py \
      --pg-dsn "postgresql://qi_app:${QI_APP_PW}@${QI_PG_HOST}:${QI_PG_PORT}/${PG_DB}" )
}

echo "DB Gates：container=${PG_CONTAINER:-<本机 psql>} host=$QI_PG_HOST port=$QI_PG_PORT db=$PG_DB"
echo "  源库：$SRC_DIR    工件：$PG_DIR    日志：$LOG_DIR    PY=$PY"
run_step 00 "等待 PostgreSQL 就绪 + 版本" "$LOG_DIR/00_ready.log" step_00
run_step 01 "01_schema.sql 建 5 角色 / 4 schema / 23 表" "$LOG_DIR/01_schema.log" step_01
run_step 02 "02_migrate.py SQLite → PostgreSQL 迁移" "$LOG_DIR/02_migrate.log" step_02
run_step 03 "03_verify.sql PG 侧校验" "$LOG_DIR/03_verify.log" step_03
run_step 04 "04_reconcile.py 逐行逐位对账" "$LOG_DIR/04_reconcile.log" step_04
assert_line "$LOG_DIR/04_reconcile.log" "RESULT: PASS — all tables bit-identical"
run_step 05 "05_guard_selfcheck.py 权限 / 护栏自检 45 条" "$LOG_DIR/05_guard_selfcheck.log" step_05
assert_line "$LOG_DIR/05_guard_selfcheck.log" "RESULT: PASS — 45/45 cases passed"
run_step 06 "06_table_cards.py 表卡注释覆盖率守卫（QI-DL-063）" "$LOG_DIR/06_table_cards.log" step_06
assert_line "$LOG_DIR/06_table_cards.log" "RESULT: PASS — comment coverage 100%"
run_step 07 "lint_metrics.py 口径卡编译校验（QI-DL-064）" "$LOG_DIR/07_metric_lint.log" step_07
assert_line "$LOG_DIR/07_metric_lint.log" "RESULT: PASS — metric cards lint"

# ---------------------------------------------------------------- 汇总
echo
echo "=== 汇总（日志目录：$LOG_DIR）==="
while IFS=$'\t' read -r id st name dt; do
  if [[ "$id" == "step" ]]; then continue; fi
  printf '  %-4s %-4s %-46s %8s s\n' "$id" "$st" "$name" "$dt"
done < "$TIMINGS"
echo "DB GATES: PASS — 00→07 全部通过（PostgreSQL @ ${QI_PG_HOST}:${QI_PG_PORT}，源库 $SRC_DIR）"
