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


######################## Target: GPU libraries (codegen) ########################
# Grammar-based generation of raw C++/CUDA programs; see Fuzz3/codegen/README.md
#   FUZZ3_LIBRARY=thrust|arrayfire|cutlass, FUZZ3_CODEGEN_OPS=all|op1,op2,...
################################################################################

def library_codegen_generator(seedsno: int, outputfolder: Path) -> int:
    """Write `seedsno` generated programs; the first call cycles over every op."""
    from Fuzz3.codegen import library as codegen_library
    from Fuzz3.codegen.core import Config, enabled_ops, generate, render

    outputfolder.mkdir(parents=True, exist_ok=True)
    lib = codegen_library(os.environ.get("FUZZ3_LIBRARY", "thrust"))
    cfg = Config.from_env()
    names = enabled_ops(lib, cfg)
    total = 0
    for index in range(max(0, seedsno)):
        first = names[index % len(names)]
        try:
            program = generate(lib, random, cfg, first=first)
        except ValueError as error:
            print(f"(Fuzz3:INFO) codegen could not start with {first}: {error}. Skip.")
            continue
        path = outputfolder / f"fuzz3_codegen_{lib.name}_{first}_{index}.cu"
        path.write_text(render(program, lib), encoding="utf-8")
        total += 1
    return total
