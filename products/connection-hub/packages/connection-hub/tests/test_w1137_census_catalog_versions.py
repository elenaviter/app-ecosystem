"""W1137: census v2 returns the stored catalog versions the answered Cards were saved with; v1 is unchanged.

The operator, 4 Dec 2026: "the descriptions of the opertations belong to the version of catalog which was saved along
with the card when it was saved last time. and when theres newer catlaog version what UI shows is in comparison to it".
The caller may read only versions its own readable Cards name; a version no longer stored answers null.
"""

from __future__ import annotations

import os

import pytest

from connection_hub.delegated_credentials.admission import AdmissionRequest, sign_admission_request
from connection_hub.delegated_credentials.cards.census_read import (
    ANSWER_SCHEMA, ANSWER_SCHEMA_V2, CATALOG_OMITTED_TOO_LARGE, CATALOG_SAME_AS_ACTIVE, CATALOG_UNNAMED,
    MAX_ANSWER_BYTES, MAX_CATALOG_VERSIONS, OPERATION, REQUEST_SCHEMA_V2, census_answer_signature,
    census_request_digest,
)
from test_card_census_read import ADMIN, NOW, OTHER, PEER, PROJECT, RECEIPT_SECRET, REQUEST_SECRET, _request, _world


def _request_v2(versions, persons=(ADMIN, OTHER), *, include_catalog=False):
    data = {"schema": REQUEST_SCHEMA_V2, "request_echo": os.urandom(16).hex(), "scope": PROJECT,
            "persons": sorted(persons), "include_catalog": include_catalog, "catalog_versions": list(versions)}
    proof = {"service_id": PEER, "timestamp": str(NOW), "nonce": os.urandom(12).hex()}
    proof["signature"] = sign_admission_request(
        secret=REQUEST_SECRET, **proof, delegated_token=f"{REQUEST_SCHEMA_V2}:{data['request_echo']}",
        request=AdmissionRequest(resource="connection-hub@1-0", operation=OPERATION,
                                 invocation_id=data["request_echo"], request_digest=census_request_digest(data),
                                 approval_context={"protocol": REQUEST_SCHEMA_V2}))
    return {**data, "service_proof": proof}


def _verified_v2(response, request):
    answer = dict(response["census_answer"])
    proof = answer.pop("receipt_proof")
    assert answer["schema"] == ANSWER_SCHEMA_V2
    assert answer["request_digest"] == census_request_digest(request)
    for name in ("request_echo", "scope", "persons", "include_catalog", "catalog_versions"):
        assert answer[name] == request[name]
    assert census_answer_signature(answer, secret=RECEIPT_SECRET, signer_id=proof["service_id"],
                                   timestamp=proof["timestamp"]) == proof["signature"]
    return answer["result"]


@pytest.mark.asyncio
async def test_v1_is_unchanged_no_catalogs_and_the_v1_schema(tmp_path):
    operation, *_ = await _world(tmp_path)
    request = _request()
    response = await operation.answer(request)
    answer = response["census_answer"]
    assert answer["schema"] == ANSWER_SCHEMA and "catalog_versions" not in answer
    assert "catalogs" not in answer["result"]


async def _world_saved_with_active(tmp_path):
    """The census world, with the Control Card saved under the catalog version the Hub actually stores."""
    import dataclasses

    from connection_hub.delegated_credentials.cards.census_read import CardCensusReadOperation
    from connection_hub.delegated_credentials.cards.participant_operation import ParticipantCaller
    from connection_hub.delegated_credentials.cards.store import subject_hash_for
    from connection_hub.delegated_credentials.catalog.store import BundleStorageDelegatedCatalogStore
    from connection_hub.delegated_credentials.project_identity_lifecycle import ProjectPersonCardIdentity
    from test_card_census_read import _Nonces
    from test_card_transaction_store import _setup
    from test_catalog_publisher import CONNECTIONS
    from test_w502_catalog_reservation import _publish

    store, service, before, after = await _setup(tmp_path)
    catalog_store = BundleStorageDelegatedCatalogStore(tmp_path / "bundle")
    await _publish(catalog_store, CONNECTIONS)
    active = await catalog_store.read_active()
    identity = ProjectPersonCardIdentity.build(project_ref=PROJECT, person_subject=ADMIN)
    control = dataclasses.replace(before, access_id=identity.control_id, grantor_subject=identity.project_subject,
                                  catalog_version=active.version)
    await service.commit(control, subject_hash=subject_hash_for(identity.project_subject), expected_revision=0,
                         now=NOW)
    caller = ParticipantCaller(service_id=PEER, request_secret=REQUEST_SECRET, receipt_secret=RECEIPT_SECRET,
                               receipt_signer_id="connection-hub@1-0", audience="problem-board@1-0",
                               hub_resource="connection-hub@1-0", bind=None, scope_field="project_ref",
                               census_scope_prefix="work:project:")
    operation = CardCensusReadOperation(callers={PEER: caller}, card_store=store, catalog_store=catalog_store,
                                        nonces=_Nonces(), clock=lambda: NOW)
    return operation, control, active


@pytest.mark.asyncio
async def test_v2_returns_the_stored_version_a_returned_card_was_saved_with(tmp_path):
    operation, control, active = await _world_saved_with_active(tmp_path)
    request = _request_v2([active.version])
    result = _verified_v2(await operation.answer(request), request)
    assert result["catalogs"] == {active.version: {"version": active.version, "content_hash": active.content_hash,
                                                   "document": active.to_dict()}}
    assert result["kind"] == "census" and len(result["persons"]) == 2


@pytest.mark.asyncio
async def test_a_named_version_outside_the_stores_naming_answers_null_not_unavailable(tmp_path):
    # The fixture's Control Card names a version the store's name check refuses: not stored here, never a 503.
    operation, store, control, *_ = await _world(tmp_path)
    request = _request_v2([control.catalog_version])
    result = _verified_v2(await operation.answer(request), request)
    assert result["catalogs"] == {control.catalog_version: None}


@pytest.mark.asyncio
async def test_a_version_no_answered_card_names_answers_unnamed_and_the_census_still_arrives(tmp_path):
    # #1105 review, P2-1: a Card re-saved between the caller's read and this one must not refuse the whole census.
    operation, store, control, *_ = await _world(tmp_path)
    request = _request_v2(sorted({control.catalog_version, "catalog-not-named-by-any-card"}))
    result = _verified_v2(await operation.answer(request), request)
    assert result["kind"] == "census" and len(result["persons"]) == 2
    assert result["catalogs"]["catalog-not-named-by-any-card"] == {"state": CATALOG_UNNAMED}
    assert result["catalogs"][control.catalog_version] is None  # named, but outside the store's naming


@pytest.mark.asyncio
async def test_an_unnamed_version_is_never_read_from_the_store(tmp_path):
    operation, store, control, identity, catalog_store = await _world(tmp_path)
    asked = []

    async def spy(version):
        asked.append(version)
        return None

    catalog_store.read_version = spy
    request = _request_v2(["catalog-not-named-by-any-card"])
    result = _verified_v2(await operation.answer(request), request)
    assert result["catalogs"] == {"catalog-not-named-by-any-card": {"state": CATALOG_UNNAMED}}
    assert asked == []


@pytest.mark.asyncio
async def test_the_active_version_with_include_catalog_is_not_sent_twice(tmp_path):
    operation, control, active = await _world_saved_with_active(tmp_path)
    request = _request_v2([active.version], include_catalog=True)
    result = _verified_v2(await operation.answer(request), request)
    assert result["catalog"]["version"] == active.version
    assert result["catalogs"] == {active.version: {"state": CATALOG_SAME_AS_ACTIVE}}


@pytest.mark.asyncio
async def test_catalogs_that_would_push_a_fitting_census_over_the_bound_are_omitted_not_413(tmp_path):
    # #1105 review, P2-2: a named document larger than the whole bound: the census (which v1 answers within the
    # bound) still arrives, the document marked omitted, never a 413. Request order is pinned by the unit test below.
    operation, control, active = await _world_saved_with_active(tmp_path)

    class _Doc:
        def __init__(self, version):
            self.version, self.content_hash = version, "h" * 64

        def to_dict(self):
            return {"version": self.version, "padding": "x" * MAX_ANSWER_BYTES}

    async def read_version(version):
        return _Doc(version)

    operation._catalog.read_version = read_version  # noqa: SLF001
    request = _request_v2([active.version])
    result = _verified_v2(await operation.answer(request), request)
    assert result["kind"] == "census" and len(result["persons"]) == 2
    assert result["catalogs"] == {active.version: {"state": CATALOG_OMITTED_TOO_LARGE}}
    v1 = await operation.answer(_request())
    assert v1["census_answer"]["result"]["kind"] == "census"


def test_the_budget_keeps_documents_in_request_order_while_they_fit():
    from connection_hub.delegated_credentials.cards.census_read import _within_budget

    document = lambda size: {"version": "v", "content_hash": "h", "document": {"p": "x" * size}}  # noqa: E731
    catalogs = {"a": document(100), "b": document(300), "c": None, "d": {"state": CATALOG_UNNAMED}, "e": document(50)}
    measure = lambda trial: sum(len(value["document"]["p"]) for value in trial.values()  # noqa: E731
                                if isinstance(value, dict) and "document" in value) + MAX_ANSWER_BYTES - 200
    kept = _within_budget(catalogs, measure)
    assert kept["a"] == catalogs["a"] and kept["e"] == catalogs["e"]
    assert kept["b"] == {"state": CATALOG_OMITTED_TOO_LARGE}
    assert kept["c"] is None and kept["d"] == {"state": CATALOG_UNNAMED}


@pytest.mark.asyncio
async def test_a_named_version_no_longer_stored_answers_null(tmp_path):
    operation, store, control, identity, catalog_store = await _world(tmp_path)

    async def gone(version):
        return None

    catalog_store.read_version = gone
    request = _request_v2([control.catalog_version])
    result = _verified_v2(await operation.answer(request), request)
    assert result["catalogs"] == {control.catalog_version: None}


@pytest.mark.asyncio
@pytest.mark.parametrize("versions", [
    [],  # v2 asks for at least one version
    ["b", "a"],  # sorted
    ["a", "a"],  # unique
    [f"v{index}" for index in range(MAX_CATALOG_VERSIONS + 1)],  # bounded
    ["x" * 300],  # each name bounded
])
async def test_a_malformed_v2_request_is_refused_unsigned(tmp_path, versions):
    operation, *_ = await _world(tmp_path)
    response = await operation.answer(_request_v2(versions))
    assert response == {"ok": False, "status": 400, "error": {"code": "card_census_request_invalid"}}


@pytest.mark.asyncio
async def test_a_v1_request_carrying_catalog_versions_is_refused_unsigned(tmp_path):
    operation, *_ = await _world(tmp_path)
    request = {**_request(), "catalog_versions": ["x"]}
    response = await operation.answer(request)
    assert response == {"ok": False, "status": 400, "error": {"code": "card_census_request_invalid"}}


@pytest.mark.asyncio
async def test_the_echoed_catalog_versions_are_tamper_evident(tmp_path):
    operation, store, control, *_ = await _world(tmp_path)
    request = _request_v2([control.catalog_version])
    answer = dict((await operation.answer(request))["census_answer"])
    proof = answer.pop("receipt_proof")
    answer["catalog_versions"] = ["another"]
    from service_foundation.coordination.participant_answer import ParticipantAnswerRefused

    try:
        signature = census_answer_signature(answer, secret=RECEIPT_SECRET, signer_id=proof["service_id"],
                                            timestamp=proof["timestamp"])
    except ParticipantAnswerRefused:
        signature = None
    assert signature != proof["signature"]
