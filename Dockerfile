FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/ronin \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY ronin ./ronin
COPY config ./config

RUN uv sync --frozen --no-dev \
    && mkdir -p /home/ronin \
    && chmod -R a+rX /app \
    && chmod 1777 /home/ronin

ENTRYPOINT ["ronin", "run"]
