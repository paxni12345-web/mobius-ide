# syntax=docker/dockerfile:1
FROM python:3.12-slim

ARG NERDCTL_VERSION=2.0.3

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl \
      ca-certificates \
      iproute2 \
      iptables \
      nftables \
      tar \
      gzip \
    && rm -rf /var/lib/apt/lists/*

# Install official nerdctl + CNI plugins into sandbox-manager ONLY (never into api/worker).
RUN --mount=type=secret,id=extra_ca \
    set -eu; \
    CA_TMP=""; \
    if [ -s /run/secrets/extra_ca ]; then \
      CA_TMP="/tmp/build-ca.crt"; \
      cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > "$CA_TMP"; \
      export CURL_CA_BUNDLE="$CA_TMP" SSL_CERT_FILE="$CA_TMP"; \
    fi; \
    case "$(uname -m)" in \
      x86_64) ARCH="amd64" ;; \
      aarch64|arm64) ARCH="arm64" ;; \
      *) echo "Unsupported arch: $(uname -m)" >&2; exit 1 ;; \
    esac; \
    mkdir -p /opt/cni/bin /tmp/nerdctl-dl; \
    curl -fsSL "https://github.com/containerd/nerdctl/releases/download/v${NERDCTL_VERSION}/nerdctl-full-${NERDCTL_VERSION}-linux-${ARCH}.tar.gz" \
      -o /tmp/nerdctl-dl/nerdctl-full.tar.gz; \
    tar -C /tmp/nerdctl-dl -xzf /tmp/nerdctl-dl/nerdctl-full.tar.gz bin/nerdctl libexec/cni; \
    install -m 0755 /tmp/nerdctl-dl/bin/nerdctl /usr/local/bin/nerdctl; \
    cp -a /tmp/nerdctl-dl/libexec/cni/. /opt/cni/bin/; \
    rm -rf /tmp/nerdctl-dl ${CA_TMP:+"$CA_TMP"}; \
    nerdctl --version

ENV CONTAINERD_ADDRESS=/run/containerd/containerd.sock \
    CONTAINERD_NAMESPACE=default \
    CNI_PATH=/opt/cni/bin \
    MOBIUS_SANDBOX_DATA_DIR=/var/lib/mobius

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
    rm -rf ${CA_TMP:+"$CA_TMP"}; \
    mkdir -p /var/lib/mobius

CMD ["python3", "-m", "mobius.sandbox.manager"]
