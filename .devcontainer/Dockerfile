# Linux baseline image for aesop origin/main.
# STATUS: see .devcontainer/BASELINE.md for whether this image has been built
# and what the in-image test run produced.
#
# Pins follow the repo's declared versions:
#   Node 22   <- .nvmrc (22)
#   Python 3.12 <- .github/workflows/ci.yml test jobs (python-version '3.12')
# Python 3.10/3.11 syntax jobs are not reproduced here.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl xz-utils git gh \
      python3 python3-venv python3-pip \
      build-essential \
 && rm -rf /var/lib/apt/lists/*

# Node 22.x official linux-x64 tarball (includes npm). Version pinned here.
ARG NODE_VERSION=22.22.1
RUN curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
      | tar -xJ -C /usr/local --strip-components=1 \
 && node -v && npm -v

WORKDIR /workspaces/aesop
COPY . /workspaces/aesop

# Setup mirrors the documented path: npm ci for JS, a Python venv for Python deps.
RUN npm ci --no-audit --no-fund \
 && python3 -m venv /opt/aesop-venv \
 && /opt/aesop-venv/bin/pip install --no-cache-dir -r requirements-ci.txt -r requirements.txt

# AESOP_ROOT / AESOP_STATE_ROOT are deliberately NOT set: the shell and node
# suites point them at their own fixtures (LANE-CONTRACT.md section 2).
ENV PATH=/opt/aesop-venv/bin:$PATH

CMD ["bash"]
