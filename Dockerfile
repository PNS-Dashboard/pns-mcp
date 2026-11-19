# Конектор ПНС для Claude/ChatGPT (pns_mcp/connector.py) — окремий сервіс поруч із дашбордом.
# Локальний pns-mcp (stdio) цього образу не потребує.
FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.13 /uv /bin/
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra connector --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --extra connector
ENV CONNECTOR_DB=/data/connector.db
EXPOSE 8100
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8100/health')"
CMD ["uv", "run", "--no-dev", "--extra", "connector", "pns-mcp-connector"]
