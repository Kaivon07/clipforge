FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fontconfig \
    fonts-dejavu-core \
    curl \
    unzip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install pinned Deno JS runtime with SHA-256 verification (no curl | sh)
ARG DENO_VERSION=v2.1.4
RUN arch="$(uname -m)" && case "$arch" in \
        x86_64)  deno_arch="x86_64-unknown-linux-gnu";  deno_sha="54a81939cccb2af114c4d0a68a554cf4a04b1f08728e70f663f83781de19d785" ;; \
        aarch64|arm64) deno_arch="aarch64-unknown-linux-gnu"; deno_sha="93ad8efe6f60da8566652dfd39cf2a23cb0e35d8c6d6faac7392a917d2b50039" ;; \
        *) echo "Unsupported arch: $arch" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-${deno_arch}.zip" -o /tmp/deno.zip \
    && echo "${deno_sha}  /tmp/deno.zip" | sha256sum -c - \
    && unzip -o /tmp/deno.zip -d /usr/local/bin \
    && chmod 0755 /usr/local/bin/deno \
    && rm -f /tmp/deno.zip \
    && /usr/local/bin/deno --version

# Install open-source Poppins ExtraBold for crisp Shorts/Reels captions (falls back cleanly to DejaVu Sans if offline)
RUN mkdir -p /app/fonts \
    && (curl -fsSL "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-ExtraBold.ttf" -o /app/fonts/Poppins-ExtraBold.ttf || true) \
    && (curl -fsSL "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Bold.ttf" -o /app/fonts/Poppins-Bold.ttf || true) \
    && fc-cache -fv

WORKDIR /app

COPY requirements.txt /app/requirements.txt
COPY requirements.lock.txt /app/requirements.lock.txt
RUN pip install --no-cache-dir -r /app/requirements.lock.txt "opencv-python-headless>=4.8,<5"

COPY render_clip.py /app/render_clip.py
COPY smart_reframe.py /app/smart_reframe.py
COPY tts.py /app/tts.py
COPY crop_profiles.json /app/crop_profiles.json

ARG UID=1000
ARG GID=1000
RUN test "${UID}" -ne 0 && test "${GID}" -ne 0 || (echo "ERROR: CLIPFORGE_UID and CLIPFORGE_GID must not be 0 (root)" >&2 && exit 1) \
    && groupadd -g "${GID}" -o clipforge && useradd -m -u "${UID}" -g "${GID}" -o clipforge \
    && mkdir -p /app/assets /app/clips /tmp/clipforge_verify \
    && chown -R clipforge:clipforge /app /tmp/clipforge_verify

ENV CLIPFORGE_FONTS_DIR=/app/fonts

USER clipforge

CMD ["sleep", "infinity"]
