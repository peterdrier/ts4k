"""Make a split package behave like the single module it replaced.

``ts4k.commands`` and ``ts4k.cli`` were single modules, and callers and tests
patch names on them (``monkeypatch.setattr(commands, "_make_adapter", fake)``).
The code that runs now lives in submodules, each with its own globals, so a
plain package attribute would no longer reach it.  :func:`install` gives the
package a module type whose ``setattr`` also rebinds the name in every loaded
submodule that defines or imports it — one namespace, as before the split.
"""

from __future__ import annotations

import sys
import types


class _PropagatingPackage(types.ModuleType):
    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        prefix = self.__name__ + "."
        # The import system binds each submodule on its package; those
        # bindings are not patches.
        if isinstance(value, types.ModuleType) and value.__name__.startswith(prefix):
            return
        for key, sub in list(sys.modules.items()):
            if key.startswith(prefix) and sub is not None and name in vars(sub):
                setattr(sub, name, value)


def install(package_name: str) -> None:
    """Propagate attribute writes on *package_name* to its submodules."""
    sys.modules[package_name].__class__ = _PropagatingPackage
