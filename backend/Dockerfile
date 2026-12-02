# =============================================================================
# 后端镜像（FastAPI + BGE-M3 运行依赖 + PDF 解析工具）
#
# 构建（在仓库根目录执行）：
#     docker build -f backend/Dockerfile -t campus-qa-api:0.8 backend
#
# 设计要点：
# 1. **模型权重不进镜像**：BGE-M3 约 2.2 GB，通过卷挂载（见 compose 的 MODEL_DIR），
#    避免每次重建镜像都重新下载；容器内用 EMBEDDING_MODEL_DIR 指向挂载点。
# 2. **torch 走 CPU 索引**：默认从 https://download.pytorch.org/whl/cpu 安装
#    CPU 版 torch（约 179 MB），GPU 部署可用 --build-arg TORCH_INDEX_URL 覆盖。
# 3. **PDF 解析工具**：安装 poppler-utils 提供 pdftotext（pypdf 质量不达标时的
#    回退引擎，见 docs/阶段5.6）。
# 4. **不写入任何密钥**：镜像里没有 .env、没有 ARG 形式的密钥；所有密钥在运行时
#    由环境变量注入（见 deploy/env.prod.example）。
# 5. 以非 root 用户运行，日志/上传目录通过卷挂载。
# =============================================================================

FROM docker.m.daocloud.io/library/python:3.11-slim

# 允许通过构建参数切换 PyPI / PyTorch 索引（本机 Docker Hub 不可达，
# 但容器内 PyPI 与 PyTorch 索引可直连；企业内网可换成自建源）。
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

# poppler-utils：提供 pdftotext；curl：容器内健康检查与就绪等待
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        poppler-utils \
        curl \
        tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ---- 依赖层：先只复制依赖清单，代码改动不会让依赖层缓存失效 ----
COPY requirements.txt ./
# torch 单独装，且**先从依赖清单里剔除**：
#   requirements.txt 里写的是 `torch==2.6.0`，若直接 `pip install -r requirements.txt`
#   pip 会从 PyPI 装 CUDA 版 torch（约 900MB），把上面装好的 CPU 版覆盖掉。
#   这里显式分两步：先装除 torch 外的全部依赖，再按 TORCH_INDEX_URL 装 torch。
# --retries/--timeout：实测本机到 PyPI 存在「连接被重置 + 极低带宽（5~15 kB/s）」的情况，
#   曾导致单次下载被截断、pip 报 hash 不匹配而整层构建失败。加长重试并允许
#   通过 PIP_INDEX_URL 换成可信镜像源（见 deploy/env.prod.example）。
RUN grep -v -E '^torch[=<>]' requirements.txt > /tmp/requirements-notorch.txt \
    && pip install --retries 10 --timeout 120 --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-notorch.txt \
    && pip install --retries 10 --timeout 120 --index-url "${TORCH_INDEX_URL}" "torch==2.6.0"

# ---- 应用层 ----
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts
COPY data ./data

# 运行时目录（compose 会挂载卷覆盖，这里先建好并交给非 root 用户）
RUN mkdir -p /app/storage/uploads /app/storage/tmp /app/logs /app/models \
    && useradd --create-home --uid 10001 campus \
    && chown -R campus:campus /app

COPY --chown=campus:campus docker/api-entrypoint.sh /usr/local/bin/api-entrypoint.sh
RUN chmod +x /usr/local/bin/api-entrypoint.sh

USER campus

EXPOSE 8000

# 健康检查：/health/live 只判断进程存活（不查 MySQL/Milvus），
# 完整的 /health 由 compose 的 healthcheck 在就绪后调用。
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health/live || exit 1

ENTRYPOINT ["/usr/local/bin/api-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
