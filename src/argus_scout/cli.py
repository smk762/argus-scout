"""argus-scout command line."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from importlib.resources import files as package_files
from pathlib import Path

import typer

import argus_scout
from argus_scout.approvals import StandingApprovals, load_rules
from argus_scout.budget import budget_from_config
from argus_scout.channels import Delivery, build_channels, build_dispatcher
from argus_scout.config import CONFIG_FILE, ENV_FILE, ConfigError, ScoutConfig, load_config, resolve_secret
from argus_scout.declared import CONFIG
from argus_scout.engine import RecommendationEngine
from argus_scout.heartbeat import PolicyFile, report_gate
from argus_scout.inbox import Inbox, InvalidEvent
from argus_scout.memory import Memory
from argus_scout.narrative import ON_REQUEST_KINDS, SuiteNotConfigured, SuiteUnavailable, build_narrator
from argus_scout.persona import load_persona
from argus_scout.prometheus import PrometheusClient
from argus_scout.rules_file import load_signal_rules
from argus_scout.signals import Evaluation, SignalState, evaluate
from argus_scout.sources import build_sources
from argus_scout.store import SqliteStore
from argus_scout.tariff import TariffFile, coverage_gaps, current_period, load_tariff, next_period_change
from argus_scout.tariff_rules import evaluate_tariff
from argus_scout.verify import Verifier

app = typer.Typer(
    help="Homelab intelligence: reads your telemetry and reports back. It never acts.", no_args_is_help=True
)
check_app = typer.Typer(help="Validate config files before scout loads them.", no_args_is_help=True)
tariff_app = typer.Typer(help="Inspect a time-of-use tariff.", no_args_is_help=True)
app.add_typer(check_app, name="check")
app.add_typer(tariff_app, name="tariff")

ExistingFile = typer.Argument(..., exists=True, dir_okay=False, readable=True)


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(argus_scout.__version__)


@check_app.command("tariff")
def check_tariff(path: Path = ExistingFile) -> None:
    """Check a tariff file loads and its periods cover the whole day."""
    try:
        tariff = load_tariff(path)
    except Exception as exc:  # noqa: BLE001 — report any load error as a failed check
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    gaps = coverage_gaps(tariff.periods)
    for start, end in gaps:
        typer.echo(f"gap: no period covers {start:%H:%M}-{end:%H:%M}", err=True)
    summary = f"plan {tariff.plan.name}, {len(tariff.periods)} periods, {len(tariff.comparison_plans)} comparison plans"
    typer.echo(f"ok: {summary}" if not gaps else f"failed: {summary}, {len(gaps)} gaps")
    if gaps:
        raise typer.Exit(1)


@check_app.command("heartbeat")
def check_heartbeat(path: Path = ExistingFile) -> None:
    """Check a heartbeat policy file parses, and show which keys it overrides."""
    policy = PolicyFile(path).get()
    if policy.file_error:
        typer.echo(f"error: {policy.file_error}", err=True)
        raise typer.Exit(1)
    overridden = sorted(k for k, v in policy.origin.items() if v == "file")
    typer.echo(f"ok: overrides {', '.join(overridden) or 'nothing'}; {len(policy.sources)} source rules")


@check_app.command("approvals")
def check_approvals(path: Path = ExistingFile) -> None:
    """Check a standing-approvals file: every rule must parse."""
    try:
        rules, errors = load_rules(path)
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    for error in errors:
        typer.echo(f"error: {error}", err=True)
    typer.echo(f"ok: {len(rules)} rules" if not errors else f"{len(rules)} rules loaded, {len(errors)} skipped")
    if errors:
        raise typer.Exit(1)


@check_app.command("signals")
def check_signals(path: Path = ExistingFile) -> None:
    """Check a signal rules file: every rule (threshold, tariff_shift, tariff_plan) must parse, and its templates
    use only allowed placeholders."""
    ruleset = load_signal_rules(path)
    if ruleset.file_error:
        typer.echo(f"error: {ruleset.file_error}", err=True)
        raise typer.Exit(1)
    for error in ruleset.errors:
        typer.echo(f"error: {error}", err=True)
    for rule in ruleset.rules:
        typer.echo(f"  {rule.name}: {rule.summary}")
    count = len(ruleset.rules)
    typer.echo(f"ok: {count} rules" if not ruleset.errors else f"{count} rules loaded, {len(ruleset.errors)} problems")
    if ruleset.errors:
        raise typer.Exit(1)


@check_app.command("persona")
def check_persona(path: Path = ExistingFile) -> None:
    """Check a persona file. Scout falls back to the neutral default persona when one is invalid."""
    try:
        persona = load_persona(path)
    except Exception as exc:  # noqa: BLE001 — report any load error as a failed check
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"ok: persona {persona.name}")


@check_app.command("config")
def check_config(path: Path = ExistingFile) -> None:
    """Check scout.yaml and every policy file it names. Secrets are reported as set or unset, never shown."""
    try:
        config = load_config(path)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    failed = False
    checks: dict[str, Callable[[Path], None]] = {
        "heartbeat": check_heartbeat,
        "approvals": check_approvals,
        "tariff": check_tariff,
        "signals": check_signals,
        "persona": check_persona,
    }
    for kind, check in checks.items():
        named = getattr(config.files, kind)
        if named is None:
            typer.echo(f"{kind}: not configured, using defaults")
            continue
        if not named.is_file():
            typer.echo(f"{kind}: error: {named} does not exist", err=True)
            failed = True
            continue
        typer.echo(f"{kind}: ", nl=False)
        try:
            check(named)
        except typer.Exit as exc:
            failed = failed or bool(exc.exit_code)
    memory = config.files.memory
    if memory is None:
        typer.echo("memory: not configured, no notes")
    elif memory.is_dir():
        typer.echo(f"memory: {len(Memory(memory).notes())} notes in {memory}")
    elif config.memory.write_rejections:
        typer.echo(f"memory: {memory} does not exist yet; scout creates it for its rejections summary")
    else:
        typer.echo(f"memory: {memory} does not exist; no notes")
    for name, reason in build_sources(config).errors.items():
        typer.echo(f"source {name}: error: {reason}", err=True)
        failed = True
    channels = build_channels(config)
    for name, reason in channels.errors.items():
        typer.echo(f"channel {name}: error: {reason}", err=True)
        failed = True
    for name in channels.disabled:
        typer.echo(f"channel {name}: disabled (validated, not started)")
    for name in config.secret_env_names():
        typer.echo(f"secret {name}: {'set' if resolve_secret(name) else 'unset'}")
    summary = _config_summary(config)
    typer.echo(f"failed: {summary}" if failed else f"ok: {summary}")
    if failed:
        raise typer.Exit(1)


def _config_summary(config: ScoutConfig) -> str:
    return (
        f"{len(config.sources)} sources, {len(config.channels)} channels, {len(config.schedule.briefings)} briefings, "
        f"store {config.store.path}, server {config.server.host}:{config.server.port}"
    )


@app.command()
def init(
    path: Path = typer.Argument(
        Path(CONFIG_FILE), help="Config file (.yaml/.yml) to write, or a directory to write scout.yaml in."
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite existing files."),
) -> None:
    """Write a commented starter scout.yaml and a .env.example beside it."""
    if path.is_dir() or (not path.exists() and path.suffix not in (".yaml", ".yml")):
        path = path / CONFIG_FILE
    env_example = path.parent / f"{ENV_FILE}.example"
    templates = package_files("argus_scout") / "examples"
    targets = {path: templates / "scout.yaml", env_example: templates / "env.example"}
    existing = [str(target) for target in targets if target.exists()]
    if existing and not force:
        typer.echo(f"error: {', '.join(existing)} already exists; pass --force to overwrite", err=True)
        raise typer.Exit(1)
    path.parent.mkdir(parents=True, exist_ok=True)
    for target, template in targets.items():
        target.write_text(template.read_text())
        typer.echo(f"wrote {target}")
    typer.echo(f"next: copy {env_example.name} to {ENV_FILE}, edit both, then: argus-scout check config {path}")


@tariff_app.command("now")
def tariff_now(path: Path = ExistingFile) -> None:
    """Show the active period and when it next changes."""
    tariff = load_tariff(path)
    now = datetime.now()
    period = current_period(tariff, now)
    name, seconds = next_period_change(tariff, now)
    hours, minutes = divmod(seconds // 60, 60)
    typer.echo(f"{period.name}: {tariff.format_rate(period.rate)}")
    typer.echo(f"next: {name} in {hours}h{minutes:02d}m")


@app.command()
def poll(
    config_path: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, help="scout.yaml"),
    source: str | None = typer.Option(
        None, "--source", "-s", help="Poll only this source (default: every polling source)."
    ),
    ingest: bool = typer.Option(False, "--ingest", help="Write the events to the store instead of only printing them."),
) -> None:
    """Poll sources once and print the events they return. A dry run unless --ingest is given."""
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    built = build_sources(config)
    if source is not None:
        bound = built.get(source)
        if bound is None:
            reason = built.errors.get(source, "no source by that name")
            typer.echo(f"error: source {source}: {reason}", err=True)
            raise typer.Exit(1)
        if not bound.polls:
            typer.echo(f"error: source {source} is a {bound.kind} source; it is pushed to, not polled", err=True)
            raise typer.Exit(1)
        targets = [bound]
    else:
        targets = built.polling
        for name, reason in built.errors.items():
            typer.echo(f"source {name}: error: {reason}", err=True)
    if not targets:
        typer.echo("no polling sources configured")
        raise typer.Exit(1 if built.errors else 0)
    inbox = Inbox(SqliteStore(config.store.path)) if ingest else None
    failed = bool(built.errors) and source is None
    try:
        for bound in targets:
            try:
                events = asyncio.run(bound.plugin.poll(bound.config))  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 — one failing source doesn't stop the others
                typer.echo(f"source {bound.name}: error: {exc}", err=True)
                failed = True
                continue
            typer.echo(f"source {bound.name}: {len(events)} events")
            for event in events:
                line = f"  [{event.severity.value}] {event.source}/{event.event_id}: {event.summary}"
                if inbox is not None:
                    try:
                        line = f"{line} ({inbox.ingest(event).outcome.value})"
                    except InvalidEvent as exc:
                        line, failed = f"{line} (refused: {exc})", True
                typer.echo(line)
    finally:
        if inbox is not None:
            inbox.store.close()
    if not ingest:
        typer.echo("dry run: nothing was written (pass --ingest to store these)")
    if failed:
        raise typer.Exit(1)


@app.command()
def analyze(
    config_path: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, help="scout.yaml"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Work on an in-memory copy of the store: show what would change, write nothing."
    ),
) -> None:
    """Run one signal evaluation and engine cycle against the configured Prometheus, and print the report.

    For testing rules; the server runs the same cycle on its schedule. Scout only proposes and (by
    standing rule) approves: nothing here deploys or acts.
    """
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if not config.services.prometheus_url:
        typer.echo("error: services.prometheus_url is not set", err=True)
        raise typer.Exit(1)
    if config.files.signals is None:
        typer.echo("error: files.signals is not set", err=True)
        raise typer.Exit(1)
    ruleset = load_signal_rules(config.files.signals)
    if ruleset.file_error:
        typer.echo(f"error: {config.files.signals}: {ruleset.file_error}", err=True)
        raise typer.Exit(1)
    for error in ruleset.errors:
        typer.echo(f"signals: skipped {error}", err=True)
    store = SqliteStore.copy_of(config.store.path) if dry_run else SqliteStore(config.store.path)
    try:
        approvals = StandingApprovals(config.files.approvals, store=store)
        engine = RecommendationEngine(store, approvals)
        client = PrometheusClient(config.services.prometheus_url)
        state, now, tariff = SignalState(store), engine.clock(), TariffFile(config.files.tariff)

        async def run() -> Evaluation:
            hits = await evaluate(ruleset.rules, client, now, state=state)
            tariff_hits = await evaluate_tariff(
                ruleset.rules, client, tariff.get(), now, tz=config.schedule.tz, state=state, tariff_error=tariff.error
            )
            return hits.merge(tariff_hits).settle(ruleset.rules, now, state=state)

        hits = asyncio.run(run())
        report = engine.run_cycle(hits)
        report.verdicts = Verifier(store, clock=engine.clock).run(hits, ruleset.rules)
    finally:
        store.close()
    typer.echo(f"{len(ruleset.rules)} rules: {len(hits)} firing, {hits.pending} pending")
    for line in report.lines():
        typer.echo(f"  {line}")
    typer.echo(report.summary())
    if dry_run:
        typer.echo("dry run: nothing was written")
    if report.unknown or ruleset.errors:
        raise typer.Exit(1)


@app.command()
def brief(
    config_path: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, help="scout.yaml"),
    kind: str = typer.Option("morning", "--kind", "-k", help=f"Report kind: {', '.join(ON_REQUEST_KINDS)}."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Store nothing: no report, no usage count, no memory file. The model is still asked."
    ),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip the model and write the report from the template."),
) -> None:
    """Write one report now and print it (the server writes the scheduled ones).

    The model's daily cap applies; over it, or with the model unreachable, the report comes from the template.
    A status report covers the open items the heartbeat policy's report rules allow (rest and quiet hours
    aside). A suite report lists every Argus service with its health and version, as Prometheus has them now; it
    is always a plain listing, never model-written. The report only describes and recommends: nothing here acts.
    """
    if kind not in ON_REQUEST_KINDS:
        typer.echo(f"error: unknown kind {kind!r} (known: {', '.join(ON_REQUEST_KINDS)})", err=True)
        raise typer.Exit(1)
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    store = SqliteStore.copy_of(config.store.path) if dry_run else SqliteStore(config.store.path)
    narrator = build_narrator(config, store, budget_from_config(config, counter=store, persist=not dry_run))
    try:
        groups = None
        if kind == "status":
            policy = PolicyFile(config.files.heartbeat).get()
            groups = [g for g in Inbox(store).open_grouped() if report_gate(g.latest, policy)[0]]
        report = asyncio.run(narrator.report(kind, groups=groups, use_llm=not no_llm, dry_run=dry_run, trigger="cli"))
    except (SuiteNotConfigured, SuiteUnavailable) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    finally:
        if narrator.generator is not None:
            narrator.generator.close()
        store.close()
    meta = report.meta
    source = f"model {meta.get('model')}" if meta["path"] == "llm" else f"template ({meta['fallback_reason']})"
    if meta.get("persona_error"):
        typer.echo(f"persona: using the default ({meta['persona_error']})", err=True)
    typer.echo(report.text)
    typer.echo(f"-- {kind} report from {source}" + ("; dry run, nothing stored" if dry_run else f", id {report.id}"))


@app.command()
def deliver(
    config_path: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, help="scout.yaml"),
    latest: bool = typer.Option(False, "--latest", help="Send the newest stored report (the only mode for now)."),
    kind: str | None = typer.Option(None, "--kind", "-k", help="The newest report of this kind (default: any)."),
    channel: list[str] | None = typer.Option(
        None, "--channel", help="Send only to this channel, repeatable (default: every channel)."
    ),
    force: bool = typer.Option(
        False, "--force", help="Send again to channels that already have it, under the same delivery id."
    ),
) -> None:
    """Send a stored report to the configured channels.

    Idempotent: a channel that already has the report is skipped (shown as duplicate) unless --force. Voice
    channels follow the heartbeat policy (quiet hours, rest hours) and the daily speech caps the same as the
    server does.
    """
    if not latest:
        typer.echo("error: say which report: --latest", err=True)
        raise typer.Exit(2)
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    store = SqliteStore(config.store.path)
    try:
        channels, dispatcher = build_dispatcher(config, store=store, budget=budget_from_config(config, counter=store))
        for name, reason in channels.errors.items():
            typer.echo(f"channel {name}: error: {reason}", err=True)
        off = [name for name in channel or [] if name in channels.disabled]
        if off:
            typer.echo(f"error: channel {', '.join(off)} is disabled (enabled: false)", err=True)
            raise typer.Exit(1)
        unknown = [name for name in channel or [] if channels.get(name) is None]
        if unknown:
            typer.echo(f"error: no channel named {', '.join(unknown)}", err=True)
            raise typer.Exit(1)
        if not channels.channels:
            typer.echo("error: no channels configured", err=True)
            raise typer.Exit(1)
        report = store.latest_report(kind)
        if report is None:
            typer.echo(f"error: no {kind + ' ' if kind else ''}report stored yet", err=True)
            raise typer.Exit(1)
        typer.echo(f"report {report.id} ({report.kind}, {report.generated_at:%Y-%m-%d %H:%M} UTC)")
        result = asyncio.run(dispatcher.deliver(Delivery.from_report(report), force=force, only=channel or None))
    finally:
        store.close()
    for row in result.results:
        why = row.error if row.status == "failed" else row.detail
        typer.echo(f"  {row.channel}: {row.status}" + (f" ({why})" if why else ""))
    if result.failed:
        raise typer.Exit(1)


@app.command()
def serve(
    config_path: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        envvar=[CONFIG.name, *CONFIG.aliases],
        exists=True,
        dir_okay=False,
        help="scout.yaml; refuses to start if it is invalid. In the container image: /config/scout.yaml.",
    ),
    host: str | None = typer.Option(
        None,
        help="Bind address (default: server.host, else 127.0.0.1). Reads are open unless server.read_auth: "
        "keep it on loopback.",
    ),
    port: int | None = typer.Option(None, help="TCP port (default: server.port, else 8400)."),
) -> None:
    """Run the HTTP server and the scheduler (needs the server extra)."""
    config = ScoutConfig()
    if config_path is not None:
        try:
            config = load_config(config_path)
        except ConfigError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
    host = host or config.server.host
    port = port or config.server.port
    if host not in ("127.0.0.1", "::1", "localhost") and not config.server.read_auth:
        typer.echo(f"warning: binding {host} with server.read_auth off: anyone who reaches it can read", err=True)
    try:
        import uvicorn

        from argus_scout.server.app import create_app
    except ImportError as exc:
        typer.echo("the server needs the [server] extra: pip install 'argus-scout[server]'", err=True)
        raise typer.Exit(1) from exc
    uvicorn.run(create_app(config), host=host, port=port)


if __name__ == "__main__":
    app()
