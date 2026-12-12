"""Run a DTMF menu on a live call.

The menu itself is data (:mod:`app.services.menus`); this mixin owns the
call-facing half: play prompts, wait for digits, enforce timeouts and retries,
and hand the chosen action a context. Because it only uses the flow context
(``live``, ``backend``, ``_wait_for``), it can run from any flow.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.ids import now
from app.domain.call_state import CallStatus
from app.domain.events import build_event
from app.services.menus import (
    Finish,
    GoTo,
    Hangup,
    Menu,
    MenuAction,
    MenuNode,
    MenuResult,
    MenuStep,
    finish,
    goto,
)

from .context import FlowContextMixin, log
from .converse import LiveCall

_DTMF_WAIT = frozenset({"dtmf_received", "hangup"})
_PLAYBACK_WAIT = frozenset({"playback_finished", "hangup"})


class MenuMediaError(Exception):
    """A prompt could not be played; the menu ends as ``media_error``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(slots=True)
class MenuContext:
    """Everything an action may need while it runs.

    ``data`` is the menu's scratch space: an action can record a language, a
    mode, a preference, and the flow receives it in :class:`MenuResult`.
    """

    controller: Any
    live: LiveCall
    menu: Menu
    node: MenuNode
    call_id: str
    deadline: float
    digits: str = ""
    collected: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    caller_number: str | None = None
    step: int = 0
    remote_hangup: bool = False

    async def say(self, prompt: str) -> bool:
        """Play one more prompt; False means the caller hung up."""
        played = await self.controller._play_menu_prompt(self.live, prompt, self.deadline)
        if not played:
            self.remote_hangup = True
        return played

    async def collect(
        self,
        prompt: str | None,
        *,
        length: int = 4,
        terminator: str | None = None,
        timeout_seconds: float | None = None,
    ) -> str | None:
        """Collect free-form digits (a PIN, a code) and return them.

        ``None`` means the caller hung up or the input timed out; check
        ``remote_hangup`` to tell those apart. The digits are also appended to
        ``collected`` so the full keypad history stays available.
        """
        digits, remote = await self.controller._collect_menu_digits(
            self.live,
            prompt,
            length=length,
            terminator=terminator,
            timeout_seconds=timeout_seconds,
            deadline=self.deadline,
        )
        if digits:
            self.collected += digits
        if remote:
            self.remote_hangup = True
        return digits

    async def hangup(self, reason: str = "menu_hangup") -> None:
        await self.controller.backend.hangup(self.call_id, reason=reason)


class MenuMixin(FlowContextMixin):
    if TYPE_CHECKING:
        menus: Any

    async def _run_named_menu(
        self,
        live: LiveCall,
        name: str,
        *,
        deadline: float | None = None,
        caller_number: str | None = None,
    ) -> MenuResult | None:
        """Look a menu up in the registry and run it; None if it is unknown."""
        menu = self.menus.get(name)
        if menu is None:
            log.error("menu_unknown", extra={"menu": name, "known": self.menus.names()})
            return None
        return await self._run_menu(
            live, menu, deadline=deadline, caller_number=caller_number
        )

    async def _run_menu(
        self,
        live: LiveCall,
        menu: Menu,
        *,
        deadline: float | None = None,
        caller_number: str | None = None,
    ) -> MenuResult:
        """Play ``menu`` and return what the caller chose.

        The result is a named string the calling flow routes on
        (``"voicemail"``, ``"converse"``, a secret-mode name, ...). A menu
        that times out, rejects every attempt or errors does not strand the
        caller: it returns a result the flow can fall back from.
        """
        deadline = deadline or now().timestamp() + self.settings.max_call_seconds
        data: dict[str, Any] = {}
        collected = ""
        node_name = menu.entry
        bad_attempts = 0
        try:
            if menu.prompt and not await self._play_menu_prompt(live, menu.prompt, deadline):
                return await self._menu_finish(
                    live, menu, node_name, "hangup", collected, data, remote_hangup=True
                )
            for step_number in range(max(1, menu.max_steps)):
                node = menu.nodes[node_name]
                if node.prompt and not await self._play_menu_prompt(live, node.prompt, deadline):
                    return await self._menu_finish(
                        live, menu, node_name, "hangup", collected, data, remote_hangup=True
                    )
                selection, pressed, timed_out, remote = await self._wait_for_selection(
                    live, node, deadline
                )
                collected += pressed
                if remote:
                    return await self._menu_finish(
                        live, menu, node_name, "hangup", collected, data,
                        reason="menu_remote_hangup", remote_hangup=True,
                    )
                if selection is None:
                    bad_attempts += 1
                    if bad_attempts >= max(1, node.attempts):
                        fallback = node.on_timeout if timed_out else node.on_invalid
                        if fallback is None:
                            result = "timeout" if timed_out else "invalid"
                            reason = "menu_timeout" if timed_out else "menu_invalid"
                            return await self._menu_finish(
                                live, menu, node_name, result, collected, data, reason=reason
                            )
                        action = self._as_menu_action(menu, fallback)
                    else:
                        prompt = node.timeout_prompt if timed_out else node.invalid_prompt
                        if prompt and not await self._play_menu_prompt(live, prompt, deadline):
                            return await self._menu_finish(
                                live, menu, node_name, "hangup", collected, data, remote_hangup=True
                            )
                        continue
                else:
                    bad_attempts = 0
                    action = node.options[selection]
                context = MenuContext(
                    controller=self,
                    live=live,
                    menu=menu,
                    node=node,
                    call_id=live.call_id,
                    deadline=deadline,
                    digits=selection or "",
                    collected=collected,
                    data=data,
                    caller_number=caller_number,
                    step=step_number,
                )
                step = await self._invoke_menu_action(action, context)
                collected = context.collected
                if context.remote_hangup:
                    return await self._menu_finish(
                        live, menu, node_name, "hangup", collected, data,
                        reason="menu_remote_hangup", remote_hangup=True,
                    )
                if step is None:
                    continue
                if isinstance(step, GoTo):
                    if step.node not in menu.nodes:
                        log.error(
                            "menu_unknown_node",
                            extra={"menu": menu.name, "node": step.node},
                        )
                        return await self._menu_finish(
                            live, menu, node_name, "error", collected, data,
                            reason=f"menu_unknown_node:{step.node}",
                        )
                    node_name = step.node
                    bad_attempts = 0
                    continue
                if isinstance(step, Hangup):
                    await self.backend.hangup(live.call_id, reason=step.reason)
                    return await self._menu_finish(
                        live, menu, node_name, step.result, collected, data, reason=step.reason
                    )
                if isinstance(step, Finish):
                    return await self._menu_finish(
                        live, menu, node_name, step.result, collected, data, reason=step.reason
                    )
                return await self._menu_finish(
                    live, menu, node_name, "error", collected, data, reason="menu_invalid_step"
                )
        except MenuMediaError as exc:
            return await self._menu_finish(
                live, menu, node_name, "media_error", collected, data, reason=exc.code
            )
        except Exception:
            log.exception("menu_error", extra={"menu": menu.name, "call_id": live.call_id})
            return await self._menu_finish(
                live, menu, node_name, "error", collected, data, reason="menu_error"
            )
        return await self._menu_finish(
            live, menu, node_name, "timeout", collected, data, reason="menu_max_steps"
        )

    async def _wait_for_selection(
        self, live: LiveCall, node: MenuNode, deadline: float
    ) -> tuple[str | None, str, bool, bool]:
        """Wait for one option, including multi-digit keys.

        Returns ``(selection, digits_pressed, timed_out, remote_hangup)``.
        A key that is a prefix of a longer one waits ``inter_digit_seconds``
        so "1" and "12" can coexist; "1" still fires if the caller stops.
        """
        buffer = ""
        pressed = ""
        while True:
            wait = node.inter_digit_seconds if buffer else node.timeout_seconds
            event_ = await self._wait_for(
                live, _DTMF_WAIT, min(deadline, now().timestamp() + max(0.01, wait))
            )
            if event_ is None:
                if buffer and buffer in node.options:
                    return buffer, pressed, False, False
                return None, pressed, True, False
            if event_.kind == "hangup":
                return None, pressed, False, True
            digit = str(event_.payload.get("digit") or "")
            if not digit:
                continue
            buffer += digit
            pressed += digit
            exact = buffer in node.options
            longer = any(key.startswith(buffer) and key != buffer for key in node.options)
            if longer:
                continue
            if exact:
                return buffer, pressed, False, False
            return None, pressed, False, False

    async def _play_menu_prompt(self, live: LiveCall, prompt: str, deadline: float) -> bool:
        """Play a prompt by Asterisk sound name; False means caller hung up."""
        sounds = Path(self.settings.asterisk_sounds_dir)
        if not any(
            (sounds / f"{prompt}{suffix}").exists()
            for suffix in (".wav", ".gsm", ".ulaw", ".sln16")
        ):
            # A missing sound "finishes" instantly in Asterisk, which would
            # look like a played menu and leave the caller in silence.
            log.error("menu_sound_missing", extra={"sound": prompt})
            raise MenuMediaError(f"menu_prompt_missing:{prompt}")
        await self._transition_call(live.call_id, CallStatus.PLAYING)
        await self.backend.play_audio(live.call_id, prompt)
        event_ = await self._wait_for(
            live, _PLAYBACK_WAIT, min(deadline, now().timestamp() + 65)
        )
        if event_ is None:
            raise MenuMediaError("menu_playback_timeout")
        if event_.kind == "hangup":
            return False
        await self._transition_call(live.call_id, CallStatus.ACTIVE)
        return True

    async def _collect_menu_digits(
        self,
        live: LiveCall,
        prompt: str | None,
        *,
        length: int = 4,
        terminator: str | None = None,
        timeout_seconds: float | None = None,
        deadline: float | None = None,
    ) -> tuple[str | None, bool]:
        """Collect up to ``length`` digits; returns ``(digits, remote_hangup)``."""
        deadline = deadline or now().timestamp() + self.settings.max_call_seconds
        if prompt and not await self._play_menu_prompt(live, prompt, deadline):
            return None, True
        digits = ""
        target = max(1, length)
        while len(digits) < target:
            wait = (timeout_seconds or 5.0) if not digits else min(timeout_seconds or 5.0, 1.0)
            event_ = await self._wait_for(
                live, _DTMF_WAIT, min(deadline, now().timestamp() + max(0.01, wait))
            )
            if event_ is None:
                return None, False
            if event_.kind == "hangup":
                return None, True
            digit = str(event_.payload.get("digit") or "")
            if not digit:
                continue
            if terminator and digit == terminator:
                return digits, False
            digits += digit
        return digits, False

    @staticmethod
    def _as_menu_action(menu: Menu, value: MenuAction | str) -> MenuAction:
        if callable(value):
            return value
        if value in menu.nodes:
            return goto(value)
        return finish(value)

    async def _invoke_menu_action(
        self, action: MenuAction, context: MenuContext, depth: int = 0
    ) -> MenuStep:
        step = action(context)
        if inspect.isawaitable(step):
            step = await step
        # An action may return another action (``return goto("main")``) instead
        # of the GoTo object; unwrap a few levels so both styles work.
        if callable(step) and depth < 4:
            return await self._invoke_menu_action(step, context, depth + 1)
        return step

    async def _menu_finish(
        self,
        live: LiveCall,
        menu: Menu,
        node: str,
        result: str,
        digits: str,
        data: dict[str, Any],
        *,
        reason: str | None = None,
        remote_hangup: bool = False,
    ) -> MenuResult:
        outcome = MenuResult(
            menu=menu.name,
            node=node,
            result=result,
            digits=digits,
            data=data,
            reason=reason,
            remote_hangup=remote_hangup,
        )
        # Menu data is operator-provided; keep the stored event JSON-safe
        # without dropping plain values (strings, numbers, booleans).
        try:
            event_data = json.loads(json.dumps(data, default=str))
        except (TypeError, ValueError):
            event_data = {}
        direction = "inbound" if live.call_id.startswith("inbound-") else "outbound"
        await self._emit_and_store(
            live.call_id,
            build_event(
                "call.menu_completed",
                call_id=live.call_id,
                direction=direction,
                source="menu",
                payload={
                    "menu": menu.name,
                    "node": node,
                    "result": result,
                    "digits": digits,
                    "reason": reason,
                    "data": event_data,
                },
            ),
        )
        return outcome
