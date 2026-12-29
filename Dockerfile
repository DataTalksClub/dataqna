FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.10.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_CONCURRENT_BUILDS=1 UV_CONCURRENT_DOWNLOADS=1 \
    UV_CONCURRENT_INSTALLS=1 UV_NO_CACHE=1 UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --group http

FROM python:3.12-slim
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY src ./src
COPY local_runtime ./local_runtime
ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH="/app/src:/app" PYTHONUNBUFFERED=1
USER 65532:65532
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--worker-class", "gthread", "--threads", "8", "--no-control-socket", "local_runtime.wsgi:create_app()"]
