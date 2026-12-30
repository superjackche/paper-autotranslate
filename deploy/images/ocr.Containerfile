FROM docker.io/library/python:3.12.16-trixie@sha256:83a456eee3a362444aafbd09ec5c2bfdd4cb4c1efcebcce709e393be86a782a8

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=0 \
    PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv==0.13.13

WORKDIR /app

COPY vendor/ocr-gateway/6c8ab24c /app
RUN uv sync --locked --no-dev --no-editable \
    && chmod -R a+rX /app

USER 1000
ENTRYPOINT ["ocr-gateway", "--config", "/etc/ocr-gateway/config.toml", "--host", "0.0.0.0", "--port", "18197"]
