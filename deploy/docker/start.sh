#!/usr/bin/env sh
# Docker 快速启动（Linux/macOS）
set -eu
cd "$(dirname "$0")/../.."
docker compose -f deploy/docker/docker-compose.console.yml up --build
