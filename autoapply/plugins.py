"""Optional plugins: local Python packages that extend the bot without changing its code.

A plugin is a folder with ``__init__.py`` in ``./plugins/`` or ``./private/`` (both are git-ignored except
``plugins/README.md``), or a path / module name listed in ``AUTOAPPLY_PLUGINS`` (comma-separated). It defines::

    def register(hooks: Hooks, cfg) -> None:
        hooks.search_providers["mysearch"] = my_search      # async (finder, query) -> [{"title", "url", "snippet"}]
        hooks.model_finder = my_model_finder                 # async (finder, text, title) -> dict | None
        hooks.model_request_params.append(my_params)         # (api_base, force_search) -> dict | None
        hooks.source_kinds["mykind"] = MySource              # a sources.base.Source subclass
        hooks.checks.append(lambda core: ["my plugin: ok"])  # lines for `./run.sh check`

Plugins are your own code running with the bot's permissions — install only code you trust, and make sure
what it does is allowed by the terms of the sites it touches. ``AUTOAPPLY_PLUGINS=off`` disables all plugins.
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import ROOT

log = logging.getLogger("plugins")

PLUGIN_DIRS = ("plugins", "private")


@dataclass
class Hooks:
    # extra web search providers: name → async fn(finder, query) -> list[{"title", "url", "snippet"}]
    search_providers: dict[str, Callable] = field(default_factory=dict)
    # replaces the built-in background "search model" step: async fn(finder, text, title) -> dict | None
    model_finder: Callable | None = None
    # extra request parameters for the search model: fn(api_base, force_search) -> dict | None
    model_request_params: list[Callable] = field(default_factory=list)
    # search the web for the original posting even when the source keeps contacts behind a paywall
    search_when_paywalled: bool = False
    # extra source kinds for SOURCES: kind → Source subclass
    source_kinds: dict[str, Any] = field(default_factory=dict)
    # fn(core) -> list[str]: lines for `./run.sh check`
    checks: list[Callable] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


_HOOKS: Hooks | None = None


def _candidates() -> list[tuple[str, Path | str]]:
    env = (os.environ.get("AUTOAPPLY_PLUGINS") or "").strip()
    found: list[tuple[str, Path | str]] = []
    for d in PLUGIN_DIRS:
        base = ROOT / d
        if base.is_dir():
            for p in sorted(base.iterdir()):
                if p.is_dir() and (p / "__init__.py").exists() and not p.name.startswith((".", "_")):
                    found.append((p.name, p))
    for item in filter(None, (x.strip() for x in env.split(","))):
        path = Path(os.path.expanduser(item))
        if not path.is_absolute():
            path = ROOT / path
        if path.exists():
            found.append((path.stem if path.is_file() else path.name, path))
        else:
            found.append((item, item))  # an importable module name
    return found


def _import(name: str, where: Path | str):
    if isinstance(where, str):
        return importlib.import_module(where)
    init = where / "__init__.py" if where.is_dir() else where
    mod_name = f"autoapply_plugin_{name}"
    spec = importlib.util.spec_from_file_location(
        mod_name, init, submodule_search_locations=[str(where)] if where.is_dir() else None)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {where}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def load(cfg, force: bool = False) -> Hooks:
    """Loads plugins once per process. → the shared Hooks."""
    global _HOOKS
    if _HOOKS is not None and not force:
        return _HOOKS
    hooks = Hooks()
    env = (os.environ.get("AUTOAPPLY_PLUGINS") or "").strip().lower()
    enabled = (cfg.get("plugins") or {}).get("enabled", True) if hasattr(cfg, "get") else True
    if env in ("off", "0", "false", "no", "none") or not enabled:
        _HOOKS = hooks
        return hooks
    for name, where in _candidates():
        try:
            module = _import(name, where)
            register = getattr(module, "register", None)
            if not callable(register):
                raise ImportError("no register(hooks, cfg) function")
            register(hooks, cfg)
            hooks.names.append(getattr(module, "PLUGIN_NAME", name))
            log.info("plugin loaded: %s", name)
        except Exception as e:  # a broken plugin must not stop the bot
            log.warning("plugin %s not loaded: %s", name, e)
            hooks.errors.append(f"{name}: {e}")
    _HOOKS = hooks
    return hooks


def get() -> Hooks:
    return _HOOKS or Hooks()
