#!/bin/bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
docker build -t dfir_ogre:latest -f "$repo_root/docker/Dockerfile" "$repo_root"
