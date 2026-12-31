# Multi-stage static Go build for R1999 Code Bot

FROM --platform=$BUILDPLATFORM golang:alpine AS builder

RUN apk add --no-cache ca-certificates && mkdir -p /out/data

WORKDIR /src

ARG TARGETOS=linux
ARG TARGETARCH=amd64

COPY go.mod go.sum ./
RUN go mod download && \
    CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} go build -trimpath \
        modernc.org/sqlite \
        golang.org/x/net/html \
        github.com/rivo/uniseg

COPY cmd/ ./cmd/
COPY internal/ ./internal/

ARG R1999_RELEASE_VERSION=dev
ARG R1999_GIT_COMMIT=unknown
ARG R1999_BUILD_TIMESTAMP=unknown

RUN CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} go build \
    -trimpath \
    -ldflags="-s -w -X main.version=${R1999_RELEASE_VERSION} -X main.commit=${R1999_GIT_COMMIT} -X main.buildTime=${R1999_BUILD_TIMESTAMP}" \
    -o /out/r1999bot ./cmd/r1999bot

FROM scratch

WORKDIR /app

ARG R1999_RELEASE_VERSION=dev
ARG R1999_GIT_COMMIT=unknown
ARG R1999_BUILD_TIMESTAMP=unknown
ARG BAHAMUT_FETCH_PROVIDER=jina_reader

LABEL org.opencontainers.image.title="r1999-code-bot" \
      org.opencontainers.image.description="Reverse: 1999 Code Bot — gift-code aggregator and Bluesky publisher" \
      org.opencontainers.image.source="https://github.com/UnderLotus/reverse1999-code-bot" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${R1999_RELEASE_VERSION}" \
      org.opencontainers.image.revision="${R1999_GIT_COMMIT}" \
      org.opencontainers.image.created="${R1999_BUILD_TIMESTAMP}"

COPY --from=builder /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=builder /out/r1999bot /app/r1999bot
COPY --from=builder /out/data /app/data

ENV DB_PATH=data/r1999_codes.db \
    BAHAMUT_FETCH_PROVIDER=${BAHAMUT_FETCH_PROVIDER}

ENTRYPOINT ["/app/r1999bot"]
