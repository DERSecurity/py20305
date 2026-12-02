# Build image for the Atheris fuzz targets in fuzz/, run by ClusterFuzzLite.
# The base image provides Python, Atheris and PyInstaller; build.sh compiles the
# targets.
FROM gcr.io/oss-fuzz-base/base-builder-python
COPY . $SRC/py20305
WORKDIR $SRC/py20305
RUN pip3 install .
COPY .clusterfuzzlite/build.sh $SRC/
