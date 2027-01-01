FROM ghcr.io/astral-sh/uv:0.13 AS uv

FROM python:3.14-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache
COPY . .
RUN SECRET_KEY=build python manage.py collectstatic --noinput \
    && useradd --system app \
    && mkdir media && chown app media
USER app
EXPOSE 8000
# One process keeps the Prometheus counters and the cache in one place; threads
# are enough for a single business.
CMD ["sh", "-c", "python manage.py migrate --noinput && exec gunicorn config.wsgi --bind 0.0.0.0:8000 --workers 1 --threads 8 --no-control-socket --access-logfile -"]
