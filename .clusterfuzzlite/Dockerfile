# Build image for the Atheris fuzz targets in fuzz/, run by ClusterFuzzLite.
# The base image provides Python, Atheris and PyInstaller; build.sh compiles the
# targets.
# Pinned by digest so every build uses the same image. The digest is the one the
# latest tag pointed to on 2026-12-02; Dependabot opens a pull request when that
# tag moves.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:29c5f0e277a3f17bb6f401c046a8f0e232d1fbf87a87e27481d6374c3b242671
COPY . $SRC/py20305
WORKDIR $SRC/py20305
RUN pip3 install .
COPY .clusterfuzzlite/build.sh $SRC/
