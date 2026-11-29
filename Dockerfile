# BriefCheck — zero-dependency stdio MCP server image
#
# Python standard library only (no pip install, no external runtime dependencies).
# Transport is newline-delimited JSON-RPC 2.0 over stdio.

FROM python:3.12-slim

LABEL io.modelcontextprotocol.server.name="io.github.yulongwu-x/briefcheck" \
      org.opencontainers.image.source="https://github.com/yulongwu-x/BriefCheck" \
      org.opencontainers.image.description="Deterministic diff-line citation verifier MCP server for AI PR reviews" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY pyproject.toml LICENSE README.md /app/
COPY src /app/src

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER nobody

ENTRYPOINT ["python3", "-u", "-m", "briefcheck", "mcp"]
