import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from Fuzz3.codegen import LIBRARIES, library
from Fuzz3.codegen.core import (
    CodegenError,
    Config,
    data_post,
    eval_dim,
    generate,
    infer,
    leaves,
    parse_seed,
    render,
    split_seed,
)
from Fuzz3.codegen.mutate import MUTATIONS, mutate
from Fuzz3.executors import codegen_docker_executor
from Fuzz3.generators import library_codegen_generator

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "library_worker" / "codegen_runner.py"
DATA_ONLY = ("value", "special_value", "subnormal", "domain", "weird_shape", "off_by_one")


def thrust_headers():
    return shutil.which("g++") and Path("/usr/include/thrust/sort.h").exists()


class GenerationTests(unittest.TestCase):
    def test_every_library_generates_valid_programs(self):
        cfg = Config(max_ops=5)
        for name in LIBRARIES:
            lib = library(name)
            rng = random.Random(1)
            for _ in range(60):
                program = generate(lib, rng, cfg)
                infer(program, lib, cfg)
                seed = render(program, lib)
                self.assertEqual(parse_seed(seed), json.loads(json.dumps(program)))
                self.assertTrue(seed.startswith(f"// fuzz3-codegen v1 library={name}"))
                self.assertTrue(leaves(program))

    def test_every_op_can_be_pinned(self):
        cfg = Config()
        for name in LIBRARIES:
            lib = library(name)
            for op in lib.ops:
                program = generate(lib, random.Random(op), cfg, first=op)
                self.assertIn(op, [s["op"] for s in program["stmts"] if s["kind"] == "op"])

    def test_shared_dimensions_unify(self):
        lib = library("cutlass")
        program = generate(lib, random.Random(3), Config(), first="gemm", n_ops=1)
        env = infer(program, lib)
        gemm = next(s for s in program["stmts"] if s["kind"] == "op")
        a, b, c = (env[v].shape for v in gemm["args"][:3])
        self.assertEqual(a[1], b[0])  # k
        self.assertEqual((a[0], b[1]), c)  # m, n

    def test_derived_extents_chain_fprop_into_dgrad(self):
        lib = library("cutlass")
        program = generate(lib, random.Random(4), Config(), first="conv2d_fprop", n_ops=1)
        fprop = next(s for s in program["stmts"] if s["kind"] == "op")
        env = infer(program, lib)
        y = env[fprop["outs"][0]]
        # dy of a dgrad with the same attributes must accept the fprop output.
        dgrad = lib.ops["conv2d_dgrad"]
        dy = dgrad.param_list(fprop["attrs"])[2]
        x = env[fprop["args"][0]]
        bindings = {"N": x.shape[0], "H": x.shape[1], "W": x.shape[2], "C": x.shape[3],
                    "K": env[fprop["args"][1]].shape[0], "R": env[fprop["args"][1]].shape[1],
                    "S": env[fprop["args"][1]].shape[2]}
        from Fuzz3.codegen.core import _bind
        self.assertIsNotNone(_bind(dy, y, {"A": y.dtype}, bindings, {"A": (y.dtype,)}))

    def test_dimension_hints_survive_shape_mutation(self):
        lib = library("cutlass")
        rng = random.Random(9)
        seed = render(generate(lib, rng, Config(), first="conv2d_wgrad", n_ops=1), lib)
        for _ in range(10):
            seed = mutate(seed, "weird_shape", rng) or seed
        program = parse_seed(seed)
        hinted = program.get("dim_hint", {})
        self.assertTrue(hinted)
        self.assertLessEqual(max(program["dims"][d] for d in hinted), 1025)

    def test_infer_rejects_broken_shapes(self):
        lib = library("cutlass")
        program = generate(lib, random.Random(3), Config(), first="gemm", n_ops=1)
        gemm = next(s for s in program["stmts"] if s["kind"] == "op")
        b = next(s for s in program["stmts"] if s.get("out") == gemm["args"][1])
        b["shape"] = [b["shape"][0] + "+1", b["shape"][1]]
        with self.assertRaises(CodegenError):
            infer(program, lib)

    def test_infer_rejects_missing_property(self):
        lib = library("thrust")
        program = generate(lib, random.Random(5), Config(), first="merge", n_ops=1)
        merge = next(s for s in program["stmts"] if s["kind"] == "op")
        source = next(s for s in program["stmts"] if s.get("out") == merge["args"][0])
        source["domain"] = "any"  # no longer sorted
        with self.assertRaises(CodegenError):
            infer(program, lib)

    def test_domains_are_enforced_by_the_data_block(self):
        self.assertEqual(data_post("index:(d0+d1)", "i32", {"d0": 3, "d1": 4}), ("mod", 7))
        self.assertEqual(data_post("perm:d0", "i32", {"d0": 3})[0], "perm")
        self.assertEqual(data_post("sorted_less", "f32", {})[0], "nonan,clamp,sort")
        self.assertEqual(data_post("any", "f32", {})[0], "-")

    def test_dimension_expressions(self):
        self.assertEqual(eval_dim("(d0+d1-1)*d2", {"d0": 4, "d1": 3, "d2": 2}), 12)
        self.assertIsNone(eval_dim("?", {}))
        with self.assertRaises(CodegenError):
            eval_dim("__import__('os')", {})

    def test_generator_writes_seeds_for_every_op(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"FUZZ3_LIBRARY": "arrayfire", "FUZZ3_CODEGEN_OPS": "matmul,fft"}
        ):
            total = library_codegen_generator(4, Path(directory))
            names = sorted(p.name for p in Path(directory).iterdir())
        self.assertEqual(total, 4)
        self.assertEqual(sum("_matmul_" in n for n in names), 2)
        self.assertEqual(sum("_fft_" in n for n in names), 2)


class MutationTests(unittest.TestCase):
    def test_mutants_stay_valid(self):
        cfg = Config(max_ops=4)
        for name in LIBRARIES:
            lib = library(name)
            rng = random.Random(7)
            for _ in range(8):
                seed = render(generate(lib, rng, cfg), lib)
                for kind in MUTATIONS:
                    mutant = mutate(seed, kind, rng, cfg)
                    if mutant is None:
                        continue
                    self.assertNotEqual(mutant, seed)
                    infer(parse_seed(mutant), lib, cfg)

    def test_value_and_shape_mutants_reuse_the_binary(self):
        cfg = Config()
        lib = library("thrust")
        rng = random.Random(11)
        seed = render(generate(lib, rng, cfg, first="sort"), lib)
        for kind in DATA_ONLY:
            mutant = mutate(seed, kind, rng, cfg)
            if mutant is not None:
                self.assertEqual(split_seed(mutant)[0], split_seed(seed)[0], kind)

    def test_non_codegen_seed_is_ignored(self):
        self.assertIsNone(mutate('{"function":"sort"}', "value"))


class ExecutorTests(unittest.TestCase):
    @mock.patch("Fuzz3.executors._codegen_runner_installed", new_callable=set)
    @mock.patch("Fuzz3.executors.subprocess.run")
    def test_docker_executor_installs_runner_and_streams_source(self, run, _installed):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, '{"return_code":0,"output":"{}"}\n', ""),
        ]
        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "seed.cu"
            seed.write_text("// fuzz3-codegen v1 library=thrust\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"DOCKER_CONTAINER": "gpu-worker"}):
                result = codegen_docker_executor("", seed, 5)
        self.assertEqual(result[1:3], (0, "{}"))
        self.assertEqual(run.call_args_list[0].args[0][:2], ["docker", "cp"])
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[:3], ["docker", "exec", "-i"])
        self.assertIn("gpu-worker", command)
        self.assertEqual(command[-1], "/fuzz_workspace/codegen_runner.py")


@unittest.skipUnless(thrust_headers(), "needs g++ and Thrust headers")
class RunnerTests(unittest.TestCase):
    def run_seed(self, text, cache):
        env = dict(os.environ, FUZZ3_CODEGEN_BACKEND="cpu", FUZZ3_CODEGEN_CACHE=cache)
        result = subprocess.run([sys.executable, str(RUNNER)], input=text, capture_output=True,
                                text=True, env=env, timeout=600)
        return json.loads(result.stdout)

    def test_compiles_once_and_runs_thrust_cpu(self):
        lib = library("thrust")
        rng = random.Random(2)
        seed = render(generate(lib, rng, Config(), first="sort", n_ops=2), lib)
        with tempfile.TemporaryDirectory() as cache:
            first = self.run_seed(seed, cache)
            self.assertEqual(first["status"], "success", first)
            self.assertFalse(first["cached"])
            values = json.loads(first["output"])
            self.assertEqual(values["shape"], [len(values["data"])])
            second = self.run_seed(mutate(seed, "weird_shape", rng), cache)
            self.assertEqual(second["status"], "success", second)
            self.assertTrue(second["cached"])

    def test_compile_error_is_invalid(self):
        bad = "// fuzz3-codegen v1 library=thrust\nint main() { return undefined; }\n"
        with tempfile.TemporaryDirectory() as cache:
            response = self.run_seed(bad, cache)
        self.assertEqual((response["status"], response["return_code"]), ("invalid", 300))


if __name__ == "__main__":
    unittest.main()
