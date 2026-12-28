# syntax=docker/dockerfile:1
FROM node:24.24.0-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    HOME=/home/agent \
    NPM_CONFIG_UPDATE_NOTIFIER=false

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        file \
        git \
        jq \
        less \
        procps \
        python3 \
        python3-pip \
        ripgrep \
        unzip \
        xz-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
    && npm cache clean --force

# Relay and orchestration helpers run from the same image. Prompts are mounted
# per agent call, never baked into the image.
COPY briefing /app/briefing

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin agent \
    && mkdir -p /work /input /home/agent \
    && chown -R agent:agent /work /home/agent

USER agent
ENV HOME=/home/agent
WORKDIR /work
