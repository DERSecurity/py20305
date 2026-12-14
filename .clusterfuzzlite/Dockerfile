# Build image for the Atheris fuzz targets in fuzz/, run by ClusterFuzzLite.
# The base image provides Python, Atheris and PyInstaller; build.sh compiles the
# targets.
# Both images are pinned by digest so every build uses the same ones. The base
# image's digest is the one its latest tag pointed to on 2026-12-02. Dependabot
# opens a pull request when that tag or the uv tag moves.
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:1947f3209728b76f2fdc47c51ced3a7655ad4f8fe084130693de7b18548d1a13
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
