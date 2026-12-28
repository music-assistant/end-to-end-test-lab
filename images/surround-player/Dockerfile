# syntax=docker/dockerfile:1
# A virtual 5.1 sound card and the Sendspin player for Python that plays on it, see docs/players.md.
# Build from this directory: docker build -t lab/surround-player:latest .
FROM debian:trixie-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        pipewire pipewire-bin pipewire-alsa wireplumber libportaudio2 python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

COPY sound-card.conf /etc/pipewire/pipewire.conf.d/sound-card.conf
COPY on-sound-card /usr/local/bin/on-sound-card

ENV XDG_RUNTIME_DIR=/run/sound-card \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

# its own venv: the player needs another aiosendspin than the lab's Sendspin client
RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m venv /opt/venv \
    && pip install sendspin==10.0.0b2

ENTRYPOINT ["on-sound-card"]
