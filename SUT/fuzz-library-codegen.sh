#!/bin/sh
# Fuzz a GPU library with generated C++/CUDA programs (Fuzz3/codegen).
#
#   ./SUT/fuzz-library-codegen.sh <seeds> <output> <crashes> <iterations> <container|local> \
#       <thrust|arrayfire|cutlass> [ops|all]
#
# <container> is a worker container (see GPU_QUICK_START.txt); "local" compiles and
# runs on this machine instead (set CUTLASS_DIR / ARRAYFIRE_DIR / FUZZ3_CODEGEN_BACKEND).
# Useful knobs: FUZZ3_SEEDS, FUZZ3_CODEGEN_MAX_OPS, FUZZ3_CODEGEN_MAX_ELEMS,
# FUZZ3_CODEGEN_SPECIALS=0 (no NaN/inf), FUZZ3_DISTRIBUTION_SIZE, HARNESS_TIMEOUT_SEC.
set -eu

if [ "$#" -lt 6 ] || [ "$#" -gt 7 ]; then
    echo "Usage: $0 <seeds> <output> <crashes> <iterations> <container|local> <thrust|arrayfire|cutlass> [ops|all]" >&2
    exit 2
fi

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
inseed=$1
out=$2
crash=$3
iterations=$4
container=$5
library=$6
ops=${7:-all}

export FUZZ3_LIBRARY="$library"
export FUZZ3_CODEGEN_OPS="$ops"
export HARNESS_TIMEOUT_SEC="${HARNESS_TIMEOUT_SEC:-30}"

if [ "$container" = "local" ]; then
    executor=codegen_local_executor
else
    executor=codegen_docker_executor
    export DOCKER_CONTAINER="$container"
    if ! docker inspect "$DOCKER_CONTAINER" >/dev/null 2>&1; then
        echo "Container does not exist: $DOCKER_CONTAINER" >&2
        exit 1
    fi
    docker start "$DOCKER_CONTAINER" >/dev/null
    echo ">> Running generated $library programs in Docker $DOCKER_CONTAINER."
fi

python3 "$script_dir/../blackbox.py" \
    -i "$inseed" -o "$out" -c "$crash" \
    --executor "$executor" \
    --generators library_codegen_generator \
    --seedsno "${FUZZ3_SEEDS:-200}" \
    --mutators codegen_value_mutator codegen_special_value_mutator codegen_subnormal_mutator \
               codegen_domain_mutator codegen_weird_shape_mutator codegen_off_by_one_mutator \
               codegen_attr_mutator codegen_insert_op_mutator codegen_delete_op_mutator \
               codegen_dtype_mutator codegen_regenerate_mutator \
    --distribution-size "${FUZZ3_DISTRIBUTION_SIZE:-10}" \
    --timeout "$HARNESS_TIMEOUT_SEC" \
    --mutation-log "${FUZZ3_MUTATION_LOG:-$out.mutations.csv}" \
    --observers entropy_sliding_window_observer local_entropy_observer statistical_sliding_window_observer \
    --oracles entropy_oracle \
              local_majority_oracle local_entropy_oracle \
              KS_plain_statistical_oracle anderson_plain_statistical_oracle wilcoxon_statistical_oracle \
    --iterations "$iterations"
