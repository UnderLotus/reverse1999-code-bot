# ── R1999 Code Bot Dockerfile (kanban t_0e2812e2) ────────────────────────────
#
# OCI label alignment
# -------------------
# We declare the three OCI image-metadata labels that are explicitly
# supported by this project (``org.opencontainers.image.version``,
# ``org.opencontainers.image.revision``, ``org.opencontainers.image.created``)
# and forward them to the same allowlisted env vars the Python layer
# reads. The runtime startup-identity record
# (``startup_identity.emit_startup_identity_once``) derives its values
# from those env vars, NOT from ``.git``, so a clean image without
# ``.git`` still reports a coherent identity line.
#
# Build-time ARG defaults
# -----------------------
# The Dockerfile declares ``ARG`` for each metadata field with the
# literal ``unknown`` as the default. Docker does NOT consult
# ``SOURCE_DATE_EPOCH`` here — that environment variable is a
# reproducible-builds convention for tools that opt into it
# (e.g. ``dpkg``, ``rpm``); the Dockerfile makes no attempt to
# consume it, and the runtime ``R1999_BUILD_TIMESTAMP`` therefore
# lands on ``unknown`` unless the operator passes
# ``--build-arg R1999_BUILD_TIMESTAMP=<ISO-8601>`` explicitly.
# Operators can override every field at build time via
# ``--build-arg``:
#
#   docker build \
#     --build-arg R1999_RELEASE_VERSION=v1.3.0 \
#     --build-arg R1999_GIT_COMMIT=$(git rev-parse HEAD) \
#     --build-arg R1999_BUILD_TIMESTAMP=$(date -u +%Y-%m-%dT%H:%M:%SZ) \
#     -t r1999-code-bot:latest .
#
# After the build the runtime process surfaces a single bounded
# ``[startup-identity]`` log line under the standard logger.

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
# Build timestamp default is the literal ``unknown``. A clean
# ``docker build`` without ``--build-arg R1999_BUILD_TIMESTAMP=...``
# therefore lands on ``unknown`` — Docker does NOT consult
# ``SOURCE_DATE_EPOCH`` (that variable is a reproducible-builds
# convention honoured by tools that opt into it such as
# ``dpkg``/``rpm``, not by ``ARG`` defaults). Operators who want
# the timestamp set must pass an explicit ISO-8601 value at
# build time; passing an empty string here would render as the
# literal ``unknown`` after sanitization, never as a
# clock-skewed empty field.
ARG R1999_BUILD_TIMESTAMP=unknown
ARG BAHAMUT_FETCH_PROVIDER=jina_reader

# ── OCI image metadata labels ─────────────────────────────────────────────────
# Aligned with the runtime ENV values below so an external image
# inspector (``docker inspect``, ``skopeo inspect``) sees the same
# release / revision / created metadata as the in-process
# ``[startup-identity]`` log line.
LABEL org.opencontainers.image.title="r1999-code-bot" \
      org.opencontainers.image.description="Reverse: 1999 Code Bot — gift-code aggregator, filter, and Bluesky publisher" \
      org.opencontainers.image.source="https://github.com/undersquid/reverse1999_code_bot" \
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