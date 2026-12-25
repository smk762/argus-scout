"""The declared settings (``argus_scout.declared``): the new names, and every old one still working as it did."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import pytest
from api_helpers import AUTH, TOKEN, make_app, scout_client
from argus_cortex.settings import declared as cortex_declared
from typer.testing import CliRunner

from argus_scout import cli
from argus_scout.config import ScoutConfig, load_config, load_env_file, resolve_secret
from argus_scout.declared import SETTINGS
from argus_scout.store import SqliteStore

ROOT = Path(__file__).resolve().parent.parent
NEW, OLD = "ARGUS_SCOUT_API_TOKEN", "SCOUT_API_TOKEN"


@pytest.fixture(autouse=True)
def clean_environ(monkeypatch):
    """``load_env_file`` writes into ``os.environ``: give each test its own, and cortex's warn-once memory too."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(cortex_declared, "_warned", set())


@pytest.fixture
def store():
    with SqliteStore(":memory:") as s:
        yield s


# --- the guards under the old name ------------------------------------------------------------------------------


@pytest.mark.parametrize("variable", [NEW, OLD])
@pytest.mark.parametrize("path", ["/api/reports", "/api/events/hook"])  # bearer auth, and the push route's own check
def test_the_token_guards_writes_under_either_name(store, tmp_path, monkeypatch, variable, path):
    monkeypatch.setitem(os.environ, variable, TOKEN)
    with scout_client(make_app(store, tmp_path)) as client:
        assert client.post(path, json={}).status_code == 401
        assert client.post(path, json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post(path, json={}, headers=AUTH).status_code not in (401, 403, 503)


def test_read_auth_and_read_only_hold_under_the_old_name(store, tmp_path, monkeypatch):
    monkeypatch.setitem(os.environ, OLD, TOKEN)
    with scout_client(make_app(store, tmp_path, read_auth=True, read_only=True)) as client:
        assert client.get("/wall").status_code == 401
        assert client.get("/wall", headers=AUTH).status_code == 200
        assert client.post("/api/reports", json={}, headers=AUTH).status_code == 403


def test_the_new_name_wins_and_the_old_token_stops_working(store, tmp_path, monkeypatch):
    monkeypatch.setitem(os.environ, NEW, TOKEN)
    monkeypatch.setitem(os.environ, OLD, "retired-token")
    with scout_client(make_app(store, tmp_path, read_auth=True)) as client:
        assert client.get("/wall", headers=AUTH).status_code == 200
        assert client.get("/wall", headers={"Authorization": "Bearer retired-token"}).status_code == 401


# --- names scout.yaml gives -------------------------------------------------------------------------------------


def test_the_default_token_name_is_the_new_one():
    assert ScoutConfig().server.token_env == NEW


@pytest.mark.parametrize("setting", [s for s in SETTINGS if s.aliases], ids=lambda s: s.name)
def test_a_declared_secret_is_read_under_its_old_name_with_a_warning(setting, monkeypatch, caplog):
    (old,) = setting.aliases
    monkeypatch.setitem(os.environ, old, "hunter2")
    with caplog.at_level(logging.WARNING):
        assert resolve_secret(setting.name).get_secret_value() == "hunter2"
    assert f"{old} is an old name for {setting.name}" in caplog.text and "hunter2" not in caplog.text
    assert resolve_secret(setting.name, environ={old: "given"}).get_secret_value() == "given"
    assert resolve_secret(setting.name, environ={old: "given", setting.name: "new"}).get_secret_value() == "new"
    assert resolve_secret(setting.name, environ={}) is None


def test_an_old_name_in_the_config_is_read_exactly_as_written(monkeypatch):
    monkeypatch.setitem(os.environ, NEW, "new")
    assert resolve_secret(OLD) is None, "the operator named that variable, not this one"
    monkeypatch.setitem(os.environ, OLD, "old")
    assert resolve_secret(OLD).get_secret_value() == "old"


# --- the .env beside scout.yaml ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("real", "in_file"), [(OLD, NEW), (NEW, OLD), (NEW, NEW), (OLD, OLD)])
def test_the_real_environment_wins_over_the_env_file_whichever_names_they_use(tmp_path, monkeypatch, real, in_file):
    monkeypatch.setitem(os.environ, real, "from-environment")
    (tmp_path / "scout.yaml").write_text("{}\n")
    (tmp_path / ".env").write_text(f"{in_file}=from-file\n")
    config = load_config(tmp_path / "scout.yaml")
    assert resolve_secret(config.server.token_env).get_secret_value() == "from-environment"


def test_an_env_file_holding_both_names_uses_the_new_one(tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"{OLD}=old\n{NEW}=new\n")
    environ: dict[str, str] = {}
    assert load_env_file(path, environ) == [OLD, NEW]
    assert resolve_secret(NEW, environ).get_secret_value() == "new"


# --- serve --config ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"SCOUT_CONFIG": "old.yaml"}, "old.yaml"),  # the image's default, or a deployment's own
        ({"SCOUT_CONFIG": "old.yaml", "ARGUS_SCOUT_CONFIG": "new.yaml"}, "new.yaml"),
        ({"SCOUT_CONFIG": "old.yaml", "ARGUS_SCOUT_CONFIG": ""}, "old.yaml"),
    ],
)
def test_serve_reads_its_config_path_under_either_name(tmp_path, monkeypatch, env, expected):
    for name in ("old.yaml", "new.yaml"):
        (tmp_path / name).write_text("{}\n")
    seen = []

    def stop(path):
        seen.append(Path(path).name)
        raise cli.ConfigError("stop here")

    monkeypatch.setattr(cli, "load_config", stop)
    variables = {name: str(tmp_path / value) if value else "" for name, value in env.items()}
    result = CliRunner().invoke(cli.app, ["serve"], env=variables)
    assert result.exit_code == 1 and seen == [expected], result.output


# --- the files that name them -----------------------------------------------------------------------------------


def test_every_secret_the_examples_name_is_declared():
    """A name the shipped configs and docs use is a declared one, so ``.env.example`` lists it."""
    declared = {setting.name for setting in SETTINGS}
    files = [ROOT / "src" / "argus_scout" / "examples" / "scout.yaml", *(ROOT / "deploy").rglob("scout*.yaml")]
    files += (ROOT / "docs").glob("*.md")
    named = {name for path in files for name in re.findall(r"_env: ((?:ARGUS_)?SCOUT_\w+)", path.read_text())}
    assert named and named <= declared, sorted(named - declared)
