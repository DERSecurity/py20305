# Build image for the Atheris fuzz targets in fuzz/, run by ClusterFuzzLite.
# The base image provides Python, Atheris and PyInstaller; build.sh compiles the
# targets.
# Both images are pinned by digest so every build uses the same ones. The base
# image's digest is the one its latest tag pointed to on 2026-12-02. Dependabot
# opens a pull request when that tag or the uv tag moves.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:1acf413501a9ade1fcce38e141845912d816a63c5397a2fa50b279c211ef5151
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
