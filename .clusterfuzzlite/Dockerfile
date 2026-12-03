# Build image for the Atheris fuzz targets in fuzz/, run by ClusterFuzzLite.
# The base image provides Python, Atheris and PyInstaller; build.sh compiles the
# targets.
# Both images are pinned by digest so every build uses the same ones. The base
# image's digest is the one its latest tag pointed to on 2026-12-02. Dependabot
# opens a pull request when that tag or the uv tag moves.
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:29c5f0e277a3f17bb6f401c046a8f0e232d1fbf87a87e27481d6374c3b242671
COPY --from=uv /uv /usr/local/bin/uv
COPY . $SRC/py20305
WORKDIR $SRC/py20305
# Install the package's dependencies and its build tools from uv.lock, checked
# against the hashes recorded there and from wheels only. build.sh builds and
# installs the package itself.
RUN uv export --locked --no-emit-project --group build --format requirements-txt \
        --output-file /tmp/requirements.txt \
    && pip3 install --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY .clusterfuzzlite/build.sh $SRC/
