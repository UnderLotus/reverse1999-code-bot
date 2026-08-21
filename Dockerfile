# ── R1999 Code Bot Dockerfile ────────────────────────────────────────────────
# Clean release artifacts contain ``release_identity.json``. The Python runtime
# reads that bounded file without Git, so normal NAS builds need no metadata
# arguments. The legacy ARG/ENV surface remains an optional explicit override
# and can populate OCI labels; with no args those labels stay ``unknown`` while
# the startup log falls through the sentinel to the generated manifest.

FROM python:3.12-slim

# ── Working directory ─────────────────────────────────────────────────────────
# Restore the ``/app`` working-directory contract. Relative ``COPY`` /
# ``CMD`` paths (``COPY requirements.txt .``, ``COPY . .``, ``CMD
# ["python", "main.py"]``) and the default ``DB_PATH=data/r1999_codes.db``
# are resolved against this directory at runtime, so the established
# in-container data path is ``/app/data/r1999_codes.db`` — matching the
# pre-``t_0e2812e2`` baseline and keeping existing volume/path
# assumptions intact.
WORKDIR /app

# ── Build metadata (default = unknown so a clean no-arg build still works) ───
ARG R1999_RELEASE_VERSION=unknown
ARG R1999_GIT_COMMIT=unknown
# Optional legacy override. With no argument, runtime treats ``unknown`` as
# absent and uses the deterministic source timestamp from the release manifest.
ARG R1999_BUILD_TIMESTAMP=unknown
ARG BAHAMUT_FETCH_PROVIDER=jina_reader

# ── OCI image metadata labels ─────────────────────────────────────────────────
# Aligned with the runtime ENV values below so an external image
# inspector (``docker inspect``, ``skopeo inspect``) sees the same
# release / revision / created metadata as the in-process
# ``[startup-identity]`` log line.
LABEL org.opencontainers.image.title="r1999-code-bot" \
      org.opencontainers.image.description="Reverse: 1999 Code Bot — gift-code aggregator, filter, and Bluesky publisher" \
      org.opencontainers.image.source="https://github.com/UnderLotus/reverse1999-code-bot" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${R1999_RELEASE_VERSION}" \
      org.opencontainers.image.revision="${R1999_GIT_COMMIT}" \
      org.opencontainers.image.created="${R1999_BUILD_TIMESTAMP}"

# ── System certificates for HTTPS RSS/API requests ───────────────────────────
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ── Application ───────────────────────────────────────────────────────────────
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Create data directory for SQLite. Path is relative so the
# effective location is ``/app/data`` once ``WORKDIR /app`` above
# is in effect — matching the pre-``t_0e2812e2`` baseline.
RUN mkdir -p data

# ── Runtime ENV (defaults carry through from the ARGs above) ─────────────────
# These are the documented, allowlisted names read by ``config.py`` and
# ``startup_identity.py``. A clean deploy with no operator overrides
# still emits a coherent identity line because each ENV defaults to
# ``unknown`` rather than empty.
ENV R1999_RELEASE_VERSION=${R1999_RELEASE_VERSION} \
    R1999_GIT_COMMIT=${R1999_GIT_COMMIT} \
    R1999_BUILD_TIMESTAMP=${R1999_BUILD_TIMESTAMP} \
    BAHAMUT_FETCH_PROVIDER=${BAHAMUT_FETCH_PROVIDER}

# Run main loop
CMD ["python", "main.py"]