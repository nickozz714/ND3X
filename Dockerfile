FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIPX_HOME=/opt/pipx \
    PIPX_BIN_DIR=/usr/local/bin

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gnupg \
    lsb-release \
    ffmpeg \
    pipx \
    nodejs \
    npm \
    pandoc \
    texlive-xetex \
    texlive-fonts-recommended \
    texlive-fonts-extra \
    texlive-latex-extra \
    fontconfig \
    poppler-utils \
    chromium \
    unzip \
    fonts-open-sans \
 && \
    curl -sL https://aka.ms/InstallAzureCLIDeb | bash \
 && \
    PUPPETEER_SKIP_DOWNLOAD=true npm install -g @mermaid-js/mermaid-cli \
 && \
    npm install -g @anthropic-ai/claude-code \
 && \
    pip install --no-cache-dir pandoc-mermaid-filter \
 && rm -rf /var/lib/apt/lists/*

# docker-CLI als statische binary (NIET docker.io — dat sleept de daemon mee):
# nodig om playgrounds als SIBLING-containers te starten wanneer ND3X zelf in
# een container draait (met /var/run/docker.sock gemount, zie compose).
# Arch komt uit `dpkg --print-architecture` — NIET het TARGETARCH-build-arg,
# want BuildKit vult dat alleen betrouwbaar bij een expliciete --platform, en
# docker's static-directory-namen (aarch64/x86_64) verschillen van Debians
# (arm64/amd64). Beide gotcha's zijn in LabX live gevonden.
ARG DOCKER_CLI_VERSION=27.3.1
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=x86_64 ;; \
      arm64) arch=aarch64 ;; \
      *) echo "unsupported arch: $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://download.docker.com/linux/static/stable/${arch}/docker-${DOCKER_CLI_VERSION}.tgz" \
      -o /tmp/docker.tgz \
    && tar -xzf /tmp/docker.tgz -C /tmp docker/docker \
    && mv /tmp/docker/docker /usr/local/bin/docker \
    && chmod +x /usr/local/bin/docker \
    && rm -rf /tmp/docker.tgz /tmp/docker

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/src/

ENV FFMPEG_BIN=/usr/bin/ffmpeg \
    FFPROBE_BIN=/usr/bin/ffprobe \
    PUPPETEER_SKIP_DOWNLOAD=true \
    PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium

EXPOSE 8088

CMD ["bash", "-lc", "if [ -f bootstrap_check.py ]; then python bootstrap_check.py || true; fi; python src/server.py"]
