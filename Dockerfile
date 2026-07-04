FROM python:3.12-slim

WORKDIR /app

# ── System certificates for HTTPS RSS/API requests ───────────────────────────
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ── Python dependencies ───────────────────────────────────────────────────────
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── Application ───────────────────────────────────────────────────────────────
COPY . .

# Create data directory for SQLite
RUN mkdir -p /app/data

# Run main loop
CMD ["python", "main.py"]
