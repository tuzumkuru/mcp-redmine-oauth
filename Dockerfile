# Builder: install package and dependencies
FROM python:3.12-slim AS builder

WORKDIR /build

COPY pyproject.toml .
COPY src/ ./src/
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

# Runtime image
FROM python:3.12-slim

# No FastMCP update check at start: the start banner would otherwise ask PyPI
# for a newer release, and a production server makes no outside calls it does
# not need.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FASTMCP_HOME=/data/fastmcp \
    FASTMCP_CHECK_FOR_UPDATES=off

WORKDIR /app

# Non-root user, and FastMCP's encrypted login store owned by it.
# Mount a volume on FASTMCP_HOME so logins survive a container recreate.
RUN adduser --disabled-password --gecos "" --uid 1000 appuser && \
    mkdir -p /data/fastmcp && \
    chown appuser:appuser /data/fastmcp

# Copy installed packages and entry point script from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

USER appuser

EXPOSE 8000

CMD ["mcp-redmine-oauth"]
