#!/bin/bash
set -eu

project_dir=$(cd -- "$(dirname -- "$0")/.." && pwd)
exec docker build --file "$project_dir/docker/Dockerfile" --tag dfir_ogre:latest "$project_dir"
