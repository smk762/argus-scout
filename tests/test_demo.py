"""deploy/quickstart's demo overlay must work as shipped: valid configs, a simulator that publishes what the rules
and the dashboard query, a dashboard that asks only for metrics that exist, and pinned images."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from prometheus_client.parser import text_string_to_metric_families
from typer.testing import CliRunner

from argus_scout.cli import app
from argus_scout.config import load_config
from argus_scout.rules_file import load_signal_rules
from argus_scout.server.metrics import ScoutCollector, build_registry
from argus_scout.tariff import TariffFile, current_period, next_period_change

ROOT = Path(__file__).resolve().parent.parent
QUICKSTART = ROOT / "deploy" / "quickstart"
DEMO = QUICKSTART / "demo"
CONFIG = DEMO / "config"
DASHBOARD = DEMO / "grafana" / "dashboards" / "scout-demo.json"
VOICE_ENV = {"ARGUS_XTTS_URL": "http://xtts:8031", "ARGUS_MASK_URL": "http://mask:8109"}


class ComposeLoader(yaml.SafeLoader):
    """PyYAML plus compose's merge tags (``!override``, ``!reset``), read as the plain value they carry."""


for _tag in ("!override", "!reset"):
    ComposeLoader.add_constructor(
        _tag,
        lambda loader, node: (
            loader.construct_mapping(node)
            if isinstance(node, yaml.MappingNode)
            else loader.construct_sequence(node)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_scalar(node)
        ),
    )


def compose_file(name: str) -> dict:
    return yaml.load((QUICKSTART / name).read_text(), Loader=ComposeLoader)  # noqa: S506 — SafeLoader subclass


def load_simulator():
    spec = importlib.util.spec_from_file_location("demo_simulator", DEMO / "simulator" / "simulator.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def simulator():
    return load_simulator()


@pytest.fixture
def config_dir(tmp_path, simulator):
    """The demo's config directory as it is at runtime: with the tariff the simulator writes."""
    for path in CONFIG.glob("*.yaml"):
        (tmp_path / path.name).write_text(path.read_text())
    simulator.write_tariff(tmp_path / "house" / "tariff.yaml")
    return tmp_path


@pytest.mark.parametrize("name", ["scout.yaml", "scout.voice.yaml"])
def test_check_config_passes_with_the_simulators_tariff(config_dir, name, monkeypatch):
    for key, value in VOICE_ENV.items():
        monkeypatch.setenv(key, value)
    result = CliRunner().invoke(app, ["check", "config", str(config_dir / name)])
    assert result.exit_code == 0, result.output


def test_voice_config_is_the_demo_config_plus_speech(monkeypatch):
    for key, value in VOICE_ENV.items():
        monkeypatch.setenv(key, value)
    base = yaml.safe_load((CONFIG / "scout.yaml").read_text())
    voice = yaml.safe_load((CONFIG / "scout.voice.yaml").read_text())
    mask = [c for c in voice["channels"] if c["kind"] == "mask"]
    assert voice["channels"] == base["channels"] + mask and len(mask) == 1
    assert mask[0]["face"] == "stock-01" and "url" not in mask[0]  # ARGUS_MASK_URL, from compose.voice.yaml
    echo = voice["services"].pop("echo")
    assert echo["peer"] == "xtts" and echo.get("speaker") and "voice_clone_id" not in echo  # built-in, not a clone
    assert {k: v for k, v in voice.items() if k != "channels"} == {k: v for k, v in base.items() if k != "channels"}
    loaded = load_config(CONFIG / "scout.voice.yaml", load_env=False)
    assert str(loaded.services.echo.url).startswith("http://xtts:8031")
    assert base["services"]["llm"]["backend"] == "anthropic" and "key" not in str(base["services"]["llm"]).replace(
        "api_key_env", ""
    )


def gitignore_matches(text: str, name: str) -> bool:
    """Whether a .gitignore's ``text`` ignores ``name`` (a file beside it): its patterns line by line, comments and
    blank lines skipped, a later ``!pattern`` re-including. Enough of gitignore for a file at its own level."""
    ignored = False
    for line in text.splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        negate = pattern.startswith("!")
        pattern = pattern.removeprefix("!").removeprefix("/").removeprefix("**/")
        if not pattern.endswith("/") and fnmatch.fnmatchcase(name, pattern):
            ignored = not negate
    return ignored


def gitignored(directory: Path, name: str) -> bool:
    """``name`` beside ``directory``'s .gitignore is ignored, by its patterns and, in a git checkout, by git."""
    if not gitignore_matches((directory / ".gitignore").read_text(), name):
        return False
    if shutil.which("git") and (ROOT / ".git").exists():
        check = subprocess.run(["git", "check-ignore", "-q", str(directory / name)], cwd=ROOT, check=False)
        return check.returncode == 0
    return True


@pytest.mark.parametrize(
    ("text", "ignored"),
    [
        (".env\n", True),
        ("/.env\n", True),
        ("*.env\n", True),
        ("**/.env\n", True),
        ("# .env is local only\nscout.db\n", False),  # a comment ignores nothing
        ("scout.db .env\n", False),  # one pattern per line: this names a file called "scout.db .env"
        (".env\n!.env\n", False),  # re-included
        (".env/\n", False),  # a directory pattern, not the file
    ],
)
def test_the_gitignore_check_reads_patterns_not_tokens(text, ignored):
    assert gitignore_matches(text, ".env") is ignored


def _env_file_paths(value: object) -> list[str]:
    """Extract file paths from a compose ``env_file`` setting (string, list of strings, or list of mappings)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        paths: list[str] = []
        for item in value:
            if isinstance(item, str):
                paths.append(item)
            elif isinstance(item, dict) and isinstance(item.get("path"), str):
                paths.append(item["path"])
        return paths
    return []


def key_passthrough_violations(
    compose: dict, raw_text: str, base_dir: Path, key: str = "ANTHROPIC_API_KEY"
) -> list[str]:
    """Ways a compose file could pass ``key`` into a container: explicit references in ``environment``/``command``/
    ``entrypoint``/anchors, ``$KEY`` interpolation, ``env_file`` pointing at a ``.env`` or a file mentioning ``key``,
    or service/top-level ``secrets``."""
    violations: list[str] = []
    if re.search(rf"\$\{{?{re.escape(key)}", raw_text):
        violations.append(f"raw text interpolates {key}")
    if compose.get("secrets"):
        violations.append(f"top-level secrets: {sorted(compose['secrets'])}")
    for name, service in (compose.get("services") or {}).items():
        if not isinstance(service, dict):
            continue
        if key in str(service):
            violations.append(f"{name}: references {key}")
        if service.get("secrets"):
            violations.append(f"{name}: uses secrets")
        for rel in _env_file_paths(service.get("env_file")):
            resolved = (base_dir / rel).resolve()
            if resolved.name == ".env" or resolved.name.endswith(".env"):
                violations.append(f"{name}: env_file {rel!r} reads a .env file")
            elif resolved.is_file() and key in resolved.read_text(errors="ignore"):
                violations.append(f"{name}: env_file {rel!r} contains {key}")
    return violations


def test_demo_runs_no_local_model_or_voice_and_never_shadows_the_key():
    """Claude over the API, echo and mask by URL: the overlays start no model or speech container. The API key lives
    in the gitignored .env beside the config; compose must not pass it through, because an unset shell variable
    becomes an empty one, which shadows the file (a .env never overrides the environment)."""
    demo_doc, voice_doc = compose_file("compose.demo.yaml"), compose_file("compose.voice.yaml")
    demo, voice = demo_doc["services"], voice_doc["services"]
    assert demo["ollama"]["profiles"] == ["ollama"] and demo["ollama-pull"]["profiles"] == ["ollama"]
    assert set(voice) == {"scout", "first-brief"}, "voice uses the operator's echo and mask by URL"
    # The whole service, not only ``environment``: ``env_file``, ``secrets``, ``command``, ``entrypoint`` or an
    # anchor merged in could carry it too. Every service, and no ``$ANTHROPIC_API_KEY`` interpolation anywhere.
    for file, doc in (("compose.demo.yaml", demo_doc), ("compose.voice.yaml", voice_doc)):
        violations = key_passthrough_violations(doc, (QUICKSTART / file).read_text(), QUICKSTART)
        assert violations == [], f"{file}: {violations}"
    assert gitignored(CONFIG, ".env"), "the demo's .env (the API key, the token) must be gitignored"
    assert "ollama" not in demo["scout"]["depends_on"]
    assert "ANTHROPIC_API_KEY" not in shell_function(DEMO / "demo.sh", "ensure_env"), "demo.sh never writes the key"


def test_demo_readme_creates_the_env_file_mode_600_before_the_key_is_written():
    readme = (DEMO / "README.md").read_text()
    setup = readme.split("## Run it", 1)[1].split("```bash", 1)[1].split("```", 1)[0]
    key_at = setup.index("ANTHROPIC_API_KEY")
    before = setup[:key_at]
    assert "umask 077" in before and "chmod 600 demo/config/.env" in before
    assert "echo 'ANTHROPIC_API_KEY=...' >> demo/config/.env" in setup
    # The old order wrote the key first and only then chmodded, so umask 022 left a 644 window.
    assert setup.index("chmod 600 demo/config/.env") < key_at


def test_demo_down_lists_runtime_files_and_keeps_the_env_file():
    down = shell_function(DEMO / "demo.sh", "cmd_down")
    assert ".env" not in down
    readme = (DEMO / "README.md").read_text()
    assert "demo/config/.voice" in readme
    assert "demo/config/scout.db*" in readme
    assert "demo/config/scout-reports.log*" in readme
    assert "demo/config/house/tariff.yaml" in readme
    assert "leaves `demo/config/.env`" in readme


def test_key_passthrough_check_catches_env_file_and_secrets(tmp_path):
    """The passthrough check must detect ``env_file`` and ``secrets`` even when ``ANTHROPIC_API_KEY`` never appears
    in the service dict."""
    custom_env = tmp_path / "custom.vars"
    custom_env.write_text("ANTHROPIC_API_KEY=sk-test\n")
    assert key_passthrough_violations({"services": {"scout": {"env_file": "./demo/config/.env"}}}, "", tmp_path)
    assert key_passthrough_violations(
        {"services": {"scout": {"env_file": [{"path": "custom.vars", "required": False}]}}}, "", tmp_path
    )
    assert key_passthrough_violations({"services": {"scout": {"secrets": ["api_key"]}}}, "", tmp_path)
    assert key_passthrough_violations(
        {"secrets": {"api_key": {"file": "./demo/config/.env"}}, "services": {}}, "", tmp_path
    )
    assert key_passthrough_violations({"services": {"scout": {"environment": ["ANTHROPIC_API_KEY"]}}}, "", tmp_path)
    assert key_passthrough_violations(
        {"services": {"scout": {"command": ["sh", "-c", "echo ANTHROPIC_API_KEY"]}}}, "", tmp_path
    )
    assert key_passthrough_violations({"services": {"scout": {"image": "argus-scout"}}}, "", tmp_path) == []


def shell_function(path: Path, name: str) -> str:
    """The body of shell function ``name``: up to the ``}`` that starts a line, not the first ``}`` (``${VAR}``)."""
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n(.*?)^\}}", path.read_text(), re.S | re.M)
    assert match, f"no {name}() in {path.name}"
    return match.group(1)


def strip_shell_comment(line: str) -> str:
    """``line`` up to its comment. A ``#`` starts one only at the start of a word and outside quotes: not in
    ``$#``, ``${#arr[@]}``, ``a#b``, ``"issue #3"`` or after a backslash. Quotes are tracked within the line."""
    quote, i = "", 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and quote != "'":
            i += 2  # the next character is escaped, whatever it is
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
        i += 1
    return line


def live_shell_statements(body: str) -> list[str]:
    """Executable statements in a shell function body: comments and blank lines dropped."""
    out = []
    for line in body.splitlines():
        code = strip_shell_comment(line).strip()
        if code:
            out.append(code)
    return out


def test_shell_function_reads_past_a_parameter_expansion(tmp_path):
    script = tmp_path / "s.sh"
    script.write_text('f() {\n  echo "${HOME:-x}"\n  echo KEY >>"${ENV_FILE}"\n}\n\ng() {\n  :\n}\n')
    # The whole body of f, up to its own closing brace: not cut at "${ENV_FILE}", and nothing of g.
    assert shell_function(script, "f") == '  echo "${HOME:-x}"\n  echo KEY >>"${ENV_FILE}"\n'
    assert shell_function(script, "g") == "  :\n"


def test_live_shell_statements_ignore_commented_chmod():
    body = '  # chmod 1777 "$HERE/config/house"\n  true\n'
    assert live_shell_statements(body) == ["true"]
    assert 'chmod 1777 "$HERE/config/house"' not in live_shell_statements(body)


def test_live_shell_statements_cut_only_at_a_real_comment():
    """A ``#`` inside a word or a quoted string is code: cutting there hid the rest of the statement from a check."""
    kept = ["[ $# -eq 0 ]", 'echo "issue #3"', "echo 'a # b'", "n=${#args[@]}", "echo a#b", "echo \\# not one"]
    assert live_shell_statements("\n".join(kept)) == kept
    assert live_shell_statements("  true # then a comment\n") == ["true"]
    assert live_shell_statements('echo "it\'s" \'a "b"\' # trailing\n') == ['echo "it\'s" \'a "b"\'']
    assert live_shell_statements("dc() { # shellcheck disable=SC2046\n\t# only a comment\n") == ["dc() {"]


def test_the_simulator_sees_only_its_tariff_directory_and_runs_unprivileged(tmp_path):
    """The simulator serves an unauthenticated control endpoint: it must never see demo/config, where .env holds the
    API key and token and scout reloads its config, nor run as root."""
    service = compose_file("compose.demo.yaml")["services"]["simulator"]
    sources = [volume.split(":")[0] for volume in service["volumes"]]
    assert sorted(sources) == ["./demo/config/house", "./demo/simulator"]
    assert service["user"] == "${SIMULATOR_USER:-65534:65534}"
    tariff = service["command"][service["command"].index("--tariff") + 1]
    house = next(v.split(":")[1] for v in service["volumes"] if v.startswith("./demo/config/house:"))
    assert Path(tariff).parent == Path(house)
    for name in ("scout.yaml", "scout.voice.yaml"):  # scout reads what the simulator writes, through /config
        assert yaml.safe_load((CONFIG / name).read_text())["files"]["tariff"] == "house/tariff.yaml"
    assert (CONFIG / "house" / ".gitignore").is_file(), "the mount must exist in a checkout, or compose makes it root's"
    # Live statement in cmd_up (not a comment), and that statement actually sets sticky+world-writable.
    chmod_line = 'chmod 1777 "$HERE/config/house"'
    assert chmod_line in live_shell_statements(shell_function(DEMO / "demo.sh", "cmd_up"))
    target = tmp_path / "config" / "house"
    target.mkdir(parents=True)
    subprocess.run(["bash", "-c", chmod_line], env={**os.environ, "HERE": str(tmp_path)}, check=True)
    assert target.stat().st_mode & 0o7777 == 0o1777


def _demo_api_script(tmp_path: Path, curl: str, variable: str = "ARGUS_SCOUT_API_TOKEN") -> str:
    """demo.sh's own ``token`` and ``api``, with ``curl`` defined as given and a token in a scratch .env."""
    text = (DEMO / "demo.sh").read_text()
    token = re.search(r"^token\(\) \{.*\}$", text, re.M)
    assert token, "no token() in demo.sh"
    (tmp_path / ".env").write_text(f"ANTHROPIC_API_KEY=unused\n{variable}=s3cret-token\n")
    api = re.search(r"^api\(\) \{.*?^\}\n", text, re.S | re.M)  # its opening line carries a usage comment
    assert api, "no api() in demo.sh"
    return f'set -euo pipefail\nENV_FILE="{tmp_path}/.env"\n{token.group(0)}\n{api.group(0)}{curl}\n'


@pytest.mark.parametrize("variable", ["ARGUS_SCOUT_API_TOKEN", "SCOUT_API_TOKEN"])
def test_demo_api_keeps_the_token_out_of_curls_arguments(tmp_path, variable):
    """Another local user can read a process's arguments (``ps``, ``/proc/<pid>/cmdline``), and the token approves
    recommendations: it goes to curl on stdin."""
    curl = f'curl() {{ printf "%s\\n" "$@" >"{tmp_path}/argv"; cat >"{tmp_path}/stdin"; }}'
    script = (
        _demo_api_script(tmp_path, curl, variable)
        + 'SCOUT=http://scout.test\napi POST /api/reports \'{"kind": "status"}\'\n'
    )
    subprocess.run(["bash", "-c", script], check=True)
    argv = (tmp_path / "argv").read_text().splitlines()
    assert not any("s3cret-token" in arg or "Bearer" in arg for arg in argv), argv
    assert argv[argv.index("-H") + 1] == "@-", "curl reads the header from stdin"
    assert (tmp_path / "stdin").read_text() == "Authorization: Bearer s3cret-token\n"
    assert (
        "http://scout.test/api/reports" in argv and '{"kind": "status"}' in argv
    )  # the request is otherwise as before


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs curl")
def test_demo_api_still_sends_the_token_to_scout(tmp_path):
    """The header read from stdin is the one a real curl sends."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        script = _demo_api_script(tmp_path, "") + f"SCOUT=http://127.0.0.1:{server.server_port}\napi GET /api/x\n"
        done = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
    finally:
        server.shutdown()
        server.server_close()
    assert done.stdout == "{}" and seen == ["Bearer s3cret-token"]


@pytest.mark.parametrize(
    ("kind", "no_llm"),
    [("evening", ""), ("status", "1"), ('x", "deliver": false, "y": "', ""), ("back\\slash 'quote' $HOME", "")],
    ids=["default", "no-llm", "closes-the-string", "backslash-and-quotes"],
)
def test_demo_report_sends_report_kind_as_one_json_string(tmp_path, kind, no_llm):
    """REPORT_KIND is the caller's text. Spliced into the body, a quote in it ended the string and the rest became
    keys of its own (``deliver`` among them), or the body was not JSON at all."""
    report = shell_function(DEMO / "demo.sh", "report")
    script = (
        f'set -euo pipefail\nnote() {{ :; }}\napi() {{ printf "%s" "$3" >"{tmp_path}/body"; echo "{{}}"; }}\n'
        f"report() {{\n{report}}}\nreport\n"
    )
    env = {**os.environ, "REPORT_KIND": kind, "NO_LLM": no_llm}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True)
    assert json.loads((tmp_path / "body").read_text()) == {"kind": kind, "deliver": True, "no_llm": bool(no_llm)}


def test_grafana_takes_no_login_so_its_default_admin_opens_nothing():
    grafana = compose_file("compose.demo.yaml")["services"]["grafana"]
    env = grafana["environment"]
    # Anonymous access is off unless enabled, and the Viewer role below means nothing without it. Compared as
    # text: compose passes an unquoted YAML true through as "True", which Grafana does not read as true.
    assert env["GF_AUTH_ANONYMOUS_ENABLED"] == "true"
    assert env["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"
    assert not {"GF_SECURITY_ADMIN_USER", "GF_SECURITY_ADMIN_PASSWORD"} & set(env), "no admin login is configured"
    assert env["GF_AUTH_DISABLE_LOGIN_FORM"] == "true" and env["GF_AUTH_BASIC_ENABLED"] == "false"
    # Hard-coded loopback host: anonymous Viewer must never be published off 127.0.0.1 via an env override.
    assert grafana["ports"] and all(str(p).startswith("127.0.0.1:") for p in grafana["ports"])


def test_demo_is_published_on_loopback_only_and_writes_need_a_token():
    """Inside its container scout must listen on all interfaces (``server.host: 0.0.0.0``) for the published port
    to reach it, so what keeps it to this machine is compose publishing that port on 127.0.0.1. Writes are on, so
    they need the token (the guards that enforce it are tested in tests/test_api_guards.py)."""
    config = load_config(CONFIG / "scout.yaml", load_env=False)
    assert config.server.token_env == "ARGUS_SCOUT_API_TOKEN" and not config.server.read_only
    compose = yaml.safe_load((QUICKSTART / "compose.yaml").read_text())
    assert compose["services"]["scout"]["ports"] == ["${SCOUT_PUBLISH:-127.0.0.1:8400}:8400"]
    for name in ("compose.demo.yaml", "compose.voice.yaml"):
        for service in compose_file(name)["services"].values():
            for port in service.get("ports", []):
                text = str(port)
                # Hard-coded loopback, or ``${VAR:-127.0.0.1:...}``; never a bare or non-loopback publish.
                assert text.startswith("127.0.0.1:") or ":-127.0.0.1:" in text, (
                    f"{name}: {port} must publish on loopback only"
                )


@pytest.mark.parametrize("hour,minute", [(12, 0), (0, 10), (23, 40)])
def test_simulator_tariff_puts_the_peak_now_at_any_hour(simulator, tmp_path, hour, minute):
    now = datetime(2026, 1, 1, hour, minute, tzinfo=UTC)
    path = tmp_path / "tariff.yaml"
    simulator.write_tariff(path, now)
    tariff = TariffFile(str(path)).get()
    assert tariff is not None
    local = now.replace(tzinfo=None)
    assert current_period(tariff, local).name == "peak"
    assert next_period_change(tariff, local) == ("off_peak", 40 * 60)


def test_simulator_tariff_normalises_timezone_and_rejects_naive(simulator, tmp_path):
    # A timezone with +02:00 offset (e.g. 14:00 local should be 12:00 UTC)
    tz = timezone(timedelta(hours=2))
    aware_local = datetime(2026, 1, 1, 14, 0, tzinfo=tz)
    path = tmp_path / "tariff_aware.yaml"
    simulator.write_tariff(path, aware_local)
    tariff = TariffFile(str(path)).get()
    assert tariff is not None
    # 12:00 UTC should be peak (centred around 12:00 UTC)
    assert current_period(tariff, datetime(2026, 1, 1, 12, 0)).name == "peak"

    # Naive datetime should be rejected
    naive = datetime(2026, 1, 1, 12, 0)
    with pytest.raises(ValueError, match="naive datetime"):
        simulator.write_tariff(path, naive)


def test_simulator_scenarios(simulator):
    clock = iter(range(0, 10_000, 3600)).__next__
    house = simulator.House(None, clock=clock)
    with pytest.raises(KeyError):
        house.set("nope")
    house.set("peak-batch")
    samples = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for family in text_string_to_metric_families(house.render())
        for s in family.samples
    }
    assert samples[("load_power_watts", (("load", "batch-render"), ("shiftable", "true")))] > 1500
    assert samples[("demo_scenario", (("name", "peak-batch"),))] == 1
    assert samples[("home_energy_kwh_total", ())] > 0
    temps = {name: spec["gpu"]["temp"] for name, spec in simulator.SCENARIOS.items()}
    assert temps["normal"] < 80 <= temps["gpu-hot"] < 90 <= temps["gpu-critical"]  # gpu-hot's two thresholds


PROMQL_GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")
PROMQL_KEYWORDS = {"and", "or", "unless", "offset", "bool"}


def metric_names(expr: str) -> set[str]:
    """The series names in a PromQL expression: what is left once label matchers, ranges, strings, grouping
    clauses, function names, keywords and numbers are taken out."""
    text = re.sub(r'"[^"]*"', "", expr)
    text = re.sub(r"\{[^}]*\}|\[[^\]]*\]", " ", text)
    text = PROMQL_GROUPING.sub(" ", text)
    text = re.sub(r"\b[A-Za-z_]\w*\s*\(", "(", text)
    return {w for w in re.findall(r"\b[A-Za-z_:][A-Za-z0-9_:]*\b", text) if w not in PROMQL_KEYWORDS}


def test_metric_name_parser_bites():
    assert metric_names('sum by (load) (load_power_watts{x="y"})') == {"load_power_watts"}
    assert metric_names("time() - scout_job_last_success_timestamp_seconds") == {
        "scout_job_last_success_timestamp_seconds"
    }
    assert metric_names("changes(demo_scenario[30s]) > 0 and demo_scenario == 1") == {"demo_scenario"}


def exposed_names(simulator) -> set[str]:
    """Every series name scout's /metrics, the simulator, node exporter and Prometheus can produce."""
    names = set(simulator.METRICS) | {"up"}
    for family in build_registry(ScoutCollector()).collect():
        names.add(family.name + ("_total" if family.type == "counter" else ""))
    return names


def dashboard_exprs() -> list[str]:
    dash = json.loads(DASHBOARD.read_text())
    exprs = [t["expr"] for p in dash["panels"] for t in p.get("targets", [])]
    exprs += [a["expr"] for a in dash["annotations"]["list"] if "expr" in a]
    return exprs


def test_dashboard_queries_only_metrics_that_exist(simulator):
    exprs = dashboard_exprs()
    assert len(exprs) > 10
    known = exposed_names(simulator)
    for expr in exprs:
        for name in metric_names(expr):
            assert name in known or name.startswith("node_"), f"{name!r} in {expr!r} is not exported by anything"
    used = set().union(*(metric_names(e) for e in exprs))
    assert {"scout_signal_rule_up", "scout_reports", "scout_recommendations", "scout_approvals_total"} <= used


def test_dashboard_check_bites(simulator):
    assert "scout_rule_latency_seconds" not in exposed_names(simulator)


def test_demo_rules_query_only_the_simulator_and_node_exporter(simulator):
    rules = load_signal_rules(CONFIG / "signals.yaml")
    assert not rules.file_error and not rules.errors
    known = set(simulator.METRICS) | {"up"}
    for rule in rules.rules:
        for name in metric_names(rule.query):
            assert name in known or name.startswith("node_"), f"{rule.name}: {name}"


def test_demo_approvals_meet_a_guardrail():
    """The scenario 3 story: a standing rule matches gpu-hot, whose escalation is critical (never auto-approved)."""
    approvals = yaml.safe_load((CONFIG / "approvals.yaml").read_text())["rules"]
    analyzers = {r["analyzer"] for r in approvals}
    rules = {r.name: r for r in load_signal_rules(CONFIG / "signals.yaml").rules}
    assert analyzers <= set(rules)
    assert "gpu-hot" in analyzers, "scenario 3 needs a standing rule for gpu-hot"
    assert any(step.severity.value == "critical" for step in rules["gpu-hot"].escalate)

    # The guardrail itself, with the demo's own rules: warning is approved, critical goes back to a person.
    from argus_scout.approvals import StandingApprovals
    from argus_scout.recommendations import Recommendation, Status
    from argus_scout.severity import Severity

    standing = StandingApprovals(CONFIG / "approvals.yaml")

    def gpu_hot(severity: Severity) -> Recommendation:
        return Recommendation(
            title="GPU 0 on morpheus is hot",
            action="Check the fans.",
            impact="low",
            analyzer="gpu-hot",
            severity=severity,
            status=Status.PROPOSED,
        )

    warning, critical = gpu_hot(Severity.WARNING), gpu_hot(Severity.CRITICAL)
    assert standing.apply(warning) is not None and warning.status is Status.APPROVED
    assert standing.apply(critical) is None and critical.status is Status.PROPOSED


def test_images_are_pinned():
    for name in ("compose.demo.yaml", "compose.voice.yaml"):
        for service, spec in compose_file(name)["services"].items():
            if "image" in spec:
                assert re.search(r":\d+\.\d+(\.\d+)?(-[a-z0-9.]+)?$", spec["image"]), (
                    f"{name}: {service} {spec['image']}"
                )


_API_CALL = re.compile(r"""\bapi\s+(GET|POST|PUT|PATCH|DELETE)\s+["']?([^\s"']+)""")
_SCOUT_URL = re.compile(r"""\$\{?SCOUT\}?(/[^\s"'|)]*)""")


def _template(path: str) -> str:
    """A path with its query cut and every parameter (``$id``, ``${id}``, ``{report_id:int}``) as ``{}``."""
    path = path.split("?")[0]
    return "/".join("{}" if part.startswith(("$", "{")) else part for part in path.split("/"))


def script_calls(script: str) -> set[tuple[str, str]]:
    """What a demo script asks scout for: ``api METHOD PATH`` calls, and any other ``$SCOUT/...`` URL as a GET."""
    calls = {(method, _template(path)) for method, path in _API_CALL.findall(script)}
    without_api = _API_CALL.sub("", script)
    return calls | {("GET", _template(path)) for path in _SCOUT_URL.findall(without_api)}


def served_routes() -> set[tuple[str, str]]:
    from argus_scout.server.app import create_app
    from argus_scout.server.guards import iter_routes

    config = load_config(CONFIG / "scout.yaml", load_env=False)
    app = create_app(config, run_scheduler=False)
    return {(method, _template(view.path)) for view in iter_routes(app) for method in view.methods}


def test_demo_script_uses_routes_that_exist():
    calls = script_calls((DEMO / "demo.sh").read_text())
    assert {("POST", "/api/recommendations/{}/approve"), ("POST", "/api/reports")} <= calls  # the flows it drives
    assert calls - served_routes() == set()


def run_demo(tmp_path: Path, command: list[str], dotenv: str | None, **exported: str) -> tuple[str, str]:
    """Run a copy of demo.sh with ``dotenv`` as deploy/quickstart/.env. Returns the URLs curl got, and the output."""
    config, stubs = tmp_path / "demo" / "config", tmp_path / "bin"
    (config / "house").mkdir(parents=True)
    stubs.mkdir()
    script = tmp_path / "demo" / "demo.sh"
    script.write_text((DEMO / "demo.sh").read_text())
    (config / ".env").write_text("ARGUS_SCOUT_API_TOKEN=test\n")
    if dotenv is not None:
        (tmp_path / ".env").write_text(dotenv)
    curl = stubs / "curl"
    curl.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" | grep ^http >>"{tmp_path}/urls"\n'
        'echo \'{"report": {"text": "ok", "meta": {"path": "llm"}}}\'\n'
    )
    curl.chmod(0o755)
    names = ("SCOUT_URL", "SCOUT_PUBLISH", "SIMULATOR_URL", "GRAFANA_PORT", "ARGUS_XTTS_URL", "ARGUS_MASK_URL")
    env = {k: v for k, v in os.environ.items() if k not in names}
    env |= {"PATH": f"{stubs}:{os.environ['PATH']}", "COMPOSE": "true", **exported}
    done = subprocess.run(["bash", str(script), *command], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr + done.stdout
    urls = tmp_path / "urls"
    return (urls.read_text() if urls.exists() else ""), done.stdout


@pytest.mark.parametrize(
    ("dotenv", "exported", "scout"),
    [
        (None, {}, "http://127.0.0.1:8400"),
        ("SCOUT_PUBLISH=127.0.0.1:18400\n", {}, "http://127.0.0.1:18400"),
        ("SCOUT_PUBLISH=18400\n", {}, "http://127.0.0.1:18400"),
        ("SCOUT_PUBLISH=0.0.0.0:18400\n", {}, "http://127.0.0.1:18400"),
        ("SCOUT_PUBLISH=10.0.0.5:18400\n", {}, "http://10.0.0.5:18400"),
        ("SCOUT_PUBLISH=1\nSCOUT_URL='http://127.0.0.1:18401'  # moved\n", {}, "http://127.0.0.1:18401"),
        ("SCOUT_URL=http://127.0.0.1:1\n", {"SCOUT_URL": "http://127.0.0.1:18402"}, "http://127.0.0.1:18402"),
        (None, {"SCOUT_PUBLISH": "127.0.0.1:18403"}, "http://127.0.0.1:18403"),
    ],
    ids=["default", "publish", "port-only", "wildcard", "address", "url-quoted", "exported-wins", "publish-exported"],
)
def test_demo_script_sends_the_token_where_compose_publishes_scout(tmp_path, dotenv, exported, scout):
    """Compose reads .env, so a port moved there moved scout but not the script, which sent the token to 8400."""
    urls, _ = run_demo(tmp_path, ["report"], dotenv, **exported)
    assert urls.split() == [f"{scout}/api/reports"]


def test_demo_up_takes_the_voice_urls_and_ports_from_the_env_file(tmp_path):
    dotenv = (
        "ARGUS_XTTS_URL=http://echo.test\nARGUS_MASK_URL=http://mask.test\nGRAFANA_PORT=13000\nSCOUT_PUBLISH=18400\n"
    )
    _, out = run_demo(tmp_path, ["up", "--voice"], dotenv)
    assert "http://mask.test/?face=stock-01" in out
    assert "http://127.0.0.1:13000/d/scout-demo" in out and "http://127.0.0.1:18400/wall" in out


def test_the_demo_route_check_bites():
    calls = script_calls('api POST "/api/recommendations/$id/approvee"\ncurl -fsS "$SCOUT/nope?x=1"\n')
    assert calls == {("POST", "/api/recommendations/{}/approvee"), ("GET", "/nope")}
    assert calls - served_routes() == calls


def test_the_simulator_answers_a_malformed_request_line(simulator):
    import socket
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), simulator.handler_for(simulator.House(None)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(server.server_address, timeout=5) as conn:
            conn.sendall(b"NOT A VALID REQUEST LINE\r\n\r\n")  # four words: refused before ``path`` is set
            reply = conn.recv(1024)
    finally:
        server.shutdown()
        server.server_close()
    assert b"400" in reply  # an error response (HTTP/0.9-style on some Pythons), not a dropped connection


def test_the_simulator_listens_on_loopback_unless_compose_asks_and_publishes_on_loopback(simulator):
    """POST /scenario/ has no auth, so the script defaults to loopback; compose opens it to the compose network
    (Prometheus scrapes it there) and publishes it on the host's loopback only (no SIMULATOR_PUBLISH override)."""
    assert simulator.parse_args([]).host == "127.0.0.1"
    service = compose_file("compose.demo.yaml")["services"]["simulator"]
    command = service["command"]
    assert simulator.parse_args(command[2:]).host == "0.0.0.0"
    assert service["ports"] == ["127.0.0.1:9101:9101"]


def test_write_tariff_cleans_up_temp_file_on_error(simulator, tmp_path):
    tariff_path = tmp_path / "tariff.yaml"

    class SimulatedError(Exception):
        pass

    import unittest.mock

    with unittest.mock.patch.object(simulator, "tariff_yaml", side_effect=SimulatedError):
        import pytest

        with pytest.raises(SimulatedError):
            simulator.write_tariff(tariff_path)

    # Ensure no leftover dotfiles in tmp_path
    dotfiles = list(tmp_path.glob(".tariff-*.yaml"))
    assert dotfiles == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", False),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("no", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
    ],
)
def test_demo_report_parses_no_llm_boolean(tmp_path, value, expected):
    demo_dir = tmp_path / "demo"
    cfg_dir = demo_dir / "config"
    bin_dir = tmp_path / "bin"
    cfg_dir.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    script = demo_dir / "demo.sh"
    script.write_text((DEMO / "demo.sh").read_text())
    (cfg_dir / ".env").write_text("ARGUS_SCOUT_API_TOKEN=test\n")
    body_out = tmp_path / "body.json"
    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if '--data' in args:\n"
        f"    pathlib.Path({str(body_out)!r}).write_text(args[args.index('--data') + 1])\n"
        'print(\'{"report": {"text": "ok", "meta": {"path": "llm"}}}\')\n'
    )
    curl_stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "NO_LLM": value}
    result = subprocess.run(["bash", str(script), "report"], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    assert json.loads(body_out.read_text())["no_llm"] is expected


@pytest.mark.parametrize(
    "recs_line",
    ["", "   \n", "rec-1\n", "rec-1 not-a-number proposed critical GPU hot\n"],
    ids=["empty", "blank", "missing-revision", "non-numeric-revision"],
)
def test_demo_run_aborts_without_approving_when_recommendation_missing_or_invalid(tmp_path, recs_line):
    cmd_run = shell_function(DEMO / "demo.sh", "cmd_run")
    calls_file = tmp_path / "approve_calls"
    recs_file = tmp_path / "recs.txt"
    recs_file.write_text(recs_line)
    script = (
        "set -euo pipefail\n"
        "SCOUT=http://scout.test\n"
        "say() { :; }\n"
        "note() { :; }\n"
        "scenario() { :; }\n"
        "wait_for() { :; }\n"
        "report() { :; }\n"
        "dc() { :; }\n"
        "sleep() { :; }\n"
        "curl() { echo 'scout_signal_rule_up 0'; }\n"
        f'recs() {{ if [[ "${{1:-}} ${{2:-}} ${{3:-}}" == "gpu-hot proposed critical" ]]; then cat "{recs_file}"; fi; }}\n'
        f'api() {{ if [[ "$1" == "POST" && "$2" == */approve ]]; then printf "%s %s %s\\n" "$1" "$2" "${{3:-}}" >>"{calls_file}"; else echo \'{{"recommendations": []}}\'; fi; }}\n'
        f"cmd_run() {{\n{cmd_run}}}\n"
        "cmd_run\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert not calls_file.exists() or calls_file.read_text() == ""
    assert "numeric revision" in result.stderr


def test_demo_run_approves_valid_critical_recommendation(tmp_path):
    cmd_run = shell_function(DEMO / "demo.sh", "cmd_run")
    calls_file = tmp_path / "approve_calls"
    script = (
        "set -euo pipefail\n"
        "SCOUT=http://scout.test\n"
        "say() { :; }\n"
        "note() { :; }\n"
        "scenario() { :; }\n"
        "wait_for() { :; }\n"
        "report() { :; }\n"
        "dc() { :; }\n"
        "sleep() { :; }\n"
        "curl() { echo 'scout_signal_rule_up 0'; }\n"
        'recs() { if [[ "${1:-} ${2:-} ${3:-}" == "gpu-hot proposed critical" ]]; then echo "rec-42 3 proposed critical GPU hot"; fi; }\n'
        f'api() {{ if [[ "$1" == "POST" && "$2" == */approve ]]; then printf "%s %s %s\\n" "$1" "$2" "${{3:-}}" >>"{calls_file}"; else echo \'{{"recommendations": []}}\'; fi; }}\n'
        f"cmd_run() {{\n{cmd_run}}}\n"
        "cmd_run\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    call = calls_file.read_text().strip()
    assert call.startswith("POST /api/recommendations/rec-42/approve ")
    assert '"revision": 3' in call
