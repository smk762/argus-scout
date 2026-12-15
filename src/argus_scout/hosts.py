"""The ``allow_hosts`` entry for a configured URL, shared by the sources, the channels and the Prometheus client."""

from __future__ import annotations

from urllib.parse import urlsplit


def allow_host(url: str) -> str:
    """The ``scheme://host:port`` entry for ``allow_hosts`` that lets a fetch reach the configured URL itself.

    The scheme is pinned too (argus-cortex 0.20, cortex#302): a redirect from ``http://host:port`` to
    ``https://host:port``, or back, is another origin and must pass the public-address rule.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port or (443 if scheme == "https" else 80)
    return f"{scheme}://[{host}]:{port}" if ":" in host else f"{scheme}://{host}:{port}"
