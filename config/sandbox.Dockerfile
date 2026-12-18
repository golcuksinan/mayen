# Mayen izole kabuk (`bash`, §9.4) konteyner imajı.
# Kurulum: docker build -t mayen-sandbox -f config/sandbox.Dockerfile config/
FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        bc \
        ffmpeg \
        jq \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir \
        numpy \
        pillow \
        pypdf

WORKDIR /work
