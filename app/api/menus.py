"""Registered DTMF menus, for discovery.

Menus are registered in-process (built-ins at startup, your own on
``controller.menus``), so this is a read-only view: names, entry nodes and
the keys each node accepts. An outbound call picks one by name in its
request body; the CLI is a thin client of this endpoint.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.core.auth import require_api_token
from app.services.menus import Menu

router = APIRouter(prefix="/v1/menus", tags=["menus"])


@router.get("")
async def list_menus(request: Request, _: str = Depends(require_api_token)) -> dict:
    return {"menus": [_menu_payload(menu) for menu in request.app.state.controller.menus]}


def _menu_payload(menu: Menu) -> dict:
    return {
        "name": menu.name,
        "entry": menu.entry,
        "prompt": menu.prompt,
        "nodes": {
            name: {
                "prompt": node.prompt,
                "options": sorted(node.options),
                "timeout_seconds": node.timeout_seconds,
                "attempts": node.attempts,
            }
            for name, node in menu.nodes.items()
        },
    }
