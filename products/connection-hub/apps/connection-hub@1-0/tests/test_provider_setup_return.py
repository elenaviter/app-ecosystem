"""The page a provider sends a person back to after they opened something to its app, and the sign-in's window that goes on there."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path


@pytest.fixture(scope="module")
def module():
    _, loaded = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    return loaded


def _request(query: str) -> Request:
    return Request({
        "type": "http", "method": "GET", "scheme": "https", "path": "/return", "query_string": query.encode(),
        "headers": [(b"host", b"board.example")], "server": ("board.example", 443),
    })


def _entrypoint_class(module):
    return next(one for _, one in inspect.getmembers(module, inspect.isclass) if "delegated_to_kdcube_setup_return" in vars(one))


@pytest.mark.asyncio
async def test_the_way_back_says_look_again_and_takes_nothing_from_its_address(module):
    back = _entrypoint_class(module).delegated_to_kdcube_setup_return
    plain = (await back(None, request=_request(""))).body.decode()
    sent = {"installation_id": "4711", "setup_action": "install", "state": "s-1", "link": "https://elsewhere.example", "notify": "x", "account_id": "a-1"}
    faked = (await back(None, request=_request("&".join(f"{key}={value}" for key, value in sent.items())), **sent)).body.decode()
    assert faked == plain, "whatever comes with the address changes nothing"
    assert '"type": "delegated_to_kdcube.reach.changed"' in plain and "account_id" not in plain


def test_the_sign_ins_window_tells_the_page_first_and_then_goes_on(module):
    address = "https://github.com/apps/example/installations/new"
    page = module._delegated_to_kdcube_html_done(title="t", body="b", link=address, go_on=address, notify={"type": "x"}).body.decode()
    assert page.index("postMessage") < page.index(f'location.replace("{address}")')
    assert "window.close" not in page
    assert f'<a href="{address}">Go on</a>' in page, "also without a script"


def test_without_a_next_page_it_closes_as_before(module):
    page = module._delegated_to_kdcube_html_done(title="t", body="b", link="https://board.example", notify={"type": "x"}).body.decode()
    assert "window.close()" in page and "location.replace" not in page and ">Return</a>" in page


def test_an_address_cannot_end_the_script(module):
    page = module._delegated_to_kdcube_html_done(title="t", body="b", go_on="https://x.example/</script><b>", notify={"type": "x"}).body.decode()
    assert page.count("</script>") == 1
