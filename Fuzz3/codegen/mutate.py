"""IR-level mutators for codegen seeds.

Each mutator parses the IR embedded in a rendered seed, changes one hole and
re-checks every constraint with :func:`infer`; it returns the re-rendered seed
or None when no valid mutant was found.  Value-only mutators change just the
FUZZ3-DATA block, so the runner reuses the compiled binary.
"""

from __future__ import annotations

import copy
import json
import random

from Fuzz3.codegen import library as get_library
from Fuzz3.codegen.core import (
    BOUNDARY_INDICES,
    FLOAT_DTYPES,
    INT_DTYPES,
    SUBNORMAL_SPECIALS,
    CodegenError,
    Config,
    enabled_ops,
    eval_dim,
    infer,
    is_float,
    parse_seed,
    raise_dim_minimums,
    render,
    sample_extent,
    sample_recipe,
    special_override,
    try_add_op,
)

ATTEMPTS = 20


def _load(text):
    prog = parse_seed(text)
    if prog is None:
        return None, None
    try:
        library = get_library(prog.get("library"))
    except ValueError:
        return None, None
    return prog, library


def _finish(prog, library, cfg):
    try:
        env = infer(prog, library, cfg)
    except (CodegenError, KeyError, TypeError, ValueError):
        return None
    raise_dim_minimums(prog, library, env)
    return render(prog, library)


def _retry(text, change, rng=None, cfg=None):
    """Apply ``change(prog, library, rng, cfg)`` to fresh copies until valid."""
    rng = rng or random
    cfg = cfg or Config.from_env()
    original, library = _load(text)
    if original is None:
        return None
    for _ in range(ATTEMPTS):
        prog = copy.deepcopy(original)
        try:
            if change(prog, library, rng, cfg) is False:
                continue
        except (CodegenError, KeyError, IndexError, ValueError):
            continue
        result = _finish(prog, library, cfg)
        if result is not None and result != text:
            return result
    return None


def _inputs(prog, predicate=None):
    return [s for s in prog["stmts"] if s["kind"] == "input" and (predicate is None or predicate(s))]


def _ops(prog):
    return [s for s in prog["stmts"] if s["kind"] == "op"]


def _extent_count(prog, stmt):
    count = 1
    for expr in stmt["shape"]:
        count *= eval_dim(expr, prog["dims"]) or 0
    return count


# ---------------------------------------------------------------------------
# value mutators (data block only)
# ---------------------------------------------------------------------------

def _value(prog, library, rng, cfg):
    stmt = rng.choice(_inputs(prog))
    recipe = stmt["data"]
    choice = rng.randrange(5)
    if choice == 0:
        recipe["seed"] = rng.getrandbits(32)
    elif choice == 1:
        fresh = sample_recipe(stmt["domain"], stmt["dtype"], rng, cfg, scalar=not stmt["shape"])
        fresh["ov"] = recipe.get("ov", [])
        stmt["data"] = fresh
    elif choice == 2:
        factor = rng.choice((2.0, 0.5, -1.0, 1024.0, 1 / 1024.0))
        recipe["a"] = float(recipe.get("a", 0.0)) * factor
        recipe["b"] = float(recipe.get("b", 0.0)) * factor
    elif choice == 3 and recipe.get("ov"):
        recipe["ov"].pop(rng.randrange(len(recipe["ov"])))
    else:
        recipe["k"] = rng.choice((0, 1, 2, 3, 7, 50, 500, 1000))


def _special(prog, library, rng, cfg):
    """Plant special values (±0, subnormals, extremes, inf/NaN where allowed)
    at warp/block boundary indices."""
    stmt = rng.choice(_inputs(prog))
    count = max(1, _extent_count(prog, stmt))
    recipe = stmt["data"]
    recipe.setdefault("ov", [])
    for _ in range(rng.choice((1, 1, 2, 4))):
        index = rng.choice(BOUNDARY_INDICES + (count - 1, count // 2, count))
        recipe["ov"].append(special_override(rng, stmt["dtype"], stmt["domain"], cfg, index=index))
    del recipe["ov"][:-16]


def _subnormal(prog, library, rng, cfg):
    candidates = _inputs(prog, lambda s: is_float(s["dtype"]))
    if not candidates:
        return False
    stmt = rng.choice(candidates)
    recipe = stmt["data"]
    if rng.random() < 0.5:
        stmt["data"] = {"pat": "subnormal", "seed": rng.getrandbits(32), "a": 0.0, "b": 0.0,
                        "k": 0, "ov": recipe.get("ov", [])}
    else:
        count = max(1, _extent_count(prog, stmt))
        recipe.setdefault("ov", [])
        for index in rng.sample(range(count), min(count, rng.choice((1, 4, 16)))):
            recipe["ov"].append([index, rng.choice(SUBNORMAL_SPECIALS)])
        del recipe["ov"][:-32]


def _domain(prog, library, rng, cfg):
    """Loosen or tighten a value domain; infer rejects it if a consumer needs more."""
    candidates = _inputs(prog, lambda s: not s["domain"].startswith(("index:", "perm:")))
    if not candidates:
        return False
    stmt = rng.choice(candidates)
    options = ("any", "ordered", "bounded", "sorted_less", "sorted_greater") if is_float(stmt["dtype"]) \
        else ("any", "bounded", "sorted_less", "sorted_greater")
    stmt["domain"] = rng.choice([d for d in options if d != stmt["domain"]])


# ---------------------------------------------------------------------------
# shape mutators
# ---------------------------------------------------------------------------

def _resample_dims(prog, rng, cfg, names, weird=True, off_by_one=False):
    hints = prog.get("dim_hint", {})
    for name in names:
        minimum = prog["dim_min"].get(name, 1)
        if off_by_one:
            prog["dims"][name] = max(minimum, prog["dims"][name] + rng.choice((-1, 1)))
        elif name in hints and rng.random() < 0.9:
            prog["dims"][name] = rng.choice([v for v in hints[name] if v >= minimum] or [minimum])
        else:
            prog["dims"][name] = sample_extent(rng, minimum, weird=weird, allow_zero=cfg.allow_zero)


def _used_dims(prog):
    names = set()
    for stmt in prog["stmts"]:
        for expr in stmt.get("shape", []):
            names.update(n for n in prog["dims"] if n in expr)
        names.update(stmt.get("new_dims", {}).values())
    return sorted(names)


def _weird_shape(prog, library, rng, cfg):
    names = _used_dims(prog)
    if not names:
        return False
    picked = names if rng.random() < 0.3 else rng.sample(names, rng.randint(1, len(names)))
    _resample_dims(prog, rng, cfg, picked, weird=True)


def _off_by_one(prog, library, rng, cfg):
    names = _used_dims(prog)
    if not names:
        return False
    _resample_dims(prog, rng, cfg, [rng.choice(names)], off_by_one=True)


# ---------------------------------------------------------------------------
# structural mutators
# ---------------------------------------------------------------------------

def _attr(prog, library, rng, cfg):
    ops = [s for s in _ops(prog) if any(len(v) > 1 for v in library.ops[s["op"]].attrs.values())]
    if not ops:
        return False
    stmt = rng.choice(ops)
    spec = library.ops[stmt["op"]]
    name = rng.choice([n for n, v in spec.attrs.items() if len(v) > 1])
    current = json.dumps(stmt["attrs"][name])
    stmt["attrs"][name] = json.loads(json.dumps(
        rng.choice([v for v in spec.attrs[name] if json.dumps(v) != current])))
    # Attributes may change the parameter dtypes (e.g. CUTLASS element types).
    allowed = spec.tvar_space(stmt["attrs"])
    for tvar, choices in allowed.items():
        if stmt["tv"].get(tvar) not in choices:
            return False


def _insert_op(prog, library, rng, cfg):
    names = enabled_ops(library, cfg)
    if len(_ops(prog)) >= max(cfg.max_ops, 1) * 2:
        return False
    position = rng.randint(0, len(prog["stmts"]))
    name = rng.choices(names, weights=[library.ops[n].weight for n in names], k=1)[0]
    return try_add_op(prog, library, library.ops[name], rng, cfg, position=position) or False


def _delete_op(prog, library, rng, cfg):
    ops = _ops(prog)
    if len(ops) < 2:
        return False
    victim = rng.choice(ops)
    dead = set(victim["outs"])
    kept = []
    for stmt in prog["stmts"]:
        if stmt is victim:
            continue
        if stmt["kind"] == "op" and dead & set(stmt["args"]):
            dead.update(stmt["outs"])
            continue
        kept.append(stmt)
    used = {a for s in kept if s["kind"] == "op" for a in s["args"]}
    prog["stmts"] = [s for s in kept if s["kind"] == "op" or s["out"] in used]
    if not _ops(prog):
        return False


def _dtype(prog, library, rng, cfg):
    """Retype every input of one dtype (keeps shared dtype variables consistent)."""
    inputs = _inputs(prog)
    old = rng.choice(inputs)["dtype"]
    family = FLOAT_DTYPES if is_float(old) else INT_DTYPES
    options = [d for d in library.input_dtypes if d in family and d != old]
    if not options:
        return False
    new = rng.choice(options)
    for stmt in inputs:
        if stmt["dtype"] == old:
            stmt["dtype"] = new
    for stmt in _ops(prog):
        for tvar, dtype in stmt["tv"].items():
            if dtype == old:
                stmt["tv"][tvar] = new


def _regenerate_suffix(prog, library, rng, cfg):
    """Keep a prefix of the program and fill the rest with new calls."""
    ops = _ops(prog)
    keep = rng.randrange(len(ops))
    cut = prog["stmts"].index(ops[keep]) + 1 if keep else 0
    kept = prog["stmts"][:cut]
    used = {a for s in kept if s["kind"] == "op" for a in s["args"]}
    prog["stmts"] = [s for s in kept if s["kind"] == "op" or s["out"] in used]
    names = enabled_ops(library, cfg)
    added = 0
    for _ in range(rng.randint(1, cfg.max_ops)):
        for _ in range(20):
            name = rng.choices(names, weights=[library.ops[n].weight for n in names], k=1)[0]
            if try_add_op(prog, library, library.ops[name], rng, cfg):
                added += 1
                break
    return bool(added) or None


MUTATIONS = {
    "value": _value,
    "special_value": _special,
    "subnormal": _subnormal,
    "domain": _domain,
    "weird_shape": _weird_shape,
    "off_by_one": _off_by_one,
    "attr": _attr,
    "insert_op": _insert_op,
    "delete_op": _delete_op,
    "dtype": _dtype,
    "regenerate": _regenerate_suffix,
}


def mutate(text, kind, rng=None, cfg=None):
    return _retry(text, MUTATIONS[kind], rng, cfg)


def mutate_any(text, rng=None, cfg=None):
    rng = rng or random
    kinds = list(MUTATIONS)
    rng.shuffle(kinds)
    for kind in kinds:
        result = mutate(text, kind, rng, cfg)
        if result is not None:
            return result
    return None
