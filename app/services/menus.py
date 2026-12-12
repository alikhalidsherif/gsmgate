"""Declarative DTMF menus.

A menu is data plus small actions. Nothing here knows about Asterisk or a
call: the runner in ``app/services/flows/menu.py`` plays prompts and collects
digits, then calls the selected action with a :class:`MenuContext`. That
split is what makes a menu reusable from any flow (inbound, delivery, a
future outbound IVR) and easy to unit test.

Example
-------
    from app.services.menus import Menu, MenuNode, finish, goto

    menu = Menu(
        name="main",
        nodes={
            "main": MenuNode(
                prompt="menu-main",
                options={
                    "1": finish("voicemail"),
                    "2": finish("converse"),
                    "0": goto("help"),
                },
                timeout_seconds=6,
            ),
            "help": MenuNode(
                prompt="menu-help",
                options={"9": goto("main")},
                on_timeout=goto("main"),
            ),
        },
    )

An action returns a step: ``GoTo`` another node, ``Finish`` the menu with a
named result, ``Hangup`` the call, or ``None`` to stay on the node. ``run``
wraps any (a)sync function for side effects such as storing a preference or
unlocking a mode; whatever it puts in ``ctx.data`` comes back to the caller
in the :class:`MenuResult` and the ``call.menu_completed`` event.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.flows.menu import MenuContext


@dataclass(frozen=True, slots=True)
class GoTo:
    """Enter another node of the same menu."""

    node: str


@dataclass(frozen=True, slots=True)
class Finish:
    """End the menu and hand ``result`` back to the flow that ran it."""

    result: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Hangup:
    """End the menu and hang up the call."""

    result: str = "hangup"
    reason: str = "menu_hangup"


MenuStep = GoTo | Finish | Hangup | None
MenuAction = Callable[["MenuContext"], Awaitable[MenuStep]]


def goto(node: str) -> MenuAction:
    async def action(ctx: MenuContext) -> MenuStep:
        return GoTo(node)

    return action


def finish(result: str, *, reason: str | None = None) -> MenuAction:
    async def action(ctx: MenuContext) -> MenuStep:
        return Finish(result, reason)

    return action


def hangup(reason: str = "menu_hangup", *, result: str = "hangup") -> MenuAction:
    async def action(ctx: MenuContext) -> MenuStep:
        return Hangup(result=result, reason=reason)

    return action


def run(func: Callable[[MenuContext], Awaitable[MenuStep] | MenuStep]) -> MenuAction:
    """Wrap a plain function (sync or async) as a menu action."""

    async def action(ctx: MenuContext) -> MenuStep:
        step = func(ctx)
        if inspect.isawaitable(step):
            return await step
        return step

    return action


@dataclass(slots=True)
class MenuNode:
    """One prompt with a set of digit options.

    ``options`` keys are digit strings ("1", "0", "12", "*", "#"). A key that
    is a prefix of a longer key waits ``inter_digit_seconds`` for the caller
    to finish typing before it fires ("1" vs "12"). ``attempts`` limits
    invalid or timed-out inputs on this node before ``on_invalid`` /
    ``on_timeout`` runs; with no fallback the menu ends with that result.
    """

    prompt: str | None = None
    options: dict[str, MenuAction] = field(default_factory=dict)
    timeout_seconds: float = 5.0
    inter_digit_seconds: float = 0.8
    attempts: int = 2
    invalid_prompt: str | None = None
    timeout_prompt: str | None = None
    on_invalid: MenuAction | str | None = None
    on_timeout: MenuAction | str | None = None


@dataclass(slots=True)
class Menu:
    """A named tree of nodes, entered at ``entry``."""

    name: str
    nodes: dict[str, MenuNode]
    entry: str = "main"
    # Optional one-off intro played before the entry node's own prompt.
    prompt: str | None = None
    max_steps: int = 32

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a menu needs a name")
        if self.entry not in self.nodes:
            raise ValueError(f"menu {self.name!r} has no entry node {self.entry!r}")

    def node(self, name: str) -> MenuNode | None:
        return self.nodes.get(name)


@dataclass(slots=True)
class MenuResult:
    """What the flow gets back after a menu ends."""

    menu: str
    node: str
    result: str
    digits: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    remote_hangup: bool = False


class MenuRegistry:
    """Name -> menu lookup, so config can refer to a menu by name."""

    def __init__(self, menus: Iterable[Menu] = ()) -> None:
        self._menus: dict[str, Menu] = {}
        for menu in menus:
            self.register(menu)

    def register(self, menu: Menu) -> Menu:
        self._menus[menu.name] = menu
        return menu

    def unregister(self, name: str) -> Menu | None:
        return self._menus.pop(name, None)

    def get(self, name: str) -> Menu | None:
        return self._menus.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._menus))

    def __contains__(self, name: object) -> bool:
        return name in self._menus

    def __len__(self) -> int:
        return len(self._menus)

    def __iter__(self):
        return iter(self._menus.values())
