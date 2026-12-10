"""pb status --format brief is a verdict for a recovery decision (W563).

Root, 2026-10-06 04:14-04:18 UTC (W563 note_e2512d98): during a relay
reconnect the brief status printed 138 lines, about 2,854 tokens, mostly
source subtree hashes printed twice, for a decision that needs the channel
state, the error, the next retry and the authorization.
"""

from __future__ import annotations

from project_board.client.render import render_envelope

SUBTREES = {f"packages/p{index}": "f" * 40 for index in range(4)}


def _status(**session_extra):
    source = {"commit": "a" * 40, "release_id": "b" * 64, "subtrees": SUBTREES,
              "components": [{"name": "app_ecosystem", "commit": "a" * 40, "subtrees": SUBTREES}]}
    return {
        "schema": "problem-board.first-run-status.v1",
        "state": "session_reconnecting",
        "machine": {
            "default_config": "/h/config.json",
            "targets": [{"target_id": "dev", "host_id": "dev-main", "workers": 23}],
            "relay": {"installed": True, "running": True, "source": source, "startup_source": source},
            "client": {"pinned": True, "source": dict(source, commit="c" * 40)},
            "prerequisites": {
                "ok": True, "missing": [],
                "checked": [
                    {"name": "python", "found": True, "why": "w" * 200},
                    {"name": "keyring", "found": False, "fix": "Unlock the login keyring, then run pb status again."},
                ],
            },
            "default_target": {"target_id": "dev", "host_id": "dev-main"},
        },
        "session": {
            "worker_name": "codex-root", "alias": "codex-main", "channel_state": "reconnecting",
            "authorization": "authorized", "control_plane_state": "published",
            "attended_project_refs": ["work:project:one"],
            **session_extra,
        },
        "next": {"step": "wait_for_relay_retry", "command": "", "explain": "The relay retries on its own."},
    }


def test_a_reconnecting_session_reads_as_a_short_verdict():
    status = _status(connection={
        "state": "reconnecting", "attempts": 3, "reason": "work_relay_transport_unavailable",
        "schedule": "backoff", "next_attempt_at": "2026-10-06T04:16:07Z", "attempt_in_progress": True,
    })

    text = render_envelope({"ok": True, "result": status})

    assert "status: session_reconnecting · next step wait_for_relay_retry" in text
    assert "channel reconnecting · authorization authorized" in text
    assert ("connection: reconnecting · error work_relay_transport_unavailable · attempts 3 · "
            "schedule backoff · next attempt 2026-10-06T04:16:07Z · an attempt is running now") in text
    assert "client: commit cccccccccccc · pinned True · DIFFERS from the relay" in text
    assert "keyring NOT usable, fix: Unlock the login keyring, then run pb status again." in text
    assert "subtrees" not in text and "f" * 40 not in text, "hashes stay in the JSON"
    lines = text.splitlines()
    assert len(lines) <= 15, f"{len(lines)} lines"
    assert len(text.encode("utf-8")) < 1_500


def test_a_parked_channel_names_its_refusal():
    status = _status(channel_state="pending_authorization",
                     refusal={"code": "delegated_card_not_active", "permanent": True, "credential": True})

    text = render_envelope({"ok": True, "result": status})

    assert "refusal: delegated_card_not_active · permanent True · credential refused True" in text


def test_an_authorized_card_with_a_hub_binding_refusal_does_not_ask_for_authorization():
    """Behavioural red/green witness that also collects on the pre-fix source."""
    from project_board.client import first_run
    status = _status(enrolled=True, channel_state="pending_authorization", authorization=first_run.AUTHORIZED,
        refusal={"reason": "work_project_control_connection_hub_refused", "permanent": True,
                 "credential": False, "connection_hub_error": "card_transactions_direct_write_refused"})
    status["state"] = first_run.SESSION_NOT_ATTENDING
    status["next"] = first_run._next_step(status["state"], config="synthetic", relay={}, session=status["session"])
    assert status["next"]["step"] == "resolve_channel_refusal"
    text = render_envelope({"ok": True, "result": status})
    assert "Connection Hub cause: card_transactions_direct_write_refused" in text
    assert "pb worker authorize" not in text


def test_the_next_step_names_who_must_approve_it():
    # Ops, review of 1ffd4a22: a runnable command without its approver hides
    # that relay install, restart and source selection are the operator's.
    status = _status()
    status["next"] = {"step": "restart_relay", "command": "pb relay-service restart", "approval": "operator",
                      "explain": "The relay is installed but not running."}

    text = render_envelope({"ok": True, "result": status})

    assert "next command: pb relay-service restart · approval operator" in text

    status["next"] = {"step": "authorize", "command": "", "approval": "card_owner", "explain": ""}
    assert "next approval: card_owner" in render_envelope({"ok": True, "result": status})


def test_status_finds_missing_pm_center_targets_in_workspace_clones(tmp_path):
    from project_board.client.first_run import _broken_workspace_hooks
    from project_board.client.project_connect import HOOK_MARK

    clone = tmp_path / "workspace" / "agent" / "project" / "repo with spaces"
    hooks = clone / ".git" / "hooks"
    hooks.mkdir(parents=True)
    package_hooks = tmp_path / "deleted package" / "knowledge" / "hooks"
    missing = package_hooks / "pre-commit"
    present = package_hooks / "post-pull"
    present.parent.mkdir(parents=True)
    present.touch()
    for name, target in (("pre-commit", missing), ("post-merge", present)):
        (hooks / name).write_text(f'#!/bin/sh\n{HOOK_MARK} ({name})\nexec sh "{target}" "$@"\n')
    (hooks / "post-rewrite").write_text(f'#!/bin/sh\nexec sh "{missing}" "$@"\n')

    issues = _broken_workspace_hooks(tmp_path / "workspace")
    assert issues == [{
        "hook": str(hooks / "pre-commit"),
        "target": str(missing),
        "fix": f"cd '{clone}' && sh src/project-mgmt@1-0/knowledge/hooks/install",
    }]
    status = _status()
    status["machine"]["broken_pm_center_hooks"] = issues
    rendered = render_envelope({"ok": True, "result": status})
    assert str(missing) in rendered
    assert issues[0]["fix"] in rendered
