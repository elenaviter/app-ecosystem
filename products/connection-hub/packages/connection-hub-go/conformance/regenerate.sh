#!/bin/sh
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
#
# Regenerate ../testdata in the pinned environment: the python:3.11-slim image
# below (Python 3.11.18, linux/arm64 or amd64), the third-party versions in
# constraints.txt, and the Python caller, app-foundation and service-foundation
# from this checkout. The generator fixes every environment variable the
# fixtures depend on, so two runs give identical files.
#
# usage: regenerate.sh [output directory]   (default: ../testdata)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../../../../.." && pwd)
out=${1:-$here/../testdata}
mkdir -p "$out"
out=$(cd "$out" && pwd)
image=python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
docker run --rm --name "w259-regenerate-$$" \
  -v "$repo":/repo:ro -v "$out":/out -e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PIP_NO_CACHE_DIR=1 \
  "$image" sh -euc '
    python -m venv /venv >/dev/null
    mkdir /build
    cp -r /repo/packages/app-foundation /repo/packages/service-foundation \
      /repo/products/connection-hub/packages/connection-hub /build/
    /venv/bin/pip install -q -c /repo/products/connection-hub/packages/connection-hub-go/conformance/constraints.txt \
      "/build/app-foundation[mcp,native-secrets]" /build/service-foundation "/build/connection-hub[client]"
    cd / && env -i PATH=/venv/bin:/usr/bin:/bin /venv/bin/python \
      /repo/products/connection-hub/packages/connection-hub-go/conformance/generate.py /out
    chown -R '"$(id -u):$(id -g)"' /out'
