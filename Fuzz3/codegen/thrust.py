"""Thrust API grammar for the code generator.

Holes that select different implementation paths inside Thrust/CUB:
* comparator: ``thrust::less``/``greater`` take the CUB radix-sort path, the
  ``FzLess``/``FzGreater`` functors force the merge-sort path;
* execution policy: ``thrust::device``, ``cuda::par.on(stream)`` and
  ``cuda::par_nosync.on(stream)`` on the GPU (``cpp::par`` on the CPU build);
* stable vs unstable algorithms, reduction / scan operators and init values.
"""

from Fuzz3.codegen.core import P, Library, Op, sym

ALL = ("f32", "f64", "i32", "i64", "u32", "i8", "u8", "i16")
NUM = ("f32", "f64", "i32", "i64", "u32")
FLOATS = ("f32", "f64")
KEYS = ("f32", "f64", "i32", "i64", "u32", "i8", "u8")

CTYPE = {"f32": "float", "f64": "double", "i32": "int", "i64": "long long",
         "u32": "unsigned", "i8": "signed char", "u8": "unsigned char", "i16": "short"}

POLICIES = ("device", "stream", "nosync")
COMPARATORS = ("less", "greater", "fz_less", "fz_greater")
INITS = ("0", "1", "-1", "max", "lowest")

PRELUDE = r"""
#include <thrust/adjacent_difference.h>
#include <thrust/binary_search.h>
#include <thrust/copy.h>
#include <thrust/count.h>
#include <thrust/device_vector.h>
#include <thrust/execution_policy.h>
#include <thrust/equal.h>
#include <thrust/extrema.h>
#include <thrust/find.h>
#include <thrust/functional.h>
#include <thrust/gather.h>
#include <thrust/host_vector.h>
#include <thrust/inner_product.h>
#include <thrust/logical.h>
#include <thrust/merge.h>
#include <thrust/mismatch.h>
#include <thrust/partition.h>
#include <thrust/reduce.h>
#include <thrust/remove.h>
#include <thrust/replace.h>
#include <thrust/reverse.h>
#include <thrust/scan.h>
#include <thrust/scatter.h>
#include <thrust/sequence.h>
#include <thrust/set_operations.h>
#include <thrust/sort.h>
#include <thrust/transform.h>
#include <thrust/transform_reduce.h>
#include <thrust/transform_scan.h>
#include <thrust/unique.h>

#ifdef __CUDACC__
#define FZ_HD __host__ __device__
#else
#define FZ_HD
#endif

#ifdef FUZZ3_GPU
#include <cuda_runtime.h>
#include <thrust/system/cuda/execution_policy.h>
template <class T> using Vec = thrust::device_vector<T>;
inline cudaStream_t fz_stream() {
    static cudaStream_t stream = [] { cudaStream_t s; cudaStreamCreate(&s); return s; }();
    return stream;
}
#define FZ_POL_device thrust::device
#define FZ_POL_stream thrust::cuda::par.on(fz_stream())
#define FZ_POL_nosync thrust::cuda::par_nosync.on(fz_stream())
namespace fz {
inline void finish() {
    cudaError_t status = cudaDeviceSynchronize();
    if (status == cudaSuccess) status = cudaGetLastError();
    if (status != cudaSuccess) throw std::runtime_error(std::string("CUDA: ") + cudaGetErrorString(status));
}
}  // namespace fz
#else
template <class T> using Vec = thrust::host_vector<T>;
#define FZ_POL_device thrust::device
#define FZ_POL_stream thrust::cpp::par
#define FZ_POL_nosync thrust::cpp::par
namespace fz {
inline void finish() {}
}  // namespace fz
#endif

// Class templates (not templated call operators): CUB would otherwise deduce
// T as thrust::device_reference<T>.
template <class T> struct FzLess { FZ_HD bool operator()(const T& a, const T& b) const { return a < b; } };
template <class T> struct FzGreater { FZ_HD bool operator()(const T& a, const T& b) const { return b < a; } };
template <class T> struct FzNeg { FZ_HD T operator()(const T& x) const { return static_cast<T>(-x); } };
template <class T> struct FzSquare { FZ_HD T operator()(const T& x) const { return static_cast<T>(x * x); } };
template <class T> struct FzAbs { FZ_HD T operator()(const T& x) const { return x < T(0) ? static_cast<T>(-x) : x; } };
template <class T> struct FzHalve { FZ_HD T operator()(const T& x) const { return static_cast<T>(x / T(2)); } };
template <class T> struct FzRecip { FZ_HD T operator()(const T& x) const { return static_cast<T>(T(1) / x); } };
template <class T> struct FzPositive { FZ_HD bool operator()(const T& x) const { return x > T(0); } };
template <class T> struct FzNonZero { FZ_HD bool operator()(const T& x) const { return x != T(0); } };
template <class T> struct FzNegative { FZ_HD bool operator()(const T& x) const { return x < T(0); } };
template <class T> struct FzSelfUnequal { FZ_HD bool operator()(const T& x) const { return !(x == x); } };
template <class T> struct FzScale {
    T s;
    FZ_HD T operator()(const T& x) const { return static_cast<T>(x * s); }
};

namespace fz {
template <class T> Vec<T> vec(const std::vector<T>& v) { return Vec<T>(v.begin(), v.end()); }
template <class T> std::vector<T> host(const Vec<T>& v) {
    thrust::host_vector<T> h(v);
    return std::vector<T>(h.begin(), h.end());
}
}  // namespace fz
"""


def _pol(e):
    return f"FZ_POL_{e.a['pol']}"


def _cmp(e, tvar="T"):
    return {
        "less": f"thrust::less<{e.T(tvar)}>()",
        "greater": f"thrust::greater<{e.T(tvar)}>()",
        "fz_less": f"FzLess<{e.T(tvar)}>()",
        "fz_greater": f"FzGreater<{e.T(tvar)}>()",
    }[e.a["cmp"]]


def _sorted_prop(cmp):
    return "sorted_less" if cmp in ("less", "fz_less") else "sorted_greater"


def _binop(e, name):
    t = e.T()
    return {
        "plus": f"thrust::plus<{t}>()",
        "minus": f"thrust::minus<{t}>()",
        "multiplies": f"thrust::multiplies<{t}>()",
        "divides": f"thrust::divides<{t}>()",
        "maximum": f"thrust::maximum<{t}>()",
        "minimum": f"thrust::minimum<{t}>()",
    }[name]


def _float_only(attr, names):
    return lambda a, D, tv: a[attr] not in names or tv.get("T") in FLOATS


def same(param="n", extra=frozenset()):
    return lambda a, S, tv: [(tv["T"], (S[param],), extra)]


def scalar(dtype_key="T"):
    return lambda a, S, tv: [(tv[dtype_key] if dtype_key in tv else dtype_key, (), frozenset())]


OPS = {}


def op(**kwargs):
    spec = Op(**kwargs)
    OPS[spec.name] = spec
    return spec


op(name="sort", params=[P("x", "n", needs={"ordered"}, min_extent=0)],
   tvars={"T": ALL}, attrs={"cmp": COMPARATORS, "stable": (False, True), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset({_sorted_prop(a["cmp"])}))],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]} = {e.x[0]};\n"
                   f"thrust::{'stable_sort' if e.a['stable'] else 'sort'}({_pol(e)}, "
                   f"{e.o[0]}.begin(), {e.o[0]}.end(), {_cmp(e)});"),
   weight=3)

op(name="sort_by_key",
   params=[P("keys", "n", tvar="K", needs={"ordered"}, min_extent=0),
           P("values", "n", tvar="V", min_extent=0)],
   tvars={"K": KEYS, "V": ALL}, attrs={"cmp": COMPARATORS, "stable": (False, True), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["K"], (S["n"],), frozenset({_sorted_prop(a["cmp"])})),
                          (tv["V"], (S["n"],), frozenset())],
   emit=lambda e: (f"Vec<{e.T('K')}> {e.o[0]} = {e.x[0]};\nVec<{e.T('V')}> {e.o[1]} = {e.x[1]};\n"
                   f"thrust::{'stable_sort_by_key' if e.a['stable'] else 'sort_by_key'}({_pol(e)}, "
                   f"{e.o[0]}.begin(), {e.o[0]}.end(), {e.o[1]}.begin(), {_cmp(e, 'K')});"),
   weight=2)

op(name="reduce", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"op": ("plus", "maximum", "minimum", "multiplies"), "init": INITS, "pol": POLICIES},
   outs=scalar(), rule="transcend",
   emit=lambda e: (f"{e.T()} {e.o[0]} = thrust::reduce({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"fz::lit<{e.T()}>(\"{e.a['init']}\"), {_binop(e, e.a['op'])});"),
   weight=2)

op(name="inclusive_scan", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"op": ("plus", "maximum", "minimum"), "pol": POLICIES}, outs=same(), rule="arith",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::inclusive_scan({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.o[0]}.begin(), {_binop(e, e.a['op'])});"))

op(name="exclusive_scan", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"op": ("plus", "maximum", "minimum"), "init": INITS, "pol": POLICIES},
   outs=same(), rule="transcend",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::exclusive_scan({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.o[0]}.begin(), "
                   f"fz::lit<{e.T()}>(\"{e.a['init']}\"), {_binop(e, e.a['op'])});"))

UNARY = {"neg": "FzNeg", "square": "FzSquare", "abs": "FzAbs", "halve": "FzHalve",
         "recip": "FzRecip"}
op(name="transform", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"f": tuple(UNARY), "pol": POLICIES}, outs=same(),
   check=_float_only("f", ("recip",)),
   # neg/abs/halve keep the input's guarantees; square may overflow; 1/x is never NaN.
   rule=lambda ts, a: ts[0].props & ({"ordered", "bounded"} if a["f"] in ("neg", "abs", "halve")
                                     else {"ordered"}),
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::transform({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.o[0]}.begin(), "
                   f"{UNARY[e.a['f']]}<{e.T()}>());"),
   weight=2)

op(name="transform2", params=[P("x", "n", min_extent=0), P("y", "n", min_extent=0)],
   tvars={"T": NUM},
   attrs={"op": ("plus", "minus", "multiplies", "divides", "maximum", "minimum"), "pol": POLICIES},
   outs=same(), rule="arith", check=_float_only("op", ("divides",)),
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::transform({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), "
                   f"{e.o[0]}.begin(), {_binop(e, e.a['op'])});"),
   weight=2)

op(name="scale", params=[P("x", "n", min_extent=0), P("s", "")], tvars={"T": NUM},
   attrs={"pol": POLICIES}, outs=same(), rule="arith",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::transform({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.o[0]}.begin(), "
                   f"FzScale<{e.T()}>{{{e.x[1]}}});"))

op(name="inner_product", params=[P("x", "n", min_extent=0), P("y", "n", min_extent=0)],
   tvars={"T": NUM}, attrs={"init": INITS, "pol": POLICIES}, outs=scalar(), rule="transcend",
   emit=lambda e: (f"{e.T()} {e.o[0]} = thrust::inner_product({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.x[1]}.begin(), fz::lit<{e.T()}>(\"{e.a['init']}\"));"))

op(name="transform_reduce", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"f": ("neg", "square", "abs", "halve"), "op": ("plus", "maximum", "minimum"),
          "init": INITS, "pol": POLICIES},
   outs=scalar(), rule="transcend",
   emit=lambda e: (f"{e.T()} {e.o[0]} = thrust::transform_reduce({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{UNARY[e.a['f']]}<{e.T()}>(), fz::lit<{e.T()}>(\"{e.a['init']}\"), {_binop(e, e.a['op'])});"))

op(name="adjacent_difference", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"pol": POLICIES}, outs=same(), rule="arith",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::adjacent_difference({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.o[0]}.begin());"))

op(name="reverse", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pol": POLICIES}, outs=same(),
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]} = {e.x[0]};\n"
                   f"thrust::reverse({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end());"))

op(name="gather",
   params=[P("src", "n", min_extent=1, dyn_ok=False),
           P("map", "m", tvar="I", domain="index:{n}", min_extent=0)],
   tvars={"T": ALL, "I": ("i32", "u32", "i64")}, attrs={"pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], (S["m"],), frozenset())],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[1]}.size());\n"
                   f"thrust::gather({_pol(e)}, {e.x[1]}.begin(), {e.x[1]}.end(), {e.x[0]}.begin(), {e.o[0]}.begin());"))

op(name="scatter",
   params=[P("src", "n", min_extent=0, dyn_ok=False),
           P("map", "n", tvar="I", domain="perm:{n}", min_extent=0)],
   tvars={"T": ALL, "I": ("i32", "i64")}, attrs={"pol": POLICIES}, outs=same(),
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::scatter({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), {e.o[0]}.begin());"))

op(name="unique", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pol": POLICIES}, outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset())],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]} = {e.x[0]};\n"
                   f"{e.o[0]}.erase(thrust::unique({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end()), {e.o[0]}.end());"))

op(name="reduce_by_key",
   params=[P("keys", "n", tvar="K", min_extent=0), P("values", "n", tvar="V", min_extent=0)],
   tvars={"K": ("i32", "i64", "u32", "i8"), "V": NUM},
   attrs={"op": ("plus", "maximum", "minimum"), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["K"], ("?",), frozenset()), (tv["V"], ("?",), frozenset())],
   rule="arith",
   emit=lambda e: (f"Vec<{e.T('K')}> {e.o[0]}({e.x[0]}.size());\nVec<{e.T('V')}> {e.o[1]}({e.x[0]}.size());\n"
                   f"{{\n    auto ends = thrust::reduce_by_key({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.x[1]}.begin(), {e.o[0]}.begin(), {e.o[1]}.begin(), thrust::equal_to<{e.T('K')}>(), "
                   f"{_binop_v(e)});\n"
                   f"    {e.o[0]}.resize(ends.first - {e.o[0]}.begin());\n"
                   f"    {e.o[1]}.resize(ends.second - {e.o[1]}.begin());\n}}"),
   weight=1.5)


def _binop_v(e):
    t = e.T("V")
    return {"plus": f"thrust::plus<{t}>()", "maximum": f"thrust::maximum<{t}>()",
            "minimum": f"thrust::minimum<{t}>()"}[e.a["op"]]


op(name="merge",
   params=lambda a: [P("a", "n", needs={_sorted_prop(a["cmp"])}, min_extent=0),
                     P("b", "m", needs={_sorted_prop(a["cmp"])}, min_extent=0)],
   tvars={"T": KEYS}, attrs={"cmp": COMPARATORS, "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], (sym("{n}+{m}", S),), frozenset({_sorted_prop(a["cmp"])}))],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size() + {e.x[1]}.size());\n"
                   f"thrust::merge({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), "
                   f"{e.x[1]}.end(), {e.o[0]}.begin(), {_cmp(e)});"))

SET_OPS = ("set_union", "set_intersection", "set_difference", "set_symmetric_difference")
op(name="set_operation",
   params=[P("a", "n", needs={"sorted_less"}, min_extent=0),
           P("b", "m", needs={"sorted_less"}, min_extent=0)],
   tvars={"T": KEYS}, attrs={"op": SET_OPS, "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset({"sorted_less"}))],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size() + {e.x[1]}.size());\n"
                   f"{e.o[0]}.resize(thrust::{e.a['op']}({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.x[1]}.begin(), {e.x[1]}.end(), {e.o[0]}.begin()) - {e.o[0]}.begin());"),
   weight=1.5)

op(name="extremum", params=[P("x", "n", needs={"ordered"}, min_extent=0)], tvars={"T": ALL},
   attrs={"which": ("min_element", "max_element"), "pol": POLICIES},
   outs=lambda a, S, tv: [("i64", (), frozenset())],
   emit=lambda e: (f"long long {e.o[0]} = thrust::{e.a['which']}({_pol(e)}, {e.x[0]}.begin(), "
                   f"{e.x[0]}.end()) - {e.x[0]}.begin();"))

op(name="count", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"value": ("0", "1", "-0", "max"), "pol": POLICIES},
   outs=lambda a, S, tv: [("i64", (), frozenset())],
   emit=lambda e: (f"long long {e.o[0]} = thrust::count({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"fz::lit<{e.T()}>(\"{e.a['value']}\"));"))

PREDICATES = {"positive": "FzPositive", "nonzero": "FzNonZero", "negative": "FzNegative",
              "nan": "FzSelfUnequal"}
op(name="copy_if", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pred": tuple(PREDICATES), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset())],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"{e.o[0]}.resize(thrust::copy_if({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.o[0]}.begin(), {PREDICATES[e.a['pred']]}<{e.T()}>()) - {e.o[0]}.begin());"))

op(name="stable_partition", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pred": tuple(PREDICATES), "pol": POLICIES}, outs=same(),
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]} = {e.x[0]};\n"
                   f"thrust::stable_partition({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end(), "
                   f"{PREDICATES[e.a['pred']]}<{e.T()}>());"))

op(name="sequence", params=[], tvars={"T": NUM}, new_dims=("n",), new_dim_min=0,
   attrs={"start": ("0", "1", "-1", "max"), "step": ("1", "-1", "0", "eps", "3"), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], (S["n"],), frozenset())], rule="transcend",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.new('n')});\n"
                   f"thrust::sequence({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end(), "
                   f"fz::lit<{e.T()}>(\"{e.a['start']}\"), fz::lit<{e.T()}>(\"{e.a['step']}\"));"),
   weight=0.5)

# ---- by-key algorithms (segmented: run boundaries are where bugs hide) ----
op(name="unique_by_key",
   params=[P("keys", "n", tvar="K", min_extent=0), P("values", "n", tvar="V", min_extent=0)],
   tvars={"K": KEYS, "V": ALL}, attrs={"pol": POLICIES},
   outs=lambda a, S, tv: [(tv["K"], ("?",), frozenset()), (tv["V"], ("?",), frozenset())],
   emit=lambda e: (f"Vec<{e.T('K')}> {e.o[0]} = {e.x[0]};\nVec<{e.T('V')}> {e.o[1]} = {e.x[1]};\n"
                   f"{{\n    auto ends = thrust::unique_by_key({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end(), "
                   f"{e.o[1]}.begin());\n"
                   f"    {e.o[0]}.resize(ends.first - {e.o[0]}.begin());\n"
                   f"    {e.o[1]}.resize(ends.second - {e.o[1]}.begin());\n}}"))

op(name="scan_by_key",
   params=[P("keys", "n", tvar="K", min_extent=0), P("values", "n", tvar="V", min_extent=0)],
   tvars={"K": ("i32", "i64", "u32", "i8"), "V": NUM},
   attrs={"inclusive": (True, False), "op": ("plus", "maximum", "minimum"), "init": INITS,
          "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["V"], (S["n"],), frozenset())], rule="transcend",
   emit=lambda e: (f"Vec<{e.T('V')}> {e.o[0]}({e.x[1]}.size());\n" + (
       f"thrust::inclusive_scan_by_key({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), "
       f"{e.o[0]}.begin(), thrust::equal_to<{e.T('K')}>(), {_binop_v(e)});" if e.a["inclusive"] else
       f"thrust::exclusive_scan_by_key({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), "
       f"{e.o[0]}.begin(), fz::lit<{e.T('V')}>(\"{e.a['init']}\"), thrust::equal_to<{e.T('K')}>(), "
       f"{_binop_v(e)});")),
   weight=1.5)

op(name="merge_by_key",
   params=lambda a: [P("ka", "n", tvar="K", needs={_sorted_prop(a["cmp"])}, min_extent=0),
                     P("va", "n", tvar="V", min_extent=0),
                     P("kb", "m", tvar="K", needs={_sorted_prop(a["cmp"])}, min_extent=0),
                     P("vb", "m", tvar="V", min_extent=0)],
   tvars={"K": KEYS, "V": ALL}, attrs={"cmp": COMPARATORS, "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["K"], (sym("{n}+{m}", S),), frozenset({_sorted_prop(a["cmp"])})),
                          (tv["V"], (sym("{n}+{m}", S),), frozenset())],
   emit=lambda e: (f"Vec<{e.T('K')}> {e.o[0]}({e.x[0]}.size() + {e.x[2]}.size());\n"
                   f"Vec<{e.T('V')}> {e.o[1]}({e.x[0]}.size() + {e.x[2]}.size());\n"
                   f"thrust::merge_by_key({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[2]}.begin(), "
                   f"{e.x[2]}.end(), {e.x[1]}.begin(), {e.x[3]}.begin(), {e.o[0]}.begin(), {e.o[1]}.begin(), "
                   f"{_cmp(e, 'K')});"))

# ---- vectorised binary search ----
op(name="search",
   params=[P("haystack", "n", needs={"sorted_less"}, min_extent=0),
           P("needles", "m", needs={"ordered"}, min_extent=0)],
   tvars={"T": KEYS}, attrs={"which": ("lower_bound", "upper_bound", "binary_search"), "pol": POLICIES},
   outs=lambda a, S, tv: [("i32" if a["which"] == "binary_search" else "i64", (S["m"],), frozenset())],
   emit=lambda e: (f"Vec<{'int' if e.a['which'] == 'binary_search' else 'long long'}> {e.o[0]}({e.x[1]}.size());\n"
                   f"thrust::{e.a['which']}({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), "
                   f"{e.x[1]}.end(), {e.o[0]}.begin());"),
   weight=1.5)

# ---- partitioning / compaction ----
op(name="partition_copy", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pred": tuple(PREDICATES), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset()), (tv["T"], ("?",), frozenset())],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size()), {e.o[1]}({e.x[0]}.size());\n"
                   f"{{\n    auto ends = thrust::partition_copy({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.o[0]}.begin(), {e.o[1]}.begin(), {PREDICATES[e.a['pred']]}<{e.T()}>());\n"
                   f"    {e.o[0]}.resize(ends.first - {e.o[0]}.begin());\n"
                   f"    {e.o[1]}.resize(ends.second - {e.o[1]}.begin());\n}}"))

op(name="remove_if", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pred": tuple(PREDICATES), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset())],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]} = {e.x[0]};\n"
                   f"{e.o[0]}.erase(thrust::remove_if({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end(), "
                   f"{PREDICATES[e.a['pred']]}<{e.T()}>()), {e.o[0]}.end());"))

op(name="replace_if", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"pred": tuple(PREDICATES), "value": ("0", "-1", "max", "lowest", "denorm_min"), "pol": POLICIES},
   outs=same(), rule="transcend",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]} = {e.x[0]};\n"
                   f"thrust::replace_if({_pol(e)}, {e.o[0]}.begin(), {e.o[0]}.end(), "
                   f"{PREDICATES[e.a['pred']]}<{e.T()}>(), fz::lit<{e.T()}>(\"{e.a['value']}\"));"))

op(name="copy_if_stencil",
   params=[P("x", "n", min_extent=0), P("stencil", "n", tvar="S", min_extent=0)],
   tvars={"T": ALL, "S": NUM}, attrs={"pred": tuple(PREDICATES), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], ("?",), frozenset())],
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"{e.o[0]}.resize(thrust::copy_if({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.x[1]}.begin(), {e.o[0]}.begin(), {PREDICATES[e.a['pred']]}<{e.T('S')}>()) - "
                   f"{e.o[0]}.begin());"))

op(name="gather_if",
   params=[P("src", "n", min_extent=1, dyn_ok=False),
           P("map", "m", tvar="I", domain="index:{n}", min_extent=0),
           P("stencil", "m", tvar="S", min_extent=0)],
   tvars={"T": ALL, "I": ("i32", "i64"), "S": NUM}, attrs={"pred": tuple(PREDICATES), "pol": POLICIES},
   outs=lambda a, S, tv: [(tv["T"], (S["m"],), frozenset())], rule="transcend",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[1]}.size());\n"
                   f"thrust::gather_if({_pol(e)}, {e.x[1]}.begin(), {e.x[1]}.end(), {e.x[2]}.begin(), "
                   f"{e.x[0]}.begin(), {e.o[0]}.begin(), {PREDICATES[e.a['pred']]}<{e.T('S')}>());"))

op(name="scatter_if",
   params=[P("src", "n", min_extent=0, dyn_ok=False),
           P("map", "n", tvar="I", domain="perm:{n}", min_extent=0),
           P("stencil", "n", tvar="S", min_extent=0)],
   tvars={"T": ALL, "I": ("i32", "i64"), "S": NUM}, attrs={"pred": tuple(PREDICATES), "pol": POLICIES},
   outs=same(), rule="transcend",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n"
                   f"thrust::scatter_if({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.x[1]}.begin(), "
                   f"{e.x[2]}.begin(), {e.o[0]}.begin(), {PREDICATES[e.a['pred']]}<{e.T('S')}>());"))

# ---- fused transform + scan ----
op(name="transform_scan", params=[P("x", "n", min_extent=0)], tvars={"T": NUM},
   attrs={"f": ("neg", "square", "abs", "halve"), "op": ("plus", "maximum", "minimum"),
          "inclusive": (True, False), "init": INITS, "pol": POLICIES},
   outs=same(), rule="transcend",
   emit=lambda e: (f"Vec<{e.T()}> {e.o[0]}({e.x[0]}.size());\n" + (
       f"thrust::transform_inclusive_scan({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.o[0]}.begin(), "
       f"{UNARY[e.a['f']]}<{e.T()}>(), {_binop(e, e.a['op'])});" if e.a["inclusive"] else
       f"thrust::transform_exclusive_scan({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), {e.o[0]}.begin(), "
       f"{UNARY[e.a['f']]}<{e.T()}>(), fz::lit<{e.T()}>(\"{e.a['init']}\"), {_binop(e, e.a['op'])});")))

# ---- queries returning one scalar ----
op(name="minmax_element", params=[P("x", "n", needs={"ordered"}, min_extent=0)], tvars={"T": ALL},
   attrs={"pol": POLICIES},
   outs=lambda a, S, tv: [("i64", (), frozenset()), ("i64", (), frozenset())],
   emit=lambda e: (f"long long {e.o[0]} = 0, {e.o[1]} = 0;\n"
                   f"{{\n    auto r = thrust::minmax_element({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end());\n"
                   f"    {e.o[0]} = r.first - {e.x[0]}.begin();\n    {e.o[1]} = r.second - {e.x[0]}.begin();\n}}"))

PRED_QUERIES = ("count_if", "find_if", "all_of", "any_of", "none_of", "is_partitioned")
op(name="predicate_query", params=[P("x", "n", min_extent=0)], tvars={"T": ALL},
   attrs={"q": PRED_QUERIES, "pred": tuple(PREDICATES), "pol": POLICIES},
   outs=lambda a, S, tv: [("i64", (), frozenset())],
   emit=lambda e: (f"long long {e.o[0]} = static_cast<long long>(thrust::{e.a['q']}({_pol(e)}, "
                   f"{e.x[0]}.begin(), {e.x[0]}.end(), {PREDICATES[e.a['pred']]}<{e.T()}>())"
                   f"{(' - ' + e.x[0] + '.begin()') if e.a['q'] == 'find_if' else ''});"))

op(name="order_query", params=[P("x", "n", needs={"ordered"}, min_extent=0)], tvars={"T": ALL},
   attrs={"q": ("is_sorted", "is_sorted_until"), "cmp": COMPARATORS, "pol": POLICIES},
   outs=lambda a, S, tv: [("i64", (), frozenset())],
   emit=lambda e: (f"long long {e.o[0]} = static_cast<long long>(thrust::{e.a['q']}({_pol(e)}, "
                   f"{e.x[0]}.begin(), {e.x[0]}.end(), {_cmp(e)})"
                   f"{(' - ' + e.x[0] + '.begin()') if e.a['q'] == 'is_sorted_until' else ''});"))

op(name="compare_ranges", params=[P("x", "n", min_extent=0), P("y", "n", min_extent=0)],
   tvars={"T": ALL}, attrs={"q": ("mismatch", "equal"), "pol": POLICIES},
   outs=lambda a, S, tv: [("i64", (), frozenset())],
   emit=lambda e: (f"long long {e.o[0]} = thrust::mismatch({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.x[1]}.begin()).first - {e.x[0]}.begin();" if e.a["q"] == "mismatch" else
                   f"long long {e.o[0]} = thrust::equal({_pol(e)}, {e.x[0]}.begin(), {e.x[0]}.end(), "
                   f"{e.x[1]}.begin());"))


def emit_input(library, var, dtype, extents):
    count = " * ".join(extents)
    t = library.ctype[dtype]
    if not extents:
        return f"{t} {var} = fz::gen<{t}>(\"{var}\", 1)[0];"
    return f"Vec<{t}> {var} = fz::vec(fz::gen<{t}>(\"{var}\", {count}));"


def emit_output(library, var, vtype):
    if not vtype.shape:
        return f"fz_out.scalar(\"{vtype.dtype}\", {var});"
    return (f"fz_out.add(\"{vtype.dtype}\", {{static_cast<long long>({var}.size())}}, "
            f"fz::host({var}));")


LIBRARY = Library(
    name="thrust", ops=OPS, ctype=CTYPE, input_dtypes=ALL, prelude=PRELUDE,
    emit_input=emit_input, emit_output=emit_output, allow_zero_dims=True,
)
