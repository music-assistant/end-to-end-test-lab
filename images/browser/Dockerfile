# syntax=docker/dockerfile:1
# Tests image of a run with the frontend area: the players image plus Playwright and its Chromium.
# Build from this directory, after the players image: docker build -t lab/browser:latest .
FROM lab/players:latest

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
# the version of the `browser` extra in pyproject.toml. The full Chromium, not the headless shell:
# only it honours --unsafely-treat-insecure-origin-as-secure, which the frontend tests need for a
# secure context. --with-deps installs its system libraries and fonts with apt
RUN pip install --no-cache-dir playwright==1.66.1 \
    && playwright install --with-deps --no-shell chromium \
    && rm -rf /var/lib/apt/lists/*
