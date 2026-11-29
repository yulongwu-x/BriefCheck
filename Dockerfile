# BriefCheck — zero-dependency stdio MCP server image
#
# Python standard library only (no pip install, no external runtime dependencies).
# Transport is newline-delimited JSON-RPC 2.0 over stdio.

FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml LICENSE README.md /app/
COPY src /app/src

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER nobody

ENTRYPOINT ["python3", "-u", "-m", "briefcheck", "mcp"]
