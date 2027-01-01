# syntax=docker/dockerfile:1
FROM mcr.microsoft.com/playwright/python:v1.52.0-noble

RUN apt-get update && apt-get install -y --no-install-recommends \
      fonts-thai-tlwg \
      fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Base image ships Chromium binaries under /ms-playwright but not the Python playwright package.
RUN --mount=type=secret,id=extra_ca \
    set -eu; \
    CA_TMP=""; \
    if [ -s /run/secrets/extra_ca ]; then \
      CA_TMP="/tmp/build-ca.crt"; \
      cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > "$CA_TMP"; \
      export PIP_CERT="$CA_TMP" SSL_CERT_FILE="$CA_TMP"; \
    fi; \
    pip3 install --no-cache-dir --break-system-packages playwright==1.52.0; \
    rm -rf ${CA_TMP:+"$CA_TMP"}; \
    python3 -c "import playwright.async_api"

COPY src/mobius/browser/daemon.py /opt/browser/daemon.py
COPY src/mobius/browser/ctl.py /opt/browser/ctl.py

RUN groupadd -g 1000 mobius 2>/dev/null || true \
    && (id -u 1000 >/dev/null 2>&1 || useradd -m -u 1000 -g 1000 -d /tmp -s /bin/bash mobius) \
    && chown -R 1000:1000 /opt/browser

USER 1000:1000
ENV HOME=/tmp

CMD ["python3", "/opt/browser/daemon.py"]
