FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fontconfig \
    fonts-dejavu-core \
    curl \
    unzip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install pinned Deno JS runtime required by modern yt-dlp for YouTube extraction
ARG DENO_VERSION=v2.1.4
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s "${DENO_VERSION}" \
    && /usr/local/bin/deno --version

# Install open-source Poppins ExtraBold for crisp Shorts/Reels captions (falls back cleanly to DejaVu Sans if offline)
RUN mkdir -p /app/fonts \
    && (curl -fsSL "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-ExtraBold.ttf" -o /app/fonts/Poppins-ExtraBold.ttf || true) \
    && (curl -fsSL "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Bold.ttf" -o /app/fonts/Poppins-Bold.ttf || true) \
    && fc-cache -fv

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt "opencv-python-headless>=4.8,<5"

COPY render_clip.py /app/render_clip.py
COPY smart_reframe.py /app/smart_reframe.py
COPY crop_profiles.json /app/crop_profiles.json

ARG UID=1000
ARG GID=1000
RUN groupadd -g "${GID}" -o clipforge && useradd -m -u "${UID}" -g "${GID}" -o clipforge \
    && mkdir -p /app/assets /app/clips /tmp/clipforge_verify \
    && chown -R clipforge:clipforge /app /tmp/clipforge_verify

ENV CLIPFORGE_FONTS_DIR=/app/fonts

USER clipforge

CMD ["sleep", "infinity"]
