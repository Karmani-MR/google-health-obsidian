"""The MCP server through a real client session: in process, and as a stdio child process."""
import asyncio
import json
import sys
from datetime import date

import pytest
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

import mock_google as mg
import qa_helpers as qa
from ghsync import mcp_server
from ghsync.config import Config
from ghsync.credentials import MemoryStore
from ghsync.errors import LockedError, ReauthRequiredError
from ghsync.models import DayOutcome, FIELD_GROUPS, HealthDay, NoteResult, RunReport

D = date(2031, 3, 14)
DAY = {"date": str(D)}
RANGE = {"start": str(D), "end": str(D)}
TOOLS = {"get_health_day", "get_health_range", "sync_health_to_obsidian", "health_sync_status", "backfill_health"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    qa.freeze_config_clock(monkeypatch)
    config = Config(vault_path=tmp_path / "vault", state_dir=tmp_path / "state")
    return mcp_server.build_server(lambda: config, lambda: MemoryStore({}))


def ask(server, *calls):
    """Results of (tool, arguments) calls, or the tool list when there are none."""
    async def run():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            return [await client.call_tool(*c) for c in calls] if calls else tools
    return asyncio.run(run())


def error(result):
    assert result.is_error
    body = json.loads(result.content[0].text)
    assert set(body) == {"code", "message", "hint"} and body == result.structured_content
    return body


class Engine:
    def __init__(self, status="updated", fail=None):
        self.calls, self.status, self.fail = [], status, fail

    def _run(self, kind, start, end, dry_run=False):
        self.calls.append((kind, start, end, dry_run))
        if self.fail:
            raise self.fail
        note = NoteResult(start, f"16 Health/Daily/{start}.md", self.status, "+steps: 4321987")
        return RunReport("fake-run", kind, start, end, dry_run, "2031-03-14T00:00:00Z", "2031-03-14T00:00:01Z",
                         outcomes=[DayOutcome(start, "ok", note)])

    def sync(self, start, end, *, dry_run=False):
        return self._run("sync", start, end, dry_run)

    def backfill(self, start, end, *, dry_run=False):
        return self._run("backfill", start, end, dry_run)


@pytest.fixture
def engine(monkeypatch):
    def install(**kw):
        e = Engine(**kw)
        monkeypatch.setattr("ghsync.engine.build_engine", lambda config, store: e)
        return e
    return install


def test_exactly_five_described_tools(server):
    tools = {t.name: t for t in ask(server)}
    assert set(tools) == TOOLS
    for t in tools.values():
        assert t.description and t.output_schema["type"] == "object" and t.output_schema["properties"]
    writers = {n for n, t in tools.items() if not t.annotations.read_only_hint}
    assert writers == {"sync_health_to_obsidian", "backfill_health"}
    assert all(tools[n].annotations.destructive_hint for n in writers)
    assert tools["health_sync_status"].annotations.open_world_hint is False
    for n, default in (("sync_health_to_obsidian", True), ("backfill_health", False)):
        props = tools[n].input_schema["properties"]
        assert props["dry_run"]["default"] is default and props["start"]["format"] == "date"
    assert "confirm the date range" in tools["backfill_health"].description


def test_read_tools(server, monkeypatch):
    day = HealthDay(D, values={"steps": 0, "exercise_sessions": ["07:15 Fake Run, 32 min"]},
                    failed={"weight": "api_error"}, estimated=())
    monkeypatch.setattr("ghsync.fetch.read_range", lambda *a: {D: day})
    one, many = ask(server, ("get_health_day", DAY), ("get_health_range", RANGE))
    body = one.structured_content
    assert body["groups"]["activity"]["steps"] == 0 and body["groups"]["sleep"]["sleep_hours"] is None
    assert body["unread_fields"] == ["weight_kg", "weight_lb"] and body["complete"] is False
    assert {g: tuple(v) for g, v in body["groups"].items()} == FIELD_GROUPS
    assert many.structured_content["days"] == [body] and json.loads(one.content[0].text) == body


@pytest.mark.parametrize("tool, kind, default", [
    ("sync_health_to_obsidian", "sync", True), ("backfill_health", "backfill", False)])
def test_writers_and_their_dry_run_default(server, engine, tool, kind, default):
    e = engine()
    results = ask(server, (tool, RANGE), (tool, {**RANGE, "dry_run": True}), (tool, {**RANGE, "dry_run": False}))
    assert e.calls == [(kind, D, D, dry) for dry in (default, True, False)]
    assert [r.structured_content["dry_run"] for r in results] == [default, True, False]
    assert all(r.structured_content["counts"] == {"ok": 1} for r in results)
    assert "4321987" not in repr(results)


@pytest.mark.parametrize("tool, args, code", [
    ("get_health_day", {"date": "14/03/2031"}, "invalid_date"),
    ("get_health_day", {"date": "2031-12-31"}, "invalid_date"),
    ("get_health_day", DAY, "not_authorized"),
    ("get_health_range", {"start": "2031-03-14", "end": "2031-03-01"}, "invalid_date"),
    ("get_health_range", {"start": "2031-01-01", "end": "2031-02-01"}, "invalid_date"),
    ("sync_health_to_obsidian", {"start": "2031-01-01", "end": "2031-02-01"}, "invalid_date"),
    ("backfill_health", {"start": "2030-01-01", "end": "2031-01-01"}, "invalid_date"),
])
def test_structured_errors(server, tool, args, code):
    assert error(ask(server, (tool, args))[0])["code"] == code


def test_range_cap_says_the_limit(server):
    body = error(ask(server, ("get_health_range", {"start": "2031-01-01", "end": "2031-02-01"}))[0])
    assert "32 days" in body["message"] and "31" in body["message"] and body["hint"]


@pytest.mark.parametrize("failure, code", [
    (LockedError("busy"), "locked"), (ReauthRequiredError("x"), "reauth_required"),
    (RuntimeError("fake-CANARY 4321987"), "internal_error")])
def test_failures_do_not_leak(server, engine, failure, code, capfd, caplog):
    engine(fail=failure)
    body = error(ask(server, ("backfill_health", RANGE))[0])
    out, err = capfd.readouterr()
    assert body["code"] == code
    seen = repr(body) + out + err + caplog.text
    assert "CANARY" not in seen and "4321987" not in seen and out == ""


# -- real child process ----------------------------------------------------------------------------

def test_stdio_process_end_to_end(tmp_path):
    google = mg.MockGoogle()
    google.rollup("steps", D, {"countSum": "4321987"})
    world = qa.World(tmp_path, google)
    log = tmp_path / "stderr.txt"
    before = qa.tree(world.vault)

    async def run(env):
        params = StdioServerParameters(command=sys.executable, args=["-m", "ghsync.mcp_server"], env=env)
        with log.open("w") as err:
            async with Client(stdio_client(params, errlog=err)) as client:
                names = {t.name for t in (await client.list_tools()).tools}
                return names, [await client.call_tool(*c) for c in (
                    ("get_health_day", DAY), ("health_sync_status", {}), ("get_health_day", {"date": "x"}),
                    ("sync_health_to_obsidian", RANGE))]

    with google.serve() as served:
        names, (day, status, bad, preview) = asyncio.run(run(world.env(served)))
    assert names == TOOLS
    assert day.structured_content["groups"]["activity"]["steps"] == 4321987 and not day.is_error
    assert set(status.structured_content["checks"]) >= {"config", "vault", "credentials", "scopes"}
    assert error(bad)["code"] == "invalid_date"
    assert not preview.is_error and preview.structured_content["dry_run"] is True
    assert qa.tree(world.vault) == before and not google.writes
    text = log.read_text()
    assert "4321987" not in text and "CANARY" not in text + repr([day, status, bad, preview])
