# RevGate 生产镜像（Python 3.12-slim，非 root 运行）
# 构建：docker compose build   （或 docker build -t revgate:0.5.0 .）
# 默认走腾讯云内网 PyPI 镜像（服务器在腾讯云上时最快）；别处构建可加
#   --build-arg PIP_INDEX_URL=https://pypi.org/simple --build-arg PIP_TRUSTED_HOST=pypi.org
FROM python:3.12-slim

ARG PIP_INDEX_URL=https://mirrors.tencentyun.com/pypi/simple
ARG PIP_TRUSTED_HOST=mirrors.tencentyun.com

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST} \
    TZ=Asia/Shanghai \
    REVGATE_HOST=0.0.0.0 \
    REVGATE_PORT=3000 \
    REVGATE_CONFIG=/app/config.yaml \
    REVGATE_CHROMIUM_PATH=/usr/bin/chromium

WORKDIR /app

# 三个 workspace 包一起装（revgate-adapters[deepseek-web] 会带上 wasmtime，DeepSeek 网页版解 PoW 用）
COPY packages/revgate-core ./packages/revgate-core
COPY packages/revgate-adapters ./packages/revgate-adapters
COPY apps/revgate-server ./apps/revgate-server

# 扫码登录用：无头 Chromium + 中文字体（候选校验/登录页截图要显示中文）
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium ca-certificates fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

RUN pip install "./packages/revgate-core" "./packages/revgate-adapters[deepseek-web]" "./apps/revgate-server" \
    && useradd --create-home --uid 10001 revgate \
    && mkdir -p /app/data \
    && chown -R revgate:revgate /app/data

USER revgate

EXPOSE 3000
VOLUME ["/app/data"]

# /healthz 由应用自带；容器无 curl，用 python 标准库探活
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:3000/healthz', timeout=3).status == 200 else 1)"]

CMD ["revgate-server", "--config", "/app/config.yaml"]