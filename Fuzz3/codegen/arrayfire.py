"""ArrayFire API grammar for the code generator.

Shapes are ArrayFire dims (dims(0) is the row count, column-major storage).
Holes that select different implementation paths: convolution mode/domain
(spatial vs FFT based), matmul transpose flags, reduction dimension, FFT
output length (padding / truncation), moddims regrouping, tile/shift amounts.
"""

from itertools import permutations

from Fuzz3.codegen.core import P, Library, Op, sym

REAL = ("f32", "f64", "i32", "u32", "i64")
FLOATS = ("f32", "f64")
CTYPE = {"f32": "float", "f64": "double", "i32": "int", "u32": "unsigned",
         "i64": "long long", "c32": "af::cfloat", "c64": "af::cdouble"}
AFTYPE = {"f32": "f32", "f64": "f64", "i32": "s32", "u32": "u32", "i64": "s64",
          "c32": "c32", "c64": "c64"}
COMPLEX_OF = {"f32": "c32", "f64": "c64"}
REAL_OF = {"c32": "f32", "c64": "f64"}

PRELUDE = r"""
#include <arrayfire.h>

namespace fz {
inline void finish() { af::sync(); }

template <class T>
af::array arr(const std::vector<T>& v, const af::dim4& dims) {
    return af::array(dims, v.data());
}

inline std::vector<long long> shape_of(const af::array& a, int rank) {
    std::vector<long long> shape;
    for (int i = 0; i < rank; ++i) shape.push_back(static_cast<long long>(a.dims(i)));
    return shape;
}

template <class T>
void out_real(Out& out, const char* dtype, const af::array& a, int rank) {
    std::vector<T> host(static_cast<std::size_t>(a.elements()));
    if (!host.empty()) a.host(host.data());
    out.add(dtype, shape_of(a, rank), host);
}

template <class C, class R>
void out_complex(Out& out, const char* dtype, const af::array& a, int rank) {
    std::vector<C> host(static_cast<std::size_t>(a.elements()));
    if (!host.empty()) a.host(host.data());
    std::vector<R> flat;
    for (const C& c : host) { flat.push_back(c.real); flat.push_back(c.imag); }
    std::vector<long long> shape = shape_of(a, rank);
    shape.push_back(2);
    out.add(dtype, shape, flat);
}
}  // namespace fz
"""

OPS = {}


def op(**kwargs):
    spec = Op(**kwargs)
    OPS[spec.name] = spec
    return spec


def syms(rank, prefix="s"):
    return " ".join(f"{prefix}{i}" for i in range(rank))


def shape_of(S, rank, prefix="s"):
    return tuple(S[f"{prefix}{i}"] for i in range(rank))


RANKS = (1, 2, 3)


def image2d(a, D, tv):
    """ArrayFire drops trailing unit extents; image functions need ndims() >= 2."""
    return (D.get("n") or 2) >= 2

UNARY = {"sin": "af::sin({x})", "cos": "af::cos({x})", "tanh": "af::tanh({x})",
         "exp": "af::exp({x})", "log": "af::log({x})", "sqrt": "af::sqrt({x})",
         "abs": "af::abs({x})", "floor": "af::floor({x})", "round": "af::round({x})",
         "sigmoid": "af::sigmoid({x})", "erf": "af::erf({x})", "neg": "-({x})",
         "trunc": "af::trunc({x})", "sign": "af::sign({x})", "log1p": "af::log1p({x})",
         "expm1": "af::expm1({x})", "cbrt": "af::cbrt({x})", "lgamma": "af::lgamma({x})",
         "tgamma": "af::tgamma({x})", "atan": "af::atan({x})", "asin": "af::asin({x})",
         "acos": "af::acos({x})", "sinh": "af::sinh({x})", "cosh": "af::cosh({x})",
         "log2": "af::log2({x})", "log10": "af::log10({x})", "rsqrt": "af::rsqrt({x})",
         "ceil": "af::ceil({x})"}
BOUNDED_FN = {"sin", "cos", "tanh", "sigmoid", "erf", "atan", "sign"}
PRESERVE = {"abs", "floor", "round", "neg", "trunc", "ceil", "cbrt"}


def _unary_rule(arg_types, attrs):
    props = arg_types[0].props
    if attrs["f"] in PRESERVE:
        return props & {"ordered", "bounded"}
    if attrs["f"] in BOUNDED_FN:
        return {"ordered", "bounded"} if "bounded" in props else set()
    return set()


op(name="unary", params=lambda a: [P("x", syms(a["rank"]))],
   tvars=lambda a: {"T": FLOATS if a["f"] not in ("abs", "neg") else ("f32", "f64", "i32", "i64")},
   attrs={"f": tuple(UNARY), "rank": RANKS},
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())],
   rule=_unary_rule,
   emit=lambda e: f"af::array {e.o[0]} = {UNARY[e.a['f']].format(x=e.x[0])};",
   weight=2)

BINARY = {"add": "{x} + {y}", "sub": "{x} - {y}", "mul": "{x} * {y}", "div": "{x} / {y}",
          "min": "af::min({x}, {y})", "max": "af::max({x}, {y})", "pow": "af::pow({x}, {y})",
          "atan2": "af::atan2({x}, {y})", "hypot": "af::hypot({x}, {y})",
          "rem": "af::rem({x}, {y})", "mod": "af::mod({x}, {y})"}
# Integer division / remainder by zero is undefined behaviour (SIGFPE), not a bug.
FLOAT_BINARY = {"div", "pow", "atan2", "hypot", "rem", "mod"}
ARITH_BINARY = {"add", "sub", "mul", "hypot"}
op(name="binary", params=lambda a: [P("x", syms(a["rank"])), P("y", syms(a["rank"]))],
   tvars={"T": REAL}, attrs={"op": tuple(BINARY), "rank": RANKS},
   check=lambda a, D, tv: a["op"] not in FLOAT_BINARY or tv["T"] in FLOATS,
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())],
   rule=lambda ts, a: (ts[0].props & ts[1].props & {"ordered", "bounded"}) if a["op"] in ("min", "max")
   else ({"ordered"} if all("bounded" in t.props for t in ts) and a["op"] in ARITH_BINARY else set()),
   emit=lambda e: f"af::array {e.o[0]} = {BINARY[e.a['op']].format(x=e.x[0], y=e.x[1])};",
   weight=2)

MATPROP = {"none": "AF_MAT_NONE", "trans": "AF_MAT_TRANS"}
op(name="matmul",
   params=lambda a: [P("a", "k m" if a["ta"] == "trans" else "m k", dyn_ok=False),
                     P("b", "n k" if a["tb"] == "trans" else "k n", dyn_ok=False)],
   tvars={"T": FLOATS + ("c32", "c64")}, attrs={"ta": tuple(MATPROP), "tb": tuple(MATPROP)},
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())], rule="arith",
   cost=lambda a, D: (D["m"] or 1) * (D["n"] or 1) * (D["k"] or 1),
   emit=lambda e: (f"af::array {e.o[0]} = af::matmul({e.x[0]}, {e.x[1]}, "
                   f"{MATPROP[e.a['ta']]}, {MATPROP[e.a['tb']]});"),
   weight=2)

op(name="transpose", params=[P("x", "m n")], tvars={"T": REAL}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["m"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::transpose({e.x[0]});")

REDUCE = {"sum": "af::sum", "product": "af::product", "min": "af::min", "max": "af::max",
          "mean": "af::mean", "count": "af::count"}
# op -> C++ template over {x} and {d}
REDUCE_DIM = {
    "sum": "af::sum({x}, {d})", "product": "af::product({x}, {d})", "min": "af::min({x}, {d})",
    "max": "af::max({x}, {d})", "mean": "af::mean({x}, {d})", "count": "af::count({x}, {d})",
    # NaN-substituting reductions take a separate code path.
    "sum_nan": "af::sum({x}, {d}, 0.0)", "product_nan": "af::product({x}, {d}, 1.0)",
    "median": "af::median({x}, {d})",
    "var_sample": "af::var({x}, AF_VARIANCE_SAMPLE, {d})",
    "var_population": "af::var({x}, AF_VARIANCE_POPULATION, {d})",
    "stdev": "af::stdev({x}, AF_VARIANCE_SAMPLE, {d})",
    "all_true": "af::allTrue({x}, {d}).as(f32)", "any_true": "af::anyTrue({x}, {d}).as(f32)",
}
FLOAT_REDUCE = {"mean", "sum_nan", "product_nan", "median", "var_sample", "var_population", "stdev"}


def _reduced(a, S, tv):
    shape = list(shape_of(S, a["rank"]))
    shape[a["dim"]] = "1"
    dtype = {"count": "u32", "all_true": "f32", "any_true": "f32"}.get(a["op"], tv["T"])
    return [(dtype, tuple(shape), frozenset())]


op(name="reduce", params=lambda a: [P("x", syms(a["rank"]))],
   tvars={"T": REAL}, attrs={"op": tuple(REDUCE_DIM), "rank": RANKS, "dim": (0, 1, 2)},
   check=lambda a, D, tv: a["dim"] < a["rank"] and (a["op"] not in FLOAT_REDUCE or tv["T"] in FLOATS),
   outs=_reduced,
   rule=lambda ts, a: (ts[0].props & {"ordered", "bounded"}) if a["op"] in ("min", "max")
   else ({"ordered"} if "bounded" in ts[0].props else set()),
   emit=lambda e: f"af::array {e.o[0]} = {REDUCE_DIM[e.a['op']].format(x=e.x[0], d=e.a['dim'])};",
   weight=2)

op(name="reduce_all", params=lambda a: [P("x", syms(a["rank"]))],
   tvars={"T": ("f32", "f64", "i32", "u32")}, attrs={"op": ("sum", "product", "min", "max"), "rank": RANKS},
   outs=lambda a, S, tv: [(tv["T"], (), frozenset())], rule="transcend",
   emit=lambda e: f"{e.T()} {e.o[0]} = {REDUCE[e.a['op']]}<{e.T()}>({e.x[0]});")

SCAN = {"add": "AF_BINARY_ADD", "mul": "AF_BINARY_MUL", "min": "AF_BINARY_MIN", "max": "AF_BINARY_MAX"}
op(name="scan", params=lambda a: [P("x", syms(a["rank"]))],
   tvars={"T": ("f32", "f64", "i32", "u32")},
   attrs={"op": tuple(SCAN), "rank": RANKS, "dim": (0, 1, 2), "inclusive": (True, False)},
   check=lambda a, D, tv: a["dim"] < a["rank"],
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::scan({e.x[0]}, {e.a['dim']}, {SCAN[e.a['op']]}, "
                   f"{'true' if e.a['inclusive'] else 'false'});"))

op(name="accum", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": ("f32", "f64", "i32")},
   attrs={"rank": RANKS, "dim": (0, 1, 2)}, check=lambda a, D, tv: a["dim"] < a["rank"],
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())], rule="arith",
   emit=lambda e: f"af::array {e.o[0]} = af::accum({e.x[0]}, {e.a['dim']});")

op(name="sort", params=lambda a: [P("x", syms(a["rank"]), needs={"ordered"})],
   tvars={"T": REAL}, attrs={"rank": (1, 2), "asc": (True, False), "with_index": (False, True)},
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]),
                           frozenset({"sorted_less" if a["asc"] else "sorted_greater"}) if a["rank"] == 1
                           else frozenset())] + ([("u32", shape_of(S, a["rank"]), frozenset())]
                                                 if a["with_index"] else []),
   emit=lambda e: (f"af::array {e.o[0]}, {e.o[1]};\naf::sort({e.o[0]}, {e.o[1]}, {e.x[0]}, 0, "
                   f"{'true' if e.a['asc'] else 'false'});" if e.a["with_index"] else
                   f"af::array {e.o[0]} = af::sort({e.x[0]}, 0, {'true' if e.a['asc'] else 'false'});"),
   weight=2)


def _fft_out(a, S, tv):
    rank = a["rank"]
    shape = list(shape_of(S, rank))
    if a["pad"] == "new":
        shape[0] = S["p"]
        if a["kind"] == "fft2" and rank > 1:
            shape[1] = S["q"]
    return [(COMPLEX_OF[tv["T"]], tuple(shape), frozenset())]


op(name="fft", params=lambda a: [P("x", syms(a["rank"]), dyn_ok=a["pad"] == "same")],
   tvars={"T": FLOATS}, attrs={"kind": ("fft", "fft2"), "rank": (1, 2), "pad": ("same", "new")},
   new_dims=("p", "q"),
   # ArrayFire drops trailing unit extents: fft2 rejects [n, 1] (ndims() == 1).
   check=lambda a, D, tv: a["kind"] == "fft" or (a["rank"] == 2 and (D["s1"] or 0) >= 2),
   outs=_fft_out, rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::fft({e.x[0]}{', ' + e.new('p') if e.a['pad'] == 'new' else ''});"
                   if e.a["kind"] == "fft" else
                   f"af::array {e.o[0]} = af::fft2({e.x[0]}"
                   f"{(', ' + e.new('p') + ', ' + e.new('q')) if e.a['pad'] == 'new' else ''});"),
   weight=1.5)

op(name="ifft", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": ("c32", "c64")},
   attrs={"rank": (1, 2)},
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())], rule="transcend",
   emit=lambda e: f"af::array {e.o[0]} = af::ifft({e.x[0]});")

COMPLEX_PART = {"real": "af::real", "imag": "af::imag", "abs": "af::abs"}
op(name="complex_part", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": ("c32", "c64")},
   attrs={"part": tuple(COMPLEX_PART), "rank": (1, 2)},
   outs=lambda a, S, tv: [(REAL_OF[tv["T"]], shape_of(S, a["rank"]), frozenset())], rule="transcend",
   emit=lambda e: f"af::array {e.o[0]} = {COMPLEX_PART[e.a['part']]}({e.x[0]});")

CONV_MODE = {"default": "AF_CONV_DEFAULT", "expand": "AF_CONV_EXPAND"}
CONV_DOMAIN = {"auto": "AF_CONV_AUTO", "spatial": "AF_CONV_SPATIAL", "freq": "AF_CONV_FREQ"}


def _conv_out(a, S, tv):
    if a["rank"] == 1:
        shape = (S["n"],) if a["mode"] == "default" else (sym("{n}+{k}-1", S),)
    else:
        shape = (S["n"], S["m"]) if a["mode"] == "default" else (
            sym("{n}+{k}-1", S), sym("{m}+{j}-1", S))
    return [(tv["T"], shape, frozenset())]


op(name="convolve",
   params=lambda a: [P("signal", "n" if a["rank"] == 1 else "n m"),
                     P("filter", "k" if a["rank"] == 1 else "k j", dyn_ok=False)],
   tvars={"T": FLOATS},
   attrs={"rank": (1, 2), "mode": tuple(CONV_MODE), "domain": tuple(CONV_DOMAIN)},
   outs=_conv_out, rule="arith",
   cost=lambda a, D: (D["n"] or 1) * (D["k"] or 1) * ((D.get("m") or 1) * (D.get("j") or 1)),
   emit=lambda e: (f"af::array {e.o[0]} = af::convolve{e.a['rank']}({e.x[0]}, {e.x[1]}, "
                   f"{CONV_MODE[e.a['mode']]}, {CONV_DOMAIN[e.a['domain']]});"),
   weight=2)


def _moddims_plans():
    plans = []
    for rank in RANKS:
        for order in permutations(range(rank)):
            # Every split of the permuted factors into contiguous groups.
            for mask in range(1 << (rank - 1)):
                groups, current = [], [order[0]]
                for i in range(1, rank):
                    if mask & (1 << (i - 1)):
                        groups.append(current)
                        current = []
                    current.append(order[i])
                groups.append(current)
                plan = (rank, tuple(tuple(g) for g in groups))
                if plan not in plans:
                    plans.append(plan)
    return tuple(plans)


MODDIMS_PLANS = _moddims_plans()


def _moddims_out(a, S, tv):
    rank, groups = a["plan"]
    shape = []
    for group in groups:
        exprs = [S[f"s{i}"] for i in group]
        if "?" in exprs:
            shape.append("?")
        else:
            shape.append("*".join(e if e.isidentifier() else f"({e})" for e in exprs))
    return [(tv["T"], tuple(shape), frozenset())]


op(name="moddims", params=lambda a: [P("x", syms(a["plan"][0]))], tvars={"T": REAL},
   attrs={"plan": MODDIMS_PLANS}, outs=_moddims_out,
   emit=lambda e: (f"af::array {e.o[0]} = af::moddims({e.x[0]}, af::dim4(" + ", ".join(
       " * ".join(f"{e.x[0]}.dims({i})" for i in group) for group in e.a["plan"][1]) + "));"))

TILES = ((1, 2, 1), (2, 1, 1), (3, 1, 1), (1, 3, 2), (2, 2, 1))


def _tile_out(a, S, tv):
    shape = []
    for i in range(a["rank"]):
        expr, reps = S[f"s{i}"], a["reps"][i]
        shape.append(expr if reps == 1 else ("?" if expr == "?" else
                                             (f"{expr}*{reps}" if expr.isidentifier() else f"({expr})*{reps}")))
    extra = [str(r) for r in a["reps"][a["rank"]:] if r != 1]
    return [(tv["T"], tuple(shape) + tuple(extra), frozenset())]


op(name="tile", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": REAL},
   attrs={"rank": (1, 2), "reps": TILES},
   check=lambda a, D, tv: all(r == 1 for r in a["reps"][a["rank"] + 1:]),
   outs=_tile_out,
   emit=lambda e: f"af::array {e.o[0]} = af::tile({e.x[0]}, {', '.join(map(str, e.a['reps']))});")


def _join_params(a):
    rank, dim = a["rank"], a["dim"]
    first = [f"s{i}" for i in range(rank)]
    second = list(first)
    second[dim] = "t"
    return [P("a", first, dyn_ok=False), P("b", second, dyn_ok=False)]


op(name="join", params=_join_params, tvars={"T": REAL}, attrs={"rank": (1, 2), "dim": (0, 1)},
   check=lambda a, D, tv: a["dim"] < a["rank"],
   outs=lambda a, S, tv: [(tv["T"], tuple(
       sym("{s%d}+{t}" % i, S) if i == a["dim"] else S[f"s{i}"] for i in range(a["rank"])), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::join({e.a['dim']}, {e.x[0]}, {e.x[1]});")

op(name="flip", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": REAL},
   attrs={"rank": RANKS, "dim": (0, 1, 2)}, check=lambda a, D, tv: a["dim"] < a["rank"],
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::flip({e.x[0]}, {e.a['dim']});")

op(name="shift", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": REAL},
   attrs={"rank": (1, 2), "s0": (1, -1, 2, 33, -1000), "s1": (0, 1, -3)},
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::shift({e.x[0]}, {e.a['s0']}, {e.a['s1'] if e.a['rank'] > 1 else 0});")


def _diff_out(a, S, tv):
    shape = list(shape_of(S, a["rank"]))
    shape[a["dim"]] = sym("{s%d}-1" % a["dim"], S)
    return [(tv["T"], tuple(shape), frozenset())]


op(name="diff1", params=lambda a: [P("x", syms(a["rank"]), min_extent=2, dyn_ok=False)],
   tvars={"T": ("f32", "f64", "i32")}, attrs={"rank": (1, 2), "dim": (0, 1)},
   check=lambda a, D, tv: a["dim"] < a["rank"], outs=_diff_out, rule="arith",
   emit=lambda e: f"af::array {e.o[0]} = af::diff1({e.x[0]}, {e.a['dim']});")

op(name="where", params=[P("x", "n")], tvars={"T": REAL}, attrs={},
   outs=lambda a, S, tv: [("u32", ("?",), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::where({e.x[0]});", weight=0.7)

op(name="set_unique", params=[P("x", "n", needs={"ordered"})], tvars={"T": REAL},
   attrs={"is_sorted": (False,)},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset({"sorted_less"}))],
   emit=lambda e: f"af::array {e.o[0]} = af::setUnique({e.x[0]}, false);", weight=0.7)

op(name="lookup", params=[P("src", "n", dyn_ok=False), P("idx", "m", tvar="I", domain="index:{n}")],
   tvars={"T": REAL, "I": ("u32", "i32")}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["m"],), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::lookup({e.x[0]}, {e.x[1]}, 0);")

op(name="inverse", params=[P("a", "n n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["n"]), frozenset())], rule="transcend",
   cost=lambda a, D: D["n"] ** 3,
   emit=lambda e: f"af::array {e.o[0]} = af::inverse({e.x[0]});", weight=0.5)

op(name="solve", params=[P("a", "n n", dyn_ok=False), P("b", "n k", dyn_ok=False)],
   tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["k"]), frozenset())], rule="transcend",
   cost=lambda a, D: D["n"] ** 3 + D["n"] ** 2 * D["k"],
   emit=lambda e: f"af::array {e.o[0]} = af::solve({e.x[0]}, {e.x[1]});", weight=0.5)

op(name="cast", params=lambda a: [P("x", syms(a["rank"]),
                                    needs={"bounded"} if a["to"] in ("i32", "u32") else ())],
   tvars={"T": REAL}, attrs={"to": ("f32", "f64", "i32"), "rank": RANKS},
   outs=lambda a, S, tv: [(a["to"], shape_of(S, a["rank"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = {e.x[0]}.as({AFTYPE[e.a['to']]});")

op(name="range", params=[], tvars={"T": REAL}, new_dims=("n",), attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::range(af::dim4({e.new('n')}), 0, {AFTYPE[e.tv['T']]});",
   weight=0.3)


# ============================================================================
# More elementwise
# ============================================================================
COMPARE = {"lt": "<", "le": "<=", "eq": "==", "neq": "!="}
op(name="compare", params=lambda a: [P("x", syms(a["rank"])), P("y", syms(a["rank"]))],
   tvars={"T": REAL}, attrs={"op": tuple(COMPARE), "rank": RANKS},
   outs=lambda a, S, tv: [("f32", shape_of(S, a["rank"]), frozenset({"ordered", "bounded"}))],
   emit=lambda e: f"af::array {e.o[0]} = ({e.x[0]} {COMPARE[e.a['op']]} {e.x[1]}).as(f32);")

CLASSIFY = {"isnan": "af::isNaN", "isinf": "af::isInf", "iszero": "af::iszero"}
op(name="classify", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": FLOATS},
   attrs={"f": tuple(CLASSIFY), "rank": RANKS},
   outs=lambda a, S, tv: [("f32", shape_of(S, a["rank"]), frozenset({"ordered", "bounded"}))],
   emit=lambda e: f"af::array {e.o[0]} = {CLASSIFY[e.a['f']]}({e.x[0]}).as(f32);")

op(name="clamp", params=lambda a: [P("x", syms(a["rank"])), P("lo", syms(a["rank"])),
                                   P("hi", syms(a["rank"]))],
   tvars={"T": REAL}, attrs={"rank": RANKS},
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::clamp({e.x[0]}, {e.x[1]}, {e.x[2]});")

op(name="select", params=lambda a: [P("a", syms(a["rank"])), P("b", syms(a["rank"])),
                                    P("x", syms(a["rank"])), P("y", syms(a["rank"]))],
   tvars={"T": REAL}, attrs={"rank": RANKS},
   outs=lambda a, S, tv: [(tv["T"], shape_of(S, a["rank"]), frozenset())],
   rule=lambda ts, a: ts[2].props & ts[3].props & {"ordered", "bounded"},
   emit=lambda e: f"af::array {e.o[0]} = af::select({e.x[0]} < {e.x[1]}, {e.x[2]}, {e.x[3]});")

op(name="make_complex", params=lambda a: [P("re", syms(a["rank"])), P("im", syms(a["rank"]))],
   tvars={"T": FLOATS}, attrs={"rank": (1, 2)},
   outs=lambda a, S, tv: [(COMPLEX_OF[tv["T"]], shape_of(S, a["rank"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::complex({e.x[0]}, {e.x[1]});")

# ============================================================================
# Selection / segmented algorithms
# ============================================================================
op(name="arg_extremum", params=lambda a: [P("x", syms(a["rank"]), needs={"ordered"})],
   tvars={"T": REAL}, attrs={"which": ("min", "max"), "rank": RANKS, "dim": (0, 1, 2)},
   check=lambda a, D, tv: a["dim"] < a["rank"],
   outs=lambda a, S, tv: [(dt, tuple("1" if i == a["dim"] else S[f"s{i}"] for i in range(a["rank"])),
                           frozenset()) for dt in (tv["T"], "u32")],
   emit=lambda e: (f"af::array {e.o[0]}, {e.o[1]};\n"
                   f"af::{e.a['which']}({e.o[0]}, {e.o[1]}, {e.x[0]}, {e.a['dim']});"))

TOPK = {"max": "AF_TOPK_MAX", "min": "AF_TOPK_MIN", "stable_max": "AF_TOPK_STABLE_MAX",
        "stable_min": "AF_TOPK_STABLE_MIN"}
op(name="topk", params=lambda a: [P("x", syms(a["rank"]), needs={"ordered"}, dyn_ok=False)],
   tvars={"T": ("f32", "f64", "i32", "u32")},
   attrs={"k": (1, 2, 5, 32, 255, 256), "order": tuple(TOPK), "rank": (1, 2)},
   check=lambda a, D, tv: a["k"] <= D["s0"],
   outs=lambda a, S, tv: [(dt, (str(a["k"]),) + shape_of(S, a["rank"])[1:], frozenset())
                          for dt in (tv["T"], "u32")],
   emit=lambda e: (f"af::array {e.o[0]}, {e.o[1]};\n"
                   f"af::topk({e.o[0]}, {e.o[1]}, {e.x[0]}, {e.a['k']}, 0, {TOPK[e.a['order']]});"),
   weight=1.5)

BY_KEY = {"sum": "af::sumByKey", "product": "af::productByKey", "min": "af::minByKey",
          "max": "af::maxByKey"}
# ArrayFire requires keys.isVector(): at least two elements.
op(name="reduce_by_key", params=[P("keys", "n", tvar="K", min_extent=2), P("values", "n", min_extent=2)],
   tvars={"K": ("i32", "u32"), "T": ("f32", "f64", "i32", "u32")},
   attrs={"op": tuple(BY_KEY), "nan_value": (False, True)},
   check=lambda a, D, tv: not a["nan_value"] or a["op"] in ("sum", "product"),
   outs=lambda a, S, tv: [(tv["K"], ("?",), frozenset()), (tv["T"], ("?",), frozenset())],
   rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]}, {e.o[1]};\n"
                   f"{BY_KEY[e.a['op']]}({e.o[0]}, {e.o[1]}, {e.x[0]}, {e.x[1]}, 0"
                   f"{(', ' + ('0.0' if e.a['op'] == 'sum' else '1.0')) if e.a['nan_value'] else ''});"),
   weight=1.5)

op(name="scan_by_key", params=[P("keys", "n", tvar="K", min_extent=2), P("values", "n", min_extent=2)],
   tvars={"K": ("i32", "u32"), "T": ("f32", "f64", "i32", "u32")},
   attrs={"op": tuple(SCAN), "inclusive": (True, False)},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::scanByKey({e.x[0]}, {e.x[1]}, 0, {SCAN[e.a['op']]}, "
                   f"{'true' if e.a['inclusive'] else 'false'});"))

op(name="sort_by_key", params=[P("keys", "n", needs={"ordered"}), P("values", "n", tvar="V")],
   tvars={"T": REAL, "V": REAL}, attrs={"asc": (True, False)},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset({"sorted_less" if a["asc"] else "sorted_greater"})),
                          (tv["V"], (S["n"],), frozenset())],
   emit=lambda e: (f"af::array {e.o[0]}, {e.o[1]};\naf::sort({e.o[0]}, {e.o[1]}, {e.x[0]}, {e.x[1]}, 0, "
                   f"{'true' if e.a['asc'] else 'false'});"))

op(name="set_op", params=[P("a", "n", needs={"ordered"}), P("b", "m", needs={"ordered"})],
   tvars={"T": REAL}, attrs={"op": ("setUnion", "setIntersect")},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset({"sorted_less"}))],
   emit=lambda e: f"af::array {e.o[0]} = af::{e.a['op']}({e.x[0]}, {e.x[1]}, false);")

# ============================================================================
# Data movement
# ============================================================================
PAD = {"zero": "AF_PAD_ZERO", "sym": "AF_PAD_SYM", "clamp": "AF_PAD_CLAMP_TO_EDGE",
       "periodic": "AF_PAD_PERIODIC"}
PADS = ((0, 0, 0), (1, 0, 0), (0, 1, 0), (3, 2, 0), (1, 1, 1), (7, 0, 0))
# Always spell out all four extents: dim4(a, b, c) defaults the 4th to 1, which
# would pad the 4th dimension too.


def _pad_out(a, S, tv):
    shape = []
    for i in range(a["rank"]):
        extra = a["begin"][i] + a["end"][i]
        shape.append(S[f"s{i}"] if not extra else sym("{s%d}+%d" % (i, extra), S))
    return [(tv["T"], tuple(shape), frozenset())]


op(name="pad", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": REAL},
   attrs={"begin": PADS, "end": PADS, "border": tuple(PAD), "rank": RANKS},
   check=lambda a, D, tv: all(a["begin"][i] == 0 and a["end"][i] == 0 for i in range(a["rank"], 3)),
   outs=_pad_out,
   emit=lambda e: (f"af::array {e.o[0]} = af::pad({e.x[0]}, af::dim4({', '.join(map(str, e.a['begin']))}, 0), "
                   f"af::dim4({', '.join(map(str, e.a['end']))}, 0), {PAD[e.a['border']]});"))

REORDERS = tuple(p for r in (2, 3) for p in permutations(range(r)) if list(p) != list(range(r)))
op(name="reorder", params=lambda a: [P("x", syms(len(a["perm"])))], tvars={"T": REAL},
   attrs={"perm": REORDERS},
   outs=lambda a, S, tv: [(tv["T"], tuple(S[f"s{i}"] for i in a["perm"]), frozenset())],
   emit=lambda e: (f"af::array {e.o[0]} = af::reorder({e.x[0]}, {', '.join(map(str, e.a['perm']))}"
                   f"{', 2' if len(e.a['perm']) == 2 else ''});"))

op(name="triangle", params=[P("x", "m n")], tvars={"T": REAL},
   attrs={"part": ("lower", "upper"), "unit_diag": (False, True)},
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())],
   emit=lambda e: (f"af::array {e.o[0]} = af::{e.a['part']}({e.x[0]}, "
                   f"{'true' if e.a['unit_diag'] else 'false'});"))

op(name="diag", params=lambda a: [P("x", "n n" if a["mode"] == "extract" else "n", dyn_ok=False)],
   tvars={"T": REAL}, attrs={"mode": ("extract", "create")},
   check=lambda a, D, tv: a["mode"] == "create" or D["n"] >= 2,  # extract: ndims() >= 2
   outs=lambda a, S, tv: [(tv["T"], (S["n"],) if a["mode"] == "extract" else (S["n"], S["n"]),
                           frozenset())],
   emit=lambda e: (f"af::array {e.o[0]} = af::diag({e.x[0]}, 0, "
                   f"{'true' if e.a['mode'] == 'extract' else 'false'});"))

op(name="flat", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": REAL}, attrs={"rank": (2, 3)},
   outs=lambda a, S, tv: [(tv["T"], ("?" if "?" in shape_of(S, a["rank"]) else
                                    "*".join(e if e.isidentifier() else f"({e})" for e in shape_of(S, a["rank"])),),
                           frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::flat({e.x[0]});")

op(name="identity", params=[], tvars={"T": REAL}, new_dims=("n",), attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["n"]), frozenset())],
   emit=lambda e: f"af::array {e.o[0]} = af::identity({e.new('n')}, {e.new('n')}, {AFTYPE[e.tv['T']]});",
   weight=0.3)

# ============================================================================
# Signal processing
# ============================================================================
op(name="fft_r2c", params=lambda a: [P("x", syms(a["rank"]), dyn_ok=False)], tvars={"T": FLOATS},
   attrs={"rank": (1, 2)},
   check=lambda a, D, tv: a["rank"] == 1 or D["s1"] >= 2,
   outs=lambda a, S, tv: [(COMPLEX_OF[tv["T"]], (sym("{s0}//2+1", S),) + shape_of(S, a["rank"])[1:],
                           frozenset())],
   rule="transcend",
   emit=lambda e: f"af::array {e.o[0]} = af::fftR2C<{e.a['rank']}>({e.x[0]});", weight=1.5)

op(name="fft_c2r", params=lambda a: [P("x", syms(a["rank"]), dyn_ok=False)], tvars={"T": ("c32", "c64")},
   attrs={"rank": (1, 2), "odd": (False, True)},
   check=lambda a, D, tv: (a["rank"] == 1 or D["s1"] >= 2) and 2 * D["s0"] - 2 + a["odd"] >= 1,
   outs=lambda a, S, tv: [(REAL_OF[tv["T"]], (sym("2*{s0}-2+%d" % a["odd"], S),) + shape_of(S, a["rank"])[1:],
                           frozenset())],
   rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::fftC2R<{e.a['rank']}>({e.x[0]}, "
                   f"{'true' if e.a['odd'] else 'false'});"),
   weight=1.5)

op(name="convolve2_separable",
   params=[P("col", "k", dyn_ok=False), P("row", "j", dyn_ok=False), P("signal", "n m")],
   tvars={"T": FLOATS}, attrs={"mode": tuple(CONV_MODE)},
   # both filters isVector(), signal.ndims() >= 2
   check=lambda a, D, tv: D["k"] >= 2 and D["j"] >= 2 and (D["m"] or 2) >= 2,
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["m"]) if a["mode"] == "default" else
                           (sym("{n}+{k}-1", S), sym("{m}+{j}-1", S)), frozenset())],
   rule="arith", cost=lambda a, D: (D["n"] or 1) * (D["m"] or 1) * (D["k"] + D["j"]),
   emit=lambda e: (f"af::array {e.o[0]} = af::convolve({e.x[0]}, {e.x[1]}, {e.x[2]}, "
                   f"{CONV_MODE[e.a['mode']]});"))

op(name="fir", params=[P("b", "k", dyn_ok=False), P("x", "n")], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset())], rule="arith",
   cost=lambda a, D: (D["n"] or 1) * D["k"],
   emit=lambda e: f"af::array {e.o[0]} = af::fir({e.x[0]}, {e.x[1]});")

op(name="iir", params=[P("b", "k", dyn_ok=False), P("a", "j", dyn_ok=False), P("x", "n")],
   tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset())], rule="transcend",
   cost=lambda a, D: (D["n"] or 1) * (D["k"] + D["j"]),
   emit=lambda e: f"af::array {e.o[0]} = af::iir({e.x[0]}, {e.x[1]}, {e.x[2]});")

INTERP1 = {"nearest": "AF_INTERP_NEAREST", "linear": "AF_INTERP_LINEAR", "cubic": "AF_INTERP_CUBIC",
           "lower": "AF_INTERP_LOWER", "linear_cosine": "AF_INTERP_LINEAR_COSINE",
           "cubic_spline": "AF_INTERP_CUBIC_SPLINE"}
INTERP2 = {"nearest": "AF_INTERP_NEAREST", "bilinear": "AF_INTERP_BILINEAR",
           "bicubic": "AF_INTERP_BICUBIC", "lower": "AF_INTERP_LOWER",
           "bilinear_cosine": "AF_INTERP_BILINEAR_COSINE", "bicubic_spline": "AF_INTERP_BICUBIC_SPLINE"}
OFF_GRID = ("0.0f", "-1.0f", "1e30f")

op(name="approx1", params=[P("in", "n"), P("pos", "m")], tvars={"T": FLOATS},
   attrs={"method": tuple(INTERP1), "off_grid": OFF_GRID},
   outs=lambda a, S, tv: [(tv["T"], (S["m"],), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::approx1({e.x[0]}, {e.x[1]}, {INTERP1[e.a['method']]}, "
                   f"{e.a['off_grid']});"), weight=1.5)

op(name="approx2", params=[P("in", "n m"), P("pos0", "p q"), P("pos1", "p q")], tvars={"T": FLOATS},
   attrs={"method": tuple(INTERP2), "off_grid": OFF_GRID},
   outs=lambda a, S, tv: [(tv["T"], (S["p"], S["q"]), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::approx2({e.x[0]}, {e.x[1]}, {e.x[2]}, "
                   f"{INTERP2[e.a['method']]}, {e.a['off_grid']});"), weight=1.5)

# ============================================================================
# Image processing (2-D, boundary heavy)
# ============================================================================
RESIZE = {"nearest": "AF_INTERP_NEAREST", "bilinear": "AF_INTERP_BILINEAR", "lower": "AF_INTERP_LOWER"}
op(name="resize", params=[P("x", "m n")], tvars={"T": FLOATS}, new_dims=("p", "q"),
   attrs={"method": tuple(RESIZE)},
   outs=lambda a, S, tv: [(tv["T"], (S["p"], S["q"]), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::resize({e.x[0]}, {e.new('p')}, {e.new('q')}, "
                   f"{RESIZE[e.a['method']]});"))

op(name="rotate", params=[P("x", "m n")], tvars={"T": FLOATS},
   attrs={"theta": ("0.0f", "0.1f", "1.5707964f", "3.1415927f", "-0.7f", "10.0f"),
          "crop": (True, False), "method": tuple(RESIZE)},
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]) if a["crop"] else ("?", "?"), frozenset())],
   rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::rotate({e.x[0]}, {e.a['theta']}, "
                   f"{'true' if e.a['crop'] else 'false'}, {RESIZE[e.a['method']]});"))

op(name="window_filter", params=[P("x", "m n")], tvars={"T": FLOATS},
   # ArrayFire 3.9 only accepts square windows; minfilt/maxfilt only AF_PAD_ZERO, window > 1.
   attrs={"f": ("medfilt2", "minfilt", "maxfilt"), "window": ((1, 1), (3, 3), (5, 5), (7, 7), (15, 15)),
          "border": ("zero", "sym")},
   check=lambda a, D, tv: image2d(a, D, tv) and (
       a["f"] == "medfilt2" or (a["border"] == "zero" and a["window"][0] > 1)),
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())],
   emit=lambda e: (f"af::array {e.o[0]} = af::{e.a['f']}({e.x[0]}, {e.a['window'][0]}, "
                   f"{e.a['window'][1]}, {PAD[e.a['border']]});"))

op(name="morph", params=[P("x", "m n"), P("mask", "p q", dyn_ok=False)], tvars={"T": FLOATS},
   attrs={"f": ("dilate", "erode")},
   check=lambda a, D, tv: image2d(a, D, tv) and D["q"] >= 2,  # mask.ndims() == 2
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())],
   cost=lambda a, D: (D["m"] or 1) * (D["n"] or 1) * D["p"] * D["q"],
   emit=lambda e: f"af::array {e.o[0]} = af::{e.a['f']}({e.x[0]}, {e.x[1]});")

HIST_RANGES = ((0.0, 1.0), (-10.0, 10.0), (0.0, 0.0), (5.0, -5.0), (-1e30, 1e30))
op(name="histogram", params=lambda a: [P("x", syms(a["rank"]))], tvars={"T": ("f32", "f64", "i32", "u32")},
   attrs={"bins": (1, 3, 16, 256, 1000), "range": HIST_RANGES, "rank": (1, 2)},
   outs=lambda a, S, tv: [("u32", (str(a["bins"]),), frozenset())],
   emit=lambda e: (f"af::array {e.o[0]} = af::histogram({e.x[0]}, {e.a['bins']}, "
                   f"{e.a['range'][0]!r}, {e.a['range'][1]!r});"))

op(name="sat", params=[P("x", "m n")], tvars={"T": ("f32", "f64", "i32")}, attrs={}, check=image2d,
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())], rule="arith",
   emit=lambda e: f"af::array {e.o[0]} = af::sat({e.x[0]});")

op(name="bilateral", params=[P("x", "m n")], tvars={"T": FLOATS},
   attrs={"spatial": ("1.0f", "3.5f", "0.01f"), "chromatic": ("0.1f", "10.0f", "1000.0f")}, check=image2d,
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::bilateral({e.x[0]}, {e.a['spatial']}, "
                   f"{e.a['chromatic']});"))

op(name="gradient", params=[P("x", "m n")], tvars={"T": FLOATS}, attrs={"f": ("sobel", "grad")},
   check=lambda a, D, tv: a["f"] != "sobel" or image2d(a, D, tv),
   outs=lambda a, S, tv: [(tv["T"], (S["m"], S["n"]), frozenset())] * 2, rule="arith",
   emit=lambda e: (f"af::array {e.o[0]}, {e.o[1]};\n" + (
       f"af::sobel({e.o[0]}, {e.o[1]}, {e.x[0]}, 3);" if e.a["f"] == "sobel" else
       f"af::grad({e.o[0]}, {e.o[1]}, {e.x[0]});")))

UNWRAP_WINDOWS = ((1, 1), (2, 2), (3, 3), (3, 1), (5, 2))
UNWRAP_STRIDES = ((1, 1), (2, 2), (3, 1))
UNWRAP_PADS = ((0, 0), (1, 1), (2, 0))


def _unwrap_counts(a, S):
    (wx, wy), (sx, sy), (px, py) = a["window"], a["stride"], a["pad"]
    nx = sym("({m}+%d)//%d+1" % (2 * px - wx, sx), S)
    ny = sym("({n}+%d)//%d+1" % (2 * py - wy, sy), S)
    return nx, ny, wx * wy


def _unwrap_out(a, S, tv):
    nx, ny, window = _unwrap_counts(a, S)
    windows = f"({nx})*({ny})"
    shape = (str(window), windows) if a["column"] else (windows, str(window))
    return [(tv["T"], shape, frozenset())]


def _unwrap_check(a, D, tv):
    (wx, wy), (sx, sy), (px, py) = a["window"], a["stride"], a["pad"]
    return (px < wx and py < wy and D["m"] + 2 * px >= wx and D["n"] + 2 * py >= wy)


op(name="unwrap", params=[P("x", "m n", dyn_ok=False)], tvars={"T": REAL},
   attrs={"window": UNWRAP_WINDOWS, "stride": UNWRAP_STRIDES, "pad": UNWRAP_PADS, "column": (True, False)},
   check=_unwrap_check, outs=_unwrap_out,
   emit=lambda e: (f"af::array {e.o[0]} = af::unwrap({e.x[0]}, {e.a['window'][0]}, {e.a['window'][1]}, "
                   f"{e.a['stride'][0]}, {e.a['stride'][1]}, {e.a['pad'][0]}, {e.a['pad'][1]}, "
                   f"{'true' if e.a['column'] else 'false'});"))

# ============================================================================
# Linear algebra (LAPACK / cuSOLVER paths)
# ============================================================================
op(name="lu", params=[P("x", "n n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["n"]), frozenset())] * 2 + [("i32", (S["n"],), frozenset())],
   rule="transcend", cost=lambda a, D: D["n"] ** 3,
   emit=lambda e: f"af::array {e.o[0]}, {e.o[1]}, {e.o[2]};\naf::lu({e.o[0]}, {e.o[1]}, {e.o[2]}, {e.x[0]});",
   weight=0.7)

op(name="qr", params=[P("x", "n n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["n"]), frozenset())] * 2 + [(tv["T"], (S["n"],), frozenset())],
   rule="transcend", cost=lambda a, D: D["n"] ** 3,
   emit=lambda e: f"af::array {e.o[0]}, {e.o[1]}, {e.o[2]};\naf::qr({e.o[0]}, {e.o[1]}, {e.o[2]}, {e.x[0]});",
   weight=0.7)

op(name="cholesky", params=[P("x", "n n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={"upper": (True, False)},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["n"]), frozenset()), ("i32", (), frozenset())],
   rule="transcend", cost=lambda a, D: D["n"] ** 3,
   emit=lambda e: (f"af::array {e.o[0]};\n"
                   f"int {e.o[1]} = af::cholesky({e.o[0]}, {e.x[0]}, {'true' if e.a['upper'] else 'false'});"),
   weight=0.7)

op(name="svd", params=[P("x", "n n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["n"]), frozenset()), (tv["T"], (S["n"],), frozenset()),
                          (tv["T"], (S["n"], S["n"]), frozenset())],
   rule="transcend", cost=lambda a, D: D["n"] ** 3,
   emit=lambda e: f"af::array {e.o[0]}, {e.o[1]}, {e.o[2]};\naf::svd({e.o[0]}, {e.o[1]}, {e.o[2]}, {e.x[0]});",
   weight=0.7)

op(name="pinverse", params=[P("x", "m n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (S["n"], S["m"]), frozenset())], rule="transcend",
   cost=lambda a, D: D["m"] * D["n"] * max(D["m"], D["n"]),
   emit=lambda e: f"af::array {e.o[0]} = af::pinverse({e.x[0]});", weight=0.7)

op(name="det", params=[P("x", "n n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={},
   outs=lambda a, S, tv: [(tv["T"], (), frozenset())], rule="transcend", cost=lambda a, D: D["n"] ** 3,
   emit=lambda e: f"{e.T()} {e.o[0]} = af::det<{e.T()}>({e.x[0]});", weight=0.7)

NORMS = {"v1": "AF_NORM_VECTOR_1", "vinf": "AF_NORM_VECTOR_INF", "v2": "AF_NORM_VECTOR_2",
         "vp": "AF_NORM_VECTOR_P", "m1": "AF_NORM_MATRIX_1", "minf": "AF_NORM_MATRIX_INF"}
op(name="norm", params=[P("x", "m n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={"type": tuple(NORMS)},
   outs=lambda a, S, tv: [("f64", (), frozenset())], rule="transcend",
   emit=lambda e: f"double {e.o[0]} = af::norm({e.x[0]}, {NORMS[e.a['type']]}, 3.0, 1.0);")

op(name="rank", params=[P("x", "m n", dyn_ok=False)], tvars={"T": FLOATS}, attrs={"tol": ("1e-5", "0.0", "1.0")},
   outs=lambda a, S, tv: [("u32", (), frozenset())], cost=lambda a, D: D["m"] * D["n"] * max(D["m"], D["n"]),
   emit=lambda e: f"unsigned {e.o[0]} = af::rank({e.x[0]}, {e.a['tol']});", weight=0.5)

op(name="dot", params=[P("x", "n", dyn_ok=False), P("y", "n", dyn_ok=False)],
   tvars={"T": FLOATS + ("c32", "c64")}, attrs={"conj": ("none", "conj")},
   check=lambda a, D, tv: a["conj"] == "none" or tv["T"] in ("c32", "c64"),
   outs=lambda a, S, tv: [(tv["T"], ("1",), frozenset())], rule="transcend",
   emit=lambda e: (f"af::array {e.o[0]} = af::dot({e.x[0]}, {e.x[1]}, "
                   f"{'AF_MAT_CONJ' if e.a['conj'] == 'conj' else 'AF_MAT_NONE'});"))

op(name="corrcoef", params=[P("x", "n", dyn_ok=False), P("y", "n", dyn_ok=False)], tvars={"T": FLOATS},
   attrs={}, outs=lambda a, S, tv: [(tv["T"], (), frozenset())], rule="transcend",
   emit=lambda e: f"{e.T()} {e.o[0]} = af::corrcoef<{e.T()}>({e.x[0]}, {e.x[1]});")


def emit_input(library, var, dtype, extents):
    t = library.ctype[dtype]
    count = " * ".join(extents)
    if not extents:
        return f"{t} {var} = fz::gen<{t}>(\"{var}\", 1)[0];"
    return (f"af::array {var} = fz::arr(fz::gen<{t}>(\"{var}\", {count}), "
            f"af::dim4({', '.join(extents)}));")


def emit_output(library, var, vtype):
    rank = len(vtype.shape)
    if not rank:
        return f"fz_out.scalar(\"{vtype.dtype}\", {var});"
    if vtype.dtype in REAL_OF:
        real = CTYPE[REAL_OF[vtype.dtype]]
        return (f"fz::out_complex<{CTYPE[vtype.dtype]}, {real}>(fz_out, \"{vtype.dtype}\", "
                f"{var}, {rank});")
    return f"fz::out_real<{CTYPE[vtype.dtype]}>(fz_out, \"{vtype.dtype}\", {var}, {rank});"


LIBRARY = Library(
    name="arrayfire", ops=OPS, ctype=CTYPE, input_dtypes=REAL, prelude=PRELUDE,
    emit_input=emit_input, emit_output=emit_output, allow_zero_dims=False,
)
