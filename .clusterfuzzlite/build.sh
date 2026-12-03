#!/bin/bash -eu
# Compile each Atheris target in fuzz/ into $OUT, with its seed corpus.

# Reinstall without dependencies so the build uses the source tree in $SRC,
# which a local reproduction mounts over the copy made in the Dockerfile.
pip3 install --no-deps .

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
