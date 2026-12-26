# The collector's image. Build it from the repo root, since the collector uses the contract code
# in web-analytics-sdk/collector-contract:
#
#   docker build -f collector/Dockerfile -t inkling-collector .
#   docker run -p 8080:8080 -e WRITE_KEYS=wk_abc=ssicsim -e DATABASE_URL=postgresql://... inkling-collector
#
# Configuration is the environment, as in collector/README.md. The image holds no keys or URLs.

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
# Bytecode compiled now, so the first requests don't pay for it. The system Python only, so the
# virtualenv works when copied into the runtime image, which has the same Python at the same path.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
COPY web-analytics-sdk/collector-contract web-analytics-sdk/collector-contract
COPY collector collector
# --no-editable installs the collector and the contract into the virtualenv, so the runtime
# image needs nothing from /src.
RUN cd collector && uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm
RUN useradd --system --uid 10001 --no-create-home collector
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER collector
EXPOSE 8080
# /healthz says the process is serving; /readyz (storage works) is for a load balancer to check.
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/healthz', timeout=2)"]
# python is PID 1, so SIGTERM from `docker stop` reaches uvicorn, which finishes in-flight
# requests and lets the store commit what it holds before exiting.
CMD ["python", "-m", "collector"]
