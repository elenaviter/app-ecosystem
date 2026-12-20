"""W2203: one read of several people's Control Cards reads the active catalog once, and each saved version once.

Before, the board asked for each person on their own, and each answer read the active catalog and that Card's saved
version again: three people made three active reads and three version reads. ``project_person_controls_get`` answers
them all in one read, each person still authorized on its own, against one read of the catalog; so a read of one
person and of ten makes the same number of active reads, and nothing is kept after it.
"""
from __future__ import annotations

import asyncio

import pytest

from connection_hub.delegated_credentials.automation_access import AutomationAccessService
from connection_hub.delegated_credentials.catalog.resolver import CatalogUnavailable
from connection_hub.delegated_credentials.project_authorization import ViewerAuthority
from connection_hub.delegated_credentials.catalog.shared_reads import shared_catalog_read, shared_catalog_reads_scope
from connection_hub.delegated_credentials.project_person_access import PERSON_CONTROLS_READ_MAX
from test_project_person_access import ADMIN, PROJECT_REF, _Host, _lifecycle, _Port


class _Resolver:
    """Counts each read of the active catalog and of each saved version."""

    def __init__(self, active):
        self.active, self.active_reads, self.version_reads = active, 0, {}

    async def resolve_active(self):
        self.active_reads += 1
        await asyncio.sleep(0)
        return self.active

    async def resolve_version(self, version):
        self.version_reads[version] = self.version_reads.get(version, 0) + 1
        await asyncio.sleep(0)
        return f"document {version}"


class _CatalogHost(_Host):
    """The person fake, with the real Hub catalog reads behind it and each Card saved with its own version."""

    _active_catalog = AutomationAccessService._active_catalog
    _baseline_document = AutomationAccessService._baseline_document

    def __init__(self, versions, among):
        super().__init__()
        self.versions, self.among = versions, among  # access id -> the catalog version that Card was saved with

    async def _control_card_public_view(self, user, record, *, state, _delegable_grants, _platform_admin,
                                        _active=None):
        active = _active or await self._active_catalog()
        baseline, _reason = await self._baseline_document(self.versions.setdefault(
            record.access_id, f"2026-12-0{len(self.versions) % self.among + 1}"))
        return {**record.to_public_dict(), "state": state, "resource_offers": [],
                "catalog_drift": {"current_version": active.version, "baseline": baseline}}


async def _people(count, versions_among=3):
    subjects = [f"platform-user-{n}" for n in range(1, count + 1)]
    versions: dict[str, str] = {}
    host = _CatalogHost(versions, versions_among)
    resolver = _Resolver(await _Host._active_catalog(host))
    host._catalog_resolver = resolver
    lifecycle = _lifecycle(host, _Port())
    for subject in subjects:
        created = await lifecycle.create(actor_subject=ADMIN, project_ref=PROJECT_REF, target_subject=subject,
                                         request_id=f"create-{subject}", label="Quickstart member")
        assert created["ok"] is True, created
    resolver.active_reads, resolver.version_reads = 0, {}
    return host, resolver, lifecycle, subjects, versions


def _read_many(lifecycle, subjects, viewer=None):
    return lifecycle.get_many(viewer=viewer, actor_subject=ADMIN, project_ref=PROJECT_REF,
                              target_subjects=subjects, request_id="request-people")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 10])
async def test_one_and_ten_people_make_the_same_active_read_and_one_read_per_saved_version(count):
    _host, resolver, lifecycle, subjects, versions = await _people(count)
    answer = await _read_many(lifecycle, subjects)
    assert answer["ok"] is True
    assert [person["target_subject"] for person in answer["people"]] == subjects
    assert resolver.active_reads == 1
    assert resolver.version_reads == {version: 1 for version in set(versions.values())}


@pytest.mark.asyncio
async def test_each_person_is_answered_as_the_single_read_answers_them():
    _host, resolver, lifecycle, subjects, _versions = await _people(4)
    many = await _read_many(lifecycle, subjects)
    for person in many["people"]:
        alone = await lifecycle.get(actor_subject=ADMIN, project_ref=PROJECT_REF,
                                    target_subject=person["target_subject"], request_id="request-people")
        assert {key: value for key, value in person.items() if key != "target_subject"} == alone
    # the single reads, one after another, read the catalog once each: what the board did before
    assert resolver.active_reads == 1 + len(subjects)


@pytest.mark.asyncio
async def test_every_person_is_still_authorized_on_its_own_and_a_refusal_stays_that_persons():
    host, _resolver, _lifecycle_, subjects, _versions = await _people(3)
    port = _Port(deny_actor="")
    lifecycle = _lifecycle(host, port)
    answer = await _read_many(lifecycle, subjects + ["platform-user-absent"])
    assert sorted(request.target_subject for request in port.requests
                  if request.operation.endswith("read")) == sorted(subjects + ["platform-user-absent"])
    absent = answer["people"][-1]
    assert absent["target_subject"] == "platform-user-absent" and absent["ok"] is False
    assert all(person["ok"] is True for person in answer["people"][:-1])


@pytest.mark.asyncio
async def test_the_viewer_of_one_read_is_asked_once_and_its_catalog_is_the_one_shown():
    _host, resolver, lifecycle, subjects, _versions = await _people(5)
    asked = []

    async def viewer():
        asked.append(1)
        await asyncio.sleep(0)
        return ViewerAuthority(grants=("work:admin",), platform_admin=True, catalog=resolver.active)

    answer = await _read_many(lifecycle, subjects, viewer=viewer)
    assert answer["ok"] is True and all(person["ok"] is True for person in answer["people"])
    assert len(asked) == 1
    assert resolver.active_reads == 0  # the viewer's catalog is the one every Card is shown against


@pytest.mark.asyncio
async def test_the_names_of_one_read_are_checked():
    _host, resolver, lifecycle, subjects, _versions = await _people(2)
    assert (await _read_many(lifecycle, []))["error"] == "project_person_controls_targets_missing"
    assert (await _read_many(lifecycle, ["", "  "]))["error"] == "project_person_controls_targets_missing"
    too_many = [f"platform-user-{n}" for n in range(PERSON_CONTROLS_READ_MAX + 1)]
    assert (await _read_many(lifecycle, too_many))["error"] == "project_person_controls_too_many"
    twice = await _read_many(lifecycle, subjects + subjects)
    assert [person["target_subject"] for person in twice["people"]] == subjects
    assert resolver.active_reads == 1


@pytest.mark.asyncio
async def test_outside_a_read_nothing_is_shared_and_nothing_is_kept_after_it():
    reads = []

    async def read():
        reads.append(1)
        return len(reads)

    assert [await shared_catalog_read(("r", "active"), read) for _ in range(2)] == [1, 2]
    async with shared_catalog_reads_scope():
        assert [await shared_catalog_read(("r", "active"), read) for _ in range(3)] == [3, 3, 3]
    async with shared_catalog_reads_scope():
        assert await shared_catalog_read(("r", "active"), read) == 4  # a new request reads again


@pytest.mark.asyncio
async def test_a_failed_read_is_the_same_answer_for_every_card_of_that_read():
    reads = []

    async def read():
        reads.append(1)
        raise CatalogUnavailable("catalog_unavailable")

    async with shared_catalog_reads_scope():
        for _ in range(3):
            with pytest.raises(CatalogUnavailable):
                await shared_catalog_read(("r", "active"), read)
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_a_read_cancelled_with_its_request_does_not_outlive_it():
    started, finished = asyncio.Event(), []

    async def slow():
        started.set()
        await asyncio.sleep(10)
        finished.append(1)

    async def request():
        async with shared_catalog_reads_scope():
            await shared_catalog_read(("r", "active"), slow)

    task = asyncio.ensure_future(request())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert finished == []


@pytest.mark.asyncio
async def test_one_person_who_fails_is_that_persons_answer_and_no_read_outlives_the_request():
    """12 people, the first one's read raises. Before, the read answered at once and the 11
    other reads went on after both scopes, each reading the catalog again."""
    _host, resolver, lifecycle, subjects, _versions = await _people(12)
    original = lifecycle._get

    async def first_fails(**kwargs):
        if kwargs["target_subject"] == subjects[0]:
            raise RuntimeError("a store fault")
        await asyncio.sleep(0.01)
        return await original(**kwargs)

    lifecycle._get = first_fails
    answer = await _read_many(lifecycle, subjects)
    assert answer["ok"] is True
    first, rest = answer["people"][0], answer["people"][1:]
    assert first["target_subject"] == subjects[0] and first["ok"] is False
    assert first["error"] == "project_person_control_read_unavailable" and first["retryable"] is True
    assert all(person["ok"] is True for person in rest)
    reads = (resolver.active_reads, dict(resolver.version_reads))
    await asyncio.sleep(0.05)
    assert (resolver.active_reads, dict(resolver.version_reads)) == reads == (1, reads[1])


@pytest.mark.asyncio
async def test_the_shared_viewer_is_cancelled_when_its_read_ends_unasked_by_the_rest():
    _host, _resolver, lifecycle, subjects, _versions = await _people(3)
    started, finished = asyncio.Event(), []

    async def viewer():
        started.set()
        await asyncio.sleep(10)
        finished.append(1)

    async def asks_then_fails(**kwargs):
        if kwargs["target_subject"] == subjects[0]:
            asking = asyncio.ensure_future(kwargs["viewer"]())
            await started.wait()
            asking.cancel()
        raise RuntimeError("a store fault")

    lifecycle._get = asks_then_fails
    answer = await _read_many(lifecycle, subjects, viewer=viewer)
    assert [person["ok"] for person in answer["people"]] == [False, False, False]
    await asyncio.sleep(0)
    assert finished == [] and not [task for task in asyncio.all_tasks()
                                   if task is not asyncio.current_task() and not task.done()]


@pytest.mark.asyncio
async def test_a_cancelled_read_of_several_people_cancels_every_persons_read():
    _host, _resolver, lifecycle, subjects, _versions = await _people(4)
    started, finished = asyncio.Event(), []

    async def slow(**kwargs):
        started.set()
        await asyncio.sleep(10)
        finished.append(kwargs["target_subject"])

    lifecycle._get = slow
    task = asyncio.ensure_future(_read_many(lifecycle, subjects))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert finished == []
