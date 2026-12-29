# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Note that during initial 0.1.x development on launch day (2026-11-21), breaking changes were shipped in patch releases
0.1.2 and 0.1.3 (under SemVer §4 for 0.y.z) before breaking changes were strictly reserved for minor versions.

Before tagging `vX.Y.Z`, move the Unreleased notes under `## [X.Y.Z] - YYYY-MM-DD`: the release
workflow's GitHub Release takes its notes from that section and fails without one.

## [Unreleased]

### Changed
- `.env` lines may use `export` followed by a tab, matching argus-cortex's parser.
- **Breaking:** a request whose `Host` scout doesn't trust is a 403 `untrusted Host`, not a 400, and a request with no
  `Host` is refused too. `/health` and `/metrics` still answer any `Host`. Scout now uses argus-cortex's `HostGuard`, so
  `localhost.` and shorthand IPv4 (`127.1`) count as local, and scout no longer logs `server.host_refused`
  (smk762/argus-cortex#475). Requires argus-cortex 0.27.

### Fixed

- A directory at `.scout-recent-rejections.md.tmp` in the memory directory no longer stops scout from writing its
  summary of recent rejections.
- `json_poll` items that share a summary, payload and link keep their ids when only their severity, timestamps,
  `body_md`, speech or delivery flags change, so a severity change is an escalation rather than a new event. Those
  items get new ids once, on the first poll after the upgrade. Set `id:` to avoid shared ids altogether.
- The config reference says which bad `sources` and `channels` entries stop scout from starting: those of a built-in
  kind do, `snapcast`, `mask` and plugin ones don't. It said that no bad entry did.
- `docs/channels.md` says that `deliver --force` sends the same `delivery_id`, so a receiver that drops repeats
  ignores it.
- `demo.sh` reads `deploy/quickstart/.env`, as compose does, and follows `SCOUT_PUBLISH`. With the port moved there, it
  sent scout's API token to whatever else was listening on 8400, and `up --voice` refused URLs that were set.

### Security

- A `Host` header with userinfo, a path, whitespace or a bad port is refused. `evil.example@localhost` was read as
  `localhost` and let through.
- **Breaking** for plain-HTTP non-loopback webhooks with `token_env`: `webhook` channels now refuse `token_env` over
  plain `http://` unless the target is loopback or listed in `ARGUS_PLAIN_HTTP_KEY_HOSTS` (matching `mask` and `echo`),
  and the `anthropic` backend drops `x-api-key` over plain `http://` to unlisted non-loopback hosts.
- The webhook receiver example in `docs/channels.md` refuses a non-ASCII signature instead of raising, and records
  the ids it accepts, without which a captured request could be replayed for five minutes. It also gives the
  status to answer, since scout takes a 4xx other than 408 or 429 as a permanent refusal: a repeat is a 200, or a 503
  while its first copy is still being handled, and a failed message is forgotten so that scout's retry is handled. If
  you copied it, copy it again, make `seen` a dict if yours is a set, and add `working` and `handle`.

## [0.4.0] - 2026-12-27

### Added
- `services.echo.token_env`: the argus-echo consumer token sent with each synthesis. After 0.4.0, echo
  speaks in a clone that has an owner only for that owner. If `voice_clone_id` names such a clone, set
  this before you upgrade echo, or scout's speech is refused.
- A release tag creates its GitHub Release once the version is on PyPI, with that version's section of this file as
  the notes and the wheel and sdist attached (#95).
- This changelog, with a section for every release so far (#96).

### Changed
- Scout's own variables are now `ARGUS_SCOUT_<NAME>`: `ARGUS_SCOUT_CONFIG`, and the names the examples and
  `server.token_env`'s default use (`ARGUS_SCOUT_API_TOKEN`, `ARGUS_SCOUT_CI_TOKEN`, ...). The old `SCOUT_<NAME>`
  names still work, and a secret read under one logs a warning. A variable `scout.yaml` names itself is read exactly
  as named, so an existing config and `.env` need no change. The quickstart's and demo's `scout.yaml` name the new
  variables: rebuild the image when you update the checkout, because 0.3.0 and older don't read an old `.env` under
  them, and writes stay closed (smk762/argus-cortex#409).
- The `.env.example` files are generated from `argus_scout.declared`, with every line commented out.
- **Breaking:** the metrics `scout_reports_total` and `scout_deliveries_total` are now the gauges `scout_reports` and
  `scout_deliveries`, because pruning the store lowers them. Update dashboards and alerts that use the old names (#122).
- **Breaking:** a signal rule with `rejection_ttl: 0s` or `expires_after: 0s` is refused. Leave the key out for the
  default (#134).
- **Breaking:** a standing-approval rule regex with overlapping alternatives inside a repeat, like `(a|aa)+`, is
  refused: it can take exponential time (#113, #123).
- **Breaking (demo):** Grafana is published on `127.0.0.1` only. `GRAFANA_PUBLISH` is gone; `GRAFANA_PORT` moves the
  port (#120).
- A version-change event's summary names only the new version, so it no longer changes while the event lasts. The old
  version is in the body (#109).
- Requires argus-cortex 0.23 (#94, #103).

### Fixed
- Status reports: an event that escalates or recurs while a report is being written or delivered is no longer
  marked announced, so the new form is still news on the next tick.
- Recommendation engine: a leftover `draft` from a crash between the two propose writes is promoted on the next
  cycle, and the two writes now commit together.
- Snapcast: a cancel while waiting out `restore_delay` after a writer failure is reported as a cancel, not as the
  writer error.
- Docs: mask `url` and `token_env`, the suite degraded window, and HTTP budget caps now match the validators.
- Standing approvals:
  - Titles that differ only in a combining mark, such as a Devanagari or Thai vowel sign, no longer match the same
    rule (#133).
  - An `until` rule stored without an expiry is skipped and logged instead of loading and never matching (#133).
  - An approvals file that couldn't be read once is tried again on the next cycle, not only after it is edited (#133).
  - A rule being removed stops applying at once, and comes back if the store can't delete it (#118).
- `json_poll`: a reply nested too deeply to read is reported as a source failure (#132), and a path segment such as
  `--1` or `²` reads as missing instead of raising (#124).
- Tariff: hours no period covers are reported as one gap when they run across midnight, not two (#101).
- Scheduler: a job cancelled mid-run is recorded as a failed run and waits for its retry delay (#107).
- Snapcast: the volume and stream are restored only after the buffered audio has played, also when a play is
  cancelled or fails (#114, #115).
- Budget: a speak unit is no longer lost when the callback that follows a charge fails (#100).
- Quickstart: the blackbox `/health` check reads the top-level `status` wherever the key sits, and no longer accepts
  an `ok` nested in `checks` (#128, #138).
- Demo: a failed tariff write leaves no temporary file behind (#110), and tariff times are always UTC (#111).
- Docs: the webhook signature example checks the timestamp's age and drops repeated deliveries (#136), and
  `services.echo.url` is shown as required only when `peer` is unset (#104).

### Security
- Standing approvals: the pattern-search worker speaks JSON instead of pickle, so a reply on that pipe is no longer
  unpickled.
- Demo: `demo.sh` no longer puts the API token in curl's arguments, where other local users could read it, and builds
  its report request as proper JSON (#127).
- The image is built with a pinned `uv` instead of `latest` (#112).

## [0.3.0] - 2026-12-15

Some config files and rules that 0.2.0 loaded are now refused. Scout keeps running without a refused policy file or
rule, so run `argus-scout check config scout.yaml` before you restart.

### Added
- Signal rules take `clear_after` (how long a signal must be gone before its proposal retires) and `cooldown` (how long
  before the same signal may propose again), so a flapping signal doesn't churn proposals (#54).
- `POST /api/recommendations/{id}/deployed` records that a person carried out an approved recommendation. Scout then
  watches whether its signal clears and reports `verified`, `not_fixed` or `inconclusive` in the next briefing, in
  `GET /api/recommendations/{id}` and as `scout_verifications_total`. The window is the rule's `verify_for`. The
  verdict changes nothing (#55).
- Secrets named in `scout.yaml` can come from the suite settings file, as the server token already could (#53).
- Architecture decision records in `docs/adr/` (#56), and `INVARIANTS.md`, the rules a check enforces (#60).

### Changed
- **Breaking:** the image runs as `scout` (uid 1000) instead of root. A directory mounted at `/config` must be writable
  by uid 1000, or pass `--user`. The quickstart sets its own user and is unaffected (#70).
- **Breaking:** a standing-approval rule must name an analyzer (`"*"` for any), a title or an action. A rule with none
  of them used to approve every low-impact proposal, and is now refused (#67).
- **Breaking:** rule regexes that repeat a repeat, like `(a+)+`, are refused in the file and over HTTP: they can take
  exponential time (#67, #72, #77).
- **Breaking:** a `mask` channel with `token_env` needs `https`, or `http` to loopback (#84).
- **Breaking:** `heartbeat.yaml` refuses window times with a UTC offset (#58) and windows whose start and end are equal
  (#69). A fractional number keeps the default instead of being cut to a whole one (#63).
- **Breaking:** signals files refuse out-of-range durations, escalation steps that don't rise in severity (#58), and
  escalation thresholds that aren't finite (#68).
- **Breaking:** a source's `interval` must be finite and at most a year (#58).
- **Breaking (suite file):** `compose.suite.yaml` mounts the directory `/etc/argus` and adds group 8120, instead of
  mounting `~/.config/argus/suite.env`. `python -m argus_cortex.settings --container` prints the host setup (#53).
- A Prometheus outage restarts the clock for clearing a proposal, so time scout couldn't see never counts as clear
  (#54).
- An impact that names both a high and a low level is never auto-approved (#92). Negated words, as in "no significant
  impact", are ignored (#83).
- A `sources:` entry in `heartbeat.yaml` changes only the keys it gives (#68).
- Only the configured scheme, host and port skip the public-address check, so a redirect from `http` to `https` on the
  same host and port is checked too (#74).
- A numeric `json_poll` id no longer matches the same id sent as text. Events with numeric ids get new ids once (#79).
- **Breaking (demo):** the simulator is published on `127.0.0.1` only and `SIMULATOR_PUBLISH` is gone (#82).
- Requires argus-cortex 0.20 (#53, #62, #74).

### Fixed
- Standing approvals: a file rule's `title_exact` was dropped, which widened the rule to every low-impact proposal from
  its analyzer (#58). Titles that differ only in non-ASCII letters no longer match the same rule (#85).
- Voice: deliveries that overlap can't exceed the daily `speak` cap (#63), and the unit is given back when nothing is
  spoken (#63, #68), to the day it was charged (#64). A voice failure no longer stops the text delivery (#58).
- Snapcast: cancelling a play waits for its audio and always restores every setting (#58, #68, #72, #77).
- Narrative: any model error falls back to the template (#68). Fewer invented numbers pass the check, and figures such
  as "1,813," are read as one number (#58, #63, #64).
- Suite status: a health event keeps one summary while the service is unhealthy (#64), as a version-skew event does
  while the skew lasts (#67), so neither loses its ack.
- Events: a link is kept only if it is `http(s)` (#63), text flags such as `"false"` read as false (#58), and an
  unusable timestamp is refused (#67).
- Store: a failed call inside a transaction leaves nothing behind, even if the caller carries on (#67).
- Scheduler: cancelling a caller no longer cancels the job it waits for (#58, #64), a job cancelled before it starts
  isn't left marked as running (#63), and an early stop request is honoured (#68).
- Metrics: one failing store query drops only its own metrics (#64), and the tariff countdown is right across a
  daylight-saving change (#58).
- Releases: only a final version moves the image's `latest` tag (#72, #80).

### Security
- Demo: the simulator can no longer read the demo's API keys, and Grafana's login is off, so `admin`/`admin` opens
  nothing (#72).
- Third-party GitHub Actions are pinned to commit SHAs (#70).

## [0.2.0] - 2026-11-29

### Added
- Suite status: the `suite_status` source reads the health and versions of the Argus services from Prometheus, and
  raises an event when one goes down, stays degraded, changes version or differs between hosts.
  `argus-scout brief --kind suite` and `POST /api/reports` list every service on request (#33).
- `anthropic` model backend, for the Claude Messages API, with an `effort` setting (#41).
- Metrics `scout_signal_rule_up`, `scout_signal_rule_hits` and `scout_reports_total` (#41), and cortex's
  `argus_build_info` (#32).
- A Grafana demo in `deploy/quickstart`, with simulated telemetry and three scripted scenarios (#41).
- The URLs of argus-echo and argus-mask can come from the suite-wide `ARGUS_XTTS_URL`, `ARGUS_TTS_URL` and
  `ARGUS_MASK_URL` when `scout.yaml` leaves them out (#32).
- `/health` reports the suite's standard service fields beside `status` and `version` (#32).

### Changed
- **Breaking:** the `scout_job_*` metrics use the label `job_name` instead of `job`, which Prometheus renamed to
  `exported_job`. Update dashboards and alerts that match `exported_job` (#30).
- A model answer that calls something critical when no fact does, or quotes a number no fact supports, is refused and
  the template is used (#42).
- `/health` is no longer listed in `/openapi.json` (#32).
- Requires argus-cortex 0.16 (#32).

### Fixed
- Status reports: news is reported again if its delivery fails (#34), and new items are no longer crowded out by ones
  already announced (#39, #46).
- Snapcast: overlapping plays queue instead of leaving the speakers on the wrong settings (#39, #46), and a change
  whose call timed out is still undone (#34).
- Store: a failed commit no longer blocks every later write (#39), and pruning keeps events their source still
  reports (#34).
- `json_poll`: ids joined from several values can't collide (#34).
- Config: files are read as UTF-8, and one that can't be decoded is a clear error (#39, #46). `KEY="value" # comment`
  in `.env` reads as `value` (#34).
- The tariff countdown is right across a daylight-saving change (#34).

### Security
- A config error never repeats a rejected value, which may be the secret itself (#34).

## [0.1.4] - 2026-11-21

### Changed
- Reports greet for their kind, not the clock, and the model is told the date, local time and report kind (#29).
- A model answer that gives the all-clear while a warning or critical is open is refused and the template is used. A
  persona can't override this (#29).

### Fixed
- A recommendation whose severity is held shows the lowest reading for `<` rules ("fell to 12%") instead of a peak
  (#29).

## [0.1.3] - 2026-11-21

Shipped as a patch release during initial 0.1.x development on launch day; includes a breaking change to tariff rate formats before breaking changes were strictly reserved for minor releases (SemVer §4).

### Added
- A refused model answer is kept in the report's `meta` as `rejected_text`, with the reason in `rejected_check`. The
  text is never delivered (#28).
- Signal templates can use `{peak}`, the worst reading so far (#28).

### Changed
- **Breaking:** tariff rates are shown as people quote them, such as `23.7 c/kWh`. `{rate}` and `{cheaper_rate}` now
  include the unit, so remove "per kWh" after them in your own rules (#28).
- A recommendation held at a higher severity shows the current reading, its peak and the threshold that set the
  severity (#28).

### Fixed
- The check that a report names every open item accepts paraphrases and spelled-out numbers, and no longer matches
  parts of words (#28).
- Long text is cut at a sentence or word instead of mid-word (#28).

## [0.1.2] - 2026-11-21

Shipped as a patch release during initial 0.1.x development on launch day; includes a breaking change to `services.llm.max_tokens` before breaking changes were strictly reserved for minor releases (SemVer §4).

### Added
- `services.llm.think` (off by default) for Ollama, and `services.llm.extra_body` for OpenAI-compatible servers, to
  control a reasoning model's thinking (#27).

### Changed
- **Breaking:** `services.llm.max_tokens` may be at most half of `context_tokens` (#27).
- `services.llm.max_tokens` defaults to 800 for briefings and 400 for status reports (#27).

### Fixed
- A model answer that was cut off, is too short or leaves out an open warning, critical or needs-ack item is no longer
  delivered. The template is used, and it lists every such item (#27).

## [0.1.1] - 2026-11-21

### Added
- HTTP routes for standing approvals: approve with `standing` to add a rule, and list or remove rules under
  `/api/approvals/rules` (#23).
- Reports over HTTP: write one on request, list them, read one and deliver one again (#24).
- An event can carry `speech`, a sentence to say aloud in place of its summary (#26).
- `memory.write_rejections: false` keeps scout from writing in the memory directory, and `services.echo.speed` sets the
  speaking rate (#26).

### Changed
- `README.md` and files starting with `_` in the memory directory are no longer read as notes (#26).

### Fixed
- The image includes the `snapcast` and `mask` channels (#22) and reports its release version (#25).
- A disabled channel no longer needs its optional extra installed (#26).

## [0.1.0] - 2026-11-21

First release. Scout reads telemetry and reports. It never carries out what it recommends or changes the systems it
reports on. The only things it acts on are the delivery channels you configure: it writes text files, posts to webhooks,
speaks through argus-mask faces, and plays on Snapcast speakers, whose volume and stream it may change to do so.

### Added
- One config file, `scout.yaml`, with `argus-scout init` and `argus-scout check config` (#2), and a SQLite store that
  survives restarts (#3).
- Status events, pushed to a webhook or polled from any JSON endpoint, with other sources as plugins (#4).
- Signal rules in YAML over PromQL, and a recommendation engine with standing approvals and a memory of what was
  rejected and why (#6).
- Tariff-aware rules that suggest shifting load to a cheaper period and compare plans (#8).
- Morning, evening and status reports written by Ollama or any OpenAI-compatible model, or from a template when the
  model can't, with a persona and operator notes (#9).
- Delivery to a text file and signed webhooks, with other channels as plugins (#10). Voice through argus-echo (#14) to
  Snapcast speakers (#13) and argus-mask faces (#13, #18), and redelivery when a channel fails (#14).
- Daily caps on model calls and speech, and GPU leases for the model through argus-iris (#12).
- A scheduler and `/metrics` (#5), and an HTTP API that refuses writes by default, with a plain-text `/wall` (#7, #19).
- A quickstart compose file with Prometheus and Ollama (#15), and guides for every part (#16).
