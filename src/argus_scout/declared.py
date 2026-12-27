"""Every environment variable scout reads, declared once (argus-cortex ADR-0010).

``argus-scout init``'s ``.env.example`` (``examples/env.example``) is generated from :data:`SETTINGS` and the
quickstart's from :data:`QUICKSTART_SETTINGS`, by ``make env-example``; CI fails when either is stale.

Most of scout's configuration is ``scout.yaml``, not the environment, and that file *names* the variables its secrets
are in. So a secret's name is the operator's choice, and the ones declared here are the default (``server.token_env``)
and those the examples and docs use. :func:`secret_setting` maps a name found in ``scout.yaml`` to its declaration:

* a declared name (``ARGUS_SCOUT_API_TOKEN``) is read with its old name (``SCOUT_API_TOKEN``) as a fallback;
* any other name, an old one included, is read exactly as written.

Scout's own variables are ``ARGUS_SCOUT_<NAME>``. What keeps its name is shared by the suite: ``ARGUS_GPU_*``, the
peers' ``ARGUS_<PEER>_URL`` and ``ARGUS_PLAIN_HTTP_KEY_HOSTS``, which argus-cortex reads for scout.
"""

from __future__ import annotations

from collections.abc import Collection

from argus_cortex.settings import Setting, service_env

_SECRETS = "Secrets scout.yaml names"
_GPU = "GPU leases (services.llm.gpu): host-wide, better kept in the suite file"
_PEERS = "Suite-wide service URLs and hosts: better kept in the suite file"


def _scout(name: str, help: str, *, secret: bool = False, section: str = "") -> Setting:  # noqa: A002 - Setting's name
    """``ARGUS_SCOUT_<name>``, still read under the bare ``SCOUT_<name>`` it had before."""
    return Setting(service_env("scout", name), help, aliases=(f"SCOUT_{name}",), secret=secret, section=section)


# The path of scout.yaml. It describes one container (a path in the shared suite file would reach every scout on the
# host), so `serve --config` reads it from the process environment only, and it is left out of SETTINGS: the .env
# those render is found beside scout.yaml, too late to say where scout.yaml is.
CONFIG = _scout("CONFIG", "The scout.yaml `argus-scout serve` loads when --config is not given.")

API_TOKEN = _scout(
    "API_TOKEN",
    "Bearer token for write routes (server.token_env). Unset: every write is refused. Writes also stay refused while\n"
    "server.read_only is true, so set this, set read_only: false in scout.yaml, then restart scout.\n"
    "Generate one with: python3 -c 'import secrets; print(secrets.token_urlsafe(32))'",
    secret=True,
    section=_SECRETS,
)
CI_TOKEN = _scout(
    "CI_TOKEN",
    "A webhook source's own token, if one names it (sources[].token_env).",
    secret=True,
    section=_SECRETS,
)
BACKUPS_AUTH = _scout(
    "BACKUPS_AUTH",
    "What a json_poll source sends in its auth_header, if one names it (sources[].auth_env): the whole header value,\n"
    "e.g. Bearer <TOKEN>.",
    secret=True,
    section=_SECRETS,
)
LLM_API_KEY = _scout(
    "LLM_API_KEY", "Hosted LLM backends only (services.llm.api_key_env).", secret=True, section=_SECRETS
)
ECHO_TOKEN = _scout(
    "ECHO_TOKEN",
    "Speaking in an argus-echo clone that has an owner (services.echo.token_env).",
    secret=True,
    section=_SECRETS,
)
MASK_TOKEN = _scout(
    "MASK_TOKEN",
    "A proxy in front of argus-mask, if a mask channel names it (channels[].token_env).",
    secret=True,
    section=_SECRETS,
)
CHAT_TOKEN = _scout(
    "CHAT_TOKEN",
    "A webhook channel's bearer token, if one names it (channels[].token_env).",
    secret=True,
    section=_SECRETS,
)
CHAT_SECRET = _scout(
    "CHAT_SECRET",
    "A webhook channel's HMAC-SHA256 signing key, if one names it (channels[].secret_env).",
    secret=True,
    section=_SECRETS,
)

GPU_BROKER_URL = Setting(
    "ARGUS_GPU_BROKER_URL",
    "The GPU broker, e.g. http://<GPU_BROKER_HOST>:8120. This and the token are all it needs.",
    section=_GPU,
)
GPU_BROKER_TOKEN = Setting("ARGUS_GPU_BROKER_TOKEN", "The broker's caller token.", secret=True, section=_GPU)
GPU_COORDINATOR = Setting(
    "ARGUS_GPU_COORDINATOR",
    "With no broker, `lease` shares the GPU through a host lock instead. Leave it unset when the broker is set.",
    example="lease",
    section=_GPU,
)
GPU_LEASE_TIMEOUT_S = Setting(
    "ARGUS_GPU_LEASE_TIMEOUT_S",
    "Seconds to wait for the GPU; past this the report uses its template.",
    example="300",
    section=_GPU,
)

XTTS_URL = Setting(
    "ARGUS_XTTS_URL",
    "argus-echo's XTTS engine, e.g. http://<ECHO_HOST>:8141. Read when services.echo has peer: xtts and no url.",
    section=_PEERS,
)
TTS_URL = Setting(
    "ARGUS_TTS_URL",
    "argus-echo's Qwen3-TTS engine, e.g. http://<ECHO_HOST>:8142. Read when services.echo has peer: tts and no url.",
    section=_PEERS,
)
MASK_URL = Setting(
    "ARGUS_MASK_URL",
    "argus-mask, e.g. http://<MASK_HOST>:8109. Read when a mask channel has no url.",
    section=_PEERS,
)
PLAIN_HTTP_KEY_HOSTS = Setting(
    "ARGUS_PLAIN_HTTP_KEY_HOSTS",
    "Comma-separated hosts a token may be sent to over plain http. Any other needs https, or http to loopback.",
    section=_PEERS,
)

SETTINGS = (
    API_TOKEN,
    CI_TOKEN,
    BACKUPS_AUTH,
    LLM_API_KEY,
    ECHO_TOKEN,
    MASK_TOKEN,
    CHAT_TOKEN,
    CHAT_SECRET,
    GPU_BROKER_URL,
    GPU_BROKER_TOKEN,
    GPU_COORDINATOR,
    GPU_LEASE_TIMEOUT_S,
    XTTS_URL,
    TTS_URL,
    MASK_URL,
    PLAIN_HTTP_KEY_HOSTS,
)
"""What a ``.env`` beside ``scout.yaml`` may set."""

QUICKSTART_SETTINGS = (API_TOKEN, CI_TOKEN)
"""The ones the quickstart's ``scout.yaml`` uses."""

_BY_NAME = {setting.name: setting for setting in SETTINGS}


def secret_setting(name: str) -> Setting | str:
    """The declared setting called ``name``, else ``name`` itself. An old name is not mapped to its new one: a
    ``scout.yaml`` that names a variable gets that variable. ``argus_cortex.auth.bearer`` takes either."""
    return _BY_NAME.get(name, name)


def shadowed(name: str, present: Collection[str]) -> bool:
    """Whether ``name``, or a declared setting's other name for it, is among the variables ``present``."""
    for setting in SETTINGS:
        names = (setting.name, *setting.aliases)
        if name in names:
            return any(other in present for other in names)
    return name in present
