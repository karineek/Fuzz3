#!/usr/bin/env python3
"""Compile (with a cache) and run one Fuzz3 codegen program.

Reads a rendered seed (C++/CUDA source with FUZZ3-IR and FUZZ3-DATA comment
blocks) on stdin and prints one JSON response in the forkserver format:
``{"status", "return_code", "output", ...}``.

The binary is cached under the hash of the code with both comment blocks
removed, so value-only mutations reuse the compiled program and only pay for
the run.  Status / return codes:

  success  0   output is the program's JSON line
  invalid  300 compile error, or the program rejected its input (exit 2)
  compiler_crash 301  the compiler died (signal / internal compiler error)
  hang     -1  the program timed out
  crash    rc  any other exit code or signal (3 = exception from the library)

Configuration (environment): FUZZ3_CODEGEN_BACKEND (default $BACKEND or cpu),
FUZZ3_CODEGEN_CACHE, FUZZ3_CODEGEN_CACHE_MAX, FUZZ3_CODEGEN_COMPILE_TIMEOUT,
HARNESS_TIMEOUT_SEC, FUZZ3_CODEGEN_CFLAGS, CUDA_ARCHITECTURES, NVCC, CXX,
CUTLASS_DIR, ARRAYFIRE_DIR.
"""

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

IR_BEGIN, IR_END = "/*FUZZ3-IR", "FUZZ3-IR*/"
DATA_BEGIN, DATA_END = "/*FUZZ3-DATA", "FUZZ3-DATA*/"
HEADER = re.compile(r"fuzz3-codegen v(\d+) library=(\w+)")
ICE = re.compile(r"internal compiler error|Segmentation fault|Internal error|"
                 r"nvcc error\s*:.*(died|signal)|LLVM ERROR|PLEASE submit a bug report",
                 re.IGNORECASE)

CACHE = Path(os.environ.get("FUZZ3_CODEGEN_CACHE", "/tmp/fuzz3-codegen-cache"))
CACHE_MAX = int(os.environ.get("FUZZ3_CODEGEN_CACHE_MAX", "256"))
COMPILE_TIMEOUT = float(os.environ.get("FUZZ3_CODEGEN_COMPILE_TIMEOUT", "900"))
RUN_TIMEOUT = float(os.environ.get("HARNESS_TIMEOUT_SEC", "30"))
BACKEND = (os.environ.get("FUZZ3_CODEGEN_BACKEND") or os.environ.get("BACKEND") or "cpu").lower()
EXTRA_FLAGS = shlex.split(os.environ.get("FUZZ3_CODEGEN_CFLAGS", ""))
CUDA_ARCH = re.split(r"[;, ]", os.environ.get("CUDA_ARCHITECTURES", "60").strip())[0] or "60"
NVCC = os.environ.get("NVCC", "nvcc")
CXX = os.environ.get("CXX", "g++")
CUTLASS_DIR = os.environ.get("CUTLASS_DIR", "/fuzz_workspace/cutlass")
ARRAYFIRE_DIR = os.environ.get("ARRAYFIRE_DIR", "/opt/arrayfire")
TAIL = 4000


def respond(status, return_code, output, started, **extra):
    response = {"status": status, "return_code": return_code, "output": output,
                "runtime_sec": time.perf_counter() - started}
    response.update(extra)
    print(json.dumps(response, sort_keys=True, separators=(",", ":")), flush=True)
    return 0


def split(source):
    data = ""
    start, end = source.find(DATA_BEGIN), source.find(DATA_END)
    if 0 <= start < end:
        data = source[start + len(DATA_BEGIN):end].strip() + "\n"
        source = source[:start] + source[end + len(DATA_END):]
    start, end = source.find(IR_BEGIN), source.find(IR_END)
    if 0 <= start < end:
        source = source[:start] + source[end + len(IR_END):]
    return source, data


def compile_command(library, source, binary):
    gpu = BACKEND == "gpu"
    macro = "-DFUZZ3_GPU" if gpu else "-DFUZZ3_CPU"
    common = ["-std=c++17", "-O2", macro, *EXTRA_FLAGS]
    nvcc = [NVCC, *common, f"-arch=sm_{CUDA_ARCH}", "-x", "cu"]
    if library == "thrust":
        if gpu:
            return [*nvcc, str(source), "-o", str(binary)]
        return [CXX, *common, "-DTHRUST_DEVICE_SYSTEM=THRUST_DEVICE_SYSTEM_CPP", "-x", "c++",
                str(source), "-o", str(binary)]
    if library == "cutlass":
        includes = [f"-I{CUTLASS_DIR}/include", f"-I{CUTLASS_DIR}/tools/util/include"]
        if gpu:
            return [*nvcc, *includes, str(source), "-o", str(binary)]
        # -fpermissive: newer GCCs reject `using TensorView = TensorView<...>`
        # in CUTLASS's host_tensor.h, which the reference GEMM includes.
        return [CXX, *common, "-fpermissive", "-w", *includes, "-x", "c++", str(source), "-o",
                str(binary)]
    if library == "arrayfire":
        libdirs = [f"{ARRAYFIRE_DIR}/lib", f"{ARRAYFIRE_DIR}/lib64"]
        command = [CXX, *common, f"-I{ARRAYFIRE_DIR}/include", "-x", "c++", str(source), "-x", "none"]
        for directory in libdirs:
            command += [f"-L{directory}", f"-Wl,-rpath,{directory}"]
        command.append("-lafcuda" if gpu else "-lafcpu")
        if gpu:
            command += ["-L/usr/local/cuda/lib64/stubs",
                        "-Wl,-rpath-link,/usr/local/cuda/lib64/stubs", "-lcuda"]
        return [*command, "-o", str(binary)]
    raise ValueError(f"unsupported library {library}")


def prune_cache(keep):
    """Drop the least recently used entries.  An entry is in use while its lock
    is held (exclusive while compiling, shared while running) and is skipped."""
    with open(CACHE / "prune.lock", "w") as prune_lock:
        fcntl.flock(prune_lock, fcntl.LOCK_EX)
        entries = []
        for path in CACHE.iterdir():
            if path.is_dir() and path.name != keep:
                try:
                    entries.append((path.stat().st_mtime, path))
                except FileNotFoundError:
                    pass
        if len(entries) < CACHE_MAX:
            return
        entries.sort()
        for _, entry in entries[: len(entries) - CACHE_MAX + 1]:
            with open(CACHE / f"{entry.name}.lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                shutil.rmtree(entry, ignore_errors=True)


def build(library, code, lock):
    """Return (entry directory, compile record).  Compiles at most once per code.
    On return ``lock`` (the entry's lock file) is held shared, so the entry
    cannot be pruned while the caller runs the binary."""
    digest = hashlib.sha256(f"{library}\0{BACKEND}\0{EXTRA_FLAGS}\0{code}".encode()).hexdigest()[:32]
    entry = CACHE / digest
    record_path = entry / "compile.json"
    lock.append(open(CACHE / f"{digest}.lock", "w"))
    fcntl.flock(lock[0], fcntl.LOCK_SH)
    if record_path.exists():
        os.utime(entry)
        record = json.loads(record_path.read_text())
        record["cached"] = True
        return entry, record
    fcntl.flock(lock[0], fcntl.LOCK_EX)
    try:
        if record_path.exists():  # compiled by another process meanwhile
            record = json.loads(record_path.read_text())
            record["cached"] = True
            return entry, record
        prune_cache(digest)
        entry.mkdir(parents=True, exist_ok=True)
        source, binary = entry / "prog.cu", entry / "prog"
        source.write_text(code)
        command = compile_command(library, source, binary)
        started = time.perf_counter()
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=COMPILE_TIMEOUT)
            stderr = (result.stdout + result.stderr)[-TAIL:]
            if result.returncode == 0 and binary.exists():
                status = "ok"
            elif result.returncode < 0 or ICE.search(stderr):
                status = "compiler_crash"
            else:
                status = "error"
        except subprocess.TimeoutExpired:
            status, stderr = "timeout", f"compilation exceeded {COMPILE_TIMEOUT}s"
        except OSError as error:
            status, stderr = "error", f"cannot run compiler: {error}"
        record = {"status": status, "stderr": stderr, "command": command,
                  "compile_sec": time.perf_counter() - started}
        if status != "timeout":  # a timeout may be load related: retry next time
            record_path.write_text(json.dumps(record))
        record["cached"] = False
        return entry, record
    finally:
        fcntl.flock(lock[0], fcntl.LOCK_SH)


def main():
    started = time.perf_counter()
    source = sys.stdin.read()
    header = HEADER.search(source[:512])
    if header is None:
        return respond("invalid", 300, "not a fuzz3-codegen program", started)
    library = header.group(2)
    code, data = split(source)
    lock = []
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        entry, record = build(library, code, lock)
    except (OSError, ValueError) as error:
        return respond("invalid", 300, f"build setup failed: {error}", started)
    meta = {"compile_sec": record.get("compile_sec", 0.0), "cached": record["cached"],
            "backend": BACKEND}
    if record["status"] == "compiler_crash":
        return respond("compiler_crash", 301, record["stderr"], started, **meta)
    if record["status"] != "ok":
        return respond("invalid", 300, f"compile {record['status']}: {record['stderr']}", started, **meta)

    try:
        result = subprocess.run([str(entry / "prog")], input=data, capture_output=True, text=True,
                                timeout=RUN_TIMEOUT, cwd=entry)
    except subprocess.TimeoutExpired:
        return respond("hang", -1, "TIMEOUT", started, **meta)
    except OSError as error:
        return respond("crash", 127, str(error), started, **meta)

    stderr = result.stderr.strip()[-TAIL:]
    if result.returncode == 0:
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines or not lines[-1].startswith("{"):
            return respond("crash", 1, f"no result line: {stderr}", started, **meta)
        return respond("success", 0, lines[-1].strip(), started, **meta)
    if result.returncode == 2:
        return respond("invalid", 300, stderr, started, **meta)
    return respond("crash", result.returncode, stderr or f"exit {result.returncode}", started, **meta)


if __name__ == "__main__":
    sys.exit(main())
