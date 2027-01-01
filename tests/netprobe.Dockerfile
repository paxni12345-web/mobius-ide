# syntax=docker/dockerfile:1
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl \
      ca-certificates \
      iproute2 \
      iptables \
      nftables \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN --mount=type=secret,id=extra_ca \
    set -eu; \
    CA_TMP=""; \
    if [ -s /run/secrets/extra_ca ]; then \
      CA_TMP="/tmp/build-ca.crt"; \
      cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > "$CA_TMP"; \
      export PIP_CERT="$CA_TMP" SSL_CERT_FILE="$CA_TMP"; \
    fi; \
    pip install --no-cache-dir .; \
    rm -rf ${CA_TMP:+"$CA_TMP"}
