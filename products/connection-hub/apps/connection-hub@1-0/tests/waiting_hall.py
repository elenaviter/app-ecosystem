# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The test world of project servers with a table for calls that wait: an agent calls through the gateway, its owner answers."""

import asyncio
import copy
import secrets

from connection_hub.delegated_gateway import DelegatedGatewayError
from hub_services import hub_service

waiting, use = hub_service("waiting_calls"), hub_service("project_server_use")


class Hall:
    def __init__(self, world, where, always=("search",), names=("search", "Add_note")):
        self.world, self._where, self._always, self._names = world, where, list(always), names
        self.rows_of = waiting.PostgresWaitingCalls(**where, application="board")
        self.heard, self.outside, self._known = [], [], {}
        self._make(world)

    def _make(self, world):
        """The world's own door, with the table beside it."""
        door = world.door

        def with_table():
            made = door()
            made._waiting, made._told = self.rows_of, self.tell
            return made
        world.door = with_table

    async def open(self):
        await self.rows_of.ensure_schema()
        """Its "always" is one picked before a project could tick an outside tool: it goes on, and still asks after a letter."""
        self.loan = await self.world.lend(names=self._names)
        self.loan["ways"] = {**(self.loan.get("ways") or {}), **{name: {"digest": self.loan["tools"][name], "always": True, "said": "unsaid"} for name in self._always}}

    def another_server(self):
        """A second process: its own connection to the table, the same service behind it."""
        other = copy.copy(self)
        other.rows_of = waiting.PostgresWaitingCalls(**self._where, application="board")
        other.world = copy.copy(self.world)
        other.world.__dict__.pop("door", None)
        other._make(other.world)
        return other

    async def tell(self, row):
        self.heard.append((row["id"], row["state"]))

    @property
    def sent(self):
        return [(tool, arguments) for tool, arguments, _ in self.world.server.seen]

    async def answer_of(self, tool, arguments, waiting_id="", keeps=True, candidate=None, meanwhile=None):
        binding, found = await self.world.listed()
        self._known.update(found)   # an agent goes on with the names it has read once
        if meanwhile is not None:   # after the gateway has read its list, right before the call
            meanwhile()
        binding.gateway.keep(keeps=keeps, waiting_id=waiting_id,
                             candidate=f"w_{secrets.token_urlsafe(32)}" if candidate is None else candidate)
        done = await binding.gateway.call_tool(binding.caller, tool_name=self._known[tool].name, arguments=arguments, invocation_id="one")
        return done.result

    async def call(self, tool, arguments, waiting_id="", **more):
        try:
            return dict((await self.answer_of(tool, arguments, waiting_id, **more)).structured_content)
        except DelegatedGatewayError as refusal:   # the gateway itself doesn't know the tool any more
            return {"reason": str(refusal)}

    async def waits(self, tool, arguments, **more):
        answer = await self.call(tool, arguments, **more)
        assert answer.get("reason") == "project_waits_for_owner", answer
        return answer["waiting"]["id"]

    @property
    def people(self):
        async def outside(_row, _arguments):
            return self.outside
        return waiting.WaitingCallsForPeople(calls=self.rows_of, secret=self.world.secret, tell=self.tell, outside=outside,
                                             off=lambda row: self.world.door().is_off(row))

    async def approve(self, name, arguments, who="ana"):
        """As the page does it: look, then answer with what was looked at."""
        try:
            seen = await self.people.look(owner=who, name=name, arguments=arguments)
            return await self.people.answer(owner=who, name=name, answer="approve", mark=seen["mark"], arguments=arguments)
        except use.ProjectAccountRefused as refusal:
            return {"reason": refusal.reason}

    async def deny(self, name, who="ana"):
        return await self.people.answer(owner=who, name=name, answer="deny", mark=None, arguments=None)

    async def waiting(self, who):
        return (await self.people.list(owner=who))["waiting"]

    async def state(self, name):
        """As the agent's program hears it. None: there is no such question of this agent."""
        binding = await self.world.binding()
        done = await binding.gateway.call_tool(binding.caller, tool_name="connection_hub_waiting_calls", arguments={"ids": [name]},
                                               invocation_id="one")
        said = done.result.structured_content
        return next((one["state"] for one in said.get("waiting_calls", said.get("calls", ())) if one["id"] == name), None)

    async def rows(self):
        async with self._where["pool"].acquire() as connection:
            return await connection.fetchval(f"SELECT COUNT(*) FROM {self.rows_of._table}")

    async def checksum_of(self, name):
        async with self._where["pool"].acquire() as connection:
            return await connection.fetchval(f"SELECT checksum FROM {self.rows_of._table} WHERE id=$1", name)

    async def set_row(self, name, *, state, minutes_ago):
        """A row as it stands when its last step was so long ago."""
        ends = {"approved": 10, "waiting": 24 * 60, "sending": 10}[state]
        async with self._where["pool"].acquire() as connection:
            await connection.execute(
                f"""UPDATE {self.rows_of._table} SET state=$2, approved=$2<>'waiting', until=NOW() + make_interval(mins => $3),
                        used_at=CASE WHEN $2='sending' THEN NOW() - make_interval(mins => $4) END WHERE id=$1""",
                name, state, ends - minutes_ago, minutes_ago)

    async def settled(self):
        """What is told after an answer is on its way beside it."""
        while use._NEWS:
            await asyncio.gather(*list(use._NEWS))


__all__ = ["Hall"]
