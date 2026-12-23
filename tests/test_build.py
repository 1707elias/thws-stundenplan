"""Tests for downloading the plans and for surviving THWS outages."""
import http.client
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build

NOW = datetime(2026, 12, 23, 21, 0, tzinfo=timezone.utc)
CONFIG = """
base_url = "https://example.test"
refresh_hours = 6
[[sources]]
id = "a"
url = "https://example.test/a.html"
name = "Plan A"
[[calendars]]
file = "kurse.ics"
name = "Kurse"
match = ["ABAP"]
"""
PLAN = """<table>
<tr><td></td><td>Mo, 05.10.2026</td></tr>
<tr><td>9</td><td class='v' id='x1'>9:00 - 10:30<br>ABAP/4<br>Muster<br>I.2.18</td></tr>
</table>"""


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def http_error(code):
    return urllib.error.HTTPError("https://example.test", code, "x", {}, None)


@pytest.fixture
def server(monkeypatch):
    """Replaces the network: plays back outcomes and records the waits."""
    class Server:
        def __init__(self):
            self.outcomes, self.calls, self.waits = [], 0, []

    fake = Server()

    def urlopen(request, timeout):
        outcome = fake.outcomes[min(fake.calls, len(fake.outcomes) - 1)]
        fake.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(build.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", fake.waits.append)
    return fake


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "DOCS", tmp_path / "docs")
    monkeypatch.setattr(build, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    return tmp_path


def write_state(project, **extra):
    state = {"last_change": "x", "total_parsed": 1, "events": {}, **extra}
    (project / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return state


def read_state(project):
    return json.loads((project / "state.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("failure", [
    urllib.error.URLError(TimeoutError("timed out")),
    http_error(503),
    http_error(429),
    FakeResponse(TimeoutError("read timed out")),
    FakeResponse(http.client.IncompleteRead(b"half")),
])
def test_fetch_recovers_from_transient_failure(server, failure):
    server.outcomes = [failure, FakeResponse(b"ok")]
    assert build.fetch("https://example.test") == "ok"
    assert server.calls == 2
    assert len(server.waits) == 1


def test_fetch_gives_up_after_all_attempts(server):
    server.outcomes = [urllib.error.URLError("down")]
    with pytest.raises(build.SourceUnavailable):
        build.fetch("https://example.test")
    assert server.calls == 3


def test_missing_plan_fails_immediately(server):
    server.outcomes = [http_error(404)]
    with pytest.raises(urllib.error.HTTPError):
        build.fetch("https://example.test")
    assert server.calls == 1


@pytest.mark.parametrize("url", ["htps://example.test/a.html", "https://exa mple.test/a"])
def test_broken_url_in_config_fails_immediately(monkeypatch, url):
    # real urlopen: both URLs are rejected before any network access
    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("must not retry"))
    with pytest.raises((ValueError, http.client.InvalidURL)):
        build.fetch(url)


def test_calendar_survives_partial_outage_and_recovery(server, project):
    second = '[[sources]]\nid = "b"\nurl = "https://example.test/b.html"\nname = "Plan B"\n'
    (project / "config.toml").write_text(CONFIG + second, encoding="utf-8")

    def snapshot():
        files = [project / "state.json", *sorted((project / "docs").iterdir())]
        return {f.name: f.read_bytes() for f in files}

    def run(*outcomes):
        server.outcomes, server.calls = list(outcomes), 0
        build.main(now=NOW)
        return snapshot()

    plan = FakeResponse(PLAN.encode())
    before = run(plan, plan)
    # first plan loads, second one is down
    during = run(plan, urllib.error.URLError("down"))
    assert during.pop("state.json") != before["state.json"]
    assert during == {k: v for k, v in before.items() if k != "state.json"}
    assert run(plan, plan) == before


def test_short_outage_keeps_calendar_and_remembers_start(server, project, capsys):
    before = write_state(project)
    server.outcomes = [urllib.error.URLError("down")]
    build.main(now=NOW)
    assert read_state(project) == {**before, "outage_since": NOW.isoformat()}
    assert not list((project / "docs").glob("*"))
    assert "::warning" in capsys.readouterr().out


def test_ongoing_outage_does_not_move_start(server, project):
    since = (NOW - timedelta(hours=19)).isoformat()
    write_state(project, outage_since=since)
    server.outcomes = [urllib.error.URLError("down")]
    build.main(now=NOW)
    assert read_state(project)["outage_since"] == since


def test_long_outage_fails_the_run(server, project):
    write_state(project, outage_since=(NOW - timedelta(hours=24)).isoformat())
    server.outcomes = [urllib.error.URLError("down")]
    with pytest.raises(SystemExit, match="Abbruch"):
        build.main(now=NOW)


def test_outage_without_previous_state_fails(server, project):
    server.outcomes = [urllib.error.URLError("down")]
    with pytest.raises(SystemExit):
        build.main(now=NOW)
    assert not (project / "state.json").exists()


def test_recovery_clears_outage_and_builds_calendar(server, project):
    write_state(project, outage_since=NOW.isoformat())
    server.outcomes = [FakeResponse(PLAN.encode())]
    build.main(now=NOW)
    assert "outage_since" not in read_state(project)
    assert "ABAP/4" in (project / "docs" / "kurse.ics").read_text(encoding="utf-8")
