FROM docker.io/library/python:3.12.16-trixie@sha256:83a456eee3a362444aafbd09ec5c2bfdd4cb4c1efcebcce709e393be86a782a8

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=0 \
    PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONPATH=/app/src \
    HOME=/opt/babeldoc-cache

RUN apt-get update && apt-get install -y --no-install-recommends \
      qpdf \
      poppler-utils \
      fonts-dejavu-core \
      postgresql-client \
      openssh-client \
      rclone \
      curl \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv==0.13.13

WORKDIR /app

COPY pyproject.toml uv.lock .python-version README.md ./
COPY vendor/paperlocale/0.8.20 ./vendor/paperlocale/0.8.20
RUN uv sync --locked --no-dev --extra engine-a --extra engine-b --no-install-project --no-editable

COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY tools/backup_v5.py tools/restore_v5.py tools/migrate_v4_to_v5.py tools/export_v5_to_v4.py ./tools/
COPY domains ./domains
COPY scripts/fetch_fonts.py ./scripts/fetch_fonts.py
COPY assets/fonts ./assets/fonts
RUN python ./scripts/fetch_fonts.py --manifest ./assets/fonts/provenance.json --dest ./assets/fonts \
    && mkdir -p /opt/paper-auto-v5/assets \
    && cp -a ./assets/fonts /opt/paper-auto-v5/assets/fonts
COPY tools/prepare_engine_assets.py deploy/images/babeldoc-assets.json /tmp/

RUN mkdir -p /opt/babeldoc-cache/.cache/babeldoc \
    && if [ -d /seed-assets/.cache/babeldoc ]; then cp -a /seed-assets/.cache/babeldoc/. /opt/babeldoc-cache/.cache/babeldoc/; fi \
    && python /tmp/prepare_engine_assets.py --cache /opt/babeldoc-cache/.cache/babeldoc --manifest /tmp/babeldoc-assets.json \
    && rm -f /tmp/prepare_engine_assets.py /tmp/babeldoc-assets.json \
    && chmod -R a+rX /app /opt/paper-auto-v5/assets/fonts \
    && chmod -R a+rwX /opt/babeldoc-cache

USER 1000
CMD ["uvicorn", "paper_auto.asgi:app", "--host", "0.0.0.0", "--port", "8892"]
