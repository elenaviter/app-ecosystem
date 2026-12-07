"""W1183: no terminal open ever closes another.

The operator, 7 Dec 2026 (relayed by the coordinator): "nothing must replace". Several opens of the same agent (views
in one page, other tabs, the same person's other devices) are all live at once, each fed from the shared per-pane
stream, each with its own access check and renewal. The pane has one size: a resize sends every view a fresh screen at
that size, and the window gets its own size back only when the last view that shows it ends.
"""

from __future__ import annotations

from test_w1183_machine_terminal import TID, World, push, run, settle

TID2 = "term_zyxwvuts9876"


def _ids(world):
    return set(world.host.terminals)


def test_a_second_open_of_the_same_agent_leaves_the_first_live(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183"))
        await settle(0.03)
        world.send(push("open", 1, worker_name="claude-w1183", terminal_id=TID2))
        await settle(0.05)
        assert _ids(world) == {TID, TID2}
        ended = [p for p in world.published if p.get("state") == "ended"]
        assert ended == []                                   # nothing was replaced
        world.send(push("keys", 2, key="C-r"))               # either view still types
        world.send(push("keys", 2, key="C-l", terminal_id=TID2))
        await settle()
        assert sorted(world.tmux.sent) == [("key", "C-l"), ("key", "C-r")]
        await world.host.aclose()

    run(go())


def test_a_resize_from_one_view_sends_every_view_the_new_screen(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183"))
        world.send(push("open", 1, worker_name="claude-w1183", terminal_id=TID2))
        await settle(0.05)
        before = {tid: sum(1 for p in world.frames() if p["terminal_id"] == tid) for tid in (TID, TID2)}
        world.send(push("resize", 2, cols=120, rows=40, terminal_id=TID2))
        await settle()
        after = {tid: sum(1 for p in world.frames() if p["terminal_id"] == tid) for tid in (TID, TID2)}
        assert world.tmux.sizes == [(120, 40)]
        assert after[TID] > before[TID] and after[TID2] > before[TID2]
        await world.host.aclose()

    run(go())


def test_the_window_keeps_the_size_until_the_last_view_ends(tmp_path):
    world = World(tmp_path)

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183"))
        world.send(push("open", 1, worker_name="claude-w1183", terminal_id=TID2))
        await settle(0.05)
        world.send(push("resize", 2, cols=120, rows=40))
        await settle()
        world.send(push("close", 3))                          # the view that sized it leaves
        await settle()
        assert _ids(world) == {TID2} and world.tmux.unsized == []
        world.send(push("close", 2, terminal_id=TID2))        # the last one leaves
        await settle()
        assert _ids(world) == set() and len(world.tmux.unsized) == 1
        await world.host.aclose()

    run(go())
