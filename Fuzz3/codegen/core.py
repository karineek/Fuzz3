"""Typed program IR, constraint checking, hole filling and rendering.

A program is a list of statements over typed variables:

* ``input`` statements create a fresh buffer.  Its shape is a list of *dimension
  expressions* over program-level dimension symbols (``d0``, ``(d0+d3-1)``),
  its ``domain`` constrains its values (``bounded``, ``sorted_less``,
  ``index:d2``...), and ``data`` is a value recipe that the generated program
  expands at run time.
* ``op`` statements call one library API described by an :class:`Op`.  The op
  declares its parameters with *op-level* shape symbols that are unified with
  the argument shapes, dtype variables, required value properties, attribute
  holes and output types.

Dimension symbols are shared symbolically, so re-sampling a dimension (the weird
shape mutator) keeps every relation such as ``[m,k] x [k,n]`` or ``n+k-1``
intact.  :func:`infer` re-checks every constraint after each mutation.
"""

from __future__ import annotations

import ast
import json
import operator
import os
import random
import re
from dataclasses import dataclass, field
from typing import Callable

CODEGEN_VERSION = 1
IR_BEGIN, IR_END = "/*FUZZ3-IR", "FUZZ3-IR*/"
DATA_BEGIN, DATA_END = "/*FUZZ3-DATA", "FUZZ3-DATA*/"

FLOAT_DTYPES = ("f16", "f32", "f64")
INT_DTYPES = ("i8", "i16", "i32", "i64", "u8", "u32")
COMPLEX_DTYPES = ("c32", "c64")

# |x| bound of the ``bounded`` domain: chains of products and sums of bounded
# values stay finite for every shape the budget allows.
FLOAT_BOUND = {"f16": 8.0, "f32": 2.0**20, "f64": 2.0**20}
INT_BOUND = 1024

# Interesting extents.  Powers of two and their neighbours hit tile/warp/block
# boundaries, primes never divide a tile size.
POW2 = tuple(2**i for i in range(0, 11))
POW2_ADJ = tuple(sorted({v for i in range(1, 12) for v in (2**i - 1, 2**i + 1)}))
PRIMES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 61, 67, 97, 101, 127, 131,
          251, 257, 509, 521, 1021, 1031)
BOUNDARY = (31, 32, 33, 63, 64, 65, 127, 128, 129, 255, 256, 257, 511, 512, 513,
            1023, 1024, 1025)
DIM_STRATEGIES = {
    "small": tuple(range(1, 17)),
    "pow2": POW2,
    "pow2_adj": POW2_ADJ,
    "prime": PRIMES,
    "boundary": BOUNDARY,
    "one": (1,),
    "zero": (0,),
}
NORMAL_DIM_WEIGHTS = {"small": 40, "pow2": 15, "pow2_adj": 15, "prime": 15,
                      "boundary": 8, "one": 5, "zero": 2}
WEIRD_DIM_WEIGHTS = {"pow2_adj": 30, "prime": 25, "boundary": 25, "one": 10,
                     "zero": 5, "pow2": 5}

FLOAT_SPECIALS = ("0", "-0", "denorm_min", "-denorm_min", "max_sub", "-max_sub",
                  "min_normal", "-min_normal", "max", "lowest", "eps", "1+eps",
                  "1-eps", "inf", "-inf", "nan")
SUBNORMAL_SPECIALS = ("denorm_min", "-denorm_min", "max_sub", "-max_sub")
INT_SPECIALS = ("min", "max", "min+1", "max-1", "0", "-1", "1")
# Indices around warp (32) and block (128..1024) boundaries.
BOUNDARY_INDICES = (0, 1, 31, 32, 33, 63, 64, 127, 128, 255, 256, 511, 512, 1023,
                    1024, -1, -2)


class CodegenError(ValueError):
    """The program violates a type, shape, value or budget constraint."""


def is_float(dtype):
    return dtype in FLOAT_DTYPES


def is_int(dtype):
    return dtype in INT_DTYPES


def is_complex(dtype):
    return dtype in COMPLEX_DTYPES


# ----------------------------------------------------------------------------
# configuration
# ----------------------------------------------------------------------------

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError as error:
        raise ValueError(f"{name} must be a number") from error


@dataclass
class Config:
    max_ops: int = 5
    max_elems: int = 1 << 16
    max_flops: int = 1 << 28
    allow_zero: bool = True
    allow_specials: bool = True
    reuse_prob: float = 0.75
    degenerate: float = 0.25
    ops: tuple[str, ...] | None = None
    # Emit extents as literals instead of reading them from the data block.
    # Literal shapes make every shape mutation a recompile.
    inline_shapes: bool = False

    @classmethod
    def from_env(cls):
        ops = os.environ.get("FUZZ3_CODEGEN_OPS", "all").strip()
        return cls(
            max_ops=max(1, _env_int("FUZZ3_CODEGEN_MAX_OPS", 5)),
            max_elems=max(1, _env_int("FUZZ3_CODEGEN_MAX_ELEMS", 1 << 16)),
            max_flops=max(1, _env_int("FUZZ3_CODEGEN_MAX_FLOPS", 1 << 28)),
            allow_zero=os.environ.get("FUZZ3_CODEGEN_ALLOW_ZERO", "1") != "0",
            allow_specials=os.environ.get("FUZZ3_CODEGEN_SPECIALS", "1") != "0",
            reuse_prob=_env_float("FUZZ3_CODEGEN_REUSE", 0.75),
            degenerate=_env_float("FUZZ3_CODEGEN_DEGENERATE", 0.25),
            inline_shapes=os.environ.get("FUZZ3_CODEGEN_INLINE_SHAPES", "0") == "1",
            ops=None if ops in ("", "all") else tuple(
                item.strip() for item in ops.split(",") if item.strip()
            ),
        )


# ----------------------------------------------------------------------------
# API descriptions
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Param:
    """A call parameter.  Each ``shape`` entry is an op-level symbol (``"k"``),
    unified with the argument's dimension, or a *derived* extent template over
    symbols bound by earlier parameters (``"({H}+2-{R})//2+1"``)."""

    name: str
    tvar: str
    shape: tuple[str, ...] = ()
    needs: frozenset = frozenset()
    # Domain template for parameters that must be fresh inputs, e.g. "index:{n}".
    domain: str | None = None
    min_extent: int = 1
    dyn_ok: bool = True
    fresh: bool = False
    # ((symbol, (extents...)), ...): extent menu for dimensions this parameter
    # creates, e.g. small filters for convolutions.  Mutators keep using it.
    hints: tuple = ()


def P(name, shape="", tvar="T", needs=(), domain=None, min_extent=1, dyn_ok=True,
      fresh=False, hints=None):
    """``shape`` is a space separated string or a list (use a list when a
    derived extent template contains spaces)."""
    dims = tuple(shape.split()) if isinstance(shape, str) else tuple(shape)
    return Param(name, tvar, dims, frozenset(needs), domain, min_extent, dyn_ok,
                 fresh or domain is not None, tuple(sorted((hints or {}).items())))


@dataclass(frozen=True)
class VType:
    dtype: str
    shape: tuple[str, ...]
    props: frozenset = frozenset()


@dataclass
class Op:
    """One library API call; every field after ``emit`` is a hole or constraint."""

    name: str
    params: Callable[[dict], list[Param]] | list[Param]
    # (attrs, S: op symbol -> dim expr, tv: tvar -> dtype) -> [(dtype, shape, extra_props)]
    outs: Callable[[dict, dict, dict], list[tuple]]
    emit: Callable[["Emit"], str]
    tvars: Callable[[dict], dict] | dict
    attrs: dict = field(default_factory=dict)
    # permute | arith | bounded_fn | transcend | callable(arg_types) -> set
    rule: str | Callable = "permute"
    # (attrs, D: op symbol -> int|None, tv) -> bool
    check: Callable[[dict, dict, dict], bool] | None = None
    new_dims: tuple[str, ...] = ()
    new_dim_min: int = 1
    # (attrs, D) -> number of multiply-adds, compared with Config.max_flops
    cost: Callable[[dict, dict], int] | None = None
    weight: float = 1.0

    def param_list(self, attrs):
        return self.params(attrs) if callable(self.params) else list(self.params)

    def tvar_space(self, attrs):
        return self.tvars(attrs) if callable(self.tvars) else self.tvars


@dataclass
class Library:
    name: str
    ops: dict[str, Op]
    ctype: dict[str, str]
    input_dtypes: tuple[str, ...]
    prelude: str
    # (library, var, dtype, extents as C++ expressions) -> code
    emit_input: Callable[["Library", str, str, list[str]], str]
    emit_output: Callable[["Library", str, VType], str]
    allow_zero_dims: bool = True


class Emit:
    """What an op's ``emit`` callback sees."""

    def __init__(self, library, prog, stmt, arg_types, out_types, inline_shapes=False):
        self.library = library
        self.inline_shapes = inline_shapes
        self.prog = prog
        self.a = stmt.get("attrs", {})
        self.x = list(stmt.get("args", []))
        self.o = list(stmt.get("outs", []))
        self.tv = stmt.get("tv", {})
        self.at = arg_types
        self.ot = out_types
        self.new_dims = stmt.get("new_dims", {})

    def ct(self, dtype):
        return self.library.ctype[dtype]

    def T(self, tvar="T"):
        return self.ct(self.tv[tvar])

    def dim(self, expr):
        value = eval_dim(expr, self.prog["dims"])
        if value is None:
            raise CodegenError(f"dimension {expr} is only known at run time")
        return value

    def new(self, symbol):
        """C++ expression for an op-owned dimension (e.g. a sequence length)."""
        return extent_code(self.new_dims[symbol], self.prog["dims"], self.inline_shapes)


# ----------------------------------------------------------------------------
# dimension expressions
# ----------------------------------------------------------------------------

_DIM_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
            ast.FloorDiv: operator.floordiv}
_TEMPLATE = re.compile(r"\{(\w+)\}")


def sym(template, S):
    """Instantiate a shape template such as ``"{n}+{k}-1"`` with bound symbols."""
    names = _TEMPLATE.findall(template)
    if any(S[name] == "?" for name in names):
        return "?"
    text = _TEMPLATE.sub(
        lambda m: S[m.group(1)] if S[m.group(1)].isidentifier() else f"({S[m.group(1)]})",
        template,
    )
    return text


def eval_dim(expr, dims):
    if expr == "?":
        return None

    def evaluate(node):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in dims:
                raise CodegenError(f"unknown dimension {node.id}")
            return dims[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _DIM_OPS:
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.FloorDiv) and right <= 0:
                raise CodegenError(f"non-positive divisor in {expr!r}")
            return _DIM_OPS[type(node.op)](left, right)
        raise CodegenError(f"unsupported dimension expression {expr!r}")

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as error:
        raise CodegenError(f"bad dimension expression {expr!r}") from error
    return evaluate(tree.body)


def dim_symbols(expr):
    return set(re.findall(r"[A-Za-z_]\w*", expr)) if expr != "?" else set()


def elements(shape, dims):
    total = 1
    for expr in shape:
        value = eval_dim(expr, dims)
        if value is None:
            return None
        total *= value
    return total


def extent_code(expr, dims, inline):
    """C++ for a dimension expression: a literal, or a run-time lookup of the
    dimension symbols in the data block (so shape mutations need no recompile)."""
    if inline:
        return str(eval_dim(expr, dims))
    code = re.sub(r"[A-Za-z_]\w*", lambda m: f'fz::dim("{m.group(0)}")', expr).replace("//", "/")
    return code if expr.isidentifier() else f"({code})"


def sample_extent(rng, minimum=1, weird=False, allow_zero=True):
    weights = dict(WEIRD_DIM_WEIGHTS if weird else NORMAL_DIM_WEIGHTS)
    if minimum > 0 or not allow_zero:
        weights.pop("zero", None)
    names = list(weights)
    choice = rng.choices(names, weights=[weights[n] for n in names], k=1)[0]
    values = [v for v in DIM_STRATEGIES[choice] if v >= minimum]
    return rng.choice(values) if values else max(minimum, 1)


def new_dim(prog, rng, cfg, minimum=1, weird=False, small=False, hint=None):
    name = f"d{prog.setdefault('next_dim', 0)}"
    prog["next_dim"] += 1
    if hint:
        prog.setdefault("dim_hint", {})[name] = list(hint)
        options = [v for v in hint if v >= minimum and (small is False or v <= 3)] or \
            [v for v in hint if v >= minimum] or [minimum]
        value = rng.choice(options)
    elif small:
        value = rng.choice([v for v in (1, 2, 3) if v >= minimum] or [minimum])
    else:
        value = sample_extent(rng, minimum, weird, cfg.allow_zero)
    prog["dims"][name] = value
    prog["dim_min"][name] = minimum
    return name


# ----------------------------------------------------------------------------
# value domains and data recipes
# ----------------------------------------------------------------------------

def domain_props(domain, dtype):
    if is_float(dtype):
        props = {
            "any": set(),
            "ordered": {"ordered"},
            "bounded": {"ordered", "bounded"},
            "sorted_less": {"ordered", "bounded", "sorted_less"},
            "sorted_greater": {"ordered", "bounded", "sorted_greater"},
        }.get(domain)
    elif is_int(dtype):
        if domain.startswith(("index:", "perm:")):
            props = {"ordered", "bounded", domain}
            if domain.startswith("perm:"):
                props.add("index:" + domain[5:])
        else:
            props = {
                "any": {"ordered"},
                "bounded": {"ordered", "bounded"},
                "sorted_less": {"ordered", "bounded", "sorted_less"},
                "sorted_greater": {"ordered", "bounded", "sorted_greater"},
            }.get(domain)
    else:
        props = None
    if props is None:
        raise CodegenError(f"domain {domain} is not valid for {dtype}")
    return frozenset(props)


def choose_domain(needs, dtype, rng):
    if "sorted_less" in needs:
        return "sorted_less"
    if "sorted_greater" in needs:
        return "sorted_greater"
    if is_int(dtype):
        return "bounded" if "bounded" in needs or rng.random() < 0.5 else "any"
    options = {"any": 40, "ordered": 25, "bounded": 35}
    if "ordered" in needs:
        options.pop("any")
    if "bounded" in needs:
        options = {"bounded": 1}
    names = list(options)
    return rng.choices(names, weights=[options[n] for n in names], k=1)[0]


def data_post(domain, dtype, dims):
    """C++ post-processing that enforces a domain whatever the recipe says."""
    if domain.startswith("index:"):
        bound = eval_dim(domain[6:], dims)
        return "mod", max(1, bound or 1)
    if domain.startswith("perm:"):
        return "perm", 0
    steps = []
    if is_float(dtype) and domain != "any":
        steps.append("nonan")
    if domain != "any" and domain != "ordered":
        steps.append("clamp")
    if domain == "sorted_less":
        steps.append("sort")
    elif domain == "sorted_greater":
        steps.append("rsort")
    bound = FLOAT_BOUND.get(dtype, INT_BOUND) if "clamp" in steps else 0
    return (",".join(steps) or "-"), bound


FLOAT_PATTERNS = ("uniform", "normal", "constant", "iota", "alternating",
                  "few_unique", "huge", "subnormal", "pow2", "cancel", "mixed",
                  "bits")
INT_PATTERNS = ("uniform", "constant", "iota", "alternating", "few_unique",
                "extreme", "index", "bits")


def _float_pattern(rng, pattern, dtype):
    bound = FLOAT_BOUND[dtype]
    scale = rng.choice((1.0, 4.0, 10.0, 1000.0, bound))
    if pattern in ("uniform", "mixed"):
        lo = rng.choice((-scale, 0.0, -1.0))
        return lo, scale, rng.choice((1, 5, 50, 200))
    if pattern == "normal":
        return 0.0, rng.choice((1.0, 10.0, 1e-3)), 0
    if pattern == "constant":
        return rng.choice((0.0, 1.0, -1.0, 0.5, 3.0, 1e-3)), 0.0, 0
    if pattern == "iota":
        return rng.choice((0.0, 1.0, -8.0)), rng.choice((1.0, -1.0, 0.5, 0.1)), 0
    if pattern == "alternating":
        return rng.choice((1.0, scale)), 0.0, 0
    if pattern == "few_unique":
        return 0.0, rng.choice((1.0, 0.5)), rng.choice((2, 3, 4))
    if pattern == "pow2":
        lo = rng.choice((-30, -10, 0))
        return float(lo), float(lo + rng.choice((4, 20, 40))), 0
    if pattern == "cancel":
        return rng.choice((1e8, 1e4, 2.0**24)), rng.choice((1.0, 1e-3)), 0
    return 0.0, 0.0, 0


def _int_pattern(rng, pattern):
    if pattern == "uniform":
        hi = rng.choice((8, 100, 1000, 2**20))
        return float(rng.choice((-hi, 0))), float(hi), 0
    if pattern == "constant":
        return float(rng.choice((0, 1, -1, 7))), 0.0, 0
    if pattern == "iota":
        return float(rng.choice((0, 1, -5))), float(rng.choice((1, -1, 3))), 0
    if pattern == "alternating":
        return float(rng.choice((1, 100))), 0.0, 0
    if pattern == "few_unique":
        return 0.0, 1.0, rng.choice((2, 3, 5))
    if pattern == "index":
        return 0.0, 0.0, rng.choice((2, 7, 1 << 20))
    return 0.0, 0.0, 0


def sample_recipe(domain, dtype, rng, cfg, degenerate=False, scalar=False):
    seed = rng.getrandbits(32)
    if degenerate:
        return {"pat": "constant", "seed": seed, "a": float(rng.choice((0, 1))),
                "b": 0.0, "k": 0, "ov": []}
    if is_float(dtype):
        if scalar:
            value = rng.choice((1.0, 1.0, 1.0, 0.5, -1.0, 2.0, 0.0, 0.0, 1.5))
            recipe = {"pat": "constant", "seed": seed, "a": value, "b": 0.0, "k": 0,
                      "ov": []}
            if cfg.allow_specials and rng.random() < 0.1:
                recipe["ov"] = [[0, rng.choice(FLOAT_SPECIALS)]]
            return recipe
        weights = {"uniform": 30, "normal": 10, "constant": 4, "iota": 6,
                   "alternating": 4, "few_unique": 6, "huge": 4, "subnormal": 5,
                   "pow2": 6, "cancel": 5, "mixed": 15 if cfg.allow_specials else 0,
                   "bits": 2 if cfg.allow_specials and domain == "any" else 0}
        names = [n for n in weights if weights[n]]
        pattern = rng.choices(names, weights=[weights[n] for n in names], k=1)[0]
        a, b, k = _float_pattern(rng, pattern, dtype)
    else:
        if scalar:
            return {"pat": "constant", "seed": seed, "a": float(rng.choice((0, 1, -1, 3))),
                    "b": 0.0, "k": 0, "ov": []}
        weights = {"uniform": 40, "constant": 5, "iota": 10, "alternating": 5,
                   "few_unique": 15, "extreme": 8, "index": 10, "bits": 7}
        names = list(weights)
        pattern = rng.choices(names, weights=[weights[n] for n in names], k=1)[0]
        a, b, k = _int_pattern(rng, pattern)
    recipe = {"pat": pattern, "seed": seed, "a": a, "b": b, "k": k, "ov": []}
    if rng.random() < 0.2:
        recipe["ov"] = [special_override(rng, dtype, domain, cfg)]
    return recipe


def special_tokens(dtype, domain, cfg):
    if is_int(dtype):
        return INT_SPECIALS
    tokens = FLOAT_SPECIALS
    if not cfg.allow_specials or domain != "any":
        tokens = tuple(t for t in tokens if t not in ("nan",))
    if not cfg.allow_specials:
        tokens = tuple(t for t in tokens if t not in ("inf", "-inf"))
    return tokens


def special_override(rng, dtype, domain, cfg, index=None):
    if index is None:
        index = rng.choice(BOUNDARY_INDICES) if rng.random() < 0.6 else rng.randrange(1 << 16)
    return [index, rng.choice(special_tokens(dtype, domain, cfg))]


# ----------------------------------------------------------------------------
# type inference / validation
# ----------------------------------------------------------------------------

def _producers(prog):
    return {
        out: stmt
        for stmt in prog["stmts"]
        for out in ([stmt["out"]] if stmt["kind"] == "input" else stmt["outs"])
    }


def derive_props(rule, arg_types, out_dtype, extra=frozenset(), attrs=None):
    if callable(rule):
        base = set(rule(arg_types, attrs or {}))
    elif rule == "permute":
        base = {"ordered", "bounded"}
        for arg in arg_types:
            base &= arg.props
    elif rule in ("arith", "bounded_fn"):
        all_bounded = all("bounded" in arg.props for arg in arg_types)
        base = ({"ordered"} if rule == "arith" else {"ordered", "bounded"}) if all_bounded else set()
    elif rule == "transcend":
        base = set()
    else:
        raise CodegenError(f"unknown property rule {rule}")
    if is_int(out_dtype):
        base.add("ordered")
    if is_complex(out_dtype):
        base = set()
    return frozenset(base | set(extra))


def is_derived(symbol):
    return "{" in symbol


def _derived(symbol, S):
    """Instantiate a derived extent; None if a symbol it uses is unbound."""
    names = _TEMPLATE.findall(symbol)
    if any(name not in S for name in names):
        return None
    return sym(symbol, S)


def _bind(param, vtype, tv, S, allowed):
    """Unify one argument with one parameter.  Returns new bindings or None."""
    if len(vtype.shape) != len(param.shape):
        return None
    want = tv.get(param.tvar)
    if want is not None and vtype.dtype != want:
        return None
    if vtype.dtype not in allowed.get(param.tvar, ()):
        return None
    if not param.needs <= vtype.props:
        return None
    local = {}
    for symbol, expr in zip(param.shape, vtype.shape):
        if is_derived(symbol):
            expected = _derived(symbol, {**S, **local})
            if expected is None or expected == "?" or expected != expr:
                return None
            continue
        bound = S.get(symbol, local.get(symbol))
        if expr == "?":
            if not param.dyn_ok or bound is not None:
                return None
            local[symbol] = "?"
        elif bound is None:
            local[symbol] = expr
        elif bound != expr:
            return None
    return local


def _norm(value):
    return json.dumps(value, sort_keys=True)


def _check_attrs(spec, attrs):
    if set(attrs) != set(spec.attrs):
        raise CodegenError(f"{spec.name}: attributes {sorted(attrs)} != {sorted(spec.attrs)}")
    for name, value in attrs.items():
        if _norm(value) not in {_norm(choice) for choice in spec.attrs[name]}:
            raise CodegenError(f"{spec.name}: attribute {name}={value!r} is not allowed")


def infer_op(stmt, env, producers, prog, library, cfg):
    spec = library.ops.get(stmt.get("op"))
    if spec is None:
        raise CodegenError(f"unknown op {stmt.get('op')}")
    attrs = stmt.get("attrs", {})
    _check_attrs(spec, attrs)
    params = spec.param_list(attrs)
    args = stmt.get("args", [])
    if len(args) != len(params):
        raise CodegenError(f"{spec.name}: expected {len(params)} arguments")
    allowed = spec.tvar_space(attrs)
    tv = dict(stmt.get("tv", {}))
    if set(tv) != set(allowed) or any(tv[k] not in allowed[k] for k in tv):
        raise CodegenError(f"{spec.name}: bad dtype binding {tv}")

    S = {}
    for symbol in spec.new_dims:
        name = stmt.get("new_dims", {}).get(symbol)
        if name not in prog["dims"]:
            raise CodegenError(f"{spec.name}: missing dimension for {symbol}")
        S[symbol] = name
    arg_types = []
    for param, arg in zip(params, args):
        if arg not in env:
            raise CodegenError(f"{spec.name}: unknown or forward variable {arg}")
        local = _bind(param, env[arg], tv, S, allowed)
        if local is None:
            raise CodegenError(f"{spec.name}: {arg}:{env[arg]} does not fit {param.name}")
        S.update(local)
        arg_types.append(env[arg])
    for param, arg in zip(params, args):
        producer = producers[arg]
        if param.fresh and producer["kind"] != "input":
            raise CodegenError(f"{spec.name}: {param.name} must be a fresh input")
        if param.domain is not None and producer.get("domain") != sym(param.domain, S):
            raise CodegenError(f"{spec.name}: {param.name} needs domain {param.domain}")

    D = {symbol: eval_dim(expr, prog["dims"]) for symbol, expr in S.items()}
    for param in params:
        for symbol in param.shape:
            value = eval_dim(sym(symbol, S), prog["dims"]) if is_derived(symbol) else D[symbol]
            if value is not None and value < param.min_extent:
                raise CodegenError(f"{spec.name}: {symbol}={value} < {param.min_extent}")
    for symbol in spec.new_dims:
        if D[symbol] < spec.new_dim_min:
            raise CodegenError(f"{spec.name}: {symbol} below minimum")
    if spec.check is not None and not spec.check(attrs, D, tv):
        raise CodegenError(f"{spec.name}: constraint failed for {D}")
    if spec.cost is not None and spec.cost(attrs, D) > cfg.max_flops:
        raise CodegenError(f"{spec.name}: exceeds the work budget")

    out_types = []
    for dtype, shape, extra in spec.outs(attrs, S, tv):
        count = elements(shape, prog["dims"])
        if count is not None and (count > cfg.max_elems or count < 0):
            raise CodegenError(f"{spec.name}: output has {count} elements")
        out_types.append(VType(dtype, tuple(shape), derive_props(spec.rule, arg_types, dtype, extra, attrs)))
    if len(out_types) != len(stmt.get("outs", [])):
        raise CodegenError(f"{spec.name}: output count mismatch")
    return out_types


def infer_input(stmt, library, prog, cfg):
    dtype = stmt.get("dtype")
    if dtype not in library.input_dtypes:
        raise CodegenError(f"input dtype {dtype} is not supported by {library.name}")
    shape = tuple(stmt.get("shape", ()))
    count = 1
    for expr in shape:
        value = eval_dim(expr, prog["dims"])
        if value is None or value < 0:
            raise CodegenError(f"input extent {expr} is invalid")
        count *= value
    if count > cfg.max_elems:
        raise CodegenError(f"input has {count} elements")
    domain = stmt.get("domain", "any")
    if domain.startswith("perm:") and (len(shape) != 1 or shape[0] != domain[5:]):
        raise CodegenError("a permutation must be a vector of its own length")
    recipe = stmt.get("data")
    if not isinstance(recipe, dict) or not isinstance(recipe.get("pat"), str):
        raise CodegenError("input has no data recipe")
    return VType(dtype, shape, domain_props(domain, dtype))


def infer(prog, library, cfg=None):
    """Type-check a whole program; returns ``{var: VType}`` or raises CodegenError."""
    cfg = cfg or Config()
    if prog.get("library") != library.name:
        raise CodegenError("library mismatch")
    for name, value in prog.get("dims", {}).items():
        if type(value) is not int or value < prog.get("dim_min", {}).get(name, 1):
            raise CodegenError(f"dimension {name}={value} is below its minimum")
    env = {}
    producers = _producers(prog)
    ops = 0
    for stmt in prog["stmts"]:
        if stmt.get("kind") == "input":
            if stmt["out"] in env:
                raise CodegenError(f"variable {stmt['out']} is defined twice")
            env[stmt["out"]] = infer_input(stmt, library, prog, cfg)
        elif stmt.get("kind") == "op":
            ops += 1
            try:
                out_types = infer_op(stmt, env, producers, prog, library, cfg)
            except CodegenError:
                raise
            except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
                # An op callback met attributes outside its intended combination.
                raise CodegenError(f"{stmt.get('op')}: invalid attributes ({error!r})") from error
            for out, vtype in zip(stmt["outs"], out_types):
                if out in env:
                    raise CodegenError(f"variable {out} is defined twice")
                env[out] = vtype
        else:
            raise CodegenError("unknown statement kind")
    if ops == 0:
        raise CodegenError("program has no library call")
    return env


def is_valid(prog, library, cfg=None):
    try:
        infer(prog, library, cfg)
        return True
    except (CodegenError, KeyError, TypeError, ValueError):
        return False


# ----------------------------------------------------------------------------
# generation (hole filling)
# ----------------------------------------------------------------------------

def empty_program(library):
    return {"codegen": CODEGEN_VERSION, "library": library.name, "dims": {},
            "dim_min": {}, "next_dim": 0, "next_var": 0, "stmts": []}


def _new_var(prog):
    name = f"v{prog['next_var']}"
    prog["next_var"] += 1
    return name


def _sample_attrs(spec, rng):
    # Round-trip through JSON so attributes look the same before and after a
    # seed is written (tuples become lists).
    return json.loads(json.dumps({name: rng.choice(list(values)) for name, values in spec.attrs.items()}))


def _sample_tvars(allowed, library, rng, fixed=None):
    return {
        name: (fixed or {}).get(name) or rng.choice(list(choices))
        for name, choices in allowed.items()
    }


def try_add_op(prog, library, spec, rng, cfg, position=None, env=None, degenerate=False,
               attrs=None):
    """Fill the holes of one call of ``spec`` and insert it.  Returns success."""
    position = len(prog["stmts"]) if position is None else position
    snapshot = json.dumps(prog)
    try:
        if env is None:
            prefix = dict(prog, stmts=prog["stmts"][:position])
            env = infer(prefix, library, cfg) if any(s["kind"] == "op" for s in prefix["stmts"]) \
                else _env_of_inputs(prefix, library, cfg)
        attrs = dict(attrs) if attrs is not None else _sample_attrs(spec, rng)
        params = spec.param_list(attrs)
        allowed = spec.tvar_space(attrs)
        tv, S, args, new_stmts = {}, {}, [], []
        new_dims = {}
        for symbol in spec.new_dims:
            new_dims[symbol] = new_dim(prog, rng, cfg, spec.new_dim_min, small=degenerate)
            S[symbol] = new_dims[symbol]
        for param in params:
            candidates = []
            if not param.fresh:
                for var, vtype in env.items():
                    if var in args:
                        continue
                    local = _bind(param, vtype, tv, S, allowed)
                    if local is not None:
                        candidates.append((var, local))
            if candidates and rng.random() < cfg.reuse_prob:
                # Prefer recent variables: they extend the dataflow chain.
                weights = [1.0 + i for i in range(len(candidates))]
                var, local = rng.choices(candidates, weights=weights, k=1)[0]
                S.update(local)
                tv.setdefault(param.tvar, env[var].dtype)
                args.append(var)
                continue
            dtype = tv.get(param.tvar)
            if dtype is None:
                options = [d for d in allowed[param.tvar] if d in library.input_dtypes]
                if not options:
                    raise CodegenError("no input dtype")
                dtype = rng.choice(options)
                tv[param.tvar] = dtype
            elif dtype not in library.input_dtypes:
                raise CodegenError("cannot create an input of this dtype")
            shape = []
            for symbol in param.shape:
                if is_derived(symbol):
                    expr = _derived(symbol, S)
                    if expr is None or expr == "?":
                        raise CodegenError("derived extent uses an unbound symbol")
                    shape.append(expr)
                    continue
                expr = S.get(symbol)
                if expr == "?":
                    raise CodegenError("fresh input cannot use a run-time extent")
                if expr is None:
                    expr = new_dim(prog, rng, cfg, param.min_extent, small=degenerate,
                                   hint=dict(param.hints).get(symbol))
                    S[symbol] = expr
                shape.append(expr)
            domain = sym(param.domain, S) if param.domain else choose_domain(param.needs, dtype, rng)
            var = _new_var(prog)
            new_stmts.append({
                "kind": "input", "out": var, "dtype": dtype, "shape": shape,
                "domain": domain,
                "data": sample_recipe(domain, dtype, rng, cfg, degenerate=degenerate
                                      and not domain.startswith(("index:", "perm:")),
                                      scalar=not shape),
            })
            env = dict(env)
            env[var] = VType(dtype, tuple(shape), domain_props(domain, dtype))
            args.append(var)
        for name, choices in allowed.items():
            if name not in tv:
                options = list(choices)
                tv[name] = rng.choice(options)
        outs = [_new_var(prog) for _ in spec.outs(attrs, S, tv)]
        stmt = {"kind": "op", "op": spec.name, "args": args, "outs": outs,
                "attrs": attrs, "tv": tv}
        if new_dims:
            stmt["new_dims"] = new_dims
        prog["stmts"][position:position] = new_stmts + [stmt]
        raise_dim_minimums(prog, library, infer(prog, library, cfg))
        return True
    except (CodegenError, KeyError, IndexError):
        restored = json.loads(snapshot)
        prog.clear()
        prog.update(restored)
        return False


def _env_of_inputs(prog, library, cfg):
    return {s["out"]: infer_input(s, library, prog, cfg) for s in prog["stmts"] if s["kind"] == "input"}


def raise_dim_minimums(prog, library, env):
    """Record the strictest minimum extent each dimension symbol takes part in,
    so that shape mutators sample only extents every consumer accepts."""
    for stmt in prog["stmts"]:
        if stmt["kind"] != "op":
            continue
        spec = library.ops[stmt["op"]]
        for param, arg in zip(spec.param_list(stmt["attrs"]), stmt["args"]):
            for expr in env[arg].shape:
                if expr in prog["dim_min"]:
                    prog["dim_min"][expr] = max(prog["dim_min"][expr], param.min_extent)
        for symbol in spec.new_dims:
            name = stmt["new_dims"][symbol]
            prog["dim_min"][name] = max(prog["dim_min"][name], spec.new_dim_min)
    if not library.allow_zero_dims:
        for name in prog["dim_min"]:
            prog["dim_min"][name] = max(prog["dim_min"][name], 1)


def enabled_ops(library, cfg):
    names = list(library.ops) if cfg.ops is None else list(cfg.ops)
    unknown = [n for n in names if n not in library.ops]
    if unknown or not names:
        raise ValueError(f"unsupported {library.name} codegen ops: {unknown}")
    return names


def generate(library, rng=None, cfg=None, first=None, n_ops=None, degenerate=None):
    """Generate one valid program.  ``first`` pins an API call that the program
    must contain: it is placed first when it can take fresh inputs, otherwise
    after producer calls that create the variables it needs (e.g. ifft needs
    an fft's complex output)."""
    rng = rng or random
    cfg = cfg or Config.from_env()
    names = enabled_ops(library, cfg)
    weights = [library.ops[n].weight for n in names]
    if degenerate is None:
        degenerate = rng.random() < cfg.degenerate

    def add_random():
        for _ in range(40):
            name = rng.choices(names, weights=weights, k=1)[0]
            if try_add_op(prog, library, library.ops[name], rng, cfg, degenerate=degenerate):
                return True
        return False

    for _ in range(50):
        prog = empty_program(library)
        target = n_ops or rng.randint(1, cfg.max_ops)
        if first:
            placed = False
            for _ in range(max(target, 4) + 4):
                if any(try_add_op(prog, library, library.ops[first], rng, cfg, degenerate=degenerate)
                       for _ in range(10)):
                    placed = True
                    break
                add_random()
            if not placed:
                continue
        while sum(s["kind"] == "op" for s in prog["stmts"]) < target:
            if not add_random():
                break
        if any(s["kind"] == "op" for s in prog["stmts"]):
            infer(prog, library, cfg)
            return prog
    raise CodegenError(f"could not generate a {library.name} program with {first}")


# ----------------------------------------------------------------------------
# rendering
# ----------------------------------------------------------------------------

def leaves(prog):
    used = {arg for stmt in prog["stmts"] if stmt["kind"] == "op" for arg in stmt["args"]}
    return [
        out
        for stmt in prog["stmts"] if stmt["kind"] == "op"
        for out in stmt["outs"] if out not in used
    ]


def _fmt_float(value):
    return repr(float(value))


def render_data(prog):
    lines = [f"DIM {name} {value}" for name, value in sorted(prog["dims"].items())]
    for stmt in prog["stmts"]:
        if stmt["kind"] != "input":
            continue
        recipe = stmt["data"]
        post, bound = data_post(stmt["domain"], stmt["dtype"], prog["dims"])
        overrides = [item for pair in recipe.get("ov", []) for item in (int(pair[0]), str(pair[1]))]
        values = [str(v) for v in recipe.get("vals", [])]
        fields = ["BUF", stmt["out"], recipe["pat"], str(int(recipe.get("seed", 0)) & (2**64 - 1)),
                  _fmt_float(recipe.get("a", 0.0)), _fmt_float(recipe.get("b", 0.0)),
                  str(int(recipe.get("k", 0))), post, _fmt_float(bound),
                  str(len(overrides) // 2), *map(str, overrides), str(len(values)), *values]
        lines.append(" ".join(fields))
    return "\n".join(lines)


def render(prog, library, cfg=None, inline_shapes=None):
    """Render the program to one self-describing C++/CUDA source file."""
    env = infer(prog, library, cfg or Config(max_elems=1 << 62, max_flops=1 << 62))
    if inline_shapes is None:
        inline_shapes = os.environ.get("FUZZ3_CODEGEN_INLINE_SHAPES", "0") == "1"
    from Fuzz3.codegen.prelude import COMMON_MAIN, COMMON_PRELUDE

    calls = [s["op"] for s in prog["stmts"] if s["kind"] == "op"]
    body = []
    for stmt in prog["stmts"]:
        if stmt["kind"] == "input":
            extents = [extent_code(expr, prog["dims"], inline_shapes) for expr in stmt["shape"]]
            body.append(library.emit_input(library, stmt["out"], stmt["dtype"], extents))
        else:
            spec = library.ops[stmt["op"]]
            emitter = Emit(library, prog, stmt, [env[a] for a in stmt["args"]],
                           [env[o] for o in stmt["outs"]], inline_shapes)
            body.append(f"// {stmt['op']} {json.dumps(stmt['attrs'], sort_keys=True)}")
            body.append(spec.emit(emitter))
    for var in leaves(prog):
        body.append(library.emit_output(library, var, env[var]))
    code = "\n".join("    " + line for chunk in body for line in chunk.splitlines())
    ir = json.dumps(prog, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return (
        f"// fuzz3-codegen v{CODEGEN_VERSION} library={library.name} calls={','.join(calls)}\n"
        f"{IR_BEGIN}\n{ir}\n{IR_END}\n"
        f"{COMMON_PRELUDE}\n{library.prelude}\n"
        f"static void fz_program(fz::Out& fz_out) {{\n{code}\n}}\n"
        f"{COMMON_MAIN}\n"
        f"{DATA_BEGIN}\n{render_data(prog)}\n{DATA_END}\n"
    )


def parse_seed(text):
    """Return the IR embedded in a rendered seed, or None."""
    start = text.find(IR_BEGIN)
    end = text.find(IR_END)
    if start < 0 or end < start:
        return None
    try:
        prog = json.loads(text[start + len(IR_BEGIN):end])
    except json.JSONDecodeError:
        return None
    return prog if isinstance(prog, dict) and prog.get("codegen") == CODEGEN_VERSION else None


def split_seed(text):
    """Split a rendered seed into (code without IR/data blocks, data block)."""
    data = ""
    start, end = text.find(DATA_BEGIN), text.find(DATA_END)
    if 0 <= start < end:
        data = text[start + len(DATA_BEGIN):end].strip() + "\n"
        text = text[:start] + text[end + len(DATA_END):]
    start, end = text.find(IR_BEGIN), text.find(IR_END)
    if 0 <= start < end:
        text = text[:start] + text[end + len(IR_END):]
    return text, data
