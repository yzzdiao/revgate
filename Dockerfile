FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# 先拷依赖描述文件，利用构建缓存
COPY pyproject.toml uv.lock ./
COPY packages ./packages
COPY apps ./apps

RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH" \
    REVGATE_HOST=0.0.0.0 \
    REVGATE_PORT=3000 \
    REVGATE_CONFIG=/app/config.yaml

EXPOSE 3000
VOLUME ["/app/data"]

CMD ["revgate-server"]