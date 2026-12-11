"""No terminal open ever closes another, with one terminal per agent session.

"nothing must replace": a second open of an agent session already shown never ends or replaces the terminal that shows
it; it is refused with ``work_agent_terminal_already_open`` and the open one keeps typing and drawing (the board gives
every browser of the owner that one terminal, as members of its room). The pane has one size: a resize sends the view a
fresh screen at that size, and the window gets its own size back when the terminal ends.
"""

from __future__ import annotations

from test_w1183_machine_terminal import TID, World, push, run, settle

TID2 = "term_zyxwvuts9876"


def _ids(world):
    return set(world.host.terminals)


def test_a_second_open_of_the_same_agent_is_refused_and_the_first_stays_live(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.03)
        world.send(push("open", 1, worker_name="agent-a", terminal_id=TID2))
        await settle(0.05)
        assert _ids(world) == {TID}
        assert [p for p in world.published if p.get("state") == "ended"] == []        # nothing was replaced
        assert [p.get("code") for p in world.published if p.get("state") == "refused"] == [
            "work_agent_terminal_already_open"]
        world.send(push("keys", 2, key="C-r"))                                         # the open one still types
        await settle()
        assert world.tmux.sent == [("key", "C-r")]
        await world.host.aclose()

    run(go())


def test_a_resize_sends_the_view_the_new_screen(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.05)
        before = sum(1 for p in world.frames() if p["terminal_id"] == TID)
        world.send(push("resize", 2, cols=120, rows=40))
        await settle()
        assert world.tmux.sizes == [(120, 40)]
        assert sum(1 for p in world.frames() if p["terminal_id"] == TID) > before
        await world.host.aclose()

    run(go())


def test_the_window_gets_its_size_back_when_the_terminal_ends(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.05)
        world.send(push("resize", 2, cols=120, rows=40))
        await settle()
        assert world.tmux.unsized == []
        world.send(push("close", 3))
        await settle()
        assert _ids(world) == set() and len(world.tmux.unsized) == 1
        await world.host.aclose()

    run(go())


# A terminal the board no longer has (its close was lost while the agent's channel reconnected) never locks the agent
# out: the refused open asks the one held for a whole screen at once; the board's not_found ends it, and the board's next
# renewal of the open opens. One the board still has stays, and the open stays refused.

def _forgetting_world(tmp_path, forgotten):
    world = World(tmp_path)
    original = world.host._send

    async def send(worker_name, project_ref, payload):
        if payload.get("terminal_id") in forgotten:
            world.published.append(dict(payload))
            return "work_agent_terminal_not_found"
        return await original(worker_name, project_ref, payload)

    world.host._send = send
    return world


def test_a_held_frame_terminal_the_board_forgot_ends_when_another_open_is_refused(tmp_path):
    forgotten = set()
    world = _forgetting_world(tmp_path, forgotten)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.05)
        forgotten.add(TID)                                    # the board ended it; the relay never heard
        world.send(push("open", 1, worker_name="agent-a", terminal_id=TID2))
        await settle(0.1)
        assert [p.get("code") for p in world.published if p.get("state") == "refused"] == [
            "work_agent_terminal_already_open"]
        assert TID not in _ids(world), "the forgotten one ended at its next screen"
        world.send(push("open", 2, worker_name="agent-a", terminal_id=TID2))   # the board's renewal
        await settle(0.05)
        assert _ids(world) == {TID2}
        await world.host.aclose()

    run(go())


def test_a_held_terminal_the_board_still_has_stays_and_only_redraws(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="agent-a"))
        await settle(0.05)
        before = sum(1 for p in world.frames() if p["terminal_id"] == TID)
        world.send(push("open", 1, worker_name="agent-a", terminal_id=TID2))
        await settle(0.05)
        assert _ids(world) == {TID}
        assert sum(1 for p in world.frames() if p["terminal_id"] == TID) > before, "asked for a screen at once"
        await world.host.aclose()

    run(go())
