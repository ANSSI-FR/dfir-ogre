#Build image
FROM python:3.13-trixie AS builder

RUN apt update && \
    apt install -y gcc python3-pip python3.13-venv git && \
    curl https://sh.rustup.rs -sSf | sh -s -- -y

RUN python3 -m venv /app/venv
RUN pip install uv
ENV PATH="/app/venv/bin:/root/.cargo/bin:${PATH}"

WORKDIR /ogre/dfir-ogre
COPY pyproject.toml README.md LICENCE ./
COPY src/ ./src/

RUN umask 022 && \
    UV_PROJECT_ENVIRONMENT=/app/venv uv sync --no-editable

# Copy the descriptors from the exact plugin revision installed above.
RUN plugin_source="$(python -c 'import tomllib; print(next(p["source"]["git"] for p in tomllib.load(open("uv.lock", "rb"))["package"] if p["name"] == "dfir-ogre-plugin-windows"))')" && \
    git init /ogre/dfir-ogre-plugin-windows && \
    git -C /ogre/dfir-ogre-plugin-windows fetch --depth 1 "${plugin_source%%[?#]*}" "${plugin_source##*#}" && \
    git -C /ogre/dfir-ogre-plugin-windows checkout --detach FETCH_HEAD

#Final image using a slim debian
FROM python:3.13-slim-trixie

COPY --chmod=755 --from=builder /ogre/dfir-ogre-plugin-windows/configuration /configuration
COPY --chmod=755 --from=builder /app/venv /app/venv

ENV PATH="/app/bin:$PATH"

ENTRYPOINT ["/app/venv/bin/dfir-ogre"]
