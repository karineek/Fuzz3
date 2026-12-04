"""Grammar-based generator of raw C++/CUDA programs for GPU libraries.

See ``Fuzz3/codegen/README.md``.  Public entry points:

* :func:`library` returns the API grammar of thrust, arrayfire or cutlass;
* :func:`Fuzz3.codegen.core.generate` fills a program's holes;
* :func:`Fuzz3.codegen.core.render` turns the IR into a seed (.cu source);
* :mod:`Fuzz3.codegen.mutate` holds the IR-level mutators.
"""

from importlib import import_module

LIBRARIES = ("thrust", "arrayfire", "cutlass")


def library(name):
    name = (name or "").strip().lower()
    if name not in LIBRARIES:
        raise ValueError(f"unsupported codegen library: {name}")
    return import_module(f"Fuzz3.codegen.{name}").LIBRARY
