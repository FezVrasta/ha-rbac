"""Saving a dashboard a role was handed to edit (`apps.dashboard_edit`).

Upstream issue #102: on a real instance `lovelace/config/save` is catalogued as
a write, so the boundedness gate refused every save as "mutates without naming
what it affects" -- Lovelace names entities under its own `entity`/`entities`
keys, which no resource walk recognises, and any Jinja in a card made it a
template besides. The grant was unusable.

A save under a dashboard-edit grant is bounded by the dashboard it names: it
changes that one layout and nothing else, and a template stored in a card is
rendered later under the viewer's own permissions. What it may not do is put
an entity the role cannot see on the page, so those are still checked -- for
read, since showing an entity on a dashboard confers no control of it.
"""

from typing import Any

from homeassistant.auth.permissions.const import (
    CAT_ENTITIES,
    POLICY_CONTROL,
    POLICY_READ,
    SUBCAT_ALL,
)
from homeassistant.auth.permissions.entities import ENTITY_ENTITY_IDS
from homeassistant.auth.permissions.models import PermissionLookup
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.ha_rbac.catalog import Catalog
from custom_components.ha_rbac.const import TIER_USER
from custom_components.ha_rbac.decide import (
    KIND_WS,
    REASON_RESOURCE,
    REASON_TIER,
    REASON_UNBOUNDED,
    Decider,
)
from custom_components.ha_rbac.filters import REGISTRY
from custom_components.ha_rbac.policy import Permissions, compile_role

SAVE = "lovelace/config/save"


def _lookup(hass: HomeAssistant) -> PermissionLookup:
    return PermissionLookup(er.async_get(hass), dr.async_get(hass))


def _role(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "family",
        "name": "family",
        "allow": {
            CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}}
        },
        "deny": {CAT_ENTITIES: {ENTITY_ENTITY_IDS: {"person.owner": True}}},
        "tiers": {"max": TIER_USER, "allow": [], "deny": []},
        "apps": {"allow": [], "deny": [], "dashboard_edit": ["family-dash"]},
    }
    base.update(kwargs)
    return base


async def _decider(hass: HomeAssistant) -> Decider:
    """Return a decider over the real catalogue, where a save is a write."""
    await async_setup_component(hass, "websocket_api", {})
    await async_setup_component(hass, "lovelace", {})
    await hass.async_block_till_done()
    for entity_id, state in (
        ("light.bedroom", "off"),
        ("sensor.bins_tomorrow", "Paper"),
        ("todo.house", "1"),
        ("person.owner", "home"),
    ):
        hass.states.async_set(entity_id, state)
    catalog = Catalog(hass)
    catalog.rebuild()
    info = catalog.info_for(SAVE)
    assert info is not None and info.is_write, "precondition: save is a write"
    return Decider(hass, catalog, REGISTRY)


def _dashboard(*cards: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": "Family",
        "views": [
            {
                "title": "Home",
                "type": "sections",
                "sections": [{"type": "grid", "cards": list(cards)}],
            }
        ],
    }


def _save(url_path: str, config: dict[str, Any]) -> dict[str, Any]:
    return {"type": SAVE, "url_path": url_path, "config": config}


async def test_a_real_dashboard_can_be_saved_under_an_edit_grant(
    hass: HomeAssistant,
) -> None:
    """Entity cards, a to-do list and a Jinja template card all save."""
    decider = await _decider(hass)
    perms = Permissions(roles=[compile_role(hass, _role(), _lookup(hass))])

    config = _dashboard(
        {"type": "heading", "heading": "Bins"},
        {"type": "tile", "entity": "light.bedroom"},
        {"type": "todo-list", "entity": "todo.house"},
        {
            "type": "custom:mushroom-template-card",
            "entity": "sensor.bins_tomorrow",
            "primary": "{{ states('sensor.bins_tomorrow') }}",
        },
        {"type": "markdown", "content": "Hello"},
    )
    decision = decider.decide(perms, KIND_WS, SAVE, _save("family-dash", config))
    assert decision.allowed is True, decision.detail


async def test_an_empty_dashboard_can_be_saved_under_an_edit_grant(
    hass: HomeAssistant,
) -> None:
    """Starting from scratch names no entity at all, and is still one dashboard."""
    decider = await _decider(hass)
    perms = Permissions(roles=[compile_role(hass, _role(), _lookup(hass))])

    decision = decider.decide(
        perms, KIND_WS, SAVE, _save("family-dash", {"views": [{"cards": []}]})
    )
    assert decision.allowed is True, decision.detail


async def test_a_hidden_entity_cannot_be_put_on_the_dashboard(
    hass: HomeAssistant,
) -> None:
    """The grant bounds the request; it does not widen what the role may see."""
    decider = await _decider(hass)
    perms = Permissions(roles=[compile_role(hass, _role(), _lookup(hass))])

    decision = decider.decide(
        perms,
        KIND_WS,
        SAVE,
        _save("family-dash", _dashboard({"type": "tile", "entity": "person.owner"})),
    )
    assert decision.allowed is False
    assert decision.reason == REASON_RESOURCE


async def test_a_read_only_entity_can_be_shown_on_the_dashboard(
    hass: HomeAssistant,
) -> None:
    """Showing an entity is not controlling it, so read access is enough."""
    decider = await _decider(hass)
    role = _role(allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}})
    perms = Permissions(roles=[compile_role(hass, role, _lookup(hass))])

    decision = decider.decide(
        perms,
        KIND_WS,
        SAVE,
        _save("family-dash", _dashboard({"type": "tile", "entity": "light.bedroom"})),
    )
    assert decision.allowed is True, decision.detail


async def test_another_dashboard_is_still_refused(hass: HomeAssistant) -> None:
    """Only the dashboard the grant names is bounded by it."""
    decider = await _decider(hass)
    perms = Permissions(roles=[compile_role(hass, _role(), _lookup(hass))])

    decision = decider.decide(
        perms,
        KIND_WS,
        SAVE,
        _save("lovelace", _dashboard({"type": "tile", "entity": "light.bedroom"})),
    )
    assert decision.allowed is False
    assert decision.reason == REASON_TIER


async def test_a_save_without_an_edit_grant_is_still_unbounded(
    hass: HomeAssistant,
) -> None:
    """A role reaching the save through its tier alone keeps the old rule.

    The boundedness exemption belongs to the per-dashboard grant, not to the
    command: a role holding the broad "dashboards" capability is judged as
    before.
    """
    decider = await _decider(hass)
    role = _role(
        apps={"allow": [], "deny": [], "dashboard_edit": []},
        capabilities=["dashboards"],
    )
    perms = Permissions(roles=[compile_role(hass, role, _lookup(hass))])

    decision = decider.decide(
        perms,
        KIND_WS,
        SAVE,
        _save("family-dash", {"views": [{"cards": []}]}),
    )
    assert decision.allowed is False
    assert decision.reason == REASON_UNBOUNDED


async def test_dashboard_save_exception_does_not_authorize_deletion(
    hass: HomeAssistant,
) -> None:
    """The exception is for saving cards, not deleting a dashboard's config."""
    decider = await _decider(hass)
    perms = Permissions(roles=[compile_role(hass, _role(), _lookup(hass))])
    command = "lovelace/config/delete"
    decision = decider.decide(
        perms, KIND_WS, command, {"type": command, "url_path": "family-dash"}
    )
    assert decision.allowed is False
    assert decision.reason == REASON_UNBOUNDED
