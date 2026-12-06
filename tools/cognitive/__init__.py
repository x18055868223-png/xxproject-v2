"""Stable Cognitive Freedom Boundary for Astra initial-deal & EV plugins.

Cognitive models (e.g. FHS priors, Bayesian posterior touch estimators, EV scorers,
or custom prompt renderers) implement `CognitivePlugin` without modifying any execution,
sealing, SSE transport, or deal-runner infrastructure.
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable


@runtime_checkable
class CognitivePlugin(Protocol):
    name: str
    version: str
    include_cognitive_notes: bool

    def system_prompt(self, context: Mapping[str, Any]) -> str: ...

    def render_evidence(self, source: Mapping[str, Any], context: Mapping[str, Any]) -> str: ...


_REGISTRY: dict[str, CognitivePlugin] = {}


def register_plugin(plugin: CognitivePlugin) -> CognitivePlugin:
    _REGISTRY[plugin.name] = plugin
    return plugin


def get_plugin(name: str = "default_v1") -> CognitivePlugin:
    if "default_v1" not in _REGISTRY:
        from . import default_v1  # noqa: F401
    if name not in _REGISTRY and isinstance(name, str) and name.isidentifier():
        mod_name = f"{__name__}.{name}"
        try:
            importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name != mod_name:
                raise
    if name not in _REGISTRY:
        raise KeyError(f"unknown cognitive plugin: {name!r}")
    return _REGISTRY[name]


def load_cognitive_spec(spec_path: Path) -> dict[str, Any]:
    return json.loads(spec_path.read_bytes().decode("utf-8"))
