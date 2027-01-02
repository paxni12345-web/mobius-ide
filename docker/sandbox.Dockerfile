FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      git \
      ripgrep \
      nodejs \
      npm \
      libpango-1.0-0 \
      libpangocairo-1.0-0 \
      libgdk-pixbuf-2.0-0 \
      libffi-dev \
      shared-mime-info \
      fonts-thai-tlwg \
      fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
      python-docx \
      python-pptx \
      openpyxl \
      weasyprint \
      markdown

RUN git config --system user.name "Mobius Agent" \
    && git config --system user.email "agent@mobius.local"

COPY docker/render /opt/render

RUN groupadd -g 1000 mobius \
    && useradd -m -u 1000 -g 1000 -d /tmp -s /bin/bash mobius \
    && mkdir -p /workspace/.local /workspace/.npm-global \
    && chown -R 1000:1000 /workspace

ENV PYTHONUSERBASE=/workspace/.local \
    NPM_CONFIG_PREFIX=/workspace/.npm-global \
    PATH="/workspace/.local/bin:/workspace/.npm-global/bin:/usr/local/bin:/usr/bin:/bin" \
    HOME=/tmp

RUN printf 'precedence ::ffff:0:0/96  100\n' >> /etc/gai.conf

USER 1000:1000
WORKDIR /workspace

CMD ["sleep", "infinity"]
