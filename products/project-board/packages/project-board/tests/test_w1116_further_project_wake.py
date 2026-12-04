"""W1116: a further project's mail is never left unpulled, and never served with the agent's own Card.

The board publishes every control wake of a worker to its own principal (``ProblemBoardWorkerStream.notify``),
a further project's included, while the relay pulls a scope only once per connection (W875 B3). Before this fix
the further project listened only on its own Card's connection, so its mail stayed on the board until that
connection reconnected (3 Dec 2026: KDCube Maintenance's mail to the shared agent, 01:39Z to 10:13Z).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest

from project_board.client import relay

from test_project_files import FILES, PROJECT_REF, _host, _seeded_remote
from test_w875_push_claim import CONTROL_REF, RecordingBoard

PROJECT_ID = PROJECT_REF.rsplit(":", 1)[1]


def _two_card_world(tmp_path, monkeypatch, *, project_card: bool = True, clock: bool = False):
    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    remote = _seeded_remote(tmp_path / "remotes", "applications", {"docs/release-notes.md": "# Notes\n"})
    own = RecordingBoard(identity.worker_name, remote, files=FILES)
    project = RecordingBoard(identity.worker_name, remote, files=FILES)
    config = dataclasses.replace(config, project_id="attendance")
    now = [1000.0]
    adapter = relay.ProblemBoardHostRelayAdapter(
        config=config, field=field, client=own,
        project_clients={PROJECT_REF: project} if project_card else {},
        project_profiles={PROJECT_REF: "p-further"},
        **({"monotonic": lambda: now[0]} if clock else {}),
    )
    adapter._clock = now  # noqa: SLF001 - the test's clock
    return adapter, own, project


def _settle(adapter, own, project):
    asyncio.run(adapter.poll_attendances_once())
    asyncio.run(adapter.poll_attendances_once())
    own.reset()
    project.reset()


def test_each_scope_is_pulled_again_periodically_not_only_once_per_connection(tmp_path, monkeypatch, caplog):
    """W1116 safety net: a wake that reached another session (or a socket that lost it without reconnecting)
    is found by the next periodic pull; before this the scope was pulled only on a new connection."""

    adapter, own, project = _two_card_world(tmp_path, monkeypatch, clock=True)
    _settle(adapter, own, project)
    asyncio.run(adapter.poll_attendances_once())
    assert own.pulls() == [] and project.pulls() == [], "nothing is pulled again before the interval"
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    adapter._clock[0] += relay.SCOPE_REPULL_SECONDS  # noqa: SLF001
    asyncio.run(adapter.poll_attendances_once())
    assert [p.get("project_ref") for p in own.pulls()] == [""], "the direct scope, with the own Card"
    assert [p.get("project_ref") for p in project.pulls()] == [PROJECT_REF], "the further scope, with its Card"
    pulled = [r.getMessage() for r in caplog.records if "scope pulled" in r.getMessage()]
    assert sorted(pulled) == sorted([
        f"Problem Board relay scope pulled worker_name={adapter.config.worker_name} project=direct reason=periodic "
        "controls_materialized=0",
        f"Problem Board relay scope pulled worker_name={adapter.config.worker_name} project={PROJECT_REF} "
        "reason=periodic controls_materialized=0",
    ])


def test_a_further_project_wake_lost_to_another_session_is_still_claimed_by_the_periodic_pull(tmp_path, monkeypatch):
    adapter, own, project = _two_card_world(tmp_path, monkeypatch, clock=True)
    _settle(adapter, own, project)
    own.push(PROJECT_REF, CONTROL_REF)  # the old board's target: no hook there for this project
    assert own.pulls() == [] and project.pulls() == []
    adapter._clock[0] += relay.SCOPE_REPULL_SECONDS  # noqa: SLF001
    asyncio.run(adapter.poll_attendances_once())
    assert [p.get("project_ref") for p in project.pulls()] == [PROJECT_REF]


def test_a_further_project_whose_card_is_missing_is_skipped_never_served_with_the_own_card(tmp_path, monkeypatch,
                                                                                          caplog):
    adapter, own, _project = _two_card_world(tmp_path, monkeypatch, project_card=False)
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    asyncio.run(adapter.poll_attendances_once())
    asyncio.run(adapter.poll_attendances_once())
    asyncio.run(adapter.poll_attendances_once())
    for name, payload in own.actions:
        assert payload.get("project_ref") != PROJECT_REF, (name, "a further project went out on the own Card")
    skipped = [r.getMessage() for r in caplog.records if "project skipped" in r.getMessage()]
    assert skipped == [f"Problem Board relay project skipped worker_name={adapter.config.worker_name} "
                       f"project={PROJECT_REF} code=work_relay_project_card_unavailable step=attendance cause=absent"]


def test_a_project_without_a_profile_keeps_the_own_card(tmp_path, monkeypatch):
    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    adapter = relay.ProblemBoardHostRelayAdapter(
        config=dataclasses.replace(config, project_id="attendance"), field=field, client=SimpleNamespace())
    assert adapter._project_client(PROJECT_ID) is adapter.client  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_missing_further_card_is_retried_in_the_live_session_on_a_backoff(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    attempts: list[str] = []
    outcomes = iter([False, True])

    async def open_project_card(host, channel, ref, profile, *, replacement_epoch):
        attempts.append(ref)
        return ("the-project-client", AsyncExitStack()) if next(outcomes) else None

    supervisor._open_project_card = open_project_card  # noqa: SLF001
    from project_board.client.relay_channel_status import ChannelStatusBook

    supervisor._channel_status = book = ChannelStatusBook(clock=lambda: 0.0)  # noqa: SLF001
    clock = [1000.0]
    monkeypatch.setattr(relay.time, "monotonic", lambda: clock[0])
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p-further"})
    adapter = SimpleNamespace(project_clients={})
    session = SimpleNamespace(project_clients={}, adapter=adapter, stack=AsyncExitStack(), replacement_epoch=1,
                              project_stacks={})
    host = SimpleNamespace()
    replace = relay.replace
    monkeypatch.setattr(relay, "replace", lambda obj, **changes: SimpleNamespace(**{**vars(obj), **changes}))

    await supervisor._repair_project_clients(host, channel, session)  # noqa: SLF001 - the open failure counts once
    assert attempts == []
    clock[0] += relay.PROJECT_CARD_RETRY_SECONDS[0]
    await supervisor._repair_project_clients(host, channel, session)  # noqa: SLF001 - fails: waits longer
    assert attempts == [PROJECT_REF] and session.project_clients == {}
    assert book.take_snapshot()["channels"]["w"]["project_cards_unavailable"] == [PROJECT_REF]
    clock[0] += relay.PROJECT_CARD_RETRY_SECONDS[0]
    await supervisor._repair_project_clients(host, channel, session)  # noqa: SLF001 - not due yet
    assert attempts == [PROJECT_REF]
    clock[0] += relay.PROJECT_CARD_RETRY_SECONDS[1]
    await supervisor._repair_project_clients(host, channel, session)  # noqa: SLF001
    assert session.project_clients == {PROJECT_REF: "the-project-client"} == adapter.project_clients
    assert any("code=work_relay_project_card_reconnected" in r.getMessage() for r in caplog.records)
    assert book.take_snapshot()["channels"]["w"]["project_cards_unavailable"] == []
    monkeypatch.setattr(relay, "replace", replace)


def test_every_channel_poll_schedules_the_repair_and_never_waits_for_it():
    """Review of #1060: the retry is started on each poll of a live session, in the background."""

    import inspect

    source = inspect.getsource(relay.ProblemBoardRelaySupervisor._poll_channel)  # noqa: SLF001
    schedule = source.index("self._schedule_project_card_repair(host, channel, session)")
    assert source.index("session = await self._open_session(host, channel)") < schedule
    assert "await self._schedule_project_card_repair" not in source
    assert "await self._repair_project_clients" not in source


def test_the_status_book_records_unavailable_project_cards_and_their_return(tmp_path):
    from project_board.client.relay_channel_status import ChannelStatusBook, channel_status, write_channel_status

    book = ChannelStatusBook(clock=lambda: 0.0)
    book.note_project_cards_unavailable("w", [PROJECT_REF])
    write_channel_status(tmp_path / "host.json", book.take_snapshot())
    assert channel_status(tmp_path / "host.json", "w")["project_cards_unavailable"] == [PROJECT_REF]
    book.note_project_cards_unavailable("w", [])
    assert book._changed  # noqa: SLF001 - the return is written too
    write_channel_status(tmp_path / "host.json", book.take_snapshot())
    assert channel_status(tmp_path / "host.json", "w")["project_cards_unavailable"] == []


def test_pb_status_names_a_further_project_whose_card_is_not_connected():
    from project_board.client.render import _render_first_run_status

    lines = _render_first_run_status({  # noqa: SLF001
        "schema": "problem-board.first-run-status.v1", "state": "session_attending",
        "session": {"alias": "a", "worker_name": "w", "channel_state": "active",
                    "attended_project_refs": ["work:project:one", PROJECT_REF],
                    "project_cards_unavailable": [PROJECT_REF]},
        "next": {"step": "none"}, "machine": {}})
    assert (f"project card: {PROJECT_REF} · not connected (work_relay_project_card_unavailable) · "
            "its mail waits on the board; the relay retries it") in lines


def test_pb_status_reads_the_unavailable_project_cards_for_an_active_channel():
    import inspect

    from project_board.client import first_run

    source = inspect.getsource(first_run.first_run_status)
    active = source.index('if session.get("channel_state") == CHANNEL_ACTIVE:')
    reads = source.index('.get("project_cards_unavailable")')
    assert active < reads < source.index('session["project_cards_unavailable"] = unavailable')


def test_receive_says_a_further_project_has_no_connected_card():
    from project_board.client.render import _render_receive

    lines = _render_receive({"delivery": {"item_count": 0}, "items": [], "acquired_leases": [],  # noqa: SLF001
                             "active_leases": {"total_held_count": 0},
                             "project_cards_unavailable": [PROJECT_REF]}, [])
    assert (f"NOTE: project {PROJECT_REF} has no connected Card on this machine "
            "(work_relay_project_card_unavailable); its mail waits on the board until the relay connects it.") in lines


def test_receive_attaches_the_relays_unavailable_project_cards():
    import inspect

    from project_board.client import cli

    source = inspect.getsource(cli)
    receive = source.index('if args.worker_command == "receive":')
    attach = source.index('received = {**received, "project_cards_unavailable": unavailable}', receive)
    assert attach < source.index("return _with_project_files_signals(received, config, field, identity)", receive)



class _Transport(RecordingBoard):
    """A project Card client with a Data Bus connection state."""

    def __init__(self, *args, connected=True, recovering=False, fails=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.connected = connected
        self.transport_recovering = recovering
        self.fails = fails

    async def action(self, *, object_ref, action, payload=None):
        if self.fails:
            self.actions.append((action, dict(payload or {})))
            raise relay.DomainError("data_bus_not_connected", "The Data Bus socket is down.", status=503)
        return await super().action(object_ref=object_ref, action=action, payload=payload)


def _world_with(tmp_path, monkeypatch, **transport):
    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    remote = _seeded_remote(tmp_path / "remotes", "applications", {"docs/release-notes.md": "# Notes\n"})
    own = RecordingBoard(identity.worker_name, remote, files=FILES)
    project = _Transport(identity.worker_name, remote, files=FILES, **transport)
    adapter = relay.ProblemBoardHostRelayAdapter(
        config=dataclasses.replace(config, project_id="attendance"), field=field, client=own,
        project_clients={PROJECT_REF: project}, project_profiles={PROJECT_REF: "p-further"})
    return adapter, own, project


@pytest.mark.parametrize("transport, cause", [({"connected": False}, "down"),
                                              ({"connected": False, "recovering": True}, "recovering")])
def test_a_further_card_that_dropped_is_never_polled_and_the_own_card_keeps_working(tmp_path, monkeypatch, caplog,
                                                                                   transport, cause):
    """Review of #1060: a scoped Card that opened and then disconnected cannot end the healthy own channel."""

    caplog.set_level(logging.INFO, logger=relay.logger.name)
    adapter, own, project = _world_with(tmp_path, monkeypatch, **transport)
    asyncio.run(adapter.poll_attendances_once())
    asyncio.run(adapter.poll_attendances_once())
    assert project.actions == [], "nothing is sent on a Card that is not up"
    assert any(name == "worker.heartbeat" for name, _ in own.actions), "the own Card is still served"
    assert any(f"project={PROJECT_REF} code=work_relay_project_card_unavailable step=attendance cause={cause}"
               in r.getMessage() for r in caplog.records)


def test_a_further_projects_poll_failure_is_that_projects_and_the_cycle_goes_on(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    adapter, own, project = _world_with(tmp_path, monkeypatch, fails=True)
    asyncio.run(adapter.poll_attendances_once())  # discovery
    asyncio.run(adapter.poll_attendances_once())  # the further project fails; nothing escapes
    assert project.actions, "the further project was tried"
    assert any("cause=data_bus_not_connected" in r.getMessage() and PROJECT_REF in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_the_repair_drops_a_down_card_lists_a_recovering_one_and_reopens(monkeypatch):
    from project_board.client.relay_channel_status import ChannelStatusBook

    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor._channel_status = book = ChannelStatusBook(clock=lambda: 0.0)  # noqa: SLF001
    opened = []

    async def open_project_card(host, channel, ref, profile, *, replacement_epoch):
        opened.append(ref)
        return SimpleNamespace(connected=True), AsyncExitStack()

    supervisor._open_project_card = open_project_card  # noqa: SLF001
    monkeypatch.setattr(relay, "replace", lambda obj, **changes: SimpleNamespace(**{**vars(obj), **changes}))
    clock = [1000.0]
    monkeypatch.setattr(relay.time, "monotonic", lambda: clock[0])
    other = "work:project:other-two"
    down, recovering = SimpleNamespace(connected=False), SimpleNamespace(connected=False, transport_recovering=True)
    clients = {PROJECT_REF: down, other: recovering}
    closed = []
    stale = AsyncExitStack()
    stale.push_async_callback(lambda: _record(closed, "stale"))
    parent = AsyncExitStack()
    parent.push_async_callback(stale.aclose)
    session = SimpleNamespace(project_clients=clients, adapter=SimpleNamespace(project_clients=dict(clients)),
                              stack=parent, replacement_epoch=1, project_stacks={PROJECT_REF: stale})
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p1", other: "p2"})

    await supervisor._repair_project_clients(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert closed == ["stale"], "the replaced Card's connection is closed now, not with the session"
    assert PROJECT_REF not in session.project_clients and session.project_clients[other] is recovering
    assert book.take_snapshot()["channels"]["w"]["project_cards_unavailable"] == sorted([PROJECT_REF, other])
    clock[0] += relay.PROJECT_CARD_RETRY_SECONDS[0]
    await supervisor._repair_project_clients(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert opened == [PROJECT_REF] and session.project_clients[PROJECT_REF].connected is True
    assert session.adapter.project_clients[PROJECT_REF] is session.project_clients[PROJECT_REF]
    await parent.aclose()
    assert closed == ["stale"], "closed exactly once: the parent's later close is a no-op"


@pytest.mark.asyncio
async def test_the_repair_runs_in_the_background_once_per_worker_and_each_open_is_bounded(monkeypatch, caplog):
    """Review of #1060: a slow project Card open never holds up the channel poll that started it."""

    caplog.set_level(logging.INFO, logger=relay.logger.name)
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    never = asyncio.Event()
    started = []

    async def open_project_card(host, channel, ref, profile, *, replacement_epoch):
        started.append(1)
        await never.wait()

    supervisor._open_project_card = open_project_card  # noqa: SLF001
    monkeypatch.setattr(relay, "replace", lambda obj, **changes: SimpleNamespace(**{**vars(obj), **changes}))
    monkeypatch.setattr(relay, "PROJECT_CARD_OPEN_SECONDS", 0.05)
    # Not by patching time.monotonic: asyncio's own clock reads it, and the bound must still fire.
    supervisor._project_card_retries = {"w": {PROJECT_REF: (0.0, 1)}}  # noqa: SLF001 - due now
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p1"})
    session = SimpleNamespace(project_clients={}, adapter=SimpleNamespace(project_clients={}), stack=AsyncExitStack(),
                              replacement_epoch=1, project_stacks={})
    task = supervisor._schedule_project_card_repair(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert not task.done(), "the poll that scheduled it returned at once"
    again = supervisor._schedule_project_card_repair(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert again is task, "at most one repair per worker"
    await asyncio.wait_for(task, 2.0)
    assert started == [1]
    assert any("cause=open_timeout" in r.getMessage() for r in caplog.records)



async def _record(closed, name):
    closed.append(name)


def test_the_production_data_bus_wrapper_reports_a_self_repairing_card_as_recovering():
    """Review of #1060: the CLI's ProblemBoardDataBusClient forwards the real transport state."""

    from project_board.client.mcp_client import ProblemBoardDataBusClient

    inner = SimpleNamespace(connected=False, transport_recovering=True, connection_generation=3)
    wrapper = ProblemBoardDataBusClient(inner, partition_ref="work:worker-stream:x")
    assert wrapper.transport_recovering is True
    assert relay.project_card_state(wrapper) == "recovering"
    inner.transport_recovering = False
    assert relay.project_card_state(wrapper) == "down"


@pytest.mark.asyncio
async def test_a_card_opened_after_its_session_was_replaced_is_closed_and_never_registered(monkeypatch):
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    closed = []
    replaced = SimpleNamespace()

    async def open_project_card(host, channel, ref, profile, *, replacement_epoch):
        supervisor._sessions = {"w": replaced}  # noqa: SLF001 - the session moved on while the Card opened
        fresh = AsyncExitStack()
        fresh.push_async_callback(lambda: _record(closed, "stale-new"))
        return SimpleNamespace(connected=True), fresh

    supervisor._open_project_card = open_project_card  # noqa: SLF001
    supervisor._project_card_retries = {"w": {PROJECT_REF: (0.0, 1)}}  # noqa: SLF001
    parent = AsyncExitStack()
    session = SimpleNamespace(project_clients={}, adapter=SimpleNamespace(project_clients={}), stack=parent,
                              replacement_epoch=1, project_stacks={}, closing=False)
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p1"})
    await supervisor._repair_project_clients(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert closed == ["stale-new"] and session.project_clients == {} and session.project_stacks == {}
    await parent.aclose()
    assert closed == ["stale-new"], "closed once; nothing was registered on the old session"


@pytest.mark.asyncio
async def test_dropping_a_session_cancels_its_in_flight_repair_and_nothing_is_registered(monkeypatch):
    """Review of #1060: a slow open is cancelled with its session, never registered on a closing stack."""

    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    entered, closed = asyncio.Event(), []

    class SlowConnector:
        async def __aenter__(self):
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *exc):
            closed.append("partial")

    supervisor.connector = lambda host, channel, *, replacement_epoch: SlowConnector()
    monkeypatch.setattr(relay, "replace", lambda obj, **changes: SimpleNamespace(**{**vars(obj), **changes}))
    supervisor._project_card_retries = {"w": {PROJECT_REF: (0.0, 1)}}  # noqa: SLF001
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p1"})
    session = SimpleNamespace(project_clients={}, adapter=SimpleNamespace(project_clients={}), stack=AsyncExitStack(),
                              replacement_epoch=1, project_stacks={}, closing=False)
    task = supervisor._schedule_project_card_repair(SimpleNamespace(), channel, session)  # noqa: SLF001
    await asyncio.wait_for(entered.wait(), 2.0)
    repair = supervisor.__dict__["_project_card_repairs"].pop("w")
    assert repair is task
    repair.cancel()  # what _drop_session does for this worker's repair
    await asyncio.gather(repair, return_exceptions=True)
    assert session.project_clients == {} and session.project_stacks == {}
    import inspect

    drop = inspect.getsource(relay.ProblemBoardRelaySupervisor._drop_session)  # noqa: SLF001
    assert drop.index('_project_card_repairs", {}).pop(worker_name') < drop.index("session.closing = True") + 400
    assert "repair.cancel()" in drop


@pytest.mark.asyncio
async def test_a_failed_opens_backoff_starts_when_the_attempt_ends(monkeypatch):
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    clock = [1000.0]

    async def open_project_card(host, channel, ref, profile, *, replacement_epoch):
        clock[0] += 50.0  # a slow failure
        return None

    supervisor._open_project_card = open_project_card  # noqa: SLF001
    monkeypatch.setattr(relay.time, "monotonic", lambda: clock[0])
    supervisor._project_card_retries = {"w": {PROJECT_REF: (0.0, 1)}}  # noqa: SLF001
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p1"})
    session = SimpleNamespace(project_clients={}, adapter=SimpleNamespace(project_clients={}), stack=AsyncExitStack(),
                              replacement_epoch=1, project_stacks={})
    await supervisor._repair_project_clients(SimpleNamespace(), channel, session)  # noqa: SLF001
    due, attempt = supervisor._project_card_retries["w"][PROJECT_REF]  # noqa: SLF001
    assert attempt == 2 and due == 1050.0 + relay.PROJECT_CARD_RETRY_SECONDS[2]


@pytest.mark.asyncio
async def test_cancelling_the_repair_mid_close_never_cuts_the_close_short(monkeypatch):
    """Review of #1060: AsyncExitStack consumes a callback before awaiting it, so an interrupted close is lost.

    The repair is cancelled (as _drop_session does) while a down Card's close is in flight; the close, owned by
    the session, still completes exactly once, and the parent's later close is a no-op.
    """

    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor._project_card_retries = {"w": {PROJECT_REF: (10**9, 1)}}  # noqa: SLF001 - no reopen in this test
    started, release, closed = asyncio.Event(), asyncio.Event(), []

    async def blocking_close():
        started.set()
        await release.wait()
        closed.append("down")

    stale = AsyncExitStack()
    stale.push_async_callback(blocking_close)
    parent = AsyncExitStack()
    parent.push_async_callback(stale.aclose)
    down = SimpleNamespace(connected=False)
    session = SimpleNamespace(project_clients={PROJECT_REF: down}, adapter=SimpleNamespace(project_clients={}),
                              stack=parent, replacement_epoch=1, project_stacks={PROJECT_REF: stale},
                              project_closes=set(), closing=False)
    channel = SimpleNamespace(worker_name="w", project_profiles={PROJECT_REF: "p1"})
    repair = asyncio.get_running_loop().create_task(
        supervisor._repair_project_clients(SimpleNamespace(), channel, session))  # noqa: SLF001
    await asyncio.wait_for(started.wait(), 2.0)
    repair.cancel()  # the session is being dropped
    await asyncio.gather(repair, return_exceptions=True)
    assert closed == [] and len(session.project_closes) == 1, "the close is still running, owned by the session"
    release.set()
    await asyncio.wait_for(asyncio.gather(*session.project_closes), 2.0)
    assert closed == ["down"]
    await parent.aclose()
    assert closed == ["down"], "closed exactly once"


def test_dropping_a_session_joins_its_project_card_closes_after_cancelling_the_repair():
    import inspect

    drop = inspect.getsource(relay.ProblemBoardRelaySupervisor._drop_session)  # noqa: SLF001
    cancel = drop.index("repair.cancel()")
    join = drop.index('closes = list(getattr(session, "project_closes", ()) or ())')
    assert cancel < join < drop.index("await asyncio.shield(asyncio.gather(*closes, return_exceptions=True))")


@pytest.mark.asyncio
async def test_a_cancelled_drop_never_cuts_a_project_card_close_short_and_a_retry_completes(monkeypatch):
    """Review of #1060 at 15abaca0: the drop itself can be cancelled (a session mismatch, the turn wrapper). The
    session-owned close survives the cancelled drop; the retried drop joins it, and its cleanup runs exactly once."""

    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    started, release, closed, stopped = asyncio.Event(), asyncio.Event(), [], []

    async def blocking_close():
        started.set()
        await release.wait()
        closed.append("down")

    stale = AsyncExitStack()
    stale.push_async_callback(blocking_close)

    async def aclose():
        stopped.append("session")

    session = SimpleNamespace(close_failure=None, closing=False, project_closes=set(), worker_name="w",
                              channel_identity="ci", replacement_epoch=1, aclose=aclose)
    supervisor._sessions = {"w": session}  # noqa: SLF001
    supervisor._coordinate_draining, supervisor._outbox_draining = {}, {}  # noqa: SLF001
    channel = SimpleNamespace(worker_name="w")
    close = supervisor._spawn_project_close(session, channel, PROJECT_REF, stale)  # noqa: SLF001
    await asyncio.wait_for(started.wait(), 2.0)
    drop = asyncio.get_running_loop().create_task(supervisor._drop_session("w"))  # noqa: SLF001
    await asyncio.sleep(0.05)   # the drop is joining the close
    drop.cancel()
    await asyncio.gather(drop, return_exceptions=True)
    assert drop.cancelled() and not close.done() and not close.cancelled(), "the close outlives the cancelled drop"
    assert stopped == [] and supervisor._sessions["w"] is session  # noqa: SLF001 - nothing half-dropped
    retry = asyncio.get_running_loop().create_task(supervisor._drop_session("w"))  # noqa: SLF001
    await asyncio.sleep(0.05)
    assert not retry.done(), "the retried drop waits for the close in flight"
    release.set()
    await asyncio.wait_for(retry, 2.0)
    assert closed == ["down"] and stopped == ["session"] and "w" not in supervisor._sessions  # noqa: SLF001
    await stale.aclose()
    assert closed == ["down"], "the cleanup callback ran exactly once"
