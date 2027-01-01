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

echo "[entrypoint] [2/3] 环境探针（不阻塞；E4/E5 以解压后的 qi_data.db 为源）"
timeout 30 "$PY" scripts/probe_env.py || echo "[entrypoint] probe_env 未正常结束（忽略，继续启动）"

echo "[entrypoint] [3/3] 启动 Streamlit（端口 7860；本进程监督 SIGTERM 末次快照）"
streamlit run app.py --server.port=7860 --server.address=0.0.0.0 --server.headless=true &
APP_PID=$!

_FINAL_DONE=0
_on_stop_signal() {
  _sig="$1"
  if [ "$_FINAL_DONE" = "1" ]; then
    return 0
  fi
  _FINAL_DONE=1
  echo "[entrypoint] 收到 $_sig → 末次快照（reason=$_sig，预算 3s）"
  "$PY" scripts/prepare_db.py --final-snapshot --reason "$_sig" \
    || echo "[entrypoint] 末次快照失败（忽略，继续退出）"
  kill -TERM "$APP_PID" 2>/dev/null || true
}
trap '_on_stop_signal SIGTERM' TERM
trap '_on_stop_signal SIGINT' INT
echo "[entrypoint] 信号监督就绪 pid=$$ streamlit_pid=$APP_PID（TERM/INT → prepare_db.py --final-snapshot --reason sigterm）"

wait "$APP_PID"
APP_RC=$?
if [ "$_FINAL_DONE" = "1" ]; then
  exit 0
fi
exit "$APP_RC"
