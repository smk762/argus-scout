from __future__ import annotations

import os
from pathlib import Path

import pytest
from hypothesis import settings as _hyp

from argus_scout.declared import CONFIG, SETTINGS

# Property tests (hypothesis): CI runs a fixed set of examples, so a red run is the same run on a re-try and a green
# one doesn't hide a flake behind luck; a local run explores new ones. HYPOTHESIS_PROFILE=deep hunts (thousands of
# examples per test) when a parser, a pattern check or a lifecycle changes.
_hyp.register_profile("ci", derandomize=True, deadline=None, print_blob=True, database=None)
_hyp.register_profile("dev", deadline=None)
_hyp.register_profile("deep", deadline=None, max_examples=3000)
_hyp.load_profile(os.environ.get("HYPOTHESIS_PROFILE") or ("ci" if os.environ.get("CI") else "dev"))

DECLARED = tuple(name for setting in (CONFIG, *SETTINGS) for name in (setting.name, *setting.aliases))


@pytest.fixture(autouse=True)
def no_suite_settings(monkeypatch):
    """Tests never read a developer's suite settings file (``~/.config/argus/suite.env``) or the suite-wide service
    URLs exported in their shell: a config that leaves a ``url`` out would otherwise validate on one machine only.
    Nor any other declared setting, under its new name or its old one."""
    monkeypatch.setenv("ARGUS_ENV_FILE", "off")
    for name in (*DECLARED, "ARGUS_PEER", "ARGUS_BUILD"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def write_file(tmp_path):
    """Write a file and bump its mtime, so mtime-keyed caches see every write.

    Each write's mtime is a second past both its own and the previous write's, so two quick rewrites (the
    filesystem clock is coarse) never share one, whatever their contents."""
    last = [0]

    def write(name: str, text: str) -> Path:
        path = tmp_path / name
        path.write_text(text)
        st = path.stat()
        last[0] = max(st.st_mtime_ns, last[0]) + 1_000_000_000
        os.utime(path, ns=(st.st_atime_ns, last[0]))
        return path

    return write
