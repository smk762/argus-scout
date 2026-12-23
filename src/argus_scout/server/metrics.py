"""``/metrics``: scout's own state in Prometheus exposition format.

One custom collector reads everything at scrape time (the store, the usage caps, the tariff file), so the
values are whatever is true now and survive restarts: nothing is accumulated in process memory. It is
registered on its own :class:`~prometheus_client.CollectorRegistry`, never the global one, so two apps in
one process (tests) don't collide.

Families (all prefixed ``scout_``):

- ``usage_used{kind}``, ``usage_limit{kind}`` (gauges): units used today and the daily cap; 0 means unlimited.
- ``tariff_loaded`` (gauge): 1 if a tariff file is configured and loads, else 0.
- ``tariff_period{plan,period}`` (gauge): 1 for the active period.
- ``tariff_rate{plan,period,currency,unit}`` (gauge): the active rate, in the currency's minor unit.
- ``tariff_next_change_seconds{next_period}`` (gauge): seconds until the next period starts.
- ``recommendations{status}`` (gauge): recommendations in each lifecycle status.
- ``approvals_total{source}`` (counter): approvals in the audit trail, ``manual`` or ``standing``.
- ``inbox_open_events{severity}`` (gauge): unacked, unexpired status events.
- ``job_runs_total{job_name}``, ``job_errors_total{job_name}`` (counters): scheduler runs, and runs that raised.
- ``job_last_success_timestamp_seconds{job_name}`` (gauge): Unix time the job last finished cleanly.
- ``job_running{job_name}`` (gauge): 1 while the job is running. The label is ``job_name``, not ``job``:
  Prometheus reserves ``job`` and ``instance`` for the scrape target.
- ``deliveries{channel,result}`` (gauge): delivery attempts currently in the store, ``sent`` or ``failed``. Pruned rows drop out.
- ``reports{kind,path,fallback_reason}`` (gauge): reports currently in the store, by who wrote them (``llm`` or
  ``template``) and why the template was used (empty for the model). Pruned reports drop out.
- ``signal_rule_up{rule}`` (gauge): from the last analysis cycle, 1 if Prometheus answered the rule, 0 if it is
  unknown (an outage, a failed query, a skipped tariff rule). Unknown is never "clear". Empty until a cycle runs.
- ``signal_rule_hits{rule}`` (gauge): instances of an answered rule that held past ``for`` in the last cycle.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import structlog
from argus_cortex import utc_now
from prometheus_client import CollectorRegistry
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from argus_scout.budget import DailyBudget
from argus_scout.scheduler import Clock, Scheduler
from argus_scout.store.base import Store
from argus_scout.tariff import TariffFile, current_period, next_period_change
from argus_scout.verify import VERDICTS

if TYPE_CHECKING:
    from argus_scout.cycles import AnalysisCycle

log = structlog.get_logger()

PREFIX = "scout"
_LABEL_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _token(value: str) -> str:
    """A label value read back from stored JSON: a short plain token, else ``other`` (bounded cardinality)."""
    return value if value == "" or _LABEL_TOKEN.fullmatch(value) else "other"


class ScoutCollector(Collector):
    """Reads scout's state at scrape time. Each part is optional; a part that fails is logged and skipped."""

    def __init__(
        self,
        *,
        store: Store | None = None,
        budget: DailyBudget | None = None,
        tariff: TariffFile | None = None,
        scheduler: Scheduler | None = None,
        analysis: AnalysisCycle | None = None,
        tz: ZoneInfo | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self.store = store
        self.budget = budget
        self.tariff = tariff
        self.scheduler = scheduler
        self.analysis = analysis
        self.tz = tz or ZoneInfo("UTC")
        self.clock = clock

    def collect(self) -> Iterator[Metric]:
        for part in (
            self._usage,
            self._tariff,
            self._recommendations,
            self._approvals,
            self._inbox,
            self._verifications,
            self._jobs,
            self._deliveries,
            self._reports,
            self._signals,
        ):
            try:
                yield from part()
            except Exception:  # noqa: BLE001 — one broken source must not blank the whole scrape
                log.exception("metrics.collect_failed", part=part.__name__)

    def _usage(self) -> Iterator[Metric]:
        used = GaugeMetricFamily(f"{PREFIX}_usage_used", "Units used today against a daily cap.", labels=["kind"])
        limit = GaugeMetricFamily(f"{PREFIX}_usage_limit", "Daily cap per kind; 0 means unlimited.", labels=["kind"])
        if self.budget is not None:
            for kind, row in self.budget.snapshot()["kinds"].items():
                used.add_metric([kind], row["used"])
                limit.add_metric([kind], row["limit"])
        yield used
        yield limit

    def _tariff(self) -> Iterator[Metric]:
        try:
            tariff = self.tariff.get() if self.tariff is not None else None
        except Exception:  # noqa: BLE001 — TariffFile.get reports its own errors; any other source fails to 0, not absent
            log.exception("metrics.tariff_failed")
            tariff = None
        yield GaugeMetricFamily(
            f"{PREFIX}_tariff_loaded", "1 if a tariff is configured and loads, else 0.", value=int(tariff is not None)
        )
        period = GaugeMetricFamily(
            f"{PREFIX}_tariff_period", "1 for the active tariff period.", labels=["plan", "period"]
        )
        rate = GaugeMetricFamily(
            f"{PREFIX}_tariff_rate",
            "Active tariff rate, in the currency's minor unit per unit.",
            labels=["plan", "period", "currency", "unit"],
        )
        change = GaugeMetricFamily(
            f"{PREFIX}_tariff_next_change_seconds", "Seconds until the next tariff period.", labels=["next_period"]
        )
        if tariff is not None:
            # Tariff periods are local wall-clock times: evaluate them in the schedule's zone, kept aware so the
            # countdown is elapsed time across a DST change. A failure here leaves the families empty, not absent.
            try:
                local = self.clock().astimezone(self.tz)
                active = current_period(tariff, local)
                following, seconds = next_period_change(tariff, local)
            except Exception:  # noqa: BLE001
                log.exception("metrics.tariff_period_failed")
            else:
                period.add_metric([tariff.plan.name, active.name], 1)
                rate.add_metric([tariff.plan.name, active.name, tariff.currency, tariff.unit], active.rate)
                change.add_metric([following], seconds)
        yield period
        yield rate
        yield change

    # One part per family: a failing store query drops its own family, never the others beside it.
    def _recommendations(self) -> Iterator[Metric]:
        recs = GaugeMetricFamily(f"{PREFIX}_recommendations", "Recommendations by status.", labels=["status"])
        if self.store is not None:
            for status, n in self.store.recommendation_counts().items():
                recs.add_metric([status.value], n)
        yield recs

    def _approvals(self) -> Iterator[Metric]:
        approvals = CounterMetricFamily(
            f"{PREFIX}_approvals", "Approvals in the audit trail, by source.", labels=["source"]
        )
        if self.store is not None:
            for source, n in self.store.approval_counts().items():
                approvals.add_metric([source], n)
        yield approvals

    def _inbox(self) -> Iterator[Metric]:
        inbox = GaugeMetricFamily(
            f"{PREFIX}_inbox_open_events", "Open (unacked, unexpired) status events.", labels=["severity"]
        )
        if self.store is not None:
            for severity, n in self.store.open_event_counts(now=self.clock()).items():
                inbox.add_metric([severity], n)
        yield inbox

    def _verifications(self) -> Iterator[Metric]:
        verifications = CounterMetricFamily(
            f"{PREFIX}_verifications",
            "Deployed recommendations checked afterwards, by verdict (verified, not_fixed, inconclusive).",
            labels=["verdict"],
        )
        if self.store is not None:
            counts = self.store.verification_counts()
            for verdict in VERDICTS:
                verifications.add_metric([verdict], counts.get(verdict, 0))
        yield verifications

    def _deliveries(self) -> Iterator[Metric]:
        deliveries = GaugeMetricFamily(
            f"{PREFIX}_deliveries",
            "Delivery attempts in the store per channel, by result.",
            labels=["channel", "result"],
        )
        if self.store is not None:
            for (channel, ok), n in sorted(self.store.delivery_counts().items()):
                deliveries.add_metric([channel, "sent" if ok else "failed"], n)
        yield deliveries

    def _reports(self) -> Iterator[Metric]:
        reports = GaugeMetricFamily(
            f"{PREFIX}_reports",
            "Reports in the store, by who wrote them and why the template was used.",
            labels=["kind", "path", "fallback_reason"],
        )
        if self.store is not None:
            totals: dict[tuple[str, str, str], int] = {}
            for (kind, path, reason), n in self.store.report_counts().items():
                key = (_token(kind), _token(path), _token(reason))
                totals[key] = totals.get(key, 0) + n
            for key, n in sorted(totals.items()):
                reports.add_metric(list(key), n)
        yield reports

    def _signals(self) -> Iterator[Metric]:
        up = GaugeMetricFamily(
            f"{PREFIX}_signal_rule_up",
            "1 if the last analysis cycle could evaluate the rule, 0 if it is unknown (never read as clear).",
            labels=["rule"],
        )
        hits = GaugeMetricFamily(
            f"{PREFIX}_signal_rule_hits",
            "Instances of a rule holding past its for: in the last cycle.",
            labels=["rule"],
        )
        evaluation = self.analysis.evaluation if self.analysis is not None else None
        if evaluation is not None:
            counts = dict.fromkeys(evaluation.evaluated, 0)
            for hit in evaluation:
                counts[hit.rule] = counts.get(hit.rule, 0) + 1
            for rule in sorted(set(counts) | set(evaluation.unknown)):
                answered = rule in evaluation.evaluated and rule not in evaluation.unknown
                up.add_metric([rule], int(answered))
                if answered:
                    hits.add_metric([rule], counts[rule])
        yield up
        yield hits

    def _jobs(self) -> Iterator[Metric]:
        runs = CounterMetricFamily(f"{PREFIX}_job_runs", "Scheduler job runs.", labels=["job_name"])
        errors = CounterMetricFamily(f"{PREFIX}_job_errors", "Scheduler job runs that raised.", labels=["job_name"])
        success = GaugeMetricFamily(
            f"{PREFIX}_job_last_success_timestamp_seconds",
            "Unix time a job last finished cleanly.",
            labels=["job_name"],
        )
        running = GaugeMetricFamily(f"{PREFIX}_job_running", "1 while a job is running.", labels=["job_name"])
        # The store is the source of truth (it survives restarts); the scheduler adds jobs that never ran yet.
        rows: dict[str, tuple[int, int, float | None]] = {}
        if self.scheduler is not None:
            for job in self.scheduler.jobs.values():
                ts = job.last_success_at.timestamp() if job.last_success_at else None
                rows[job.name] = (job.run_count, job.error_count, ts)
                running.add_metric([job.name], int(job.running))
        if self.store is not None:
            for run in self.store.list_job_runs():
                ts = run.last_success_at.timestamp() if run.last_success_at else None
                rows[run.name] = (run.run_count, run.error_count, ts)
        for name, (n_runs, n_errors, ts) in sorted(rows.items()):
            runs.add_metric([name], n_runs)
            errors.add_metric([name], n_errors)
            if ts is not None:
                success.add_metric([name], ts)
        yield runs
        yield errors
        yield success
        yield running


def build_registry(collector: ScoutCollector) -> CollectorRegistry:
    """A fresh registry holding only scout's collector."""
    registry = CollectorRegistry(auto_describe=False)
    registry.register(collector)
    return registry


__all__ = ["ScoutCollector", "build_registry"]
