FROM python:3.12-slim

ARG TARGETARCH
ARG BILIUP_VERSION=v1.5.1
ARG PIP_CACHE_BUST=0
ARG BUILD_TIME=unknown
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    X2BILI_BUILD_TIME=${BUILD_TIME}

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        curl \
        xz-utils \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    ARCH="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${ARCH}" in \
        amd64|x86_64) BILIUP_ASSET="biliupR-${BILIUP_VERSION}-x86_64-linux.tar.xz" ;; \
        arm64|aarch64) BILIUP_ASSET="biliupR-${BILIUP_VERSION}-aarch64-linux.tar.xz" ;; \
        *) echo "Unsupported architecture: ${ARCH}" >&2; exit 1 ;; \
    esac; \
    mkdir -p /tmp/biliup; \
    curl -fSL "https://github.com/biliup/biliup/releases/download/${BILIUP_VERSION}/${BILIUP_ASSET}" \
        -o /tmp/biliup/biliup.tar.xz; \
    tar -xJf /tmp/biliup/biliup.tar.xz -C /tmp/biliup; \
    BIN_PATH="$(find /tmp/biliup -type f -name biliup | head -n 1)"; \
    test -n "${BIN_PATH}"; \
    cp "${BIN_PATH}" /usr/local/bin/biliup; \
    chmod +x /usr/local/bin/biliup; \
    rm -rf /tmp/biliup; \
    biliup --version

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN echo "pip-cache-bust=${PIP_CACHE_BUST}" && \
    pip install --no-cache-dir --upgrade -r /app/requirements.txt

COPY app /app/app
COPY tests /app/tests

RUN mkdir -p /app/data /app/tmp

CMD ["python", "-m", "app.main"]
