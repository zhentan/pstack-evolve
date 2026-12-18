FROM ubuntu:26.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash \
      bubblewrap \
      build-essential \
      ca-certificates \
      curl \
      dbus-x11 \
      git \
      jq \
      libclang-dev \
      libdbus-1-dev \
      libpipewire-0.3-dev \
      libssl-dev \
      pkg-config \
      procps \
      python3 \
      python3-pip \
      python3-venv \
      ripgrep \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

RUN mkdir -p /bench-home /bench /tmp/cargo-target && chmod 1777 /bench-home /bench /tmp/cargo-target

WORKDIR /bench
ENTRYPOINT ["/bin/bash", "-lc"]
