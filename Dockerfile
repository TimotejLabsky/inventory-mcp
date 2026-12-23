FROM python:3.12-slim

WORKDIR /app
# Exact versions with checksums; see AGENTS.md for how to update them.
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps --no-build-isolation .

# Run as non-root; /data is where the volume is mounted.
RUN useradd -m -u 10001 appuser \
    && mkdir -p /data \
    && chown appuser:appuser /data
USER appuser

ENV INVENTORY_DB=/data/inventory.db \
    PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["python", "-m", "inventory_mcp.server"]
