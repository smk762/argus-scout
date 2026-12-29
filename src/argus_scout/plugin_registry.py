"""Shared entry-point loading for source and channel plugins.

Both registries take built-in kinds, then every plugin in their entry-point group. A plugin that fails to
import, takes a built-in name, or fails its kind check is an error for that kind only.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from importlib.metadata import EntryPoint, entry_points
from typing import Any, Protocol

import structlog
from pydantic import ValidationError

log = structlog.get_logger(__name__)


class KindRegistry(Protocol):
    kinds: dict[str, Any]
    errors: dict[str, str]


def format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"])
        msg = "unknown key" if err["type"] == "extra_forbidden" else err["msg"].removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


def load_kind_registry(
    registry: KindRegistry,
    *,
    builtins: dict[str, Any],
    group: str,
    eps: Iterable[EntryPoint] | None,
    check: Callable[[str, Any], Any],
    failed_event: str,
) -> None:
    """Fill ``registry`` with ``builtins`` plus every plugin in ``group`` (or ``eps`` when given)."""
    registry.kinds = dict(builtins)
    for ep in entry_points(group=group) if eps is None else eps:
        try:
            obj = ep.load()
        except Exception as exc:  # noqa: BLE001 — any import failure disables that plugin only
            registry.errors[ep.name] = f"{ep.value} failed to load: {type(exc).__name__}: {exc}"
            log.warning(failed_event, kind=ep.name, error=registry.errors[ep.name])
            continue
        if ep.name in builtins:
            if obj is not builtins[ep.name]:
                registry.errors[ep.name] = f"{ep.value} ignored: {ep.name!r} is a built-in kind"
                log.warning(failed_event, kind=ep.name, error=registry.errors[ep.name])
            continue
        if ep.name in registry.kinds:
            registry.errors[ep.name] = f"{ep.value} ignored: kind {ep.name!r} is already provided"
            continue
        try:
            registry.kinds[ep.name] = check(ep.name, obj)
        except Exception as exc:  # noqa: BLE001
            registry.errors[ep.name] = f"{ep.value}: {exc}"
            log.warning(failed_event, kind=ep.name, error=registry.errors[ep.name])
