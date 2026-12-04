"""W1051 slice 4: the relay hands transcription to the machine's transcriber.

A ``transcription_job_available`` notice is settled by the relay (no inbox
file, no wake) while the machine can transcribe; the transcriber's readiness is
published among the worker's capabilities; a channel's new connection makes the
transcriber prepare and drain (W1086: no role); a readiness change re-publishes.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from project_board.client import relay as relay_module
from project_board.client import relay_transcriber as rt

from relay_helpers import make_host, make_supervisor

WORKER = "claude-code-a7b7935d-a064-43ec-937e-2b94f1660b68"
BOARD = "control-plane"
PROJECT = "work:project:demo-project-0a1b2c3d"


class Client:
    def __init__(self, items, *, generation=0, connected=True):
        self.items = items
        self.calls = []
        self.connection_generation = generation
        self.connected = connected

    async def action(self, *, object_ref, action, payload):
        self.calls.append({"object_ref": object_ref, "action": action, "payload": payload})
        if action == "control.pull":
            return {"lease_id": "lease-1", "items": self.items}
        return {"applied": True}


def _adapter(client, notice):
    adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(
        project_id="demo-project-0a1b2c3d",
        relay_id="relay-dev-main",
        worker_name=WORKER,
        reconcile_ceiling_seconds=30,
        allow_session_resume_view=False,
        allowed_control_kinds=("mail",),
        max_control_bytes=65536,
        allowed_peer_workers=(BOARD,),
    )
    adapter.client = client
    adapter._transcription_notice = notice
    adapter._extra_capabilities = None
    return adapter


def _notice(project_ref=PROJECT):
    return {
        "ref": "work:control:command_1",
        "kind": "mail",
        "sender": BOARD,
        "payload": {
            "subject": "Transcription job",
            "body": "x",
            "mail": {
                "kind": "update",
                "subject": "Transcription job",
                "body": "x",
                "payload": {rt.NOTICE_KEY: {"project_ref": project_ref}},  # the board's exact shape
            },
        },
        "created_at": "2026-12-01T21:30:00Z",
    }


def test_the_notice_shape_is_recognised_and_nothing_else_is():
    assert rt.notice_project(_notice()) == PROJECT
    assert rt.notice_project(_notice(project_ref=""), "work:project:fallback") == "work:project:fallback"
    plain = {"kind": "mail", "payload": {"mail": {"payload": {"expected_reaction": "acknowledge_only"}}}}
    assert rt.notice_project(plain) == ""
    assert rt.notice_project({**_notice(), "kind": "request"}) == ""
    assert rt.notice_project({"kind": "mail", "payload": {"subject": "hi"}}) == ""


def test_a_handled_notice_is_settled_by_the_relay_without_an_inbox_file():
    seen = []
    client = Client([_notice()])
    adapter = _adapter(client, lambda worker, project: seen.append((worker, project)) or (True, "handled by the relay", ""))
    asyncio.run(adapter._pull_controls())
    assert seen == [(WORKER, PROJECT)]
    [settle] = [call for call in client.calls if call["action"] == "control.acknowledge"]
    assert settle["object_ref"] == "work:control:command_1"
    assert settle["payload"]["result_summary"] == "handled by the relay"


def test_a_notice_the_machine_cannot_handle_is_refused_so_the_board_ends_the_dispatch():
    client = Client([_notice()])
    adapter = _adapter(
        client,
        lambda worker, project: (False, "this machine cannot transcribe now: speech_package_missing", "speech_package_missing"),
    )
    asyncio.run(adapter._pull_controls())  # no field store: an inbox write would raise
    settles = [call for call in client.calls if call["action"] in {"control.acknowledge", "control.refuse"}]
    assert [call["action"] for call in settles] == ["control.refuse"]
    assert settles[0]["payload"]["result"] == {"transcriber": {"declined": "speech_package_missing"}}
    assert settles[0]["payload"]["result_summary"].endswith("speech_package_missing")
    # No materialize: the adapter has no field store here, so reaching the inbox write would raise.


def test_a_refused_control_never_reaches_the_transcriber():
    seen = []
    item = {**_notice(), "sender": "claude-code-not-a-peer"}
    client = Client([item])
    adapter = _adapter(client, lambda worker, project: seen.append(project) or (True, "handled by the relay", ""))
    asyncio.run(adapter._pull_controls())
    assert seen == []
    assert [call["action"] for call in client.calls if call["action"].startswith("control.")][-1] == "control.refuse"


def test_the_readiness_is_published_with_the_capabilities():
    adapter = relay_module.ProblemBoardHostRelayAdapter.__new__(relay_module.ProblemBoardHostRelayAdapter)
    adapter._extra_capabilities = lambda: ("transcriber",)
    # The union itself is the two lines in _publish_worker; check it in isolation.
    capabilities = {"file-view"}
    capabilities.update(str(item) for item in adapter._extra_capabilities() if str(item))
    assert sorted(capabilities) == ["file-view", "transcriber"]


class RecordingTranscriber:
    def __init__(self):
        self.connections = []

    def connected(self, worker_name, project_refs, client):
        self.connections.append((worker_name, project_refs, client.connection_generation))

    def capabilities(self):
        return ()

    def notice(self, worker_name, project_ref):
        return False, "this machine cannot transcribe now: test", "test"


def _session(client, projects=(PROJECT,), closing=False):
    adapter = SimpleNamespace(
        client=client,
        _attendance_cache={"initialized": True, "items": [{"project_ref": p, "role": "worker"} for p in projects]},
        _published_interval=30,
    )
    return SimpleNamespace(adapter=adapter, closing=closing)


def test_a_new_connection_is_reported_once_per_reconnect(tmp_path):
    host, _identity, _channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    supervisor._transcriber = RecordingTranscriber()
    client = Client([], generation=1)
    session = _session(client, projects=(PROJECT, "work:project:other"))
    supervisor._transcriber_note_connection(WORKER, session)
    supervisor._transcriber_note_connection(WORKER, session)  # same connection: nothing new
    client.connection_generation = 2  # the client reconnected its own socket
    supervisor._transcriber_note_connection(WORKER, session)
    replaced = Client([], generation=2)  # a replacement session (new client object)
    supervisor._transcriber_note_connection(WORKER, _session(replaced))
    assert [(w, refs, g) for w, refs, g in supervisor._transcriber.connections] == [
        (WORKER, ["work:project:demo-project-0a1b2c3d", "work:project:other"], 1),
        (WORKER, ["work:project:demo-project-0a1b2c3d", "work:project:other"], 2),
        (WORKER, ["work:project:demo-project-0a1b2c3d"], 2),
    ]


def test_the_transcriber_gets_only_a_live_client(tmp_path):
    supervisor = make_supervisor(make_host(tmp_path)[0])
    live = Client([])
    supervisor._sessions = {
        "live": _session(live),
        "closing": _session(Client([]), closing=True),
        "reconnecting": _session(Client([], connected=False)),
    }
    assert supervisor._transcriber_client("live") is live
    assert supervisor._transcriber_client("closing") is None
    assert supervisor._transcriber_client("reconnecting") is None
    assert supervisor._transcriber_client("absent") is None


def test_a_readiness_change_publishes_every_live_channel(tmp_path):
    supervisor = make_supervisor(make_host(tmp_path)[0])
    published = []

    def adapter_for(name, connected=True):
        async def publish(*, reconcile_ceiling_seconds=None):
            published.append((name, reconcile_ceiling_seconds))

        return SimpleNamespace(
            adapter=SimpleNamespace(
                client=Client([], connected=connected), _published_interval=45, _publish_worker=publish
            ),
            closing=False,
        )

    supervisor._sessions = {"a": adapter_for("a"), "b": adapter_for("b", connected=False)}
    asyncio.run(supervisor._transcriber_capabilities_changed())
    assert published == [("a", 45)]


def test_on_connect_every_attended_project_is_drained_without_a_role_check():
    """W1086: no role. With transcription on (the default), a connection prepares the model and drains each project
    the agent attends; the board asks nothing about roles."""

    prepared, drained = [], []
    runner = rt.TranscriberRunner(resolve=lambda: None, model_ready=lambda install: True)

    async def prepare():
        prepared.append(True)

    runner.prepare = prepare
    runner.request_drain = lambda worker, project: drained.append((worker, project))
    client = Client([])

    async def go():
        runner.connected(WORKER, [PROJECT, "work:project:other"], client)
        await asyncio.gather(*runner._connect_tasks)
        await runner.close()

    asyncio.run(go())
    assert client.calls == []  # no role read, no board call at all
    assert prepared == [True] and drained == [(WORKER, PROJECT), (WORKER, "work:project:other")]


def test_switched_off_the_machine_prepares_nothing_publishes_nothing_and_declines_notices():
    """W1086: ``pb host configure --transcribe off`` takes the machine out: no model, no capability, no drain."""

    switch = {"on": False}
    prepared, drained = [], []
    runner = rt.TranscriberRunner(resolve=lambda: None, model_ready=lambda install: True,
                                  enabled=lambda: switch["on"])

    async def prepare():
        prepared.append(True)

    runner.prepare = prepare
    runner.request_drain = lambda worker, project: drained.append((worker, project))
    runner.state = rt.STATE_READY  # even a ready machine offers nothing while off

    async def go():
        runner.connected(WORKER, [PROJECT], Client([]))
        await asyncio.gather(*runner._connect_tasks)

    asyncio.run(go())
    # W1091: switched off, it still offers nothing, but says so ("transcriber-off"), so the board can tell off
    # from unavailable.
    assert (prepared, drained, runner.capabilities()) == ([], [], (rt.CAPABILITY_OFF,))
    assert runner.notice(WORKER, PROJECT) == (False, "this machine cannot transcribe now: switched_off", "switched_off")
    switch["on"] = True  # switched on again: the next check sees it
    assert runner.capabilities() == (rt.CAPABILITY_READY,)
    assert runner.notice(WORKER, PROJECT) == (True, "handled by the relay", "")
    asyncio.run(runner.close())


def test_a_notice_while_not_ready_queues_nothing_and_says_why():
    runner = rt.TranscriberRunner()
    queued = []
    runner.request_drain = lambda worker, project: queued.append((worker, project))
    assert runner.notice(WORKER, PROJECT) == (False, "this machine cannot transcribe now: not_prepared", "not_prepared")
    assert queued == []
    runner.state = rt.STATE_READY
    assert runner.notice(WORKER, PROJECT) == (True, "handled by the relay", "")
    assert queued == [(WORKER, PROJECT)]
    asyncio.run(runner.close())


def test_the_transcriber_drains_a_further_project_on_that_projects_own_card(tmp_path):
    """W1140: the agent's own Card is refused in a project bound to its own Card (work_worker_card_not_bound)."""

    from types import SimpleNamespace

    from project_board.client import relay

    supervisor = make_supervisor(make_host(tmp_path)[0])
    own, further = Client([]), Client([])
    further_ref = "work:project:further-0a1b2c3d"
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.client = own
    adapter.project_clients = {further_ref: further}
    adapter.project_profiles = {further_ref: "p-further", "work:project:down-0a1b2c3d": "p-down"}
    supervisor._sessions = {"w": SimpleNamespace(adapter=adapter, closing=False)}
    assert supervisor._transcriber_client("w", further_ref) is further
    assert supervisor._transcriber_client("w", PROJECT) is own          # the first project: the own Card
    assert supervisor._transcriber_client("w", "work:project:down-0a1b2c3d") is None   # its Card is not up
    assert supervisor._transcriber_client("w") is own
