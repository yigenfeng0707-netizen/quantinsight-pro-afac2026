#!/usr/bin/env bash
# QuantInsight Pro - ModelScope 创空间入口（QI-DL-011 / A12 启动顺序修复）
#
# 顺序（所有会改写本地库的动作都在 streamlit run 之前完成）：
#   1. 数据库准备 prepare_db.py    —— 快照还原（仅 QI_PERSIST=snapshot）+ 解压 qi_data_db.gz；
#                                     失败则明确报错退出 1（不再合成假数据）
#   2. 环境探针 probe_env.py      —— 约 15–25s；失败/超时不阻塞启动。放在 prepare_db 之后：
#                                     E4/E5 要以解压后的真实 qi_data.db 为源测 backup()/还原耗时
#                                     （镜像里只有 .gz；探针若在解压前跑，E4/E5 只会 source missing）
#   3. 以子进程启动 streamlit run —— 本脚本留在 PID 1 做信号监督（E7 严格项）：
#                                     收到 SIGTERM/SIGINT 时先调 prepare_db.py --final-snapshot
#                                     --reason sigterm（3s 预算）把末次快照落盘，再转发 SIGTERM 给
#                                     streamlit 子进程。此前用 exec 让 streamlit 直接成为 PID 1，
#                                     而进程内 SnapshotService 在 Streamlit 的 ScriptRunnerThread
#                                     注册 SIGTERM handler 失败（非主线程），平台停机两轮实测均
#                                     未产出 atexit/sigterm 快照 → E7 严格项 FAIL；改由本进程
#                                     （bash 主线程，trap 可捕获 PID 1 的 SIGTERM）执行末次快照。
#
# 注意：魔搭构建器对 CMD 的 "sh -c ... &" 形式有兼容问题（见 Dockerfile 注释），因此 CMD 保持
# exec 形式 ["bash", "/app/entrypoint.sh"]；脚本内部用普通后台作业 + bash wait 托管，不经 sh -c。

set -u

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
cd "$APP_DIR" || { echo "[entrypoint] FATAL: 无法进入 $APP_DIR" >&2; exit 1; }
PY="${PYTHON:-python}"

echo "[entrypoint] host=$(hostname 2>/dev/null || echo unknown) app_dir=$APP_DIR pid=$$ python=$("$PY" -c 'import sys; print(sys.version.split()[0])' 2>/dev/null || echo '?')"

echo "[entrypoint] [1/3] 数据库准备（快照还原 + qi_data_db.gz 解压）"
if ! "$PY" scripts/prepare_db.py; then
  echo "[entrypoint] FATAL: 行情数据库未就绪（data/qi_data.db 无效且无法从 data/qi_data_db.gz 解压）。" >&2
  echo "[entrypoint]        拒绝以空库/假数据启动，容器退出以便平台明确报错。" >&2
  exit 1
fi

# PostgreSQL 内置实例（可选；QI_DB_BACKEND=postgres 时启用，默认 sqlite 完全不走此分支）：
#   PGDATA 在容器本地盘（不放 ossfs /mnt/workspace）；快照为 pg_dump 自定义格式单文件到 <snap>/pg/
#   （启动优先还原快照，否则 01_schema + 02_migrate 从本地 SQLite 首次迁移；停服前末次快照）。
PG_MODE=0
PGWATCH_PID=""
MON_PID=""
if [ "${QI_DB_BACKEND:-sqlite}" = "postgres" ]; then
  PG_MODE=1
  echo "[entrypoint] [1.5/3] PostgreSQL 内置实例准备（QI_DB_BACKEND=postgres）"
  for v in QI_PG_ADMIN_PW QI_APP_PW QI_ETL_PW QI_RO_PW; do
    eval "val=\${$v:-}"
    if [ -z "$val" ]; then
      echo "[entrypoint] FATAL: QI_DB_BACKEND=postgres 需要环境变量 $v（口令只走环境变量/Studio Secrets）" >&2
      exit 1
    fi
  done
  # 应用连接串（127.0.0.1 本地实例；口令已校验为 URI 安全字符）
  export QI_PG_DSN="postgresql://qi_app:${QI_APP_PW}@127.0.0.1:${QI_PG_PORT:-5432}/${QI_PG_DB:-qi}"
  # 只读角色连接串（QI-DL-036 层 2：DataAgent 只读 SQL 护栏要求显式 QI_PG_RO_DSN 指向 qi_dataagent_ro，
  # 禁止回落到 QI_PG_DSN；同时供 readiness 只读池使用）。口令只来自环境变量，不落盘、不打印。
  export QI_PG_RO_DSN="postgresql://qi_dataagent_ro:${QI_RO_PW}@127.0.0.1:${QI_PG_PORT:-5432}/${QI_PG_DB:-qi}"
  if ! "$PY" scripts/pg_bootstrap.py --start; then
    echo "[entrypoint] FATAL: PostgreSQL 启动/快照还原/首次迁移失败（详见上方 [pg] 日志）。" >&2
    exit 1
  fi
  # 线上影子比对（QI-DL-052 / DoD 6）：PG 启动/还原完成后的静止状态，与本地 SQLite 副本逐表双读 15 表
  # （db.shadow 同口径），输出 [shadow] 单行 JSON；只读、不阻断启动。放后台执行：全量比对在 2 vCPU 上
  # 约 70s（2027-01-02 线上实测 71.4s），不得拖慢 Streamlit 启动（与探针/启动并行）。
  ( "$PY" scripts/pg_shadow_diff.py || echo "[entrypoint] 影子比对未通过（见 [shadow] 日志；不阻断启动）" ) &
  "$PY" scripts/pg_bootstrap.py --watch &
  PGWATCH_PID=$!
fi

echo "[entrypoint] [2/3] 环境探针（不阻塞；E4/E5 以解压后的 qi_data.db 为源）"
timeout 30 "$PY" scripts/probe_env.py || echo "[entrypoint] probe_env 未正常结束（忽略，继续启动）"

echo "[entrypoint] [3/3] 启动 Streamlit（端口 7860；本进程监督 SIGTERM 末次快照）"
streamlit run app.py --server.port=7860 --server.address=0.0.0.0 --server.headless=true &
APP_PID=$!
if [ "$PG_MODE" = "1" ]; then
  # 运行监控（DoD 7）：每 QI_MON_INTERVAL 秒（默认 60s）输出 [mon] 结构化日志（RSS/连接数/慢查询），
  # fail-open；SIGTERM 时输出 final 峰值汇总后退出。
  "$PY" scripts/pg_monitor.py --watch --app-pid "$APP_PID" &
  MON_PID=$!
fi

_FINAL_DONE=0
_on_stop_signal() {
  _sig="$1"
  if [ "$_FINAL_DONE" = "1" ]; then
    return 0
  fi
  _FINAL_DONE=1
  echo "[entrypoint] 收到 $_sig → 末次快照（reason=$_sig，预算 3s）"
  if [ -n "$MON_PID" ]; then kill -TERM "$MON_PID" 2>/dev/null || true; fi
  if [ "$PG_MODE" = "1" ]; then
    if [ -n "$PGWATCH_PID" ]; then kill -TERM "$PGWATCH_PID" 2>/dev/null || true; fi
    "$PY" scripts/pg_bootstrap.py --snapshot --reason "$_sig" \
      || echo "[entrypoint] PG 末次快照失败（忽略，继续退出）"
  fi
  "$PY" scripts/prepare_db.py --final-snapshot --reason "$_sig" \
    || echo "[entrypoint] 末次快照失败（忽略，继续退出）"
  kill -TERM "$APP_PID" 2>/dev/null || true
  if [ "$PG_MODE" = "1" ]; then
    "$PY" scripts/pg_bootstrap.py --stop || true
  fi
}
trap '_on_stop_signal SIGTERM' TERM
trap '_on_stop_signal SIGINT' INT
echo "[entrypoint] 信号监督就绪 pid=$$ streamlit_pid=$APP_PID（TERM/INT → prepare_db.py --final-snapshot --reason sigterm）"

wait "$APP_PID"
APP_RC=$?
if [ "$_FINAL_DONE" = "1" ]; then
  exit 0
fi
if [ "$PG_MODE" = "1" ]; then
  # Streamlit 意外退出：先保一份快照再停 PG，避免未落盘写入丢失
  if [ -n "$MON_PID" ]; then kill -TERM "$MON_PID" 2>/dev/null || true; fi
  if [ -n "$PGWATCH_PID" ]; then kill -TERM "$PGWATCH_PID" 2>/dev/null || true; fi
  "$PY" scripts/pg_bootstrap.py --snapshot --reason app_exit || true
  "$PY" scripts/pg_bootstrap.py --stop || true
fi
exit "$APP_RC"
