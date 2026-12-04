ARG BASE_IMAGE=ubuntu:22.04
FROM ${BASE_IMAGE} AS dependencies

ARG BACKEND=cpu

ENV DEBIAN_FRONTEND=noninteractive \
    BACKEND=${BACKEND} \
    LD_LIBRARY_PATH=/opt/arrayfire/lib:/opt/arrayfire/lib64

RUN apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=True update \
    && apt-get install -y --no-install-recommends \
        build-essential ca-certificates cmake git nlohmann-json3-dev python3 \
    && rm -rf /var/lib/apt/lists/*

ARG TARGET_LIBRARY=thrust
ARG CUTLASS_REF=v3.5.1
ARG ARRAYFIRE_REF=v3.9.0
ARG BUILD_JOBS=2
ARG CUDA_ARCHITECTURES=60
ARG CUDA_ARCHITECTURE_TARGETS=6.0

ENV CUTLASS_REF=${CUTLASS_REF} \
    ARRAYFIRE_REF=${ARRAYFIRE_REF} \
    BUILD_JOBS=${BUILD_JOBS} \
    CUDA_ARCHITECTURES=${CUDA_ARCHITECTURES} \
    CUDA_ARCHITECTURE_TARGETS=${CUDA_ARCHITECTURE_TARGETS}

COPY drivers/${TARGET_LIBRARY}/install.sh /tmp/driver-install.sh

RUN case "$BACKEND" in cpu|gpu) ;; *) exit 2 ;; esac \
    && sh /tmp/driver-install.sh "$BACKEND" \
    && rm /tmp/driver-install.sh

FROM dependencies AS driver-build

# exec (default) | forkserver | persistent. Declared here, not in the
# dependencies stage, so switching modes does not rebuild heavy libraries.
ARG EXEC_MODE=exec

WORKDIR /fuzz_workspace

COPY common /fuzz_workspace/common
COPY drivers/${TARGET_LIBRARY}/build.sh /fuzz_workspace/driver/build.sh
COPY drivers/${TARGET_LIBRARY}/driver.* /fuzz_workspace/driver/

RUN case "$EXEC_MODE" in \
        exec) FUZZ3_EXEC_FLAGS= ;; \
        forkserver) FUZZ3_EXEC_FLAGS=-DFUZZ3_FORKSERVER ;; \
        persistent) FUZZ3_EXEC_FLAGS=-DFUZZ3_PERSISTENT ;; \
        *) echo "EXEC_MODE must be exec, forkserver or persistent" >&2; exit 2 ;; \
    esac \
    && FUZZ3_EXEC_FLAGS="$FUZZ3_EXEC_FLAGS" sh /fuzz_workspace/driver/build.sh "$BACKEND"

FROM dependencies AS worker

ARG EXEC_MODE=exec
ENV FUZZ3_EXEC_MODE=${EXEC_MODE}

WORKDIR /fuzz_workspace

COPY --from=driver-build /fuzz_workspace/native_harness /fuzz_workspace/native_harness
COPY forkserver.py /fuzz_workspace/forkserver.py
# Compiles and runs generated programs (Fuzz3/codegen); needs the toolchain and
# library headers of the dependencies stage, which this stage inherits.
COPY codegen_runner.py /fuzz_workspace/codegen_runner.py

ENTRYPOINT []
CMD ["python3", "-u", "/fuzz_workspace/forkserver.py"]
