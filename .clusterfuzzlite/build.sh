#!/bin/bash -eu
# Compile each Atheris target in fuzz/ into $OUT, with its seed corpus.

# Build and install the package from the source tree in $SRC, which a local
# reproduction mounts over the copy made in the Dockerfile. The Dockerfile
# installed the dependencies and the build tools from uv.lock with their hashes.
# No isolation, so the build uses that setuptools and downloads nothing.
python3 -m build --wheel --no-isolation --outdir /tmp/py20305-wheel
pip3 install --no-deps --force-reinstall /tmp/py20305-wheel/py20305-*.whl

python3 fuzz/make_seeds.py "$OUT"

# PyInstaller bundles Python modules only, so the bundle needs three additions:
# - the IEEE 2030.5 and CSIP-AUS schemas, package data that validation loads
#   from the package directory at run time;
# - the xsdata-pydantic distribution metadata, whose entry point registers the
#   pydantic class type with xsdata;
# - the module that entry point names, which nothing imports directly.
for fuzzer in fuzz/fuzz_*.py; do
  compile_python_fuzzer "$fuzzer" \
    --collect-data py20305 \
    --copy-metadata xsdata-pydantic \
    --hidden-import xsdata_pydantic.hooks.class_type
done
