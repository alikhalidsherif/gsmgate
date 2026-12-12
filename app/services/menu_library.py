"""The built-in menus.

``main`` is the inbound starter: enable ``GSMGATE_INBOUND_MENU=main`` and
callers hear a menu instead of voicemail. Results are names the inbound flow
routes on:

- ``"voicemail"``: greet, beep and record a message;
- ``"converse"``: hand the caller to the live conversation.

``outreach`` is the outbound starter for a message call (a reminder, an
offer, anything where the person can respond): talk, leave a reply, decline,
or ask to hear more. Results are names the outbound flow routes on:

- ``"converse"``: hand over to the live conversation;
- ``"record"`` (or ``"voicemail"``): record the reply;
- ``"hangup"``: end the call (the built-in decliners use this).

``demo`` is the action example: press 7, enter ``demo_menu_code``, and the
menu runs real work (notifies the operator), records ``mode=vip`` in
``ctx.data``, and continues to voicemail/reply. It is the smallest complete
example of a secret code unlocking something, and is safe to leave registered
because it only runs when a flow or call explicitly selects ``demo``.

Add any other result name and the flow falls back safely (voicemail inbound,
hangup outbound), so a custom action can never strand a caller.
"""

from __future__ import annotations

from app.core.config import Settings
from app.services.menus import Menu, MenuNode, finish, goto, hangup, run


def build_main_menu(settings: Settings) -> Menu:
    """1 = voicemail, 2 = live conversation, 0 = help, back with 9."""
    voicemail = finish("voicemail")
    converse = finish("converse")
    return Menu(
        name="main",
        nodes={
            "main": MenuNode(
                prompt=settings.inbound_menu_prompt or None,
                options={
                    "1": voicemail,
                    "2": converse,
                    "0": goto("help"),
                },
                timeout_seconds=6.0,
                attempts=2,
                # Silence or two bad keys should not leave the line open.
                on_timeout=voicemail,
                on_invalid=voicemail,
            ),
            "help": MenuNode(
                prompt=settings.inbound_menu_help_prompt or None,
                options={
                    "1": voicemail,
                    "2": converse,
                    "9": goto("main"),
                },
                timeout_seconds=6.0,
                on_timeout=goto("main"),
                on_invalid=goto("main"),
            ),
        },
    )


def build_outreach_menu(settings: Settings) -> Menu:
    """1 = talk, 2 = leave a reply, 3 = not interested, 0 = hear more."""
    talk = finish("converse")
    leave_a_message = finish("record")
    not_interested = hangup("not_interested")
    return Menu(
        name="outreach",
        nodes={
            "main": MenuNode(
                prompt=settings.outbound_menu_prompt or None,
                options={
                    "1": talk,
                    "2": leave_a_message,
                    "3": not_interested,
                    "0": goto("detail"),
                },
                timeout_seconds=8.0,
                attempts=2,
                # Silence or repeated bad keys ends the call: an outbound
                # call must not sit on an open line after the person left.
                on_timeout=hangup("menu_timeout"),
                on_invalid=hangup("menu_invalid"),
            ),
            "detail": MenuNode(
                prompt=settings.outbound_menu_detail_prompt or None,
                options={"1": talk, "2": leave_a_message, "9": goto("main")},
                timeout_seconds=8.0,
                on_timeout=goto("main"),
                on_invalid=goto("main"),
            ),
        },
    )


def build_demo_menu(settings: Settings) -> Menu:
    """7 + the configured code runs an action, then voicemail/reply."""

    async def unlock(ctx):
        code = await ctx.collect(settings.demo_menu_code_prompt or None, length=4)
        if code != settings.demo_menu_code:
            await ctx.say(settings.demo_menu_denied_prompt)
            return goto("main")
        ctx.data["mode"] = "vip"
        # The side effect is the point: a menu action can call any service.
        await ctx.controller.notifier.notify(
            f"Secret mode unlocked by {ctx.caller_number or 'unknown caller'}",
            call_id=ctx.call_id,
        )
        await ctx.say(settings.demo_menu_granted_prompt)
        # Same result works on both sides: inbound records a voicemail,
        # outbound records a reply.
        return finish("voicemail")

    return Menu(
        name="demo",
        nodes={
            "main": MenuNode(
                prompt=settings.demo_menu_prompt or None,
                options={
                    "1": finish("voicemail"),
                    "2": finish("converse"),
                    "7": run(unlock),
                    "9": finish("hangup"),
                },
                timeout_seconds=6.0,
                attempts=2,
                on_timeout=finish("voicemail"),
                on_invalid=finish("voicemail"),
            )
        },
    )


def register_builtin_menus(controller, settings: Settings) -> None:
    controller.menus.register(build_main_menu(settings))
    controller.menus.register(build_outreach_menu(settings))
    controller.menus.register(build_demo_menu(settings))
