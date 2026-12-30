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

COPY pyproject.toml uv.lock .python-version README.md ./
COPY vendor/paperlocale/0.8.20 ./vendor/paperlocale/0.8.20
COPY vendor/index-translate ./vendor/index-translate
COPY patches ./patches
COPY tools/build_release.py ./tools/build_release.py
RUN python -c "from pathlib import Path; from tools.build_release import build_bridge; build_bridge(Path('/app/call_api.py'))"
COPY src/index_transport/admission.py src/index_transport/model_aliases.py src/index_transport/model_fallback.py src/index_transport/stream_completion.py /app/

RUN uv sync --locked --no-dev --extra index --no-install-project --no-editable \
    && rm -rf /app/vendor/paperlocale \
    && chmod -R a+rX /app

USER 1000
ENTRYPOINT ["python", "/app/call_api.py", "--serve", "8891", "--host", "0.0.0.0"]
