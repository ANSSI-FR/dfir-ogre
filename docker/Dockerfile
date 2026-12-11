# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
FROM rust:1.96.0-trixie@sha256:58fe97504a0e4cbba5d85599619a589923d3e779472a6fb0840d58d1c4ba99d7 AS rust
FROM ghcr.io/astral-sh/uv:0.11.27@sha256:4d01caf3b22dfd11003455e2e68153da08c4ee1fa54fdbd166c6282d22693419 AS uv
FROM python:3.13-trixie@sha256:80f8a540be36b8fb1251fea043e42ce01539c45232e5d7b032d79f9b0dcb3efc AS builder

COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=uv /uv /usr/local/bin/uv
ENV CARGO_HOME=/usr/local/cargo \
    RUSTUP_HOME=/usr/local/rustup \
    PATH="/usr/local/cargo/bin:${PATH}" \
    UV_PROJECT_ENVIRONMENT=/app/venv

WORKDIR /ogre
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-editable --no-python-downloads

# Fetch configuration from the same commit that uv installs.
RUN python - <<'PY'
import subprocess
import tomllib

with open("pyproject.toml", "rb") as file:
    source = tomllib.load(file)["tool"]["uv"]["sources"]["dfir-ogre-plugin-windows"]

plugin = "/tmp/windows-plugin"
subprocess.run(["git", "init", "-q", plugin], check=True)
git = ["git", "-C", plugin]
subprocess.run([*git, "fetch", "--depth=1", source["git"], source["rev"]], check=True)
subprocess.run([*git, "checkout", "FETCH_HEAD", "--", "configuration"], check=True)
PY

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

COPY --from=builder /tmp/windows-plugin/configuration /configuration
COPY --chmod=755 --from=builder /app/venv /app/venv

ENV PATH="/app/bin:$PATH"

ENTRYPOINT ["/app/venv/bin/dfir-ogre"]
