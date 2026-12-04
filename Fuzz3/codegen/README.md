# Fuzz3 codegen: grammar-based C++/CUDA program generation

`library_worker` drives fixed native drivers with JSON requests. `Fuzz3/codegen`
generates *source programs* that call Thrust, ArrayFire or CUTLASS directly. The
worker container compiles and runs them. The design mixes two ideas:

* **Typed API descriptions, as in syzkaller.** Each library call is an `Op`. It
  declares its parameters with symbolic shapes (`[m,k] x [k,n] -> [m,n]`,
  `n+k-1`), dtype variables, the value properties it needs (`ordered` = no NaN,
  `bounded`, `sorted_less`, `index:n`, `perm:n`), its attribute holes, extra
  constraints, a work budget and the C++ it emits.
* **Hole filling, as in JAttack.** A program is a typed dataflow IR. The
  generator fills each hole at random from the space the hole allows: which
  call comes next, whether to reuse an existing variable or create a fresh
  input, every dimension, every attribute, and a value recipe per input.
  `infer()` checks every constraint again after each step and after every
  mutation.

```
generate ──> IR (json) ──render──> seed.cu ──runner──> compile (cached) ──> run ──> JSON values
               ^                                                                  │
               └──── mutate (re-type-checked) <──── entropy / statistical oracles ┘
```

## Seed format

A seed is one standalone source file:

```
// fuzz3-codegen v1 library=cutlass calls=gemm,batched_gemm
/*FUZZ3-IR
{...the program IR...}
FUZZ3-IR*/
<shared prelude> <library prelude>
static void fz_program(fz::Out& fz_out) {
    fz::Tensor<float> v0 = fz::tensor(fz::gen<float>("v0", fz::dim("d0") * fz::dim("d1")), 1, fz::dim("d0"), fz::dim("d1"));
    ...
    auto v5 = fz::gemm<cutlass::half_t, cutlass::layout::ColumnMajor, ..., 64, 64, 8, 32, 64, 8, 1, 4, true>(v0, v1, v2, v3, v4, 7);
    fz::out_tensor(fz_out, "f32", v5, 2);
}
int main() { ... }
/*FUZZ3-DATA
DIM d0 33
BUF v0 subnormal 1234 0.0 0.0 0 nonan,clamp 1048576.0 1 31 -0 0
FUZZ3-DATA*/
```

The program reads the `FUZZ3-DATA` block on stdin. It holds the dimensions and
one value recipe per input: pattern, PRNG seed, parameters and special-value
overrides. The program expands the recipes on the host with a fixed PRNG, so the
CPU and GPU builds see identical inputs. The domain constraint is enforced in
C++ after expansion (`nonan`, `clamp`, `sort`, `mod n`, `perm`), so a value
mutation can never break a type constraint. The runner hashes the code
*without* the IR and data blocks: **value and shape mutants reuse the compiled
binary**, and only structural mutants (call or attribute changes) recompile.
Set `FUZZ3_CODEGEN_INLINE_SHAPES=1` to emit extents as literals instead.

To compile a seed by hand, cut it in two:

```sh
python3 -c "import sys; from Fuzz3.codegen.core import split_seed; c, d = split_seed(open(sys.argv[1]).read()); open('prog.cu','w').write(c); open('data.txt','w').write(d)" seed.cu
g++ -std=c++17 -O2 -DFUZZ3_CPU -DTHRUST_DEVICE_SYSTEM=THRUST_DEVICE_SYSTEM_CPP -x c++ prog.cu -o prog && ./prog < data.txt
```

The program prints `{"type":"vector","dtype":"mixed","shape":[N],"data":[...]}`:
the values of every leaf variable, concatenated, with NaN and infinity written
as `NaN`/`Infinity`. The plain statistical oracles read this format.
`FUZZ3_CODEGEN_PARTS=1` adds each leaf's dtype and shape. Exit code 2 means a
precondition was rejected (for example CUTLASS `can_implement`), and the runner
reports it as invalid (300). Exit code 3 means the library threw an exception.

## Grammars

115 calls in total. Each one has its own holes (attributes, dtypes, shapes,
values), and all signatures were checked against the headers of the versions
the worker images use: Thrust 1.15 (CPU image) and 2.x (CUDA 12.4),
ArrayFire 3.9, and CUTLASS 3.5.1.

**Thrust (38).** `sort`, `sort_by_key`, `reduce`, `inclusive_scan`,
`exclusive_scan`, `transform`, `transform2`, `scale`, `inner_product`,
`transform_reduce`, `transform_scan` (inclusive/exclusive),
`adjacent_difference`, `reverse`, `gather`, `gather_if`, `scatter`,
`scatter_if`, `unique`, `unique_by_key`, `reduce_by_key`, `scan_by_key`
(inclusive/exclusive), `merge`, `merge_by_key`, `set_operation`
(union/intersection/difference/symmetric difference), `search`
(lower_bound/upper_bound/binary_search, vectorised), `partition_copy`,
`stable_partition`, `remove_if`, `replace_if`, `copy_if`, `copy_if_stencil`,
`extremum`, `minmax_element`, `count`, `predicate_query`
(count_if/find_if/all_of/any_of/none_of/is_partitioned), `order_query`
(is_sorted/is_sorted_until), `compare_ranges` (mismatch/equal), `sequence`.
Holes that switch implementation paths: radix sort (`less`/`greater`) or merge
sort (functors), stable or unstable, `device`, `par.on(stream)` or
`par_nosync`, operators, init values, predicates (including a NaN test), and 8
dtypes.

**ArrayFire (69).**
* Elementwise: 28 unary functions, 11 binary operators, `compare`,
  `classify` (isNaN/isInf/iszero), `clamp`, `select`, `cast`, `make_complex`.
* Reductions per dimension: sum, product, min, max, mean, count, NaN-substituting
  sum/product, median, var (sample/population), stdev, allTrue, anyTrue. Also
  over everything: `arg_extremum`, `topk` (4 orders, k up to 256), `scan`,
  `accum`.
* Segmented and sets: sum/product/min/max by key (with NaN value),
  `scan_by_key`, `sort` (with indices), `sort_by_key`, `set_unique`, `set_op`.
* Data movement: `moddims`, `flat`, `tile`, `join`, `pad` (4 border types),
  `reorder`, `flip`, `shift`, `diff1`, `triangle`, `diag`, `where`, `lookup`,
  `transpose`, `range`, `identity`.
* Signal: `fft`/`fft2` with padding, `ifft`, `fft_r2c`/`fft_c2r` (half
  spectrum, odd/even), `convolve1`/`convolve2` (mode, and spatial vs FFT
  domain), separable convolution, `fir`, `iir`, `approx1`/`approx2` (6
  interpolation methods each, off-grid values).
* Image: `resize`, `rotate`, `medfilt2`/`minfilt`/`maxfilt`, `dilate`/`erode`,
  `histogram`, `sat`, `bilateral`, `sobel`/`grad`, `unwrap`.
* Linear algebra: `matmul` (real and complex, transposes), `dot`, `inverse`,
  `solve`, `lu`, `qr`, `cholesky`, `svd`, `pinverse`, `det`, `norm` (6 kinds),
  `rank`, `corrcoef`.

**CUTLASS (8).** All SIMT, since the P100 is sm_60 and has no tensor cores.
* `gemm` (serial split-K, swizzle), `batched_gemm`, `gemm_splitk_parallel`,
  `gemm_universal` (identity swizzles, **stream-K**, split factors), `gemv`
  (row/column-major, threads per block and threads per row).
* `conv2d_fprop`, `conv2d_dgrad`, `conv2d_wgrad`: implicit GEMM with NHWC
  tensors; padding, stride, dilation, convolution vs cross-correlation,
  analytic vs optimized iterators, strided vs unity stride support.
* Shared holes: element types (f32, f64, f16 with f32 accumulation), layouts,
  the six SM50 SIMT tiles, and the epilogue. alpha and beta are data, so value
  mutations reach `beta == 0`. On the CPU every one of these runs through
  CUTLASS's host references (`reference::host::Gemm`, `Conv2dFprop/Dgrad/Wgrad`).

**Not covered on purpose.** CUTLASS rank-k, rank-2k, TRMM and SYMM (tensor-core
kernels only, unusable on sm_60); `thrust::shuffle` (its output depends on the
backend); direct CUB device APIs (no CPU twin for differential testing).

**Preconditions learned the hard way.** Rejected inputs show up as
exceptions (exit 3) and would flood the crash folder, so the grammar encodes
every ArrayFire 3.9 precondition we hit:
* trailing unit extents are dropped, so `fft2`, `sobel`, `sat`, `bilateral`,
  the filters and `diag` extraction need `ndims() >= 2`;
* by-key ops need at least two keys;
* `medfilt2`, `minfilt` and `maxfilt` only take square windows, and
  `minfilt`/`maxfilt` only zero padding and windows larger than 1;
* `dilate`/`erode` masks must be 2-D;
* integer `rem`/`mod` are float-only in the grammar, because x % 0 is
  undefined behaviour.

Shape-heavy calls declare *derived* extents. For example the `dy` of dgrad and
wgrad is `[N, (H+2p-d(R-1)-1)//s+1, …, K]`, so an fprop output can feed a dgrad
with the same attributes. *Dimension hints* give convolution dimensions their
own extent menu (filters 1–7, channels around 32, images around tile edges),
which the shape mutators keep.

## Findings

While the grammars were being validated against ArrayFire 3.9.0 (CPU backend),
the generated programs found:

1. **`af::approx1` / `af::approx2` segfault when an interpolation position is
   NaN.** This happens for every interpolating method (linear, cubic, cosine,
   spline, bilinear, bicubic); nearest and lower are fine, and ±inf/huge
   positions are handled correctly through the off-grid path. Found from a
   subnormal position buffer with one planted NaN. Repro:
   `findings/arrayfire_approx_nan_segfault.cpp`. Check upstream before reporting.
2. **`af::svd` never returns when the matrix contains one `+inf`** (every size
   from 4×4 to 127×127; NaN or huge finite values return). ArrayFire passes
   the matrix to LAPACK's SVD unchecked, so the loop may be in LAPACK/OpenBLAS
   rather than ArrayFire. Repro: `findings/arrayfire_svd_inf_hang.cpp`.

Both stay reachable on purpose: the fuzzer will rediscover them, so expect
signal-11 crashes from `approx*` and hangs from `svd`. Once they are reported,
set `FUZZ3_CODEGEN_OPS` to a list of calls that leaves them out.

Value domains are part of each type. `sort`, `merge` and `set_intersection`
need `ordered` (no NaN) or `sorted` inputs, because NaN breaks strict weak
ordering and the result would be unspecified, which is not a bug. `gather` and
`lookup` maps are `index:n` and `scatter` maps are `perm:n`. Every op propagates
these properties to its outputs. For example an arithmetic op on `bounded`
inputs gives an `ordered` output, `sort` adds `sorted_less`, and `log` or
`sqrt` drop every guarantee. Runtime-sized outputs (`unique`, `where`,
`reduce_by_key`) get the extent `?`, and only calls that use that dimension
once can consume them.

## Values and shapes

* Dimensions are drawn from: small (1–16), powers of two, 2^k±1, primes up to
  1031 (including the ones next to powers of two), warp and block boundaries
  (31/32/33 … 1023/1024/1025), 1 and 0 (where the op allows it). Element and
  work budgets: `FUZZ3_CODEGEN_MAX_ELEMS`, `FUZZ3_CODEGEN_MAX_FLOPS`.
* Patterns: uniform, normal, constant, iota, alternating, few_unique, huge
  (close to the type's max), subnormal, powers of two, cancellation triples,
  mixed (uniform with specials sprinkled in), and raw bits (NaN payloads,
  where the domain allows it). Integers also get extremes, `index` and
  `perm`.
* Specials: ±0, ±denorm_min, ±largest subnormal, ±min normal, max, lowest,
  eps, 1±eps, ±inf and NaN (domain permitting; `FUZZ3_CODEGEN_SPECIALS=0`
  disables NaN and inf). Integer types get min, max, min+1, max-1, 0 and ±1.
  Each value is computed in the element's own format (f16, f32 or f64).
* About 25 % of the initial seeds are *degenerate* (constant 0/1 data, extents
  1–3, `FUZZ3_CODEGEN_DEGENERATE`), so some different programs produce equal
  results. blackbox refuses to start when output entropy is as high as input
  entropy.

## Mutators (`Fuzz3/mutators.py`)

| Mutator | Change | Recompiles |
| --- | --- | --- |
| `codegen_value_mutator` | re-seeds, re-patterns or re-scales one input | no |
| `codegen_special_value_mutator` | plants specials at warp/block boundary indices, the last index and the middle | no |
| `codegen_subnormal_mutator` | fills a buffer with subnormals, or sprinkles them in | no |
| `codegen_domain_mutator` | loosens or tightens an input domain (rejected if a consumer needs more) | no |
| `codegen_weird_shape_mutator` | re-samples dimensions with weird extents; shared dimensions move together | no |
| `codegen_off_by_one_mutator` | moves one dimension by ±1 | no |
| `codegen_attr_mutator` | flips one hole (comparator, policy, layout, tile, conv domain, …) | yes |
| `codegen_insert_op_mutator` / `codegen_delete_op_mutator` | inserts a call that uses existing variables / deletes a call and its dependents | yes |
| `codegen_dtype_mutator` | re-types inputs (f32→f64, i32→u8, …) | yes |
| `codegen_regenerate_mutator` | keeps a prefix and regenerates the rest | yes |
| `library_codegen_mutator` | tries all of the above in random order | – |

## Running

```sh
# in a worker container (the GPU containers need nvcc: the cuda *devel* image)
./SUT/fuzz-library-codegen.sh /tmp/cg-seeds /tmp/cg-out /tmp/cg-crashes 1000 thrust-gpu thrust all
./SUT/fuzz-library-codegen.sh /tmp/cg-seeds /tmp/cg-out /tmp/cg-crashes 1000 cutlass-gpu cutlass all
FUZZ3_CODEGEN_OPS=matmul,convolve,fft ./SUT/fuzz-library-codegen.sh ... arrayfire-cpu arrayfire

# without Docker: compile and run with the local toolchain
FUZZ3_CODEGEN_BACKEND=cpu ./SUT/fuzz-library-codegen.sh /tmp/s /tmp/o /tmp/c 200 local thrust
CUTLASS_DIR=~/cutlass ./SUT/fuzz-library-codegen.sh /tmp/s /tmp/o /tmp/c 200 local cutlass
```

`codegen_docker_executor` copies `library_worker/codegen_runner.py` into the
container on first use, so containers built before the runner existed work too.
The compile cache lives in the container under `/tmp/fuzz3-codegen-cache`
(`FUZZ3_CODEGEN_CACHE_MAX` entries). CUTLASS GEMMs take 10–20 s to compile and
Thrust programs 3–20 s. Mutants that change only values or shapes run straight
from the cache.

**Differential replay.** The same seed builds for both CPU and GPU, and on the
CPU, CUTLASS runs `cutlass::reference::host::Gemm`. Seeds from a GPU campaign
can therefore be replayed against the CPU container:

```sh
python3 blackbox.py -r 1 -i /tmp/cg-seeds -o /tmp/cg-out -c /tmp/cg-crashes \
  --distribution-size 0 \
  --executor codegen_docker_executor --executor-args container=cutlass-gpu \
  --replay-executors codegen_docker_executor --replay-executors-args container=cutlass-cpu
```

Replay prints `!! DIFF DETECTED !!` whenever the return code or output
differ. Differences of a few ulps between a SIMT kernel and the host reference
are expected. Look for NaN/inf mismatches, wrong elements at tile edges, and
crashes on one side only.

## Adding an op

Add an `op(...)` entry to `Fuzz3/codegen/<library>.py`: its parameters (`P(name,
"m k", tvar=..., needs=..., domain=..., min_extent=...)`), `tvars`, `attrs`,
`outs`, the property `rule`, an optional `check` and `cost`, and `emit`, which
returns C++ using `e.x` (arguments), `e.o` (outputs), `e.a` (attributes) and
`e.T('T')` (C++ types). `python3 -m unittest library_worker.tests.test_codegen`
checks that every op can be generated, rendered and mutated.
