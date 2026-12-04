#!/bin/sh
set -eu

# Headers only. The CPU image needs them too: generated programs (Fuzz3/codegen)
# run CUTLASS's host reference GEMM there.
mkdir -p /fuzz_workspace
git clone --branch "${CUTLASS_REF:-v3.5.1}" --depth 1 \
    https://github.com/NVIDIA/cutlass.git /fuzz_workspace/cutlass
