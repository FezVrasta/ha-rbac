"""Regressions for defects found in review.

Each test here demonstrated a real failure before its fix. They are kept
together because they document how this layer can fail *open*, which is the
only failure mode that matters.
"""

import json
import socket
from collections import OrderedDict
from fnmatch import fnmatch
from typing import Any

import pytest
from aiohttp import hdrs
from homeassistant.auth.permissions.const import (
    CAT_ENTITIES,
    POLICY_CONTROL,
    POLICY_READ,
    SUBCAT_ALL,
)
from homeassistant.auth.permissions.models import PermissionLookup
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.ha_rbac import async_setup_entry, async_unload_entry
from custom_components.ha_rbac.catalog import (
    Catalog,
    CommandInfo,
    RouteInfo,
    _url_to_pattern,
    build_routes,
)
from custom_components.ha_rbac.const import (
    CONF_BIND_ADDRESS,
    CONF_PROXY_PORT,
    CONF_UPSTREAM_HOST,
    CONF_UPSTREAM_PORT,
    DATA_RBAC,
    DOMAIN,
    ROLE_READ_ONLY,
    ROLE_USER,
    TIER_ADMIN,
    TIER_OPEN,
    TIER_USER,
)
from custom_components.ha_rbac.decide import (
    KIND_HTTP,
    KIND_WS,
    REASON_APP,
    REASON_RESOURCE,
    REASON_TIER,
    REASON_UNBOUNDED,
    Decider,
    Decision,
    _invokes_a_service,
)
from custom_components.ha_rbac.extract import extract
from custom_components.ha_rbac.filters import REGISTRY, FilterContext
from custom_components.ha_rbac.policy import (
    ROLE_SCHEMA,
    Permissions,
    compile_role,
    default_roles,
    desugar,
)
from custom_components.ha_rbac.proxy import (
    INIT_HEADERS_FILTER,
    MAX_ENDPOINTS,
    MAX_PENDING_IDS,
    _carries_entity_data,
    _WsSession,
)
from custom_components.ha_rbac.store import RbacStore
from testsupport.ha_test import MockConfigEntry


class _AllowAll:
    """A decider that permits everything, to isolate the framing logic."""

    @staticmethod
    def decide(*args: Any, **kwargs: Any) -> Decision:
        return Decision(allowed=True)

    @staticmethod
    def is_recording(*args: Any, **kwargs: Any) -> bool:
        return False


class _SentinelClient:
    """Collects the frames a session writes back to its client."""

    def __init__(self, sent: list[str]) -> None:
        self._sent = sent

    async def send_str(self, raw: str) -> None:
        self._sent.append(raw)


def _lookup(hass: HomeAssistant) -> PermissionLookup:
    return PermissionLookup(er.async_get(hass), dr.async_get(hass))


def _role(role_id: str = "r", **kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": role_id,
        "name": role_id,
        "allow": {},
        "deny": {},
        "tiers": {"max": TIER_OPEN, "allow": [], "deny": []},
    }
    base.update(kwargs)
    return base


def _read_only(hass: HomeAssistant) -> Permissions:
    role = compile_role(
        hass,
        _role(allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}}),
        _lookup(hass),
    )
    return Permissions(roles=[role])


@pytest.fixture(name="decider")
async def decider_fixture(hass: HomeAssistant) -> Decider:
    """Return a decider backed by a real command catalogue."""
    for domain in ("websocket_api", "config", "api", "conversation"):
        await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()
    catalog = Catalog(hass)
    catalog.rebuild()
    return Decider(hass, catalog, REGISTRY)


async def test_intent_commands_are_denied_to_the_predefined_roles() -> None:
    """`conversation/process` acts on free text, naming nothing it will touch.

    A read-only user could say "unlock the front door" and have it happen.
    Nothing Home Assistant exposes distinguishes it from an ordinary read, so
    the predefined roles deny the family by glob. Keeping that in role data
    rather than in the decision code means an administrator can see it in the
    panel and change it.

    Requiring an explicit response filter for every unbounded command was tried
    instead, and denied 17 of the 27 commands a real frontend issues on load.
    """
    roles = default_roles()
    for role_id in (ROLE_USER, ROLE_READ_ONLY):
        denies = roles[role_id]["tiers"]["deny"]
        assert any(fnmatch("conversation/process", pattern) for pattern in denies), (
            f"{role_id} does not deny conversation/process"
        )
        assert any(fnmatch("assist_pipeline/run", pattern) for pattern in denies), (
            f"{role_id} does not deny assist_pipeline/run"
        )


async def test_predefined_roles_admit_an_ordinary_frontend_boot(
    hass: HomeAssistant,
) -> None:
    """The commands a frontend issues on load must not be refused.

    A guest whose dashboard cannot load is not access control, it is an outage.
    """
    for domain in ("websocket_api", "config", "api", "frontend"):
        await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(hass, default_roles()[ROLE_READ_ONLY], _lookup(hass))
    perms = Permissions(roles=[role])

    boot = [
        "get_config",
        "get_panels",
        "auth/current_user",
        "frontend/get_user_data",
        "frontend/get_themes",
        "get_services",
        "config/area_registry/list",
        "config/device_registry/list",
        "config/entity_registry/list",
        "lovelace/info",
        "person/list",
        "energy/info",
        "repairs/list_issues",
        "sensor/numeric_device_classes",
    ]
    # Only commands this instance actually registered: an unregistered one
    # resolves to admin by design, and would prove nothing here.
    registered = [command for command in boot if command in catalog.commands]
    assert len(registered) > 8, "fixture did not register enough of the boot set"

    refused = [
        command
        for command in registered
        if not decider.decide(perms, KIND_WS, command, {"type": command}).allowed
    ]
    assert not refused, f"a normal frontend boot was refused: {refused}"


async def test_execute_script_is_checked_for_control(
    hass: HomeAssistant, decider: Decider
) -> None:
    """Its name is not write-shaped and it carries no top-level domain/service.

    An admin-tier role restricted to reading was granted it, because the gate
    asked for READ access to the entities the script targets.
    """
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            tiers={"max": TIER_ADMIN, "allow": [], "deny": []},
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "execute_script",
        {
            "type": "execute_script",
            "sequence": [
                {"service": "lock.unlock", "target": {"entity_id": "lock.front"}}
            ],
        },
    )
    assert decision.allowed is False


async def test_full_access_respects_a_tier_denial(hass: HomeAssistant) -> None:
    """Cloning Administrator and denying config/* must not skip every gate.

    full_access short-circuits all inspection, so computing it without
    consulting tier_deny silently disabled the whole layer for that role.
    """
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: True},
            tiers={"max": TIER_ADMIN, "allow": ["*"], "deny": ["config/*"]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])
    assert perms.full_access is False
    assert perms.tier_allowed("config/core/update_location", TIER_ADMIN) is False


async def test_full_access_respects_an_entity_denial(hass: HomeAssistant) -> None:
    """A deny block that desugars to nothing today may not tomorrow."""
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: True},
            deny={CAT_ENTITIES: {"entity_ids": {"lock.front": True}}},
            tiers={"max": TIER_ADMIN, "allow": ["*"], "deny": []},
        ),
        _lookup(hass),
    )
    assert Permissions(roles=[role]).full_access is False


async def test_desugar_accepts_a_valid_home_assistant_policy(
    hass: HomeAssistant,
) -> None:
    """`{"entities": {"all": True}}` is HA's own schema and must not crash.

    It raised TypeError, which propagated out of permission resolution and
    bricked every request from the bound user.
    """
    role = ROLE_SCHEMA({"id": "x", "name": "x", "allow": {CAT_ENTITIES: {"all": True}}})
    policy = desugar(hass, role["allow"])
    compiled = compile_role(hass, role, _lookup(hass))
    assert policy[CAT_ENTITIES]["all"] is True
    assert compiled.check("light.kitchen", POLICY_CONTROL) is True


async def test_query_string_resources_are_extracted(
    hass: HomeAssistant, decider: Decider
) -> None:
    """A REST caller naming an entity in the query string must be checked.

    `?filter_entity_id=lock.front` was invisible to the resource gate, and
    minimal_response history omits entity_id from all but the first sample, so
    the generic response filter could not recover it either.
    """
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            deny={CAT_ENTITIES: {"domains": {"lock": True}}},
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_HTTP,
        "GET /api/history/period",
        {},
        query={"filter_entity_id": "lock.front", "minimal_response": ""},
    )
    assert decision.allowed is False


async def test_rest_history_minimal_response_does_not_leak(
    hass: HomeAssistant,
) -> None:
    """The `/api/history/period` list-of-lists leak, through the real policy.

    Home Assistant puts the entity id only on the first sample of each series
    and minimises the rest to a state and a timestamp. The generic walk
    recovered an id only from a sample's own key, so a denied entity lost its
    first sample and kept the leaking tail. A role that reads everything but
    the lock domain must get no lock sample at all, first or later.
    """
    from custom_components.ha_rbac.filters import filter_rest_history  # noqa: PLC0415

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            deny={CAT_ENTITIES: {"domains": {"lock": True}}},
        ),
        _lookup(hass),
    )
    ctx = FilterContext.for_user(hass, Permissions(roles=[role]))

    payload = [
        [
            {"entity_id": "lock.front", "state": "locked", "last_changed": "t0"},
            {"state": "unlocked", "last_changed": "t1"},
            {"state": "locked", "last_changed": "t2"},
        ],
        [
            {"entity_id": "sensor.temp", "state": "20", "last_changed": "t0"},
            {"state": "21", "last_changed": "t1"},
        ],
    ]

    result = filter_rest_history(ctx, payload)
    flat = json.dumps(result)
    assert "lock.front" not in flat
    assert "unlocked" not in flat, "the minimised tail must not survive either"
    assert "sensor.temp" in flat and "21" in flat, "an allowed series is untouched"


async def test_route_matching_prefers_the_more_specific_url() -> None:
    """A permissive pattern from another integration must not shadow a core one.

    Routes were ordered by URL length, so `/api/{username}` (15 characters)
    outranked `/api/error_log` (14) and downgraded an admin-only endpoint to
    open.
    """
    import homeassistant.components.api  # noqa: F401, PLC0415
    from homeassistant.components.http import HomeAssistantView  # noqa: PLC0415

    class _ShadowingView(HomeAssistantView):
        """A permissive catch-all, as emulated_hue registers."""

        url = "/api/{username}"
        name = "shadow:test"
        requires_auth = False

        async def get(self, request: object, username: str) -> None:
            """Do nothing."""

    routes = build_routes()

    def _match(path: str) -> str:
        for route in routes:
            if route.pattern.match(path):
                return route.url
        return ""

    assert _match("/api/error_log") == "/api/error_log"
    assert _match("/api/states") == "/api/states"
    assert _match("/api/states/light.kitchen") == "/api/states/{entity_id}"


async def test_client_supplied_forwarded_headers_are_discarded(
    hass: HomeAssistant,
) -> None:
    """A client must not be able to claim its own source address.

    Home Assistant trusts X-Forwarded-For from a configured proxy, so relaying
    whatever the client sent would let anyone spoof their address past IP
    banning and the trusted_networks auth provider.
    """
    assert hdrs.X_FORWARDED_FOR in INIT_HEADERS_FILTER
    assert hdrs.X_FORWARDED_HOST in INIT_HEADERS_FILTER
    assert hdrs.X_FORWARDED_PROTO in INIT_HEADERS_FILTER


async def test_a_malformed_stored_role_is_skipped_not_fatal(
    hass: HomeAssistant,
) -> None:
    """Failing setup would leave the proxy unbound and cut off all access.

    On a loopback-only deployment that is the only route in, so one unreadable
    role must not take the installation down with it.
    """
    store = RbacStore(hass)
    await store._store.async_save(
        {
            "roles": {"broken": {"id": "broken", "tiers": {"max": "not-a-tier"}}},
            "bindings": {},
            "global_deny": {},
        }
    )

    await store.async_load()

    assert "broken" not in store.roles
    # The predefined roles are still available, so users keep working.
    assert "read_only" in store.roles


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(
            {"domain": "light", "service": "turn_on"}, True, id="call_service"
        ),
        pytest.param(
            {"sequence": [{"service": "lock.unlock", "target": {"entity_id": "l.a"}}]},
            True,
            id="execute_script",
        ),
        pytest.param(
            {"sequence": [{"action": "lock.unlock"}]}, True, id="action-syntax"
        ),
        pytest.param(
            {"views": [{"cards": [{"tap_action": {"action": "toggle"}}]}]},
            False,
            id="lovelace-tap-action",
        ),
        pytest.param(
            {"views": [{"cards": [{"tap_action": {"action": "navigate"}}]}]},
            False,
            id="lovelace-navigate",
        ),
        pytest.param({"type": "get_states"}, False, id="plain-read"),
    ],
)
async def test_service_invocation_detection(
    payload: dict[str, Any], expected: bool
) -> None:
    """A service call is found anywhere, but a Lovelace tap action is not one.

    Matching a bare `action` key would deny reads of any dashboard containing a
    button, so the value has to look like a service: `domain.service`, or a bare
    name alongside an explicit domain.
    """
    assert _invokes_a_service(payload) is expected


async def test_entity_ids_are_matched_case_insensitively(
    hass: HomeAssistant, decider: Decider
) -> None:
    """Home Assistant lowercases entity ids; comparing the raw string bypasses deny.

    `cv.entity_id` lowercases on the way in and the policy lookup is an exact
    dict match, so `LOCK.Front` missed a rule written for `lock.front` while
    Home Assistant still acted on the lock.
    """
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, "control": True}}},
            deny={CAT_ENTITIES: {"entity_ids": {"lock.front": True}}},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    for spelling in ("lock.front", "LOCK.Front", "Lock.FRONT"):
        decision = decider.decide(
            perms,
            KIND_WS,
            "call_service",
            {
                "type": "call_service",
                "domain": "lock",
                "service": "unlock",
                "target": {"entity_id": spelling},
            },
        )
        assert decision.allowed is False, spelling


async def test_the_all_sentinel_is_recognised_in_any_case(
    hass: HomeAssistant, decider: Decider
) -> None:
    """`ALL` counted as one named entity, which satisfied the boundedness gate."""
    for spelling in ("all", "ALL", "All"):
        found = extract({"target": {"entity_id": spelling}})
        assert found.unbounded is True, spelling
        assert found.entities == set(), spelling


async def test_sign_path_is_denied_to_every_restricted_role(
    hass: HomeAssistant,
) -> None:
    """A signed URL authenticates with no header, so it must not be obtainable.

    `auth/sign_path` is `ws_require_user`, so raising the predefined roles to
    that tier exposed it: the signed path it returns carries no Authorization
    header and no path restriction.
    """
    for role_source in (
        default_roles()[ROLE_READ_ONLY],
        # A role created in the panel gets the schema defaults, which is where
        # relying on role data alone left a hole.
        ROLE_SCHEMA({"id": "custom", "name": "Custom"}),
    ):
        role = compile_role(hass, role_source, _lookup(hass))
        perms = Permissions(roles=[role])
        assert perms.tier_allowed("auth/sign_path", TIER_USER) is False
        assert perms.tier_allowed("conversation/process", TIER_OPEN) is False


async def test_a_full_access_role_keeps_sign_path(hass: HomeAssistant) -> None:
    """The baseline denials must not restrict an administrator."""
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: True},
            tiers={"max": TIER_ADMIN, "allow": ["*"], "deny": []},
        ),
        _lookup(hass),
    )
    assert Permissions(roles=[role]).full_access is True


async def test_reusing_an_id_after_eviction_is_still_refused() -> None:
    """The reuse check must not be defeatable by pushing the entry out.

    It tested membership of a bounded map, so filling the map evicted the entry
    and the id could then be reused to re-label which response filter applied.
    Home Assistant requires ids to increase, so the highest one seen is enough.
    """
    sent: list[str] = []
    session = _WsSession.__new__(_WsSession)
    session._pending = OrderedDict()
    session._streaming = {}
    session._endpoints = OrderedDict()
    session._highest_id = 0
    session._user = None
    session._permissions = Permissions(pass_through=True)
    session._client = _SentinelClient(sent)
    session._decider = _AllowAll()

    assert await session._intercept({"id": 5, "type": "get_states"}) is True
    for filler in range(6, 6 + MAX_PENDING_IDS + 10):
        assert await session._intercept({"id": filler, "type": "get_config"}) is True

    assert 5 not in session._pending, "precondition: the entry was evicted"
    # The reuse check no longer depends on the evicted entry.
    assert await session._intercept({"id": 5, "type": "get_config"}) is False
    assert session._correlate(5) is None
    assert "Lost track of this connection" in sent[-1]


async def test_a_streaming_id_survives_eviction() -> None:
    """Subscriptions are the oldest ids on a connection, so FIFO evicts them first."""
    session = _WsSession.__new__(_WsSession)
    session._pending = OrderedDict()
    session._streaming = {}
    session._highest_id = 0

    session._remember(1, "subscribe_entities")
    session._streaming.setdefault(1, "subscribe_entities")
    for filler in range(2, 2 + MAX_PENDING_IDS + 10):
        session._remember(filler, "get_config")

    assert 1 not in session._pending
    assert session._correlate(1) == "subscribe_entities"


def test_media_responses_are_not_refused_for_being_unfilterable() -> None:
    """A camera stream cannot be buffered to filter, and discloses no state."""
    assert _carries_entity_data("multipart/x-mixed-replace") is False
    assert _carries_entity_data("image/jpeg") is False
    assert _carries_entity_data("video/mp4") is False
    assert _carries_entity_data("application/json") is True


async def test_a_role_created_in_the_panel_can_start_a_frontend(
    hass: HomeAssistant,
) -> None:
    """A role with schema defaults must permit `auth/current_user`.

    It sits behind `ws_require_user`, which means only "a signed-in user" -- and
    a frontend cannot finish loading without it. Defaulting a new role to the
    open tier produced a session that never came up.
    """
    role = compile_role(hass, ROLE_SCHEMA({"id": "c", "name": "Custom"}), _lookup(hass))
    perms = Permissions(roles=[role])

    assert perms.tier_allowed("auth/current_user", TIER_USER) is True
    # ...without also handing it the command that defeats the whole layer.
    assert perms.tier_allowed("auth/sign_path", TIER_USER) is False


async def test_a_service_call_naming_no_entity_is_judged_by_the_service(
    hass: HomeAssistant, decider: Decider
) -> None:
    """`persistent_notification.create` targets nothing, and must still work.

    Treating every targetless call as unbounded refused the lot, so a role could
    not raise a notification, send anything, or run a script.
    """
    await async_setup_component(hass, "persistent_notification", {})
    await hass.async_block_till_done()
    assert (
        decider._catalog.service_is_admin_only("persistent_notification", "create")
        is False
    )

    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}}
            }
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "call_service",
        {
            "type": "call_service",
            "domain": "persistent_notification",
            "service": "create",
            "service_data": {"message": "hello"},
        },
    )
    assert decision.allowed is True


async def test_a_read_only_role_cannot_call_a_targetless_service(
    hass: HomeAssistant, decider: Decider
) -> None:
    """Bound by the service, not unbound: a reader still may not act."""
    await async_setup_component(hass, "persistent_notification", {})
    await hass.async_block_till_done()

    decision = decider.decide(
        _read_only(hass),
        KIND_WS,
        "call_service",
        {
            "type": "call_service",
            "domain": "persistent_notification",
            "service": "create",
            "service_data": {"message": "hello"},
        },
    )
    assert decision.allowed is False


async def test_an_administrative_service_needs_the_admin_tier(
    hass: HomeAssistant, decider: Decider
) -> None:
    """Home Assistant records which services are administrative; that is read.

    `homeassistant.restart` is registered with async_register_admin_service, so
    no list of service names is needed to recognise it.
    """
    await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    assert decider._catalog.service_is_admin_only("homeassistant", "restart") is True

    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}}
            }
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "call_service",
        {"type": "call_service", "domain": "homeassistant", "service": "restart"},
    )
    assert decision.allowed is False
    assert decision.reason == REASON_TIER


async def test_an_unknown_service_is_treated_as_administrative(
    hass: HomeAssistant, decider: Decider
) -> None:
    """A service this build has never seen cannot be reasoned about."""
    assert decider._catalog.service_is_admin_only("nope", "nope") is True


async def test_a_denied_app_is_removed_from_the_sidebar(hass: HomeAssistant) -> None:
    """Add-ons are panels, so one rule covers both them and built-in apps."""
    ctx = FilterContext(hass, lambda e, k: True, lambda url: url != "energy")
    panels = {
        "energy": {"title": "Energy"},
        "history": {"title": "History"},
        "a0d7b954_nodered": {"title": "Node-RED"},
    }
    result = REGISTRY.filter_result("get_panels", ctx, panels)
    assert set(result) == {"history", "a0d7b954_nodered"}


async def test_app_rules_are_deny_by_default_open(hass: HomeAssistant) -> None:
    """No app rules means the tier gate alone decides, as before."""
    role = compile_role(hass, _role(), _lookup(hass))
    assert Permissions(roles=[role]).app_allowed("energy") is True


async def test_an_app_denial_does_not_override_another_role(
    hass: HomeAssistant,
) -> None:
    """Roles union, so one role's denial cannot hide what another opens.

    The panel writes "where this role can go" as a deny list of everything left
    unticked. A user holding "Lights only" and "Climate only" must get both:
    with a denial that vetoed across roles each one hid the other's app and the
    user landed on "No access" with an empty sidebar.
    """
    lights = compile_role(
        hass, _role("a", apps={"allow": [], "deny": ["climate"]}), _lookup(hass)
    )
    climate = compile_role(
        hass, _role("b", apps={"allow": [], "deny": ["light"]}), _lookup(hass)
    )
    perms = Permissions(roles=[lights, climate])
    assert perms.app_allowed("light") is True
    assert perms.app_allowed("climate") is True
    assert Permissions(roles=[lights]).app_allowed("climate") is False


async def test_a_tier_denial_does_not_override_another_role(
    hass: HomeAssistant,
) -> None:
    """The same shape for tiers, with the baseline denial still shared."""
    denying = compile_role(
        hass,
        _role("a", tiers={"max": TIER_USER, "allow": [], "deny": ["lovelace/*"]}),
        _lookup(hass),
    )
    granting = compile_role(
        hass,
        _role("b", tiers={"max": TIER_USER, "allow": [], "deny": []}),
        _lookup(hass),
    )
    perms = Permissions(roles=[denying, granting])
    assert perms.tier_allowed("lovelace/config", TIER_USER) is True
    assert (
        Permissions(roles=[denying]).tier_allowed("lovelace/config", TIER_USER) is False
    )
    assert perms.tier_allowed("auth/sign_path", TIER_OPEN) is False


async def test_an_app_allow_list_hides_everything_else(hass: HomeAssistant) -> None:
    """An explicit list is the 'only these' case."""
    role = compile_role(
        hass,
        _role(apps={"allow": ["history", "a0d7b954_*"], "deny": []}),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])
    assert perms.app_allowed("history") is True
    assert perms.app_allowed("a0d7b954_nodered") is True
    assert perms.app_allowed("energy") is False


async def test_denying_an_app_also_refuses_the_commands_behind_it(
    hass: HomeAssistant,
) -> None:
    """Hiding a sidebar entry is cosmetic; the address bar still works."""
    await async_setup_component(hass, "websocket_api", {})
    await async_setup_component(hass, "frontend", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            apps={"allow": [], "deny": ["energy"]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    # Only meaningful if the panel is actually registered on this instance.
    if any(app["url_path"] == "energy" for app in catalog.apps()):
        decision = decider.decide(
            perms, KIND_WS, "energy/info", {"type": "energy/info"}
        )
        assert decision.allowed is False
        assert decision.reason == REASON_APP


async def test_denying_one_dashboard_leaves_the_others_alone(
    hass: HomeAssistant,
) -> None:
    """Dashboards are panels, but they all share the `lovelace/` commands.

    Matching by command prefix would take every dashboard down with one of
    them, so a dashboard is matched by the `url_path` the request carries.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    # Two dashboards, as a real instance has.
    catalog.apps = lambda: [
        {
            "url_path": "lovelace",
            "title": "Overview",
            "kind": "lovelace",
            "addon": None,
        },
        {"url_path": "map", "title": "Map", "kind": "lovelace", "addon": None},
    ]
    # Isolate the app gate: this command is not registered in this
    # fixture, so the tier gate would answer first and prove nothing.
    catalog.tier_for = lambda command, payload=None: TIER_OPEN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            apps={"allow": [], "deny": ["map"]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    blocked = decider.decide(
        perms,
        KIND_WS,
        "lovelace/config",
        {"type": "lovelace/config", "url_path": "map"},
    )
    allowed = decider.decide(
        perms,
        KIND_WS,
        "lovelace/config",
        {"type": "lovelace/config", "url_path": "lovelace"},
    )
    assert blocked.allowed is False
    assert blocked.reason == REASON_APP
    assert allowed.allowed is True


async def test_the_default_dashboard_is_not_refused_by_accident(
    hass: HomeAssistant,
) -> None:
    """`lovelace/config` with no url_path means the default dashboard.

    Guessing which one that is and refusing it would take out the home screen
    for everyone, so an unnamed dashboard is left alone.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    catalog.apps = lambda: [
        {"url_path": "lovelace", "title": "Overview", "kind": "lovelace", "addon": None}
    ]
    catalog.tier_for = lambda command, payload=None: TIER_OPEN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            apps={"allow": [], "deny": ["lovelace"]},
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "lovelace/config",
        {"type": "lovelace/config"},
    )
    assert decision.allowed is True


async def test_a_dashboard_edit_grant_unlocks_only_that_dashboard(
    hass: HomeAssistant,
) -> None:
    """A role may be handed one dashboard to edit without the "dashboards" capability.

    That capability would hand the tier gate every dashboard at once.
    `lovelace/config/save` is forced to the admin tier here, the same as Home
    Assistant marks it, so this proves the per-dashboard grant -- not the
    tier ceiling -- is what lets the request through, and only for the
    dashboard actually named.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    catalog.apps = lambda: [
        {
            "url_path": "lovelace",
            "title": "Overview",
            "kind": "lovelace",
            "addon": None,
        },
        {"url_path": "map", "title": "Map", "kind": "lovelace", "addon": None},
    ]
    catalog.tier_for = lambda command, payload=None: TIER_ADMIN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}}
            },
            apps={"allow": [], "deny": [], "dashboard_edit": ["map"]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    granted = decider.decide(
        perms,
        KIND_WS,
        "lovelace/config/save",
        {"type": "lovelace/config/save", "url_path": "map", "config": {}},
    )
    other_dashboard = decider.decide(
        perms,
        KIND_WS,
        "lovelace/config/save",
        {"type": "lovelace/config/save", "url_path": "lovelace", "config": {}},
    )
    assert granted.allowed is True
    assert other_dashboard.allowed is False
    assert other_dashboard.reason == REASON_TIER


async def test_a_dashboard_edit_grant_does_not_defeat_an_explicit_deny(
    hass: HomeAssistant,
) -> None:
    """A role's own `tiers.deny` still vetoes a dashboard it was handed to edit.

    `tier_allowed` returning False means either of two different things: the
    ceiling is too low, or a deny glob matched outright. The per-dashboard
    override may only raise the first -- a role that explicitly refused
    `lovelace/config/*` meant that refusal to stick, not to be read as merely
    needing a narrower grant.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    catalog.apps = lambda: [
        {"url_path": "map", "title": "Map", "kind": "lovelace", "addon": None},
    ]
    catalog.tier_for = lambda command, payload=None: TIER_ADMIN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}}
            },
            tiers={"max": TIER_USER, "allow": [], "deny": ["lovelace/config/*"]},
            apps={"allow": [], "deny": [], "dashboard_edit": ["map"]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    decision = decider.decide(
        perms,
        KIND_WS,
        "lovelace/config/save",
        {"type": "lovelace/config/save", "url_path": "map", "config": {}},
    )
    assert decision.allowed is False
    assert decision.reason == REASON_TIER


async def test_a_dashboard_edit_grant_reports_the_role_as_admin_only_when_opted_in(
    hass: HomeAssistant,
) -> None:
    """Home Assistant's dashboard editor is shown or hidden by `is_admin` alone.

    Reporting as an administrator widens what the frontend *offers* -- the
    whole Settings sidebar, not just the dashboard editor -- so the grant
    alone is not enough: a role needs `report_as_admin` too, on purpose,
    before `auth/current_user` reports it as an admin. A plain role, and one
    holding the grant but not the opt-in, both still report as non-admin;
    only the combination of both does.
    """
    plain = compile_role(hass, _role(), _lookup(hass))
    unacknowledged = compile_role(
        hass, _role(apps={"dashboard_edit": ["map"]}), _lookup(hass)
    )
    editor = compile_role(
        hass,
        _role(apps={"dashboard_edit": ["map"], "report_as_admin": True}),
        _lookup(hass),
    )

    def _is_admin(role: Any) -> Any:
        ctx = FilterContext.for_user(hass, Permissions(roles=[role]))
        return REGISTRY.filter_result(
            "auth/current_user", ctx, {"id": "u", "is_admin": True}
        )["is_admin"]

    assert _is_admin(plain) is False
    assert _is_admin(unacknowledged) is False
    assert _is_admin(editor) is True


async def test_an_administrative_capability_reports_the_role_as_admin(
    hass: HomeAssistant,
) -> None:
    """#93: Home Assistant offers its Settings sidebar only to an administrator.

    A role granted automations, or devices and integrations, does that job in
    the Settings pages, so without the sidebar the grant was unusable from the
    interface. Notifications live in the bell and don't count.
    """

    def _is_admin(role: dict[str, Any]) -> Any:
        compiled = compile_role(hass, role, _lookup(hass))
        ctx = FilterContext.for_user(hass, Permissions(roles=[compiled]))
        return REGISTRY.filter_result(
            "auth/current_user", ctx, {"id": "u", "is_admin": True}
        )["is_admin"]

    assert _is_admin(_role(capabilities=["automations", "devices"])) is True
    assert _is_admin(_role(capabilities=["notifications"])) is False
    assert _is_admin(_role(capabilities=["templates"])) is False
    assert _is_admin(_role()) is False


async def test_a_denied_addon_is_refused_at_the_supervisor_api(
    hass: HomeAssistant,
) -> None:
    """An add-on is reached through an endpoint that names its slug."""
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    catalog.apps = lambda: [
        {
            "url_path": "a0d7b954_nodered",
            "title": "Node-RED",
            "kind": "app",
            "addon": "a0d7b954_nodered",
        }
    ]
    catalog.tier_for = lambda command, payload=None: TIER_OPEN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            apps={"allow": [], "deny": ["a0d7b954_nodered"]},
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "hassio/api",
        {
            "type": "hassio/api",
            "endpoint": "/addons/a0d7b954_nodered/info",
            "method": "get",
        },
    )
    assert decision.allowed is False
    assert decision.reason == REASON_APP


async def test_a_denied_addon_is_refused_at_the_ingress_commands(
    hass: HomeAssistant,
) -> None:
    """Since Home Assistant 2026.11 the frontend names the add-on in `slug`.

    `supervisor/ingress/info` and `supervisor/ingress/session` carry no
    endpoint, so matching the slug inside one let a role that denies an add-on
    read its ingress URL and mint a session for it.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    catalog.apps = lambda: [
        {
            "url_path": "a0d7b954_nodered",
            "title": "Node-RED",
            "kind": "app",
            "addon": "a0d7b954_nodered",
        }
    ]
    catalog.tier_for = lambda command, payload=None: TIER_OPEN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            apps={"allow": [], "deny": ["a0d7b954_nodered"]},
        ),
        _lookup(hass),
    )
    for command in ("supervisor/ingress/info", "supervisor/ingress/session"):
        decision = decider.decide(
            Permissions(roles=[role]),
            KIND_WS,
            command,
            {"type": command, "slug": "a0d7b954_nodered"},
        )
        assert decision.allowed is False
        assert decision.reason == REASON_APP


async def test_a_template_reading_attributes_is_refused_when_any_are_hidden(
    hass: HomeAssistant, decider: Decider
) -> None:
    """A render reports the entities it read, never the attributes.

    So `{{ state_attr('person.me', 'latitude') }}` would come back through the
    response filter looking like an ordinary read of an entity the role can see.
    """
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            attributes={"rules": [{"ids": [], "names": ["latitude", "longitude"]}]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    blocked = decider.decide(
        perms,
        KIND_WS,
        "render_template",
        {
            "type": "render_template",
            "template": "{{ state_attr('person.me','latitude') }}",
        },
    )
    assert blocked.allowed is False

    # A template that reads no attribute is unaffected.
    allowed = decider.decide(
        perms,
        KIND_WS,
        "render_template",
        {"type": "render_template", "template": "{{ states('person.me') }}"},
    )
    assert allowed.allowed is True


async def test_a_condition_naming_a_hidden_attribute_is_refused(
    hass: HomeAssistant, decider: Decider
) -> None:
    """`attribute:` on a state condition reads the value with no template.

    `subscribe_condition` answers true or false, so `numeric_state` with
    `above` bisects a hidden number, and on a text attribute the error frame
    quotes the value outright.
    """
    hass.states.async_set("sensor.x", "1", {"outdoor_temp": 4.1, "unit": "C"})
    hass.states.async_set("sensor.y", "2", {"outdoor_temp": 3.0})
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            # Core marks it administrative; the Automations capability grants it.
            tiers={"max": TIER_OPEN, "allow": ["subscribe_condition"], "deny": []},
            attributes={
                "rules": [
                    {
                        "target": "entity_ids",
                        "ids": ["sensor.x"],
                        "names": ["outdoor_*"],
                    }
                ]
            },
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    def _ask(condition: dict[str, Any]) -> bool:
        return decider.decide(
            perms,
            KIND_WS,
            "subscribe_condition",
            {"type": "subscribe_condition", "condition": condition},
        ).allowed

    numeric = {
        "condition": "numeric_state",
        "entity_id": "sensor.x",
        "attribute": "outdoor_temp",
        "above": 3.6,
    }
    assert _ask(numeric) is False
    # Nested, listed, or spelled with a different case: still the same read.
    assert _ask({"condition": "or", "conditions": [numeric]}) is False
    assert (
        _ask(
            {
                "condition": "state",
                "entity_id": ["sensor.y", "Sensor.X"],
                "attribute": "outdoor_temp",
                "state": 4.1,
            }
        )
        is False
    )

    # An attribute the role leaves visible, or the same one on an entity the
    # rule does not cover, is answered as before.
    assert _ask({**numeric, "attribute": "unit"}) is True
    assert _ask({**numeric, "entity_id": "sensor.y"}) is True


async def test_a_role_without_attribute_rules_keeps_templates(
    hass: HomeAssistant, decider: Decider
) -> None:
    """The restriction only applies to roles that actually withhold something."""
    role = compile_role(
        hass,
        _role(allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}}),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "render_template",
        {
            "type": "render_template",
            "template": "{{ state_attr('person.me','latitude') }}",
        },
    )
    assert decision.allowed is True


async def test_attribute_patterns_match_by_glob(hass: HomeAssistant) -> None:
    """`gps_*` is easier to write than every attribute a tracker reports."""
    role = compile_role(
        hass,
        _role(attributes={"rules": [{"ids": [], "names": ["gps_*", "latitude"]}]}),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])
    assert perms.attribute_hidden("person.me", "gps_accuracy") is True
    assert perms.attribute_hidden("person.me", "latitude") is True
    assert perms.attribute_hidden("person.me", "friendly_name") is False
    assert perms.hides_attributes is True


async def test_an_attribute_rule_is_scoped_to_its_target(
    hass: HomeAssistant,
) -> None:
    """Hiding a person's location must leave the zone that defines home alone."""
    role = compile_role(
        hass,
        _role(
            attributes={
                "rules": [
                    {
                        "target": "domains",
                        "ids": ["person", "device_tracker"],
                        "names": ["latitude", "longitude"],
                    }
                ]
            }
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])
    assert perms.attribute_hidden("person.me", "latitude") is True
    assert perms.attribute_hidden("device_tracker.phone", "latitude") is True
    assert perms.attribute_hidden("zone.home", "latitude") is False


async def test_an_attribute_rule_can_name_one_entity(hass: HomeAssistant) -> None:
    """The narrowest case: this lock's code, not every lock's."""
    role = compile_role(
        hass,
        _role(
            attributes={
                "rules": [
                    {
                        "target": "entity_ids",
                        "ids": ["lock.front_door"],
                        "names": ["code"],
                    }
                ]
            }
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])
    assert perms.attribute_hidden("lock.front_door", "code") is True
    assert perms.attribute_hidden("lock.back_door", "code") is False


async def test_the_original_untargeted_shape_still_works(
    hass: HomeAssistant,
) -> None:
    """Roles written before rules existed must keep working after an upgrade."""
    role = compile_role(hass, _role(attributes={"deny": ["latitude"]}), _lookup(hass))
    perms = Permissions(roles=[role])
    assert perms.attribute_hidden("person.me", "latitude") is True
    assert perms.attribute_hidden("zone.home", "latitude") is True


async def test_the_owner_keeps_every_attribute(hass: HomeAssistant) -> None:
    """Pass-through means pass-through."""
    perms = Permissions(pass_through=True)
    assert perms.attribute_hidden("person.me", "latitude") is False
    assert perms.hides_attributes is False


async def test_every_transport_gets_the_same_filter_context(
    hass: HomeAssistant,
) -> None:
    """One constructor, so a transport cannot silently lose a restriction.

    Building contexts by hand at each call site meant the HTTP path lost
    attribute hiding while the websocket path kept it: the same role withheld a
    location over one transport and served it over the other.
    """
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            attributes={"rules": [{"ids": [], "names": ["latitude"]}]},
        ),
        _lookup(hass),
    )
    ctx = FilterContext.for_user(hass, Permissions(roles=[role]))

    assert ctx.hides_attributes is True
    assert ctx.strip_attributes("person.me", {"latitude": 51.5, "battery": 80}) == {
        "battery": 80
    }

    # And a role with no attribute rules must still pay nothing.
    plain = FilterContext.for_user(
        hass, Permissions(roles=[compile_role(hass, _role(), _lookup(hass))])
    )
    assert plain.hides_attributes is False


def _admin_clone(hass: HomeAssistant, **extra: Any) -> Any:
    """Compile a role cloned from Administrator, plus one restriction."""
    return compile_role(
        hass,
        {
            "id": "clone",
            "name": "Clone",
            "allow": {"entities": True},
            "tiers": {"max": TIER_ADMIN, "allow": ["*"], "deny": []},
            **extra,
        },
        _lookup(hass),
    )


async def test_an_unrestricted_admin_clone_is_full_access(hass: HomeAssistant) -> None:
    """The precondition for the three tests below: without a restriction it is."""
    assert _admin_clone(hass).full_access is True


@pytest.mark.parametrize(
    "restriction",
    [
        {"attributes": {"rules": [{"names": ["latitude"]}]}},
        {"attributes": {"deny": ["latitude"]}},
        {"apps": {"allow": ["lovelace"]}},
        {"apps": {"deny": ["core_ssh"]}},
    ],
    ids=["targeted-rules", "legacy-deny", "app-allowlist", "app-denylist"],
)
async def test_a_restricted_admin_clone_is_not_full_access(
    hass: HomeAssistant, restriction: dict[str, Any]
) -> None:
    """Full access skips every gate, so it has to mean nothing is restricted.

    Cloning Administrator and withholding one thing is the obvious authoring
    flow. Compiling that to full access made the proxy serve exactly what the
    role was written to withhold -- and an app *allow* list restricts every app
    not on it, which is a stronger statement than any deny list.
    """
    assert _admin_clone(hass, **restriction).full_access is False


async def test_attribute_rule_domains_are_lowercased(hass: HomeAssistant) -> None:
    """Entity ids are lowercase, so a domain typed `Light` has to match too."""
    role = compile_role(
        hass,
        {
            "id": "shouty",
            "name": "Shouty",
            "allow": {"entities": {"all": {"read": True}}},
            "attributes": {
                "rules": [{"target": "domains", "ids": ["Light"], "names": ["rgb"]}]
            },
        },
        _lookup(hass),
    )
    permissions = Permissions(roles=[role])
    assert permissions.attribute_hidden("light.kitchen", "rgb") is True


async def test_creating_a_role_cannot_replace_a_predefined_one(
    hass: HomeAssistant,
) -> None:
    """It would apply in memory and vanish on restart, which reads as a bug."""
    store = RbacStore(hass)
    await store.async_load()
    with pytest.raises(ValueError, match="predefined"):
        await store.async_create_role({"id": ROLE_READ_ONLY, "name": "Impostor"})
    assert store.roles[ROLE_READ_ONLY]["system_generated"] is True


async def test_a_non_state_change_event_is_pruned(hass: HomeAssistant) -> None:
    """Registering a filter for `subscribe_events` bypasses the generic walk.

    A `call_service` event names its targets under `service_data`, so matching
    only a top-level `entity_id` forwarded it whole to a restricted subscriber.
    """
    ctx = FilterContext(hass, lambda entity_id, key: entity_id != "lock.front")
    event = REGISTRY.filter_event(
        "subscribe_events",
        ctx,
        {
            "event_type": "call_service",
            "data": {
                "domain": "lock",
                "service": "unlock",
                "service_data": {"entity_id": "lock.front"},
            },
        },
    )
    leaked = json.dumps(event) if event is not None else ""
    assert "lock.front" not in leaked


async def test_supervisor_calls_in_flight_are_refused_not_forgotten() -> None:
    """Evicting a correlation would leave its reply unjudged.

    `strip_denied_addons` only fires while the reply is still tied to the
    endpoint that asked for it, so forgetting an older call let a Supervisor
    listing come back with every denied add-on in it.
    """
    sent: list[str] = []
    session = _WsSession.__new__(_WsSession)
    session._pending = OrderedDict()
    session._streaming = {}
    session._endpoints = OrderedDict()
    session._highest_id = 0
    session._user = None
    session._permissions = Permissions()
    session._client = _SentinelClient(sent)
    session._record = lambda *args: None
    session._decider = _AllowAll()

    for msg_id in range(1, MAX_ENDPOINTS + 1):
        assert (
            await session._intercept(
                {"id": msg_id, "type": "supervisor/api", "endpoint": "/addons"}
            )
            is True
        )

    overflow = MAX_ENDPOINTS + 1
    assert (
        await session._intercept(
            {"id": overflow, "type": "supervisor/api", "endpoint": "/addons"}
        )
        is False
    )
    assert len(session._endpoints) == MAX_ENDPOINTS
    assert 1 in session._endpoints, "the oldest call kept its correlation"


async def test_denying_settings_leaves_the_registries_readable(
    hass: HomeAssistant,
) -> None:
    """`config/` is Home Assistant's namespace, not the Settings panel's.

    The convention that an app's data comes from commands sharing its name is a
    guess. For Settings it was wrong in the worst way: `config/area_registry/list`
    and its siblings are what every dashboard reads before it can draw, so
    hiding one sidebar entry left the user staring at a dashboard that failed
    to load.
    """
    await async_setup_component(hass, "websocket_api", {})
    await async_setup_component(hass, "frontend", {})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    decider = Decider(hass, catalog, REGISTRY)
    perms = Permissions(
        roles=[
            compile_role(
                hass,
                _role(
                    allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
                    tiers={"max": TIER_ADMIN, "allow": ["*"], "deny": []},
                    apps={"allow": [], "deny": ["config"]},
                ),
                _lookup(hass),
            )
        ]
    )
    assert any(app["url_path"] == "config" for app in catalog.apps()), (
        "precondition: the Settings panel is registered"
    )

    for command in (
        "config/area_registry/list",
        "config/device_registry/list",
        "config/entity_registry/list_for_display",
        "config/floor_registry/list",
    ):
        decision = decider.decide(perms, KIND_WS, command, {"type": command})
        assert decision.allowed is True, f"{command} must still be readable"

    # Changing something through the panel that was denied is still refused.
    blocked = decider.decide(
        perms,
        KIND_WS,
        "config/area_registry/create",
        {"type": "config/area_registry/create", "name": "New"},
    )
    assert blocked.allowed is False
    assert blocked.reason == REASON_APP


async def test_a_fired_one_time_listener_is_not_unsubscribed_again(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    """Every shutdown logged an ERROR and a traceback that meant nothing.

    The proxy start is deferred to the started event with a *one-time*
    listener, and Home Assistant removes one of those when it fires. Its
    unsubscribe was kept alongside the ordinary ones and called again on
    unload, asking for something already gone. Home Assistant catches that and
    logs it, so nothing broke -- but an ERROR with a stack trace on a clean
    shutdown is the kind of thing people quite reasonably open issues about.
    """
    for domain in ("http", "websocket_api"):
        await async_setup_component(hass, domain, {"http": {}})
    await hass.async_block_till_done()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_PROXY_PORT: _free_port(),
            CONF_BIND_ADDRESS: "127.0.0.1",
            CONF_UPSTREAM_HOST: "127.0.0.1",
            CONF_UPSTREAM_PORT: _free_port(),
        },
    )
    entry.add_to_hass(hass)

    # `not_running`, not `starting`: `hass.is_running` is true for both
    # `starting` and `running`, so setting up while starting takes the
    # immediate path and never registers the listener this is about.
    hass.set_state(CoreState.not_running)
    assert await async_setup_entry(hass, entry)
    deferred = len(hass.data[DATA_RBAC].unsubscribes)

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)

    assert hass.data[DATA_RBAC].proxy is not None, "precondition: it started"
    assert len(hass.data[DATA_RBAC].unsubscribes) == deferred - 1, (
        "the listener that has already fired must not be unsubscribed again"
    )

    assert await async_unload_entry(hass, entry)


def _free_port() -> int:
    """Return an unused TCP port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_a_view_registered_after_setup_is_reclassified_on_start(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    """The route a non-admin's phone hung on was one the catalogue built before.

    The catalogue is a snapshot: `rebuild` freezes the tier of every view that
    exists at that moment. Setup builds it early, but `mobile_app` pulls in the
    `ios` component -- and its `/api/ios/config` view -- later in start-up. A
    route missing from the snapshot falls through to the admin default, so a
    restricted user's companion app, which fetches that path on every launch,
    was refused it and hung after login. Setup registers one more rebuild on
    the started event to capture whatever appeared in between; without it, the
    late view stays admin forever. This registers a view *after* setup's build
    and proves the started rebuild -- and only it -- reclassifies the route.
    """
    from homeassistant.components.http import HomeAssistantView  # noqa: PLC0415

    for domain in ("http", "websocket_api"):
        await async_setup_component(hass, domain, {"http": {}})
    await hass.async_block_till_done()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_PROXY_PORT: _free_port(),
            CONF_BIND_ADDRESS: "127.0.0.1",
            CONF_UPSTREAM_HOST: "127.0.0.1",
            CONF_UPSTREAM_PORT: _free_port(),
        },
    )
    entry.add_to_hass(hass)

    # Not running, so the started listener is registered rather than skipped.
    hass.set_state(CoreState.not_running)
    assert await async_setup_entry(hass, entry)
    catalog = hass.data[DATA_RBAC].catalog

    # A user-level view that comes into being only now -- after setup already
    # snapshotted the catalogue -- standing in for `ios` arriving late.
    class _LateUserView(HomeAssistantView):
        url = "/api/rbac_regression/late"
        name = "api:rbac_regression:late"
        requires_auth = True

        async def get(self, request: object) -> None:
            """Answer a plain user-level GET, with no admin gate."""

    method, path = "GET", _LateUserView.url
    try:
        # The snapshot predates the view, so the path is unknown and admin.
        assert catalog.tier_for_request(method, path) == TIER_ADMIN, (
            "precondition: the late view is absent from the build-time snapshot"
        )

        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        hass.set_state(CoreState.running)

        # The started rebuild re-walked the views and captured the late one.
        assert catalog.tier_for_request(method, path) != TIER_ADMIN, (
            "the started rebuild must reclassify a view registered after setup"
        )
    finally:
        assert await async_unload_entry(hass, entry)


async def test_a_role_can_refuse_one_ordinary_service(
    hass: HomeAssistant,
) -> None:
    """A denial written against a service name did nothing, and said nothing.

    Home Assistant marks its own dangerous services, and those were checked
    against the role. Everything else took the domain-level path, where the
    name is never consulted -- so an administrator could write
    `notify.mobile_app_kids` in the deny box, watch it save, and have it
    silently ignored for the life of the role. Worse than absent: it looked
    like it worked.

    The shape comes from the RBAC proposal in home-assistant/architecture#1374,
    which asks core for a `services` category with per-service denial. The tier
    globs already were one; they just were not being read here.
    """
    for domain in ("websocket_api", "config", "persistent_notification"):
        await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()
    catalog = Catalog(hass)
    catalog.rebuild()
    decider = Decider(hass, catalog, REGISTRY)
    assert (
        catalog.service_is_admin_only("persistent_notification", "create") is False
    ), "precondition: Home Assistant does not gate this one itself"

    def _call(deny: list[str]) -> Decision:
        role = compile_role(
            hass,
            {
                "id": "r",
                "name": "R",
                "allow": {
                    CAT_ENTITIES: {
                        SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}
                    }
                },
                "tiers": {"max": TIER_USER, "allow": [], "deny": deny},
            },
            PermissionLookup(er.async_get(hass), dr.async_get(hass)),
        )
        return decider.decide(
            Permissions(roles=[role]),
            KIND_WS,
            "call_service",
            {
                "type": "call_service",
                "domain": "persistent_notification",
                "service": "create",
                "service_data": {"message": "hello"},
            },
        )

    assert _call([]).allowed is True, "precondition: allowed when nothing forbids it"
    assert _call(["persistent_notification.create"]).allowed is False
    assert _call(["persistent_notification.*"]).allowed is False
    assert _call(["notify.*"]).allowed is True, (
        "a rule for another domain must not bite"
    )


async def test_a_snapshot_under_local_is_not_refused_to_its_own_audience(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """`/local` is a static path, not a view, so it resolved to admin.

    Reported by someone whose camera snapshot, written into `www/` by an
    automation and fetched with a token, came back as "role does not permit
    admin-tier request". The gate protected nothing: Home Assistant serves
    everything under `/local` to anyone at all, and the proxy already forwards
    the same request when it carries no token -- which is what a dashboard's
    `<img>` sends. It only broke the clients that do send one.
    """
    from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

    await async_setup_component(hass, "http", {})
    await hass.http.async_register_static_paths(
        [StaticPathConfig("/local", str(tmp_path), False)]
    )
    catalog = Catalog(hass)
    catalog.rebuild()
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            tiers={"max": TIER_USER, "allow": [], "deny": []},
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_HTTP,
        "GET /local/tmp/snapshot_camera__1788254723.jpg",
        {},
    )
    assert decision.allowed is True


async def _script_decider(hass: HomeAssistant) -> Decider:
    """Return a decider on an instance with two scripts and the system log."""
    for domain in ("websocket_api", "config", "api", "system_log"):
        await async_setup_component(hass, domain, {})
    await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "camera_ptz_left": {"sequence": []},
                "unlock_everything": {"sequence": []},
            }
        },
    )
    await hass.async_block_till_done()
    catalog = Catalog(hass)
    catalog.rebuild()
    return Decider(hass, catalog, REGISTRY)


def _may_control(hass: HomeAssistant, *entity_ids: str) -> Permissions:
    """Return permissions granting control of exactly these entities."""
    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {
                    "entity_ids": {
                        entity_id: {POLICY_READ: True, POLICY_CONTROL: True}
                        for entity_id in entity_ids
                    }
                }
            },
            tiers={"max": TIER_USER, "allow": [], "deny": []},
        ),
        _lookup(hass),
    )
    return Permissions(roles=[role])


async def test_a_service_named_after_an_entity_is_judged_by_that_entity(
    hass: HomeAssistant,
) -> None:
    """Granting one script did not let anyone run it (#12).

    A script's own service is named after it -- `script.camera_ptz_left` -- and
    that is what a dashboard button calls: no target, nothing in the payload but
    a domain and a service name. The domain probe answered for it, so the call
    needed control of *every* script, and the person who ticked one box was told
    they had no permission for the thing they had just been given.
    """
    decider = await _script_decider(hass)
    assert (
        decider._catalog.service_is_admin_only("script", "camera_ptz_left") is False
    ), "precondition: Home Assistant does not gate a script itself"

    decision = decider.decide(
        _may_control(hass, "script.camera_ptz_left"),
        KIND_WS,
        "call_service",
        {"type": "call_service", "domain": "script", "service": "camera_ptz_left"},
    )
    assert decision.allowed is True
    assert decision.resources == ["script.camera_ptz_left"]


async def test_the_service_name_does_not_hand_over_the_other_scripts(
    hass: HomeAssistant,
) -> None:
    """The entity in the name is the bound, so the rest stay refused."""
    decider = await _script_decider(hass)

    decision = decider.decide(
        _may_control(hass, "script.camera_ptz_left"),
        KIND_WS,
        "call_service",
        {"type": "call_service", "domain": "script", "service": "unlock_everything"},
    )
    assert decision.allowed is False
    assert decision.reason == REASON_RESOURCE
    assert decision.resources == ["script.unlock_everything"]


async def test_the_frontend_can_report_its_own_errors(hass: HomeAssistant) -> None:
    """`system_log.write` is where the frontend puts unhandled JavaScript errors.

    Every one of them arrived as a `call_service` naming no entity, was refused
    for want of control over a domain that has no entities to grant, and landed
    in the deny log -- which is the one place an administrator looks to find out
    what actually broke. The reporter of #12 read a page of them and concluded
    the problem was `system_log`.
    """
    decider = await _script_decider(hass)

    decision = decider.decide(
        _may_control(hass, "script.camera_ptz_left"),
        KIND_WS,
        "call_service",
        {
            "type": "call_service",
            "domain": "system_log",
            "service": "write",
            "service_data": {"message": "boom", "level": "error"},
        },
    )
    assert decision.allowed is True


async def test_a_role_can_still_refuse_the_log(hass: HomeAssistant) -> None:
    """The allowance is a default, not a hole: an explicit denial outranks it."""
    decider = await _script_decider(hass)
    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}}
            },
            tiers={"max": TIER_USER, "allow": [], "deny": ["system_log.*"]},
        ),
        _lookup(hass),
    )
    decision = decider.decide(
        Permissions(roles=[role]),
        KIND_WS,
        "call_service",
        {"type": "call_service", "domain": "system_log", "service": "write"},
    )
    assert decision.allowed is False
    assert decision.reason == REASON_TIER


async def test_the_rest_spelling_of_a_call_is_judged_the_same_way(
    hass: HomeAssistant,
) -> None:
    """`POST /api/services/script/x` is a `call_service` with the name in the URL.

    Over the websocket the service is the bound. Over REST nothing looked at the
    path, so every targetless call -- a script, a notification, anything an
    agent driving the HTTP API asks for -- was refused as unbounded, and the
    same request got opposite answers depending on how it arrived.
    """
    decider = await _script_decider(hass)
    permissions = _may_control(hass, "script.camera_ptz_left")

    allowed = decider.decide(
        permissions, KIND_HTTP, "POST /api/services/script/camera_ptz_left", {}
    )
    assert allowed.allowed is True
    assert allowed.resources == ["script.camera_ptz_left"]

    refused = decider.decide(
        permissions, KIND_HTTP, "POST /api/services/script/unlock_everything", {}
    )
    assert refused.allowed is False
    assert refused.reason == REASON_RESOURCE


async def test_the_rest_spelling_of_the_dashboard_config_is_covered(
    hass: HomeAssistant,
) -> None:
    """`GET /api/lovelace/dashboard/<url_path>` is `lovelace/config` over REST.

    The dashboards capability named only the websocket spellings, so the same
    config a role could read over the websocket was refused as an admin-tier
    setting over REST, and the answer depended on which transport asked.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()
    catalog = Catalog(hass)
    catalog.rebuild()
    # Isolate the capability: the tier gate would otherwise answer for the
    # route's own derived tier and prove nothing about the pattern list.
    catalog.tier_for_request = lambda method, path: TIER_ADMIN
    decider = Decider(hass, catalog, REGISTRY)

    def perms_for(*capabilities: str) -> Permissions:
        role = compile_role(
            hass,
            _role(
                tiers={"max": TIER_USER, "allow": [], "deny": []},
                capabilities=list(capabilities),
            ),
            _lookup(hass),
        )
        return Permissions(roles=[role])

    name = "GET /api/lovelace/dashboard/lovelace"
    allowed = decider.decide(perms_for("dashboards"), KIND_HTTP, name, {})
    assert allowed.allowed is True

    refused = decider.decide(perms_for(), KIND_HTTP, name, {})
    assert refused.allowed is False
    assert refused.reason == REASON_TIER


async def test_denying_a_dashboard_also_refuses_its_rest_spelling(
    hass: HomeAssistant,
) -> None:
    """`GET /api/lovelace/dashboard/<url_path>` names its dashboard in the path.

    The app gate matched dashboards by the `url_path` in the websocket
    payload, so the REST spelling of a denied dashboard slipped past it while
    the websocket spelling was refused.
    """
    await async_setup_component(hass, "websocket_api", {})
    await hass.async_block_till_done()
    catalog = Catalog(hass)
    catalog.rebuild()
    catalog.apps = lambda: [
        {
            "url_path": "lovelace",
            "title": "Overview",
            "kind": "lovelace",
            "addon": None,
        },
        {"url_path": "map", "title": "Map", "kind": "lovelace", "addon": None},
    ]
    # Isolate the app gate: the tier gate would otherwise answer first.
    catalog.tier_for_request = lambda method, path: TIER_ADMIN
    decider = Decider(hass, catalog, REGISTRY)

    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            tiers={"max": TIER_USER, "allow": [], "deny": []},
            capabilities=["dashboards"],
            apps={"allow": [], "deny": ["map"]},
        ),
        _lookup(hass),
    )
    perms = Permissions(roles=[role])

    blocked = decider.decide(perms, KIND_HTTP, "GET /api/lovelace/dashboard/map", {})
    assert blocked.allowed is False
    assert blocked.reason == REASON_APP

    allowed = decider.decide(
        perms, KIND_HTTP, "GET /api/lovelace/dashboard/lovelace", {}
    )
    assert allowed.allowed is True


async def test_a_rest_body_naming_a_resource_is_not_bound_by_its_service(
    hass: HomeAssistant,
) -> None:
    """`entity_id: all` names a target the service must not answer for.

    The body of a REST call is the service data, so the sentinel sits at the top
    level rather than under `target`. Reading the path as the whole bound would
    have let one through on the strength of the script beside it.
    """
    decider = await _script_decider(hass)

    decision = decider.decide(
        _may_control(hass, "script.camera_ptz_left"),
        KIND_HTTP,
        "POST /api/services/homeassistant/turn_off",
        {"entity_id": "all"},
    )
    assert decision.allowed is False
    assert decision.reason == REASON_UNBOUNDED


async def test_a_templated_target_cannot_walk_past_a_deny_rule(
    hass: HomeAssistant,
) -> None:
    """GHSA-r5fr-xh67-8fwc: a one-line Jinja template defeated every denial.

    A resource key was the one place a string reached the buckets without
    passing the template check the generic walk runs on every other string, so
    `{"entity_id": "{{ 'lock.gun_safe' }}"}` was recorded as an entity
    literally called `{{ 'lock.gun_safe' }}`. No deny rule is written against
    that name, and a blanket `all` allow -- the shape of the built-in User and
    Editor roles, and of every "allow broadly, deny a few" role -- matched it
    without ever consulting the deny side. The payload then looked bounded, so
    it was allowed, and Home Assistant rendered the template server-side and
    unlocked the entity the role denies.

    Templates are unbounded by the rule that already exists for them. This
    checks it holds wherever the template is written, including the one place
    it was not being looked for.
    """
    hass.states.async_set("lock.gun_safe", "locked")
    hass.states.async_set("light.hall", "on")
    for domain in ("websocket_api", "config", "api"):
        await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()
    catalog = Catalog(hass)
    catalog.rebuild()
    decider = Decider(hass, catalog, REGISTRY)

    # Allow everything, deny one thing: what the deny side is for.
    permissions = Permissions(
        roles=[
            compile_role(
                hass,
                _role(
                    allow={
                        CAT_ENTITIES: {
                            SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True}
                        }
                    },
                    deny={CAT_ENTITIES: {"entity_ids": {"lock.gun_safe": True}}},
                    tiers={"max": TIER_USER, "allow": [], "deny": []},
                ),
                _lookup(hass),
            )
        ]
    )
    assert permissions.check_entity("light.hall", POLICY_CONTROL) is True
    assert permissions.check_entity("lock.gun_safe", POLICY_CONTROL) is False

    named = decider.decide(
        permissions,
        KIND_WS,
        "call_service",
        {
            "type": "call_service",
            "domain": "lock",
            "service": "unlock",
            "target": {"entity_id": "lock.gun_safe"},
        },
    )
    assert named.allowed is False, "precondition: the direct way is refused"

    for payload in (
        {
            "type": "execute_script",
            "sequence": [
                {
                    "service": "lock.unlock",
                    "target": {"entity_id": "{{ 'lock.gun_safe' }}"},
                }
            ],
        },
        {
            "type": "call_service",
            "domain": "lock",
            "service": "unlock",
            "target": {"entity_id": "{% if 1 %}lock.gun_safe{% endif %}"},
        },
        # A list under the resource key goes the same way, and a real entity
        # sitting beside the template must not bound the call either.
        {
            "type": "call_service",
            "domain": "lock",
            "service": "unlock",
            "target": {"entity_id": ["light.hall", "{{ 'lock.gun_safe' }}"]},
        },
    ):
        decision = decider.decide(permissions, KIND_WS, payload["type"], payload)
        assert decision.allowed is False, f"allowed: {payload}"
        # `execute_script` is above this role's tier and is refused there
        # first; the templated `call_service` reaches the boundedness rule,
        # which is the gate this is about.
        assert decision.reason in (REASON_UNBOUNDED, REASON_TIER)
        assert "{{" not in "".join(decision.resources), (
            "a template is not an entity id and must not be logged as one"
        )

    # Without the tier gate in the way, the boundedness rule is what refuses it.
    templated = decider.decide(
        permissions,
        KIND_WS,
        "call_service",
        {
            "type": "call_service",
            "domain": "lock",
            "service": "unlock",
            "target": {"entity_id": "{{ 'lock.gun_safe' }}"},
        },
    )
    assert templated.allowed is False
    assert templated.reason == REASON_UNBOUNDED


async def _camera_decider(hass: HomeAssistant) -> Decider:
    """Return a decider on an instance with one registered camera."""
    for domain in ("websocket_api", "config", "api"):
        await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()
    entities = er.async_get(hass)
    entities.async_get_or_create(
        "camera", "demo", "bedroom", suggested_object_id="bedroom"
    )
    hass.states.async_set("camera.bedroom", "recording")
    catalog = Catalog(hass)
    catalog.rebuild()
    # As Frigate registers them: its own commands, admin-gated by nothing, so
    # the tier gate lets them through and the resource gate is what must judge.
    for command in ("frigate/recordings/get", "frigate/events/get"):
        catalog._commands[command] = CommandInfo(
            command=command,
            tier=TIER_OPEN,
            required_resources=set(),
            optional_resources=set(),
            is_write=False,
        )
    return Decider(hass, catalog, REGISTRY)


def _may_read_all_but(hass: HomeAssistant, denied: str) -> Permissions:
    """Return permissions reading everything except one entity."""
    role = compile_role(
        hass,
        _role(
            allow={CAT_ENTITIES: {SUBCAT_ALL: {POLICY_READ: True}}},
            deny={CAT_ENTITIES: {"entity_ids": {denied: True}}},
        ),
        _lookup(hass),
    )
    return Permissions(roles=[role])


async def test_an_integrations_own_word_for_a_camera_still_names_it(
    hass: HomeAssistant,
) -> None:
    """GHSA-23ch-3r34-x2hq: Frigate asks for a camera without an entity id.

    An integration is free to invent its own vocabulary for something Home
    Assistant already has an entity for. Frigate's websocket commands take
    `{"camera": "bedroom"}` and its REST routes put the same name in a path
    segment, so the resource gate saw a request that named nothing at all and
    the role's deny rule for `camera.bedroom` was never consulted. The reply is
    video, which carries no entity data of its own and is therefore streamed
    rather than filtered, so nothing downstream caught it either.

    Resolved the way every other guess here is: try it, and let the registry
    decide. A key that is a domain qualifies its value, and `camera.bedroom`
    counts only because it turns out to be a real entity.
    """
    decider = await _camera_decider(hass)
    permissions = _may_read_all_but(hass, "camera.bedroom")

    named = decider.decide(
        permissions,
        KIND_WS,
        "frigate/recordings/get",
        {"type": "frigate/recordings/get", "instance_id": "x", "camera": "bedroom"},
    )
    assert named.allowed is False, "the camera it asks for is denied"
    assert named.reason == REASON_RESOURCE

    plural = decider.decide(
        permissions,
        KIND_WS,
        "frigate/events/get",
        {"type": "frigate/events/get", "cameras": ["bedroom"]},
    )
    assert plural.allowed is False, "a list of them is spelled `cameras`"

    # A camera the role may see is unaffected, and so is a value naming nothing.
    entities = er.async_get(hass)
    entities.async_get_or_create("camera", "demo", "hall", suggested_object_id="hall")
    hass.states.async_set("camera.hall", "recording")
    allowed = decider.decide(
        permissions,
        KIND_WS,
        "frigate/recordings/get",
        {"type": "frigate/recordings/get", "camera": "hall"},
    )
    assert allowed.allowed is True

    unknown = decider.decide(
        permissions,
        KIND_WS,
        "frigate/recordings/get",
        {"type": "frigate/recordings/get", "camera": "not_a_camera"},
    )
    assert unknown.allowed is True, "a name that is no entity binds nothing"


async def test_an_integrations_own_route_names_its_camera_too(
    hass: HomeAssistant,
) -> None:
    """The same name, in a path segment instead of a payload.

    `/api/frigate/{instance}/recording/{camera}/start/{s}/end/{e}` names
    `camera.bedroom` in a segment called `camera`. Only segments named after a
    Home Assistant resource key were read, so this one was invisible and the
    request named nothing -- and the reply is `video/mp4`, which is streamed
    rather than filtered.
    """
    decider = await _camera_decider(hass)
    url = (
        "/api/frigate/{frigate_instance_id:.+}/recording/{camera:.+}"
        "/start/{start:[.0-9]+}/end/{end:[.0-9]*}"
    )
    decider._catalog._routes = [
        RouteInfo(
            pattern=_url_to_pattern(url),
            url=url,
            tiers={"get": TIER_OPEN},
            requires_auth=True,
        )
    ]

    decision = decider.decide(
        _may_read_all_but(hass, "camera.bedroom"),
        KIND_HTTP,
        "GET /api/frigate/example/recording/bedroom/start/1/end/2",
        {},
    )
    assert decision.allowed is False
    assert decision.resources == ["camera.bedroom"], (
        "the request has to name the camera for the deny rule to be consulted"
    )


async def _member_decider(hass: HomeAssistant) -> Decider:
    """Return a decider on an instance with a light group and a scene.

    The group is the helper kind -- an ordinary `light.` entity that forwards to
    its members -- rather than an old-style `group.` entity, because those two
    are expanded by different machinery and only the old one was covered.
    """
    for domain in ("websocket_api", "config", "api"):
        await async_setup_component(hass, domain, {})
    await async_setup_component(
        hass,
        "input_select",
        {"input_select": {"announcing": {"options": ["Jan", "Federico"]}}},
    )
    await hass.async_block_till_done()

    hass.states.async_set("light.bed_light", "on", {})
    hass.states.async_set("light.ceiling_lights", "on", {})
    # The two an installation gets from the helper editor and the scene editor,
    # published the way Home Assistant publishes them.
    hass.states.async_set(
        "light.hall",
        "on",
        {"entity_id": ["light.bed_light", "light.ceiling_lights"]},
    )
    hass.states.async_set(
        "scene.evening",
        "unknown",
        {"entity_id": ["input_select.announcing", "light.bed_light"]},
    )
    hass.states.async_set(
        "media_player.speakers",
        "playing",
        {"group_members": ["media_player.kitchen"]},
    )
    hass.states.async_set("media_player.kitchen", "playing", {"volume_level": 1.0})
    await hass.async_block_till_done()

    catalog = Catalog(hass)
    catalog.rebuild()
    return Decider(hass, catalog, REGISTRY)


def _may_control_all_but(hass: HomeAssistant, *entity_ids: str) -> Permissions:
    """Control of everything except these, which stay readable."""
    role = compile_role(
        hass,
        _role(
            allow={
                CAT_ENTITIES: {
                    SUBCAT_ALL: {POLICY_READ: True, POLICY_CONTROL: True},
                    "entity_ids": {
                        entity_id: {POLICY_READ: True} for entity_id in entity_ids
                    },
                }
            },
            tiers={"max": TIER_USER, "allow": [], "deny": []},
        ),
        _lookup(hass),
    )
    return Permissions(roles=[role])


def _call(domain: str, service: str, entity_id: str, **data: Any) -> dict[str, Any]:
    return {
        "type": "call_service",
        "domain": domain,
        "service": service,
        "target": {"entity_id": entity_id},
        "service_data": data,
    }


async def test_a_group_helper_cannot_carry_a_call_to_a_denied_member(
    hass: HomeAssistant,
) -> None:
    """GHSA-6qwm-3pgq-2w7h: a read-only light went off with the group it is in.

    Only an old-style `group.` entity is expanded before the service runs, and
    that is the one this layer was resolving. A group *helper* is an ordinary
    `light.` entity whose own handler forwards to its members from inside Home
    Assistant, after the answer has already been given -- so the members were
    never judged, and the group was a one-click way around any rule naming one.
    """
    decider = await _member_decider(hass)
    permissions = _may_control_all_but(hass, "light.bed_light")

    direct = decider.decide(
        permissions,
        KIND_WS,
        "call_service",
        _call("light", "turn_off", "light.bed_light"),
    )
    assert direct.allowed is False, "the rule works when the entity is named"

    through = decider.decide(
        permissions, KIND_WS, "call_service", _call("light", "turn_off", "light.hall")
    )
    assert through.allowed is False, "and has to work when the group names it"
    assert "light.bed_light" in through.resources

    # The other member is not the reason, and a group of only allowed members
    # stays workable.
    hass.states.async_set(
        "light.hall_ok", "on", {"entity_id": ["light.ceiling_lights"]}
    )
    await hass.async_block_till_done()
    assert decider.decide(
        permissions,
        KIND_WS,
        "call_service",
        _call("light", "turn_off", "light.hall_ok"),
    ).allowed


async def test_a_scene_cannot_carry_a_value_to_a_denied_entity(
    hass: HomeAssistant,
) -> None:
    """GHSA-8vfg-2wp7-3rh8: a read-only select took a new value from a scene.

    `scene.apply` names the states it reproduces in its payload and was already
    read. A *stored* scene names nothing -- `scene.turn_on` carries only the
    scene -- and what it puts back is on the scene entity, which nothing looked
    at. Activating one was a way to write any entity it had been built with.
    """
    decider = await _member_decider(hass)
    permissions = _may_control_all_but(hass, "input_select.announcing")

    decision = decider.decide(
        permissions,
        KIND_WS,
        "call_service",
        _call("scene", "turn_on", "scene.evening"),
    )
    assert decision.allowed is False
    assert decision.reason == REASON_RESOURCE
    assert "input_select.announcing" in decision.resources


async def test_a_speaker_group_cannot_carry_a_volume_to_a_denied_member(
    hass: HomeAssistant,
) -> None:
    """GHSA-rm59-p5pc-35m5: a read-only speaker took a volume from its group.

    Same shape again, under the attribute a media player uses for it. Kept as
    its own test because it is a different attribute, and covering one of the
    two would have read as covering both.
    """
    decider = await _member_decider(hass)
    permissions = _may_control_all_but(hass, "media_player.kitchen")

    decision = decider.decide(
        permissions,
        KIND_WS,
        "call_service",
        _call("media_player", "volume_set", "media_player.speakers", volume_level=0.5),
    )
    assert decision.allowed is False
    assert "media_player.kitchen" in decision.resources


async def test_a_member_list_is_followed_through_a_nested_group(
    hass: HomeAssistant,
) -> None:
    """A group holding a group is one more hop to the same denied entity."""
    decider = await _member_decider(hass)
    hass.states.async_set("light.outer", "on", {"entity_id": ["light.hall"]})
    await hass.async_block_till_done()

    decision = decider.decide(
        _may_control_all_but(hass, "light.bed_light"),
        KIND_WS,
        "call_service",
        _call("light", "turn_off", "light.outer"),
    )
    assert decision.allowed is False
    assert "light.bed_light" in decision.resources


async def test_a_member_list_that_points_at_itself_terminates(
    hass: HomeAssistant,
) -> None:
    """A cycle is a configuration mistake, not a reason to hang the proxy."""
    decider = await _member_decider(hass)
    hass.states.async_set("light.a", "on", {"entity_id": ["light.b"]})
    hass.states.async_set("light.b", "on", {"entity_id": ["light.a"]})
    await hass.async_block_till_done()

    decision = decider.decide(
        _may_control_all_but(hass, "light.bed_light"),
        KIND_WS,
        "call_service",
        _call("light", "turn_off", "light.a"),
    )
    assert decision.allowed is True


async def test_an_attribute_that_is_not_a_member_list_is_not_expanded(
    hass: HomeAssistant,
) -> None:
    """`entity_id` naming something that is not an entity must not deny a call.

    The list is confirmed against the state machine rather than trusted, so an
    integration publishing an unrelated string under the same attribute costs a
    failed lookup instead of a refusal nobody can explain.
    """
    decider = await _member_decider(hass)
    hass.states.async_set("light.odd", "on", {"entity_id": ["not_an_entity", 7]})
    await hass.async_block_till_done()

    decision = decider.decide(
        _may_control_all_but(hass, "light.bed_light"),
        KIND_WS,
        "call_service",
        _call("light", "turn_off", "light.odd"),
    )
    assert decision.allowed is True


async def test_notifications_are_withheld_unless_the_role_holds_the_capability(
    hass: HomeAssistant,
) -> None:
    """The bell's text is free-form and no entity list narrows it.

    `persistent_notification/*` is open to every role at the user tier, so a
    restricted role read whatever an administrator or an integration wrote
    there. A role now gets none unless it names the capability; an
    administrative ceiling is left alone.
    """
    bare = compile_role(hass, _role("a"), _lookup(hass))
    held = compile_role(hass, _role("b", capabilities=["notifications"]), _lookup(hass))
    admin = compile_role(
        hass,
        _role("c", tiers={"max": TIER_ADMIN, "allow": ["*"], "deny": []}),
        _lookup(hass),
    )
    for command in ("persistent_notification/get", "persistent_notification/subscribe"):
        assert Permissions(roles=[bare]).tier_allowed(command, TIER_OPEN) is False
        assert Permissions(roles=[held]).tier_allowed(command, TIER_OPEN) is True
        assert Permissions(roles=[admin]).tier_allowed(command, TIER_OPEN) is True


async def test_a_dashboard_edit_grant_survives_another_roles_denial(
    hass: HomeAssistant,
) -> None:
    """Roles union: a deny in one role cannot take away what another grants."""
    denying = compile_role(
        hass,
        _role(
            "a", tiers={"max": TIER_USER, "allow": [], "deny": ["lovelace/config/*"]}
        ),
        _lookup(hass),
    )
    granting = compile_role(
        hass,
        _role("b", apps={"dashboard_edit": ["map"]}),
        _lookup(hass),
    )
    perms = Permissions(roles=[denying, granting])
    assert perms.dashboard_edit_allowed("lovelace/config/save", "map") is True
    assert perms.dashboard_edit_allowed("lovelace/config/save", "other") is False
    assert (
        Permissions(roles=[denying]).dashboard_edit_allowed(
            "lovelace/config/save", "map"
        )
        is False
    )
