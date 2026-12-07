# Build the wheel in one stage and install it in another, so the runtime image
# carries neither the build backend nor the source tree -- what ships is the
# same artifact `pip install py20305` would fetch.
#
# Every image is pinned by digest, and every package comes from uv.lock and is
# checked against the hashes recorded there. The tags stay in the references so
# Dependabot can propose updates.

# uv reads uv.lock in the build stage. Only its binary is copied, and only into
# the build stage.
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv


FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build

COPY --from=uv /uv /usr/local/bin/uv
# Use the image's Python, never a downloaded one.
ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /src

# Install the build frontend and setuptools from uv.lock. The metadata changes
# far less often than the source tree, so copying it first keeps this layer
# cached across ordinary edits.
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN uv sync --locked --only-group build

# No isolation, so the build uses the setuptools installed above rather than
# downloading the newest one.
COPY src ./src
RUN .venv/bin/python -m build --wheel --no-isolation --outdir /dist

# The extras a container deployment actually uses: `cli` for the configuration
# file the entrypoint reads, `sunspec` to reach a SunSpec device.
# `api` is left out -- it serves on a port, and a deployment that wants it can
# build with a different extra set rather than have every image carry a web
# framework it does not serve.
ARG EXTRAS=cli,sunspec

# Write the runtime dependencies of the package and those extras, with their
# hashes, for the runtime stage to install.
RUN extras=""; \
    for extra in $(echo "${EXTRAS}" | tr ',' ' '); do extras="${extras} --extra ${extra}"; done; \
    uv export --locked --no-emit-project --format requirements-txt ${extras} \
        --output-file /dist/requirements.txt


FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS runtime

# Install the dependencies first, hash-checked and from wheels only, so pip
# neither fetches an unverified file nor builds one from source. Then install
# the wheel alone; pip check confirms nothing it needs is missing.
COPY --from=build /dist/ /tmp/
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && pip install --no-cache-dir --no-deps /tmp/py20305-*.whl \
    && pip check \
    && rm -rf /tmp/*.whl /tmp/requirements.txt

# Runs as a non-root user: this process makes outbound connections and reads a
# certificate, and needs no privilege beyond that. The ids are pinned rather
# than left to useradd, because a bind-mounted file is matched by number and a
# base-image change that shifted them would stop the client reading its own
# key. Override at build time, or run with `--user "$(id -u):$(id -g)"` to
# borrow the host account that already owns the certificate -- either beats
# making a private key world-readable.
ARG UID=10005
ARG GID=10005
RUN groupadd --system --gid "${GID}" py20305 \
    && useradd --system --uid "${UID}" --gid "${GID}" \
        --create-home --shell /usr/sbin/nologin py20305

# Where a deployment mounts its configuration and certificates. Declared so
# `docker run -v ./config:/etc/py20305` needs no path archaeology, and left
# read-only in the compose example -- the client never writes here.
ENV PY20305_CONFIG=/etc/py20305/client.yaml
RUN mkdir -p /etc/py20305 && chown py20305:py20305 /etc/py20305

USER py20305
WORKDIR /home/py20305

# Exec form, so the client receives SIGTERM directly from the runtime rather
# than through a shell that would not forward it. The runner shuts down in
# order on that signal, and a shell wrapper here would turn every stop into a
# ten-second kill instead.
ENTRYPOINT ["py20305"]
CMD ["--config", "/etc/py20305/client.yaml"]
