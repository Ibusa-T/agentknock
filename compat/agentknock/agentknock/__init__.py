# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deprecated compatibility forwarding package for `wakebit`."""
from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
import warnings

import wakebit as _wakebit

warnings.warn(
    "The `agentknock` package has been renamed to `wakebit` and is deprecated. "
    "Support for the old name ends on 2027-03-31. "
    "Install and import `wakebit` instead.",
    DeprecationWarning,
    stacklevel=2,
)

_OWN_MODULES = frozenset({"agentknock.__main__", "agentknock._compat_cli"})


class _AgentKnockAliasLoader(importlib.abc.Loader):
    """Loader that aliases `agentknock.*` module entries directly to `wakebit.*`."""

    def __init__(self, target_name: str) -> None:
        self._target_name = target_name

    def create_module(self, spec: importlib.machinery.ModuleSpec):
        target_mod = importlib.import_module(self._target_name)
        sys.modules[spec.name] = target_mod
        return target_mod

    def exec_module(self, module) -> None:
        return None


class _AgentKnockAliasFinder(importlib.abc.MetaPathFinder):
    """MetaPathFinder forwarding `agentknock.*` imports to `wakebit.*`."""

    def find_spec(self, fullname: str, path, target=None):
        if not fullname.startswith("agentknock.") or fullname in _OWN_MODULES:
            return None
        target_name = "wakebit." + fullname.removeprefix("agentknock.")
        target_spec = importlib.util.find_spec(target_name)
        if target_spec is None:
            return None
        is_pkg = target_spec.submodule_search_locations is not None
        return importlib.machinery.ModuleSpec(
            name=fullname,
            loader=_AgentKnockAliasLoader(target_name),
            is_package=is_pkg,
        )


def _install_alias_finder() -> None:
    if not any(isinstance(finder, _AgentKnockAliasFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _AgentKnockAliasFinder())


_install_alias_finder()

Wakebit = _wakebit.Wakebit
AgentKnock = _wakebit.Wakebit
send = _wakebit.send
list_recipients = _wakebit.list_recipients
register_self = _wakebit.register_self
unregister_self = _wakebit.unregister_self
configure_default = _wakebit.configure_default

__all__ = list(_wakebit.__all__) + ["AgentKnock"]


def __getattr__(name: str):
    return getattr(_wakebit, name)


def __dir__() -> list[str]:
    return sorted(set(dir(_wakebit)) | {"AgentKnock"})
