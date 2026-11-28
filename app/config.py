"""Runtime settings: values saved from the UI (SQLite) override env vars.

`create_app` calls `load()` with the persisted settings on startup, so values
saved on the Settings page survive restarts. Blank values are never stored, so
an empty field in the UI means "fall back to the process environment" (.env via
compose / exported vars) or the built-in default.
"""

import os

_overrides: dict[str, str] = {}


def load(values: dict[str, str]) -> None:
    global _overrides
    _overrides = dict(values)


def get(name: str, default: str = "") -> str:
    if name in _overrides:
        return _overrides[name]
    return os.environ.get(name, default)


def set_values(values: dict[str, str]) -> None:
    _overrides.update(values)


def snapshot() -> dict[str, str]:
    return dict(_overrides)


def restore(values: dict[str, str]) -> None:
    global _overrides
    _overrides = dict(values)
