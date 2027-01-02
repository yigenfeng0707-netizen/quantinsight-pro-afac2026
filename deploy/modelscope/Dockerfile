# QuantInsight Pro - ModelScope 创空间 Docker 镜像
# 端口规则：必须 7860（8080 被平台占用）
FROM python:3.11-slim

# 中文字体（matplotlib 中文图表不乱码）+ curl（健康探测）
# PostgreSQL 17（Debian trixie 主仓，与 QI-DL-031/039/040 验证版本同大版本）：
# 仅 QI_DB_BACKEND=postgres 时由 entrypoint 启动（容器本地 PGDATA + /mnt/workspace 单文件快照）。
RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-noto-cjk \
    curl \
    postgresql \
    postgresql-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
# PyPI 源用阿里云镜像：魔搭构建器在阿里云（出口 47.92.200.108，张家口），同云内网路径最短最稳。
# 此前用清华镜像，2027-01-01 两次 BuildFailed：pip 报 "streamlit==1.69.0 … from versions: none"——
# 清华对构建器 IP 返回"200 但空"的索引页（疑似限流；同日从开发机 curl 同一页面正常），且 pip 自带重试
# 只覆盖连接错误、不覆盖空响应，重试 3 次在 43s 内全部同样失败。整条命令仍重试 3 次兜底镜像抖动；
# 三次都失败则构建失败（末尾 [ "$ok" = 1 ] 决定退出码，不能让循环吞掉失败）。
RUN ok=0; for i in 1 2 3; do \
      pip install --no-cache-dir -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/ && { ok=1; break; }; \
      echo "[deps] pip install attempt $i failed; retrying in 20s"; sleep 20; \
    done; [ "$ok" = 1 ]

# 应用代码 + 数据库（qi_data_db.gz 随仓库携带，启动时由 entrypoint.sh 解压）
COPY . .

# entrypoint.sh 兜底去除 CR（防止 Windows CRLF 检出让 bash 报 $'\r' 错误）
RUN sed -i 's/\r$//' /app/entrypoint.sh

# 财报引导开关：app 启动线程检测到该 ENV 时后台拉取 financials（幂等，失败静默）
# TZ=Asia/Shanghai（QI-DL-034）：容器本地时间与 PG 会话/列时区一致，naive 时间戳口径不漂
ENV QI_FIN_BOOTSTRAP=1
ENV TZ=Asia/Shanghai
# 持久化快照（QI-DL-012）默认关闭（QI_PERSIST 未设 = none，与此前行为一致）；
# 探针实证 /mnt/workspace 可用后再由平台环境变量开启 QI_PERSIST=snapshot。

EXPOSE 7860

# 健康探测（QI-DL-041 前半，随 Phase 0 先行）：探 Streamlit 自带的 /_stcore/health（由 Tornado 服务器直接
# 应答 "ok"，不经过 app 脚本，不受会话 rerun / 慢查询影响）。首页 "/" 要跑完整脚本渲染，慢且会触发一次
# 无会话执行。start-period 90s 覆盖 entrypoint 的 qi_data_db.gz 解压(~8s) + 探针(timeout 30s) + 首次 import。
HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 \
    CMD curl -sf http://localhost:7860/_stcore/health || exit 1

# 启动顺序（QI-DL-011 A12）：数据库准备（解压 qi_data_db.gz / 快照还原）→ 环境探针（E4/E5 须见解压后的库）→ exec streamlit
# 显式用 bash 调用，不依赖文件可执行位（git 检出模式可能是 644）。
# 保持 exec 形式：不要改成 sh -c 后台子 shell（部分平台构建器会失败）。
CMD ["bash", "/app/entrypoint.sh"]
