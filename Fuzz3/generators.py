#WBL 15 Jun 2026 add olc_decoder_generator_corner

import json
import os
from pathlib import Path
import random
import subprocess
import sys

from Fuzz3.library_grammar import (
    DEFAULT_FUNCTION,
    GRAMMARS,
    generate_program,
    max_chain_depth,
    operations,
)


################################ Target: OLC #################################
# Source code from https://github.com/google/open-location-code.
# See the readme of Fuzz3 regarding how to install it
##############################################################################

def olc_encoder_generator_legal(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)

    total = 0
    for i in range(seedsno):
        lat = random.randint(-90, 90)
        long = random.randint(-180, 180)

        seed_path = outputfolder / f"fuzz3_olce_legal_{i}.seed"
        seed_path.write_text(f"{lat},{long}")

        total += 1

    return total


def olc_encoder_generator_illegal(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)
    
    total = 0
    for i in range(seedsno):
        lat = random.randint(-1024, 1024)
        long = random.randint(-1024, 1024)

        seed_path = outputfolder / f"fuzz3_olce_illegal_{i}.seed"
        seed_path.write_text(f"{lat},{long}")

        total += 1

    return total

def _helper_gen_olc_code_semi_legal() -> str:
    alphabet = "123456789CFGHJMPQRVWX"
    
    total_length = random.randint(3, 18)  # must be at least 3 to allow split
    split_index = total_length // 2       # position of '+'
    
    left = "".join(random.choice(alphabet) for _ in range(split_index))
    right = "".join(random.choice(alphabet) for _ in range(total_length - split_index))
    
    return f"{left}+{right}"

def olc_decoder_generator_semi_legal(seedsno: int, outputfolder: Path) -> tuple[int, int]:
    outputfolder.mkdir(parents=True, exist_ok=True)

    total = 0
    for i in range(seedsno):
        ret = _helper_gen_olc_code_semi_legal() 
        seed_path = outputfolder / f"fuzz3_olcd_sm_{i}.seed"
        seed_path.write_text(f"{ret}")
        total += 1

    return total
    
def _helper_gen_olc_code() -> str:
    alphabet = "123456789CFGHJMPQRVWX+-?"
    length = random.randint(2, 25)

    # 9C5V2RP7+JVXH835 examplple
    return "".join(random.choice(alphabet) for _ in range(length))

def olc_decoder_generator_illegal(seedsno: int, outputfolder: Path) -> tuple[int, int]:
    outputfolder.mkdir(parents=True, exist_ok=True)

    total = 0
    for i in range(seedsno):
        ret = _helper_gen_olc_code() 
        seed_path = outputfolder / f"fuzz3_olcd_illegal_{i}.seed"
        seed_path.write_text(f"{ret}")
        total += 1

    return total


def olc_decoder_generator_legal(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)

    total = 0
    for i in range(seedsno):
        lat = random.randint(-90, 90)
        long = random.randint(-180, 180)

        # Then encode it, and we get legal decoder seeds!
        code = (
            "from openlocationcode import openlocationcode as olc;"
            f"print(olc.encode({lat},{long}))"
        )

        try:
            r = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=50,
            )
            if r.returncode == 0:
                seed_path = outputfolder / f"fuzz3_olcd_legal_{i}.seed"
                seed_path.write_text(f"{r.stdout}")
                total += 1
            else:
                print(f"(Fuzz3:INFO) Failed to generate 1 seed {lat},{long} mapped to invalid seed. Skip.")
        except subprocess.TimeoutExpired as e:
            print(f"(Fuzz3:INFO) Failed to generate 1 seed {lat},{long} timed out. Skip.")

    return total

def olc_decoder_generator_corner(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)

    OLC_ALPHABET = "23456789CFGHJMPQRVWX"
    total = 0
    for lat in range(12):                    #southpole to northpole plus errors
        for long in range(len(OLC_ALPHABET)):#round equator plus errors
            seed_path = outputfolder / f"fuzz3_olcd_corner_{lat}_{long}.seed"
            text = OLC_ALPHABET[lat]+OLC_ALPHABET[long]+"222222+22"
            seed_path.write_text(f"{text}")
            total += 1

    return total


################################# Target: H3 #################################
# Source code from https://github.com/uber/h3.
# See the readme of Fuzz3 regarding how to install it
##############################################################################

def _helper_gen_h3_encode_seed() -> str:
    lat = random.uniform(-90, 90)
    lng = random.uniform(-180, 180)
    res = 10
    return f"{lat},{lng},{res}"

def _helper_gen_h3_index() -> str:
    value = random.getrandbits(64)
    return f"{value:016x}"

def h3_encoder_generator(seedsno: int, outputfolder: Path) -> tuple[int, int]:
    outputfolder.mkdir(parents=True, exist_ok=True)

    total = 0
    for i in range(seedsno):
        ret = _helper_gen_h3_encode_seed() 
        seed_path = outputfolder / f"fuzz3_h3e_{i}.seed"
        seed_path.write_text(f"{ret}")
        total += 1

    return total
    
def h3_decoder_generator(seedsno: int, outputfolder: Path) -> tuple[int, int]:
    outputfolder.mkdir(parents=True, exist_ok=True)

    total = 0
    for i in range(seedsno):
        ret = _helper_gen_h3_index() 
        seed_path = outputfolder / f"fuzz3_h3d_{i}.seed"
        seed_path.write_text(f"{ret}")
        total += 1

    return total
LIBRARY_FUNCTIONS = {library: tuple(grammar) for library, grammar in GRAMMARS.items()}



def _selected_functions(library):
    selected = os.environ.get("FUZZ3_FUNCTION", DEFAULT_FUNCTION[library]).strip()
    functions = LIBRARY_FUNCTIONS[library] if selected == "all" else tuple(
        item.strip() for item in selected.split(",") if item.strip()
    )
    unknown = set(functions) - set(LIBRARY_FUNCTIONS[library])
    if not functions or unknown:
        raise ValueError(f"unsupported {library} functions: {sorted(unknown)}")
    return functions


def _generate_requests(seedsno, outputfolder, library, functions, max_depth=None):
    outputfolder.mkdir(parents=True, exist_ok=True)
    depth = max_chain_depth(max_depth)
    for index in range(max(0, seedsno)):
        first = functions[index % len(functions)]
        request = generate_program(library, functions, depth, sequence=[first])
        label = operations(request)[0]["function"]
        path = outputfolder / f"fuzz3_{library}_{label}_{index}.json"
        path.write_text(
            json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False),
            encoding="utf-8",
        )
    return max(0, seedsno)


def library_worker_generator(seedsno: int, outputfolder: Path) -> int:
    library = os.environ.get("FUZZ3_LIBRARY", "thrust").strip().lower()
    if library not in LIBRARY_FUNCTIONS:
        raise ValueError(f"unsupported library: {library}")
    return _generate_requests(seedsno, outputfolder, library, _selected_functions(library))


def sort_generator_legal(seedsno: int, outputfolder: Path) -> int:
    return _generate_requests(seedsno, outputfolder, "thrust", ("sort",), max_depth=1)






#########################################################################################################################################################
## This code was written with the aid of ChatGPT: the main goal is to create diversified seeds out of thin air; this is not part of the fuzzing loop!!! #
#########################################################################################################################################################

# thrust sort: another generator to avoid the error of entropy gap being too low.
def sort_generator_diverse(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)

    patterns = (
        lambda n: [0.0] * n,
        lambda n: list(range(n)),
        lambda n: list(range(n, 0, -1)),
        lambda n: [float(i % 4) for i in range(n)],
        lambda n: [(-1.0) ** i for i in range(n)],
    )

    sizes = (1, 2, 8, 16, 32, 64, 128, 256)

    for index in range(max(0, seedsno)):
        size = sizes[index % len(sizes)]
        pattern = patterns[(index // len(sizes)) % len(patterns)]

        values = pattern(size)

        request = {
            "schema_version": 1,
            "library": "thrust",
            "function": "sort",
            "inputs": {
                "values": {
                    "type": "vector",
                    "dtype": "f32",
                    "shape": [size],
                    "data": values,
                }
            },
        }

        path = outputfolder / f"fuzz3_thrust_sort_diverse_{index}.json"
        path.write_text(
            json.dumps(
                request,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            encoding="utf-8",
        )

    return max(0, seedsno)

# The first profile keeps the grammar's original random values.
_VECTOR_PROFILES = {
    "sort": ("random", "ascending", "descending", "duplicates", "alternating", "zero"),
    "reduce_sum": ("random", "positive", "alternating", "cancellation", "mixed", "zero"),
    "fft": ("random", "impulse", "constant", "periodic", "alternating", "zero"),
    "convolve1": ("random", "impulse", "constant", "periodic", "alternating", "zero"),
}
_MATRIX_PROFILES = ("random", "diagonal", "sparse", "repeated", "checkerboard", "zero")

def _vector_values(profile, size):
    if profile == "ascending":
        return list(range(size))
    if profile == "descending":
        return list(range(size, 0, -1))
    if profile == "duplicates":
        return [i % 4 for i in range(size)]
    if profile == "positive":
        return [1 + i % 7 for i in range(size)]
    if profile == "alternating":
        return [1 - 2 * (i % 2) for i in range(size)]
    if profile == "cancellation":
        return [32, -32] * (size // 2) + [0] * (size % 2)
    if profile == "mixed":
        return [1024 if i % 4 == 0 else 0.125 for i in range(size)]
    if profile == "impulse":
        return [1] + [0] * (size - 1)
    if profile == "constant":
        return [2] * size
    if profile == "periodic":
        return [(0, 1, 0, -1)[i % 4] for i in range(size)]
    if profile == "zero":
        return [0] * size
    raise ValueError(f"Unknown vector profile: {profile}")

def _matrix_values(profile, rows, columns, dense):
    if profile == "random":
        return dense
    if profile == "diagonal":
        return [int(row == col) for row in range(rows) for col in range(columns)]
    if profile == "sparse":
        return [
            dense[row * columns + col] if col == (2 * row + 1) % columns else 0
            for row in range(rows)
            for col in range(columns)
        ]
    if profile == "repeated":
        return [dense[row * columns] for row in range(rows) for _ in range(columns)]
    if profile == "checkerboard":
        return [
            1 - 2 * ((row + col) % 2)
            for row in range(rows)
            for col in range(columns)
        ]
    if profile == "zero":
        return [0] * (rows * columns)
    raise ValueError(f"Unknown matrix profile: {profile}")

def arrayfire_generator_diverse(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)
    functions = _selected_functions("arrayfire")

    vector_sizes = (1, 2, 7, 8, 15, 16, 31, 33)
    matrix_sizes = ((1, 1, 1), (1, 3, 5), (3, 1, 7), (5, 7, 1), (8, 8, 8))
    convolution_sizes = ((1, 1), (1, 7), (7, 1), (8, 3), (31, 5))

    for index in range(max(0, seedsno)):
        function = functions[index % len(functions)]
        case = index // len(functions)

        if function == "convolve1":
            signal_size, kernel_size = convolution_sizes[case % len(convolution_sizes)]
            profiles = _VECTOR_PROFILES[function][1:]
            profile_index = case // len(convolution_sizes)
            vectors = {
                "signal": (signal_size, profiles[profile_index % len(profiles)]),
                "kernel": (kernel_size, profiles[(profile_index + 1) % len(profiles)]),
            }
        elif function in _VECTOR_PROFILES:
            size = vector_sizes[case % len(vector_sizes)]
            profiles = _VECTOR_PROFILES[function][1:]
            profile = profiles[(case // len(vector_sizes)) % len(profiles)]
            vectors = {"values": (size, profile)}
        else:
            vectors = {}

        inputs = {
            name: {
                "type": "vector",
                "dtype": "f32",
                "shape": [size],
                "data": _vector_values(profile, size),
            }
            for name, (size, profile) in vectors.items()
        }

        if function in ("matmul", "transpose"):
            m, k, n = matrix_sizes[case % len(matrix_sizes)]
            shapes = {"a": (m, k), "b": (k, n)} if function == "matmul" else {
                "matrix": (m, k)
            }
            profile_index = case // len(matrix_sizes)
            for offset, (name, (rows, columns)) in enumerate(shapes.items()):
                profile = _MATRIX_PROFILES[(profile_index + offset) % len(_MATRIX_PROFILES)]
                dense = [random.randint(-8, 8) for _ in range(rows * columns)]
                inputs[name] = {
                    "type": "matrix",
                    "dtype": "f32",
                    "shape": [rows, columns],
                    "data": _matrix_values(profile, rows, columns, dense),
                }

        request = {
            "schema_version": 1,
            "library": "arrayfire",
            "function": function,
            "inputs": inputs,
        }
        path = outputfolder / f"fuzz3_arrayfire_{function}_diverse_{index}.json"
        path.write_text(
            json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False),
            encoding="utf-8",
        )

    return max(0, seedsno)

_CUTLASS_DIMS = (
    (1, 1, 1),
    (1, 2, 3),
    (2, 1, 3),
    (2, 2, 2),
    (3, 5, 7),
    (7, 5, 3),
    (8, 8, 8),
    (15, 16, 17),
    (16, 16, 16),
    (16, 31, 8),
    (31, 16, 33),
    (32, 32, 32),
    (63, 64, 65),
    (64, 64, 64),
)

_CUTLASS_MATRIX_PROFILES = (
    "zeros",
    "ones",
    "constant",
    "alternating",
    "identity_like",
    "ramp",
    "small_random",
)

_CUTLASS_FUNCTIONS = (
    "gemm",
    "gemm_accumulate",
    "batched_gemm",
    "gemm_chain",
)

def _matrix_data(rows, cols, profile, index):
    n = rows * cols

    if profile == "zeros":
        return [0.0] * n

    if profile == "ones":
        return [1.0] * n

    if profile == "constant":
        value = float((index % 7) - 3)
        return [value] * n

    if profile == "alternating":
        return [1.0 if i % 2 == 0 else -1.0 for i in range(n)]

    if profile == "ramp":
        return [float((i % 17) - 8) for i in range(n)]

    if profile == "identity_like":
        return [
            1.0 if (i // cols) == (i % cols) else 0.0
            for i in range(n)
        ]

    # deterministic pseudo-random-ish profile
    return [
        float(((i * 17 + index * 13) % 21) - 10)
        for i in range(n)
    ]

def _cutlass_gemm_request(m, n, k, profile_a, profile_b, index):
    return {
        "schema_version": 1,
        "library": "cutlass",
        "function": "gemm",
        "inputs": {
            "a": {
                "type": "matrix",
                "dtype": "f32",
                "shape": [m, k],
                "data": _matrix_data(m, k, profile_a, index),
            },
            "b": {
                "type": "matrix",
                "dtype": "f32",
                "shape": [k, n],
                "data": _matrix_data(k, n, profile_b, index + 1),
            },
        },
    }

def cutlass_generator_diverse(seedsno: int, outputfolder: Path) -> int:
    outputfolder.mkdir(parents=True, exist_ok=True)

    profiles = _CUTLASS_MATRIX_PROFILES

    for index in range(max(0, seedsno)):
        function = _CUTLASS_FUNCTIONS[index % len(_CUTLASS_FUNCTIONS)]

        m, n, k = _CUTLASS_DIMS[index % len(_CUTLASS_DIMS)]

        profile_a = profiles[index % len(profiles)]
        profile_b = profiles[(index // len(profiles) + 1) % len(profiles)]

        if function == "gemm":
            request = _cutlass_gemm_request(
                m, n, k,
                profile_a,
                profile_b,
                index,
            )

        elif function == "gemm_accumulate":
            request = _cutlass_gemm_accumulate_request(
                m, n, k,
                profile_a,
                profile_b,
                index,
            )

        elif function == "batched_gemm":
            request = _cutlass_batched_gemm_request(
                m, n, k,
                profile_a,
                profile_b,
                index,
            )

        elif function == "gemm_chain":
            request = _cutlass_gemm_chain_request(
                m, n, k,
                profile_a,
                profile_b,
                index,
            )

        path = outputfolder / f"fuzz3_cutlass_{function}_diverse_{index}.json"

        path.write_text(
            json.dumps(
                request,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            encoding="utf-8",
        )

    return max(0, seedsno)


# End of ChatGPT code for diversification of input seeds before start of fuzzing. #
