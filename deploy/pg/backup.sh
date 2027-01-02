#!/usr/bin/env bash
# backup.sh — QI-DL-044：本地 PostgreSQL 每日备份（pg_dump 自定义格式 → _archive/backups/pg/，保留最近 N 份）
#
# 用法（Git Bash）：
#   bash deploy/pg/backup.sh
# 计划任务：scripts/install_pg_backup_task.ps1 注册每日定时运行本脚本。
#
# 环境变量（全部可选，均有默认值）：
#   PG_CONTAINER     运行中的 PG 容器名（默认 qi-pg-local，即 deploy/pg/docker-compose.yml 的 container_name）
#   QI_PG_DB         数据库名（默认 qi）
#   QI_BACKUP_DIR    备份目录（默认 <工作区根>/_archive/backups/pg，即 repo/../../_archive/backups/pg；不进仓库）
#   QI_BACKUP_KEEP   保留份数（默认 30）
#   QI_PG_START      容器未运行时是否自动 docker compose up（默认 1；需 deploy/pg/.env 存在）；备份完会把容器停回原状态
#   QI_PY            Python（未用，占位保持与其他脚本一致；本脚本只依赖 docker + bash 内建/sha256sum）
#
# 产物（每个备份一份 dump + 一份 sidecar manifest + 索引日志）：
#   qi_YYYYMMDD_HHMMSS.dump         pg_dump -Fc（zlib 压缩的自定义格式，可用 pg_restore 选择性还原）
#   qi_YYYYMMDD_HHMMSS.dump.json    {file, bytes, sha256, created_at, container, db, pg_version}
#   backup.log                      每次运行的追加日志（时间 / 文件 / 字节 / sha256）
# 安全：dump 原名生成临时文件 → pg_restore --list 校验可读 → 原子 mv 为正式名；任何一步失败非零退出且不留半成品。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
WORKSPACE_ROOT="$(cd "$REPO_ROOT/.." && pwd)"

PG_CONTAINER="${PG_CONTAINER:-qi-pg-local}"
PG_DB="${QI_PG_DB:-qi}"
BACKUP_DIR="${QI_BACKUP_DIR:-$WORKSPACE_ROOT/_archive/backups/pg}"
KEEP="${QI_BACKUP_KEEP:-30}"
AUTO_START="${QI_PG_START:-1}"
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml"
ENV_FILE="$SCRIPT_DIR/.env"

to_native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }
BACKUP_DIR_NATIVE="$(to_native "$BACKUP_DIR")"

die() { echo "FATAL: $*" >&2; exit 2; }

command -v docker >/dev/null 2>&1 || die "未找到 docker"
mkdir -p "$BACKUP_DIR"

started_by_us=0
running="$(docker container inspect -f '{{.State.Running}}' "$PG_CONTAINER" 2>/dev/null || true)"
if [[ "$running" != "true" ]]; then
  if [[ "$AUTO_START" == "1" && -f "$COMPOSE_FILE" && -f "$ENV_FILE" ]]; then
    echo "[backup] 容器 $PG_CONTAINER 未运行 → docker compose up -d --wait"
    ( cd "$SCRIPT_DIR" && docker compose up -d --wait )
    started_by_us=1
  else
    die "容器 $PG_CONTAINER 未运行（或缺少 deploy/pg/.env 无法自动拉起）；请先启动本地 PG"
  fi
fi

cleanup() {
  rm -f "$BACKUP_DIR/.tmp_qi.dump" 2>/dev/null || true
  if [[ "$started_by_us" == "1" ]]; then
    echo "[backup] 备份完成，停止本脚本拉起的容器 $PG_CONTAINER"
    docker stop "$PG_CONTAINER" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

TS="$(date +%Y%m%d_%H%M%S)"
NAME="qi_${TS}.dump"
FINAL="$BACKUP_DIR/$NAME"
MANIFEST="$FINAL.json"
TMP="$BACKUP_DIR/.tmp_qi.dump"

# 1) pg_dump（容器内执行；-Fc 自定义格式 + zlib；只读操作，不锁业务写入除外的事务快照）
docker exec "$PG_CONTAINER" pg_dump -U postgres -d "$PG_DB" -Fc -Z 6 > "$TMP"
[[ -s "$TMP" ]] || die "pg_dump 产物为空：$TMP"

# 2) 校验归档可读（pg_restore --list 走容器内 pg_restore；失败则中止，不落正式文件）
docker exec -i "$PG_CONTAINER" pg_restore --list < "$TMP" > /dev/null \
  || die "pg_restore --list 校验失败（dump 不可读）"

# 3) 原子落盘 + manifest
mv -f "$TMP" "$FINAL"
BYTES="$(wc -c < "$FINAL" | tr -d ' ')"
SHA="$(sha256sum "$FINAL" | awk '{print $1}')"
PG_VER="$(docker exec "$PG_CONTAINER" psql -U postgres -d "$PG_DB" -Atc 'SHOW server_version' | tr -d '\r')"
NOW_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat > "$MANIFEST" <<EOF
{
  "file": "$NAME",
  "bytes": $BYTES,
  "sha256": "$SHA",
  "created_at": "$NOW_UTC",
  "container": "$PG_CONTAINER",
  "db": "$PG_DB",
  "pg_version": "$PG_VER",
  "format": "pg_dump -Fc -Z 6"
}
EOF
printf '%s\t%s\t%s\t%s\n' "$NOW_UTC" "$NAME" "$BYTES" "$SHA" >> "$BACKUP_DIR/backup.log"

# 4) 保留最近 $KEEP 份（按文件名时间戳倒序；同步删除对应的 .json sidecar）
mapfile -t dumps < <(ls -1 "$BACKUP_DIR"/qi_*.dump 2>/dev/null | sort -r || true)
if (( ${#dumps[@]} > KEEP )); then
  for old in "${dumps[@]:KEEP}"; do
    [[ "$old" == "$FINAL" ]] && continue
    rm -f "$old" "$old.json"
    echo "[backup] 清理超期备份: $(basename "$old")"
  done
fi

echo "[backup] OK $NAME bytes=$BYTES sha256=${SHA:0:16}… pg=$PG_VER dir=$BACKUP_DIR_NATIVE"
echo "[backup] 当前保留 $(( ${#dumps[@]} > KEEP ? KEEP : ${#dumps[@]} )) 份（上限 $KEEP）"
