FROM mcr.microsoft.com/playwright/python:v1.52.0-noble

RUN apt-get update && apt-get install -y --no-install-recommends \
      fonts-thai-tlwg \
      fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY src/mobius/browser/daemon.py /opt/browser/daemon.py
COPY src/mobius/browser/ctl.py /opt/browser/ctl.py

RUN groupadd -g 1000 mobius 2>/dev/null || true \
    && (id -u 1000 >/dev/null 2>&1 || useradd -m -u 1000 -g 1000 -d /tmp -s /bin/bash mobius) \
    && chown -R 1000:1000 /opt/browser

USER 1000:1000
ENV HOME=/tmp

CMD ["python3", "/opt/browser/daemon.py"]
