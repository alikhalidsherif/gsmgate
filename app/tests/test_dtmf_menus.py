"""DTMF menus end to end on the fake backend.

The menu runner is exercised the way a caller uses it: an inbound call is
answered, digits are delivered as backend events, and the chosen action
routes the call. Timing is kept generous (150 ms before the first digit) so
the test drives the menu, not a race.
"""

from __future__ import annotations

from pathlib import Path

from app.services.menus import (
    Menu,
    MenuNode,
    finish,
    goto,
    hangup,
    run,
)

from .conftest import INTERNAL, auth, wait_terminal

FIRST_DIGIT_DELAY = 0.15


def _ring(client, from_number: str = "+251****5123") -> str:
    response = client.post(
        "/v1/dev/inbound-call",
        headers={"Authorization": f"Bearer {INTERNAL}"},
        json={"from_number": from_number},
    )
    assert response.status_code == 202, response.text
    return response.json()["call_id"]


def _prepare_sounds(client, tmp_path: Path) -> None:
    """Point Asterisk sounds at a temp dir with the prompts these menus use."""
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    for name in (
        "menu-main",
        "menu-help",
        "menu-code",
        "menu-secret",
        "menu-outreach",
        "menu-outreach-more",
        "menu-demo",
        "menu-granted",
        "menu-denied",
        "vm-intro",
    ):
        (sounds / f"{name}.wav").write_bytes(b"")
    client.app.state.settings.asterisk_sounds_dir = str(sounds)


def _use_menu(client, menu: Menu) -> None:
    client.app.state.controller.menus.register(menu)
    client.app.state.settings.inbound_menu = menu.name


def _press(client, call_id: str, digits: str, delay: float = FIRST_DIGIT_DELAY) -> None:
    client.portal.call(client.app.state.backend.simulate_dtmf, call_id, digits, delay)


def _menu_event(client, call_id: str) -> dict:
    response = client.get(
        "/v1/events",
        params={"stream": "false", "types": "call.menu_completed"},
        headers=auth(),
    )
    assert response.status_code == 200, response.text
    for event_ in response.json()["events"]:
        if event_["call_id"] == call_id:
            return event_["payload"]
    raise AssertionError(f"no call.menu_completed event for {call_id}")


def test_menu_routes_to_voicemail(client, tmp_path):
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="test-main",
            nodes={
                "main": MenuNode(
                    prompt="menu-main",
                    options={"1": finish("voicemail"), "2": finish("converse")},
                    timeout_seconds=5,
                )
            },
        ),
    )
    call_id = _ring(client)
    _press(client, call_id, "1")

    final = wait_terminal(client, call_id)
    assert final["status"] == "completed"
    assert final["recording"]["available"] is True
    payload = _menu_event(client, call_id)
    assert payload["menu"] == "test-main"
    assert payload["node"] == "main"
    assert payload["result"] == "voicemail"
    assert payload["digits"] == "1"


def test_builtin_main_menu_routes_to_voicemail(client, tmp_path):
    _prepare_sounds(client, tmp_path)
    menu = client.app.state.controller.menus.get("main")
    assert menu is not None
    # Pin the prompt so the test does not depend on the machine's .env.
    menu.nodes["main"].prompt = "menu-main"
    client.app.state.settings.inbound_menu = "main"

    call_id = _ring(client)
    _press(client, call_id, "1")

    final = wait_terminal(client, call_id)
    assert final["recording"]["available"] is True
    payload = _menu_event(client, call_id)
    assert payload["menu"] == "main"
    assert payload["result"] == "voicemail"


def test_menu_is_not_run_when_unconfigured(client):
    # The existing inbound recipe must stay the default: no menu, no extra
    # prompt, straight to voicemail.
    client.app.state.settings.inbound_menu = ""
    call_id = _ring(client)
    final = wait_terminal(client, call_id)
    assert final["recording"]["available"] is True
    detail = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
    assert "call.menu_completed" not in [event_["event_type"] for event_ in detail["events"]]


def test_menu_retries_an_invalid_digit(client, tmp_path):
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="retry-menu",
            nodes={
                "main": MenuNode(
                    prompt="menu-main",
                    options={"1": finish("voicemail")},
                    timeout_seconds=5,
                    attempts=2,
                )
            },
        ),
    )
    call_id = _ring(client)
    _press(client, call_id, "5")
    _press(client, call_id, "1", delay=0.5)

    final = wait_terminal(client, call_id)
    assert final["recording"]["available"] is True
    assert _menu_event(client, call_id)["result"] == "voicemail"


def test_menu_timeout_falls_back_to_voicemail(client, tmp_path):
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="timeout-menu",
            nodes={
                "main": MenuNode(
                    prompt="menu-main",
                    options={"1": finish("converse")},
                    timeout_seconds=0.2,
                    attempts=1,
                    on_timeout=finish("voicemail"),
                )
            },
        ),
    )
    call_id = _ring(client)

    final = wait_terminal(client, call_id)
    assert final["recording"]["available"] is True
    payload = _menu_event(client, call_id)
    assert payload["result"] == "voicemail"
    assert payload["reason"] is None


def test_menu_can_hang_up_the_call(client, tmp_path):
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="bye-menu",
            nodes={
                "main": MenuNode(
                    prompt="menu-main",
                    options={"9": hangup("menu_bye")},
                    timeout_seconds=5,
                )
            },
        ),
    )
    call_id = _ring(client)
    _press(client, call_id, "9")

    final = wait_terminal(client, call_id)
    assert final["outcome"] == "hung_up_local"
    assert final["hangup_cause"] == "menu_bye"


def test_menu_prefix_digit_waits_for_the_longer_option(client, tmp_path):
    # "1" and "12" coexist: a lone "1" fires after the inter-digit pause.
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="long-menu",
            nodes={
                "main": MenuNode(
                    prompt="menu-main",
                    options={"1": finish("short"), "12": finish("long")},
                    timeout_seconds=5,
                    inter_digit_seconds=0.2,
                )
            },
        ),
    )
    call_id = _ring(client)
    _press(client, call_id, "1")

    wait_terminal(client, call_id)
    assert _menu_event(client, call_id)["result"] == "short"


def test_menu_runs_an_action_and_returns_its_data(client, tmp_path):
    # "Press 7, then enter the code": an action collects free-form digits,
    # records a mode in ctx.data and finishes with a custom result. That is
    # how a secret mode (or any side effect) is unlocked from a menu.
    _prepare_sounds(client, tmp_path)

    async def unlock(ctx):
        code = await ctx.collect("menu-code", length=4)
        ctx.data["code_ok"] = code == "1234"
        if code != "1234":
            return goto("main")
        ctx.data["mode"] = "secret"
        await ctx.say("menu-secret")
        return finish("secret")

    _use_menu(
        client,
        Menu(
            name="secret-menu",
            nodes={
                "main": MenuNode(
                    prompt="menu-main",
                    options={"7": run(unlock)},
                    timeout_seconds=5,
                )
            },
        ),
    )
    call_id = _ring(client)
    _press(client, call_id, "7")
    _press(client, call_id, "1234", delay=0.3)

    wait_terminal(client, call_id)
    payload = _menu_event(client, call_id)
    assert payload["result"] == "secret"
    assert payload["data"]["mode"] == "secret"
    assert payload["data"]["code_ok"] is True
    assert payload["digits"] == "71234"


def test_missing_menu_prompt_fails_loudly(client, tmp_path):
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="missing-prompt-menu",
            nodes={
                "main": MenuNode(
                    prompt="no-such-prompt",
                    options={"1": finish("voicemail")},
                )
            },
        ),
    )
    call_id = _ring(client)

    final = wait_terminal(client, call_id)
    assert final["outcome"] == "media_error"
    assert final["hangup_cause"] == "menu_prompt_missing:no-such-prompt"


def test_unknown_menu_name_falls_back_to_voicemail(client):
    client.app.state.settings.inbound_menu = "does-not-exist"
    call_id = _ring(client)
    final = wait_terminal(client, call_id)
    assert final["recording"]["available"] is True


def test_builtin_demo_menu_runs_the_secret_action(client, tmp_path):
    # The repo ships a complete action example: 7 + 4242 notifies the
    # operator, records mode=vip and continues to voicemail/reply.
    _prepare_sounds(client, tmp_path)
    menu = client.app.state.controller.menus.get("demo")
    assert menu is not None
    menu.nodes["main"].prompt = "menu-demo"
    client.app.state.settings.demo_menu_code_prompt = "menu-code"
    client.app.state.settings.demo_menu_granted_prompt = "menu-granted"
    client.app.state.settings.demo_menu_denied_prompt = "menu-denied"
    client.app.state.settings.inbound_menu = "demo"

    call_id = _ring(client)
    _press(client, call_id, "7")
    _press(client, call_id, "4242", delay=0.3)

    final = wait_terminal(client, call_id)
    assert final["recording"]["available"] is True
    payload = _menu_event(client, call_id)
    assert payload["result"] == "voicemail"
    assert payload["data"]["mode"] == "vip"
    assert payload["digits"] == "74242"


def test_fake_backend_send_dtmf_records_digits(client):
    backend = client.app.state.backend
    client.portal.call(backend.send_dtmf, "call_test", "123#")
    assert backend.sent_dtmf[-1] == ("call_test", "123#")


def _wait_for_live(client, call_id: str, timeout_s: float = 10.0) -> None:
    """Wait until the call is answered, so digits are not sent too early."""
    import time

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        body = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
        if body.get("status") in ("answered", "active", "playing", "recording"):
            return
        time.sleep(0.05)
    raise AssertionError(f"call {call_id} was never answered")


def _outbound_menu_call(client, menu: str, *, idem: str) -> str:
    response = client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": idem},
        json={"to": "+251911000000", "menu": menu},
    )
    assert response.status_code == 202, response.text
    call_id = response.json()["call_id"]
    # The queue worker may start the call a beat later; a key pressed before
    # the live call is registered would be dropped.
    _wait_for_live(client, call_id)
    return call_id


def test_builtin_outreach_menu_declines_and_hangs_up(client, tmp_path):
    # The built-in outbound menu: 3 = not interested, end the call. Prompts
    # are pinned so the test does not depend on the machine's .env.
    _prepare_sounds(client, tmp_path)
    menu = client.app.state.controller.menus.get("outreach")
    assert menu is not None
    menu.nodes["main"].prompt = "menu-outreach"
    menu.nodes["detail"].prompt = "menu-outreach-more"

    call_id = _outbound_menu_call(client, "outreach", idem="outreach-decline")
    _press(client, call_id, "3", delay=0.3)

    final = wait_terminal(client, call_id)
    assert final["outcome"] == "hung_up_local"
    assert final["hangup_cause"] == "not_interested"
    payload = _menu_event(client, call_id)
    assert payload["menu"] == "outreach"
    assert payload["digits"] == "3"


def test_outbound_menu_routes_to_recording(client, tmp_path):
    # A marketing/reminder call: play the message, then let the person press 2
    # to leave a reply. The menu result drives the rest of the outbound flow.
    _prepare_sounds(client, tmp_path)
    _use_menu(
        client,
        Menu(
            name="outreach-test",
            nodes={
                "main": MenuNode(
                    prompt="menu-outreach",
                    options={"2": finish("record")},
                    timeout_seconds=5,
                )
            },
        ),
    )
    call_id = _outbound_menu_call(client, "outreach-test", idem="outreach-record")
    _press(client, call_id, "2", delay=0.3)

    final = wait_terminal(client, call_id)
    assert final["status"] == "completed"
    assert final["recording"]["available"] is True
    payload = _menu_event(client, call_id)
    assert payload["result"] == "record"
    assert payload["digits"] == "2"


def test_outbound_menu_secret_code_runs_action(client, tmp_path):
    # Press 7, enter a code: the action records the mode in ctx.data and the
    # outbound call ends cleanly on its custom result.
    _prepare_sounds(client, tmp_path)

    async def unlock(ctx):
        code = await ctx.collect("menu-code", length=4)
        ctx.data["mode"] = "vip" if code == "4242" else "none"
        return finish("vip")

    _use_menu(
        client,
        Menu(
            name="outbound-secret",
            nodes={
                "main": MenuNode(
                    prompt="menu-outreach",
                    options={"7": run(unlock)},
                    timeout_seconds=5,
                )
            },
        ),
    )
    call_id = _outbound_menu_call(client, "outbound-secret", idem="outreach-secret")
    _press(client, call_id, "7", delay=0.3)
    _press(client, call_id, "4242", delay=0.8)

    final = wait_terminal(client, call_id)
    assert final["outcome"] == "hung_up_local"
    payload = _menu_event(client, call_id)
    assert payload["result"] == "vip"
    assert payload["data"]["mode"] == "vip"
    assert payload["digits"] == "74242"


def test_unknown_outbound_menu_is_rejected_before_dialing(client):
    response = client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": "outreach-bogus"},
        json={"to": "+251911000000", "menu": "does-not-exist"},
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "unknown_menu"
    assert "outreach" in error["details"]["known_menus"]


def test_menus_endpoint_lists_the_builtins(client):
    response = client.get("/v1/menus", headers=auth())
    assert response.status_code == 200, response.text
    menus = {menu["name"]: menu for menu in response.json()["menus"]}
    assert {"main", "outreach"} <= set(menus)
    assert "3" in menus["outreach"]["nodes"]["main"]["options"]
