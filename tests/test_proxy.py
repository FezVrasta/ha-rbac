"""End-to-end tests driving the proxy with a raw client.

No browser is involved: the websocket protocol is small and fully specified, so
a plain aiohttp client exercises the same path a frontend would.
"""

import asyncio
import contextlib
import json
import socket
from collections import OrderedDict
from datetime import timedelta
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
from yarl import URL

from custom_components.ha_rbac.catalog import Catalog
from custom_components.ha_rbac.const import ROLE_READ_ONLY, TIER_ADMIN
from custom_components.ha_rbac.decide import Decider
from custom_components.ha_rbac.denylog import Denial, DenyLog
from custom_components.ha_rbac.filters import REGISTRY
from custom_components.ha_rbac.ingress import SESSION_ENDPOINT
from custom_components.ha_rbac.policy import Evaluator, Permissions
from custom_components.ha_rbac.proxy import (
    MAX_BUFFERED_RESPONSE_SIZE,
    RbacProxy,
    _carries_entity_data,
    _WsSession,
)
from custom_components.ha_rbac.record import Recorder
from custom_components.ha_rbac.store import RbacStore
from testsupport.ha_test import MockUser


class _RecordingClient:
    """Stands in for the browser side of a relayed connection."""

    async def send_str(self, raw: str) -> None:
        """Swallow the frame; these tests assert on side effects."""


def _free_port() -> int:
    """Return an unused TCP port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(name="proxy_env")
async def proxy_env_fixture(
    hass: HomeAssistant,
    aiohttp_server: Any,
    socket_enabled: None,
    hass_access_token: str,
    hass_read_only_user: MockUser,
    hass_read_only_access_token: str,
    tmp_path: Any,
) -> dict[str, Any]:
    """Start Home Assistant behind the proxy and return the pieces under test."""
    for domain in ("http", "websocket_api", "api", "config", "auth"):
        await async_setup_component(hass, domain, {"http": {}})
    await hass.async_block_till_done()

    # Registered before the server starts: aiohttp freezes the router on start.
    query_strings: list[str] = []

    async def _probe(request: web.Request) -> web.Response:
        query_strings.append(request.rel_url.query_string)
        return web.Response(text="ok")

    hass.http.app.router.add_route("GET", "/rbac_probe", _probe)

    async def _webhook(request: web.Request) -> web.Response:
        return web.Response(text="webhook reached")

    hass.http.app.router.add_route("POST", "/api/webhook/{id}", _webhook)

    # Non-JSON responses the companion app fetches on every connect. None
    # carries entity data; all were being refused to a restricted user, which
    # hung the app on the loading screen after login.
    async def _manifest(request: web.Request) -> web.Response:
        return web.Response(
            text='{"name": "Home Assistant"}',
            content_type="application/manifest+json",
        )

    hass.http.app.router.add_route("GET", "/manifest.json", _manifest)

    async def _camera(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(
            headers={"Content-Type": 'multipart/x-mixed-replace; boundary="frame"'}
        )
        await response.prepare(request)
        await response.write(b"--frame--\r\n")
        await response.write_eof()
        return response

    hass.http.app.router.add_route("GET", "/rbac_camera", _camera)

    # The frontend index, as a view at "/" the way Home Assistant registers it.
    # `build_statics` skips "/" outright, so provenance cannot cover the index
    # and the `text/html` exemption is the only thing that lets it through --
    # which is the residual risk the design records.
    class _IndexView(HomeAssistantView):
        """Stands in for the frontend shell."""

        url = "/"
        name = "rbac_test:index"
        requires_auth = False

        async def get(self, request: web.Request) -> web.Response:
            """Return the shell, with no state rendered into it."""
            return web.Response(
                text="<html>Home Assistant</html>", content_type="text/html"
            )

    hass.http.register_view(_IndexView())

    # `/api/onboarding` as it actually answers a restricted user, measured on the
    # live instance: the onboarding views are gone once onboarding is done, so
    # Home Assistant 404s with a `text/plain` body. During onboarding proper
    # nobody is signed in, so no response is filtered and this path is not
    # reachable with a role at all. An earlier stub here returned 200
    # `text/plain`, which no Home Assistant build does -- the onboarding views
    # answer JSON -- and asserting on it is what made `text/plain` look like a
    # type that has to be exempt.
    async def _onboarding(request: web.Request) -> web.Response:
        raise web.HTTPNotFound(text="404: Not Found", content_type="text/plain")

    hass.http.app.router.add_route("GET", "/api/onboarding", _onboarding)

    # A rendered template: entity state in a 200 `text/plain` body from a view
    # that no role marks admin, which is why `text/plain` is not exempt by type.
    class _RenderedTemplateView(HomeAssistantView):
        """Stands in for an endpoint that answers with rendered state."""

        url = "/rbac_rendered"
        name = "rbac_test:rendered"

        async def get(self, request: web.Request) -> web.Response:
            """Return entity state as plain text."""
            return web.Response(
                text="light.bedroomlight is on", content_type="text/plain"
            )

    hass.http.register_view(_RenderedTemplateView())

    # A body over the buffering cap, in an exempt shape so it reaches the
    # forwarding path rather than the filter. Held in memory whole, this is what
    # a backup download or a media file costs the proxy.
    class _BigView(HomeAssistantView):
        """Stands in for a backup or a media file."""

        url = "/rbac_big"
        name = "rbac_test:big"

        async def get(self, request: web.Request) -> web.Response:
            """Return a body over the buffering cap."""
            return web.Response(
                body=b"x" * (MAX_BUFFERED_RESPONSE_SIZE + 1), content_type="image/png"
            )

    hass.http.register_view(_BigView())

    # The same shape, comfortably under the cap.
    class _SmallView(HomeAssistantView):
        """Stands in for the small replies the companion app fires in bursts."""

        url = "/rbac_small"
        name = "rbac_test:small"

        async def get(self, request: web.Request) -> web.Response:
            """Return a body well under the buffering cap."""
            return web.Response(body=b"x" * 1024, content_type="image/png")

    hass.http.register_view(_SmallView())

    # A file served straight off disk, for the provenance exemption. Registered
    # through Home Assistant so the catalogue derives it the way it does live.
    (tmp_path / "note.txt").write_text("a note on disk")
    await hass.http.async_register_static_paths(
        [StaticPathConfig("/rbac_static", str(tmp_path), False)]
    )

    upstream = await aiohttp_server(hass.http.app)

    store = RbacStore(hass)
    await store.async_load()
    catalog = Catalog(hass)
    catalog.rebuild()
    evaluator = Evaluator(hass, store)
    denylog = DenyLog(hass)
    recorder = Recorder()
    decider = Decider(hass, catalog, REGISTRY, recorder)

    port = _free_port()
    proxy = RbacProxy(
        hass,
        evaluator,
        decider,
        denylog,
        upstream_host=upstream.host,
        upstream_port=upstream.port,
        bind_address="127.0.0.1",
        port=port,
    )
    await proxy.async_start()

    yield {
        "hass": hass,
        "proxy": proxy,
        "store": store,
        "denylog": denylog,
        "recorder": recorder,
        "base": f"http://127.0.0.1:{port}",
        "ws": f"http://127.0.0.1:{port}/api/websocket",
        "admin_token": hass_access_token,
        "read_only_user": hass_read_only_user,
        "read_only_token": hass_read_only_access_token,
        "query_strings": query_strings,
    }

    await proxy.async_stop()


async def _bind(store: RbacStore, user: MockUser, role_id: str) -> None:
    """Bind a user to a role."""
    await store.async_set_binding(user.id, [role_id])


async def _ws_login(session: aiohttp.ClientSession, url: str, token: str) -> Any:
    """Complete the websocket auth handshake and return the open socket."""
    ws = await session.ws_connect(url)
    first = await asyncio.wait_for(ws.receive_json(), timeout=5)
    assert first["type"] == "auth_required"
    await ws.send_json({"type": "auth", "access_token": token})
    result = await asyncio.wait_for(ws.receive_json(), timeout=5)
    assert result["type"] == "auth_ok", result
    return ws


async def test_handshake_is_relayed(proxy_env: dict[str, Any]) -> None:
    """auth_required must arrive well inside Home Assistant's ten second window."""
    store = proxy_env["store"]
    await _bind(store, proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.close()


async def test_get_states_is_filtered(proxy_env: dict[str, Any]) -> None:
    """A read-only user sees every entity; a denied one disappears."""
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("lock.front", "locked")

    user, token = proxy_env["read_only_user"], proxy_env["read_only_token"]
    role = await store.async_create_role(
        {
            "name": "No locks",
            "allow": {"entities": {"all": {"read": True}}},
            "deny": {"entities": {"domains": {"lock": True}}},
        }
    )
    await store.async_set_binding(user.id, [role["id"]])

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json({"id": 1, "type": "get_states"})
        message = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

    entity_ids = {state["entity_id"] for state in message["result"]}
    assert "light.kitchen" in entity_ids
    assert "lock.front" not in entity_ids


async def test_a_recorded_role_sees_the_whole_instance(
    proxy_env: dict[str, Any],
) -> None:
    """Recording suspends the response filter as well as the request gate.

    Reported as "recording user activity doesn't seem to go anywhere": the
    request side allowed everything and noted it, but the reply was still
    filtered against the rules the recording is meant to be suspending. The
    person being recorded saw an empty Home Assistant, could therefore touch
    nothing, and the recording came back with nothing in it.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("lock.front", "locked")

    user, token = proxy_env["read_only_user"], proxy_env["read_only_token"]
    role = await store.async_create_role({"name": "Guests", "allow": {}, "deny": {}})
    await store.async_set_binding(user.id, [role["id"]])

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json({"id": 1, "type": "get_states"})
        before = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

        proxy_env["recorder"].start(role["id"])

        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json({"id": 1, "type": "get_states"})
        during = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

        proxy_env["recorder"].stop(role["id"])

        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json({"id": 1, "type": "get_states"})
        after = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

    seen = {state["entity_id"] for state in during["result"]}
    assert {"light.kitchen", "lock.front"} <= seen
    # And it is the recording doing it, not the role: the same role sees
    # nothing either side of it.
    assert before["result"] == []
    assert after["result"] == []


async def test_recording_notes_a_toggle_on_an_already_open_connection(
    proxy_env: dict[str, Any],
) -> None:
    """The reporter's scenario for issue #13, exactly.

    A restricted role -- not admin -- is put into recording while its holder is
    already connected, and they toggle an entity. This is the case the
    direct-decide tests never covered: the frame has to travel the real inbound
    path (`_intercept`, `_refresh_permissions`, the id-reuse guard) rather than
    reaching `decide` directly, and the connection was open before recording
    started, so it has to pick the recording up per frame rather than at auth.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("script.night_lights", "off")

    user, token = proxy_env["read_only_user"], proxy_env["read_only_token"]
    role = await store.async_create_role({"name": "Guests", "allow": {}, "deny": {}})
    await store.async_set_binding(user.id, [role["id"]])

    async def _drain(ws: Any) -> None:
        """Read the reply if it comes; the recording is noted on the way in."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ws.receive_json(), timeout=5)

    async with aiohttp.ClientSession() as session:
        # Connect first: the browser is already open when recording begins.
        ws = await _ws_login(session, proxy_env["ws"], token)

        proxy_env["recorder"].start(role["id"])

        # A toggle from a dashboard: entity under target.
        await ws.send_json(
            {
                "id": 1,
                "type": "call_service",
                "domain": "light",
                "service": "toggle",
                "target": {"entity_id": "light.kitchen"},
            }
        )
        await _drain(ws)

        # Running a script: the service is named after the entity, so the
        # payload carries no entity at all -- only `script` / `night_lights`.
        await ws.send_json(
            {
                "id": 2,
                "type": "call_service",
                "domain": "script",
                "service": "night_lights",
            }
        )
        await _drain(ws)
        await ws.close()

        # And the same toggle over REST, in case the frontend uses that path.
        async with session.post(
            f"{proxy_env['base']}/api/services/light/toggle",
            headers={"Authorization": f"Bearer {token}"},
            json={"entity_id": "light.kitchen"},
        ):
            pass

    recording = proxy_env["recorder"].get(role["id"])
    assert recording is not None
    assert recording.entities.get("light.kitchen") == "control", (
        f"toggle was not recorded; saw {recording.entities}"
    )
    assert recording.entities.get("script.night_lights") == "control", (
        f"script run was not recorded; saw {recording.entities}"
    )


async def test_a_templates_value_never_reaches_a_denied_reader(
    proxy_env: dict[str, Any],
) -> None:
    """End to end: the decoy entity_ids buys nothing, and no value comes back.

    The subscription is permitted -- the request cannot be judged, but every
    result it streams reports what it read, and that can be. The rendered value
    of a denied lock must never arrive.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("lock.front", "unlocked")

    user, token = proxy_env["read_only_user"], proxy_env["read_only_token"]
    role = await store.async_create_role(
        {
            "name": "No locks",
            "allow": {"entities": {"all": {"read": True}}},
            "deny": {"entities": {"domains": {"lock": True}}},
        }
    )
    await store.async_set_binding(user.id, [role["id"]])

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json(
            {
                "id": 1,
                "type": "render_template",
                "template": "{{ states('lock.front') }}",
                "entity_ids": ["sun.sun"],
            }
        )
        received: list[str] = []
        for _ in range(3):
            try:
                received.append(await asyncio.wait_for(ws.receive_str(), timeout=2))
            except TimeoutError:
                break
        await ws.close()

    assert "unlocked" not in " ".join(received)


async def test_a_template_reading_nothing_still_renders(
    proxy_env: dict[str, Any],
) -> None:
    """The dashboard heading is a template that reads no entity at all.

    Refusing every template showed restricted users raw Jinja on their home
    screen, which is what this exists to avoid.
    """
    store = proxy_env["store"]
    await _bind(store, proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json(
            {"id": 1, "type": "render_template", "template": "Welcome home"}
        )
        rendered = None
        for _ in range(3):
            try:
                message = await asyncio.wait_for(ws.receive_json(), timeout=3)
            except TimeoutError:
                break
            if message.get("type") == "event":
                rendered = message["event"].get("result")
                break
        await ws.close()

    assert rendered == "Welcome home"


async def test_denial_reaches_the_deny_log(proxy_env: dict[str, Any]) -> None:
    """An operator has to be able to see why the UI broke."""
    store = proxy_env["store"]
    await _bind(store, proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json({"id": 1, "type": "execute_script", "sequence": []})
        await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

    recent = proxy_env["denylog"].async_recent()
    assert recent[0]["name"] == "execute_script"
    assert recent[0]["reason"] == "tier"


async def test_admin_passes_through_unfiltered(proxy_env: dict[str, Any]) -> None:
    """The fast path must not filter, so administrators pay nothing."""
    hass = proxy_env["hass"]
    hass.states.async_set("lock.front", "locked")

    token = proxy_env["admin_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json({"id": 1, "type": "get_states"})
        message = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

    entity_ids = {state["entity_id"] for state in message["result"]}
    assert "lock.front" in entity_ids


async def test_rest_states_are_filtered(proxy_env: dict[str, Any]) -> None:
    """The REST surface is covered too, not just the websocket."""
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("lock.front", "locked")

    user, token = proxy_env["read_only_user"], proxy_env["read_only_token"]
    role = await store.async_create_role(
        {
            "name": "No locks",
            "allow": {"entities": {"all": {"read": True}}},
            "deny": {"entities": {"domains": {"lock": True}}},
        }
    )
    await store.async_set_binding(user.id, [role["id"]])

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{proxy_env['base']}/api/states",
            headers={"Authorization": f"Bearer {token}"},
        ) as response,
    ):
        payload = await response.json()

    entity_ids = {state["entity_id"] for state in payload}
    assert "light.kitchen" in entity_ids
    assert "lock.front" not in entity_ids


async def test_rest_control_is_denied_for_read_only(
    proxy_env: dict[str, Any],
) -> None:
    """POST is a mutation regardless of what the path is called."""
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "off")
    await _bind(store, proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with (
        aiohttp.ClientSession() as session,
        session.post(
            f"{proxy_env['base']}/api/services/light/turn_on",
            headers={"Authorization": f"Bearer {token}"},
            json={"entity_id": "light.kitchen"},
        ) as response,
    ):
        assert response.status == 401


async def test_peek_json_lets_cancellation_propagate(
    proxy_env: dict[str, Any],
) -> None:
    """A cancelled body read must not be judged as an empty payload.

    The proxy runs with ``handler_cancellation=True``, so if the client
    disconnects while the body is being read the handler task is cancelled.
    Swallowing that and returning ``{}`` would make the gate judge a half-read
    body as naming nothing, and -- worse -- bury a cancellation the event loop
    is entitled to see. Nothing reaches Home Assistant either way, but the
    cancellation must travel, not be turned into an empty-payload decision.
    """
    proxy = proxy_env["proxy"]

    async def _cancelled_read() -> bytes:
        raise asyncio.CancelledError

    request = SimpleNamespace(method="POST", read=_cancelled_read)

    with pytest.raises(asyncio.CancelledError):
        await proxy._peek_json(request)  # type: ignore[arg-type]


async def test_a_body_in_another_charset_cannot_hide_its_target(
    proxy_env: dict[str, Any],
) -> None:
    """A UTF-16 body named a denied lock that the gate could not read.

    The gate parsed the raw bytes as UTF-8, failed, and judged the call as
    naming nothing, so it came down to whether the role controls the lock
    domain at all. Home Assistant's services view decodes with the declared
    charset, read `lock.front`, and unlocked it.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("lock.front", "locked")
    hass.states.async_set("lock.shed", "locked")
    calls: list[ServiceCall] = []

    async def _unlock(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("lock", "unlock", _unlock)
    role = await store.async_create_role(
        {
            "name": "Every door but the front",
            "allow": {"entities": {"all": {"read": True, "control": True}}},
            "deny": {"entities": {"entity_ids": {"lock.front": True}}},
        }
    )
    await store.async_set_binding(proxy_env["read_only_user"].id, [role["id"]])
    auth = {"Authorization": f"Bearer {proxy_env['read_only_token']}"}
    url = f"{proxy_env['base']}/api/services/lock/unlock"
    front = '{"entity_id": "lock.front"}'

    async with aiohttp.ClientSession() as session:
        for charset in ("utf-16", "utf-16-le", "utf-32", "utf-7", "latin-1"):
            async with session.post(
                url,
                headers={
                    **auth,
                    "Content-Type": f"application/json; charset={charset}",
                },
                data=front.encode(charset),
            ) as response:
                assert response.status == 401, charset

        # The ordinary spellings still reach Home Assistant for a lock the
        # role does control, with or without the charset stated.
        for content_type in ("application/json", "application/json; charset=UTF-8"):
            async with session.post(
                url,
                headers={**auth, "Content-Type": content_type},
                data=b'{"entity_id": "lock.shed"}',
            ) as response:
                assert response.status == 200, content_type

    assert [call.data["entity_id"] for call in calls] == ["lock.shed", "lock.shed"]
    assert any(
        "charset" in denial["detail"] for denial in proxy_env["denylog"].async_recent()
    )


async def test_coalesced_batches_are_handled(proxy_env: dict[str, Any]) -> None:
    """Once negotiated, both directions may carry JSON arrays."""
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "on")
    await _bind(store, proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json(
            {
                "id": 1,
                "type": "supported_features",
                "features": {"coalesce_messages": 1},
            }
        )
        await asyncio.wait_for(ws.receive_json(), timeout=5)

        # A batch containing one permitted and one refused command.
        await ws.send_str(
            json.dumps(
                [
                    {"id": 2, "type": "get_states"},
                    {"id": 3, "type": "execute_script", "sequence": []},
                ]
            )
        )

        seen: dict[int, Any] = {}
        while len(seen) < 2:
            raw = await asyncio.wait_for(ws.receive_str(), timeout=5)
            parsed = json.loads(raw)
            for message in parsed if isinstance(parsed, list) else [parsed]:
                if isinstance(message, dict) and "id" in message:
                    seen.setdefault(message["id"], message)
        await ws.close()

    assert seen[2]["success"] is True
    assert seen[3]["success"] is False


async def test_signed_paths_survive_the_proxy(proxy_env: dict[str, Any]) -> None:
    """Signed URLs are an HMAC over the exact path and ordered query parameters.

    Any prefix, reordering or added parameter breaks every camera snapshot and
    download link, and the signing secret cannot be re-created outside Home
    Assistant. This asserts the proxy forwards both untouched.
    """
    token = proxy_env["admin_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json(
            {
                "id": 1,
                "type": "auth/sign_path",
                "path": "/api/states",
                "expires": 30,
            }
        )
        message = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

    assert message["success"] is True, message
    signed = message["result"]["path"]
    assert "authSig=" in signed

    async with (
        aiohttp.ClientSession() as session,
        session.get(f"{proxy_env['base']}{signed}") as response,
    ):
        assert response.status == 200


async def test_query_string_is_forwarded_verbatim(proxy_env: dict[str, Any]) -> None:
    """Parameter order is part of the signature, so it must not be normalised."""
    seen = proxy_env["query_strings"]

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{proxy_env['base']}/rbac_probe?z=1&a=2&m=3",
            headers={"Authorization": f"Bearer {proxy_env['admin_token']}"},
        ) as response,
    ):
        assert response.status == 200

    assert seen == ["z=1&a=2&m=3"]


async def test_reusing_a_message_id_cannot_relabel_a_filter(
    proxy_env: dict[str, Any],
) -> None:
    """A repeated id in one coalesced frame must not swap which filter applies.

    Home Assistant requires ids to increase strictly and rejects a repeat, so a
    second use is always an attack. The proxy recorded it anyway, which meant
    `[{"id":5,"get_states"},{"id":5,"get_config"}]` correlated the get_states
    result to get_config's pass-through filter and forwarded every entity.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("lock.secret", "unlocked")

    user, token = proxy_env["read_only_user"], proxy_env["read_only_token"]
    role = await store.async_create_role(
        {
            "name": "No locks",
            "allow": {"entities": {"all": {"read": True}}},
            "deny": {"entities": {"domains": {"lock": True}}},
        }
    )
    await store.async_set_binding(user.id, [role["id"]])

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_str(
            json.dumps(
                [
                    {"id": 5, "type": "get_states"},
                    {"id": 5, "type": "get_config"},
                ]
            )
        )
        received: list[str] = []
        for _ in range(2):
            try:
                received.append(await asyncio.wait_for(ws.receive_str(), timeout=2))
            except TimeoutError:
                break
        await ws.close()

    assert "lock.secret" not in " ".join(received)


async def test_a_subscription_keeps_streaming_after_its_result(
    proxy_env: dict[str, Any],
) -> None:
    """Correlation must survive the result frame, or events are dropped.

    Only commands literally named `subscribe_*` used to keep their correlation,
    so history/stream, logbook/event_stream and weather/subscribe_forecast lost
    every event after the first reply.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("light.kitchen", "off")
    await _bind(store, proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], token)
        await ws.send_json(
            {"id": 1, "type": "subscribe_entities", "entity_ids": ["light.kitchen"]}
        )
        result = await asyncio.wait_for(ws.receive_json(), timeout=5)
        assert result["success"] is True

        # Initial state, then a change: both must arrive.
        first = await asyncio.wait_for(ws.receive_json(), timeout=5)
        assert "a" in first["event"]

        hass.states.async_set("light.kitchen", "on")
        second = await asyncio.wait_for(ws.receive_json(), timeout=5)
        await ws.close()

    assert "c" in second["event"]
    assert "light.kitchen" in second["event"]["c"]


async def _seed_ingress(proxy_env: dict[str, Any], token: str, slug: str) -> Any:
    """Give the proxy an ingress token map without a Supervisor to read one from."""
    guard = proxy_env["proxy"]._ingress
    guard._slugs = {token: slug}
    guard._loaded_at = float("inf")
    return guard


async def test_ingress_refuses_unknown_session(proxy_env: dict[str, Any]) -> None:
    """An ingress session the proxy never issued belongs to nobody.

    Home Assistant serves ingress with `requires_auth = False`, so there is no
    bearer token to fall back on. Anyone who learns an add-on's ingress path --
    a value stable for the life of the installation -- would otherwise reach it.
    """
    await _bind(proxy_env["store"], proxy_env["read_only_user"], ROLE_READ_ONLY)
    await _seed_ingress(proxy_env, "tok", "core_ssh")

    async with (
        aiohttp.ClientSession(cookies={"ingress_session": "forged"}) as session,
        session.get(
            f"{proxy_env['base']}/api/hassio_ingress/tok/", allow_redirects=False
        ) as response,
    ):
        assert response.status == 401


async def test_ingress_refuses_denied_addon(proxy_env: dict[str, Any]) -> None:
    """A session of a user whose role denies the add-on does not open it."""
    store = proxy_env["store"]
    user = proxy_env["read_only_user"]
    await store.async_create_role(
        {
            "id": "no_ssh",
            "name": "No SSH",
            "allow": {"entities": {"all": {"read": True}}},
            "tiers": {"max": "admin", "allow": ["*"], "deny": []},
            "apps": {"deny": ["core_ssh"]},
        }
    )
    await _bind(store, user, "no_ssh")
    guard = await _seed_ingress(proxy_env, "tok", "core_ssh")
    guard.remember_session("mine", user.id)

    async with (
        aiohttp.ClientSession(cookies={"ingress_session": "mine"}) as session,
        session.get(
            f"{proxy_env['base']}/api/hassio_ingress/tok/", allow_redirects=False
        ) as response,
    ):
        assert response.status == 401


async def test_ingress_allows_permitted_addon(proxy_env: dict[str, Any]) -> None:
    """Denying one add-on must not take the rest of ingress down with it."""
    store = proxy_env["store"]
    user = proxy_env["read_only_user"]
    await store.async_create_role(
        {
            "id": "no_ssh_only",
            "name": "No SSH only",
            "allow": {"entities": {"all": {"read": True}}},
            "tiers": {"max": "admin", "allow": ["*"], "deny": []},
            "apps": {"deny": ["core_ssh"]},
        }
    )
    await _bind(store, user, "no_ssh_only")
    guard = await _seed_ingress(proxy_env, "tok", "core_configurator")
    guard.remember_session("mine", user.id)

    async with (
        aiohttp.ClientSession(cookies={"ingress_session": "mine"}) as session,
        session.get(
            f"{proxy_env['base']}/api/hassio_ingress/tok/", allow_redirects=False
        ) as response,
    ):
        # Upstream has no Supervisor, so 404 is the expected answer. What
        # matters is that the gate did not refuse it.
        assert response.status != 401


async def test_ingress_websocket_is_gated_too(proxy_env: dict[str, Any]) -> None:
    """Add-ons speak websocket over their own ingress path.

    The gate ran only on the HTTP side while `_handle` dispatched upgrades
    first, so a denied add-on's terminal was reachable over `ws://` even though
    the same path was refused over `http://`.
    """
    await _bind(proxy_env["store"], proxy_env["read_only_user"], ROLE_READ_ONLY)
    await _seed_ingress(proxy_env, "tok", "core_ssh")

    async with aiohttp.ClientSession(cookies={"ingress_session": "forged"}) as session:
        with pytest.raises(aiohttp.WSServerHandshakeError) as err:
            await session.ws_connect(f"{proxy_env['base']}/api/hassio_ingress/tok/ws")
    assert err.value.status == 401


async def test_full_access_connection_still_records_ingress_sessions(
    proxy_env: dict[str, Any],
) -> None:
    """An unrecorded session is refused, so skipping this locked the owner out.

    The outbound pump short-circuited on full access before reaching the point
    where a minted session is tied to its user, so an administrator could not
    open any add-on's own page -- the gate denied a session it had never seen.
    """
    guard = proxy_env["proxy"]._ingress
    session = _WsSession.__new__(_WsSession)
    session._pending = OrderedDict()
    session._streaming = {}
    session._endpoints = OrderedDict({7: SESSION_ENDPOINT})
    session._highest_id = 7
    session._permissions = Permissions(pass_through=True)
    # The session re-resolves its permissions per frame so a role's schedule
    # can end mid-connection; this stands in for the evaluator that does it.
    session._evaluator = SimpleNamespace(
        async_permissions=lambda _user: Permissions(pass_through=True)
    )
    session._ingress = guard
    session._client = _RecordingClient()
    session._user = proxy_env["read_only_user"]

    await session._on_server_text(
        json.dumps(
            {
                "id": 7,
                "type": "result",
                "success": True,
                "result": {"session": "minted"},
            }
        )
    )

    assert guard.user_id_for("minted") == proxy_env["read_only_user"].id


async def test_dedicated_ingress_commands_record_and_renew_sessions(
    proxy_env: dict[str, Any],
) -> None:
    """Since Home Assistant 2026.11 the frontend opens ingress without an endpoint.

    It mints the session with `supervisor/ingress/session` and keeps it alive
    with `supervisor/ingress/validate_session`. Neither names `/ingress/session`,
    so the session went unrecorded and every add-on's own page was refused,
    the owner's included.
    """
    guard = proxy_env["proxy"]._ingress
    session = _WsSession.__new__(_WsSession)
    session._pending = OrderedDict()
    session._streaming = {}
    session._endpoints = OrderedDict()
    session._highest_id = 0
    session._permissions = Permissions(pass_through=True)
    session._evaluator = SimpleNamespace(
        async_permissions=lambda _user: Permissions(pass_through=True)
    )
    session._decider = SimpleNamespace(is_recording=lambda _permissions: False)
    session._ingress = guard
    session._client = _RecordingClient()
    session._user = proxy_env["read_only_user"]

    assert await session._intercept(
        {"id": 7, "type": "supervisor/ingress/session", "slug": "core_ssh"}
    )
    await session._on_server_text(
        json.dumps(
            {
                "id": 7,
                "type": "result",
                "success": True,
                "result": {"session": "minted"},
            }
        )
    )
    assert guard.user_id_for("minted") == proxy_env["read_only_user"].id

    guard._sessions["minted"] = (proxy_env["read_only_user"].id, 0.0)
    assert await session._intercept(
        {"id": 8, "type": "supervisor/ingress/validate_session", "session": "minted"}
    )
    assert guard._sessions["minted"][1] > 0.0


async def test_a_signed_path_is_filtered_for_its_owner(
    proxy_env: dict[str, Any],
) -> None:
    """A signed path carries no Authorization header, so it looked anonymous.

    An anonymous request is forwarded ungoverned and unfiltered, which handed
    whoever held the URL the full response -- the opposite of what signing it
    for a restricted user is supposed to mean.
    """
    hass = proxy_env["hass"]
    hass.states.async_set("lock.front", "locked")
    hass.states.async_set("light.kitchen", "on")

    store = proxy_env["store"]
    user = proxy_env["read_only_user"]
    await store.async_create_role(
        {
            "id": "no_locks",
            "name": "No locks",
            "allow": {"entities": {"domains": {"light": {"read": True}}}},
            "tiers": {"max": TIER_ADMIN, "allow": ["*"], "deny": []},
        }
    )
    await _bind(store, user, "no_locks")

    signed = async_sign_path(
        hass,
        "/api/states",
        timedelta(minutes=5),
        refresh_token_id=list(user.refresh_tokens)[0],
    )

    async with (
        aiohttp.ClientSession() as session,
        session.get(proxy_env["base"] + signed) as response,
    ):
        assert response.status == HTTPStatus.OK
        body = await response.text()

    assert "light.kitchen" in body
    assert "lock.front" not in body


async def test_a_webhook_reaches_home_assistant(proxy_env: dict[str, Any]) -> None:
    """The companion app talks over `/api/webhook/{id}` and carries no user.

    These were refused, on the grounds that a request naming no user cannot be
    judged. That took every mobile_app registration offline as soon as the
    proxy was the only way in, and protected nobody: the id is the credential
    Home Assistant itself checks, and the body may be encrypted end to end, so
    there is nothing here to read even when the owner is known.
    """
    async with (
        aiohttp.ClientSession() as session,
        session.post(f"{proxy_env['base']}/api/webhook/abc123") as response,
    ):
        assert response.status == HTTPStatus.OK
        assert await response.text() == "webhook reached"


async def test_the_login_flow_still_reaches_home_assistant(
    proxy_env: dict[str, Any],
) -> None:
    """The other anonymous traffic that has to pass, or nobody can sign in."""
    async with (
        aiohttp.ClientSession() as session,
        session.post(
            f"{proxy_env['base']}/auth/login_flow",
            json={
                "client_id": proxy_env["base"] + "/",
                "handler": ["homeassistant", None],
                "redirect_uri": proxy_env["base"] + "/",
            },
        ) as response,
    ):
        assert response.status != HTTPStatus.UNAUTHORIZED


async def test_the_proxy_does_not_relay_through_home_assistants_shared_session(
    proxy_env: dict[str, Any],
) -> None:
    """A relayed websocket holds its upstream connection for the whole session.

    Drawing those from Home Assistant's shared pool let a burst of clients
    exhaust it, and a forwarded request with no timeout then waited on a free
    connection forever, so the proxy stopped answering while still bound. The
    proxy keeps its own connector instead.
    """
    proxy = proxy_env["proxy"]
    shared = async_get_clientsession(proxy_env["hass"])

    assert proxy._websession is not None
    assert proxy._websession is not shared
    assert proxy._websession._connector.limit == 0


async def test_stopping_the_proxy_closes_its_session(
    proxy_env: dict[str, Any],
) -> None:
    """The session is the proxy's own, so nothing else will close it.

    Closed by the drain rather than by `async_stop` itself, because a request
    still being drained is still using it.
    """
    proxy = proxy_env["proxy"]
    session = proxy._websession
    assert session is not None

    await proxy.async_stop()
    await proxy_env["hass"].async_block_till_done(wait_background_tasks=True)

    assert session.closed
    assert proxy._websession is None


async def test_a_denial_never_reaches_a_restricted_subscriber(
    proxy_env: dict[str, Any], hass_admin_user: MockUser
) -> None:
    """GHSA-h97w-7gj8-g423: the deny log was being broadcast to everyone.

    Every refusal is fired onto Home Assistant's own bus as `rbac_denied`,
    carrying `detail` -- which names commands, tiers and entity ids, and which
    `decide.py` documents as a diagnostic that must never reach the person
    refused -- along with the id and name of whoever was refused. Neither the
    state-changed filter nor the generic walk touched it: `resources` is not a
    key either of them recognises, and `detail` is free text.

    The subscriber here is a Home Assistant administrator scoped down by a
    role, which is the case this whole integration exists for -- and the case
    that can reach `subscribe_events` with no filter, since Home Assistant
    refuses that to a genuinely non-admin account. Their role denies every
    lock, and the denial they must not see is about one.
    """
    hass, store = proxy_env["hass"], proxy_env["store"]
    hass.states.async_set("lock.front", "locked")
    hass.states.async_set("light.kitchen", "on")

    role = await store.async_create_role(
        {
            "name": "Scoped down",
            "allow": {"entities": {"all": {"read": True}}},
            "deny": {"entities": {"domains": {"lock": True}}},
            # The tier gate refuses an unfiltered subscription by default. This
            # role is handed it on purpose, so what is under test is what the
            # response filter does once it is let through.
            "tiers": {"max": "user", "allow": ["subscribe_events"], "deny": []},
        }
    )
    await store.async_set_binding(hass_admin_user.id, [role["id"]])

    async with aiohttp.ClientSession() as session:
        ws = await _ws_login(session, proxy_env["ws"], proxy_env["admin_token"])
        await ws.send_json({"id": 1, "type": "subscribe_events"})
        first = await asyncio.wait_for(ws.receive_json(), timeout=5)
        assert first["success"], first

        proxy_env["denylog"].async_record(
            Denial(
                user_id="someone-else",
                user_name="Bystander",
                kind="ws",
                name="call_service",
                reason="resource",
                resources=["lock.front"],
                detail="no control access to lock.front",
            )
        )
        # Something they may see, fired afterwards: it proves the subscription
        # is live, so an empty result cannot pass this test by accident.
        hass.states.async_set("light.kitchen", "off")
        await hass.async_block_till_done()

        seen = []
        with contextlib.suppress(TimeoutError):
            while len(seen) < 8:
                seen.append(await asyncio.wait_for(ws.receive_json(), timeout=2))
        await ws.close()

    raw = json.dumps(seen)
    assert "rbac_denied" not in raw, f"the denial reached a restricted user: {raw}"
    assert "Bystander" not in raw, "and named who was refused"
    assert "no control access" not in raw, "and what they were refused"
    assert any(
        frame.get("event", {}).get("event_type") == "state_changed" for frame in seen
    ), "precondition: the subscription really was streaming"


async def test_a_protocol_relative_path_cannot_redirect_the_upstream(
    proxy_env: dict[str, Any],
) -> None:
    """The proxy must only ever fetch from the host it was configured with.

    `join` resolves its argument the way a browser resolves a link, so a
    request path beginning with two slashes is a protocol-relative URL naming
    a host: `//example.com/x` replaced the upstream outright. The proxy then
    fetched `http://example.com/x` from the Home Assistant machine and relayed
    the answer -- reaching anything that machine can reach, the rest of the
    home network and a cloud instance's metadata endpoint included.

    It happens in `_upstream_url`, before any user is resolved, so it needs no
    login at all. Driven through a real socket rather than a mocked request,
    because aiohttp's test helper parses `//example.com/x` into a host and a
    path of `/x` and so cannot reproduce what the server actually receives.
    """
    proxy = proxy_env["proxy"]
    upstream = proxy._base.host
    seen: list[str] = []
    original = proxy._upstream_url

    def _record(request: Any) -> Any:
        url = original(request)
        seen.append(str(url))
        return url

    proxy._upstream_url = _record
    base = proxy_env["base"].rsplit(":", 1)[0].removeprefix("http://")
    port = int(proxy_env["base"].rsplit(":", 1)[1])

    for target in ("//example.com/x", "///example.com/x", "//example.com:80/y?a=b"):
        reader, writer = await asyncio.open_connection(base, port)
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: h\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        with contextlib.suppress(TimeoutError, OSError):
            await asyncio.wait_for(reader.read(64), timeout=3)
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()

    proxy._upstream_url = original
    assert seen, "precondition: the requests reached the proxy"
    for url in seen:
        assert URL(url).host == upstream, f"upstream was redirected to {url}"


@pytest.mark.parametrize(
    ("content_type", "carries"),
    [
        # The exemption set: shapes with no representation for entity state.
        # There is nowhere in any of these formats to put an entity id and a
        # value, so an unfilterable body in one of them discloses nothing.
        ("image/png", False),
        ("image/svg+xml", False),
        ("video/mp4", False),
        ("audio/mpeg", False),
        ("font/woff2", False),
        ("multipart/x-mixed-replace", False),
        ("multipart/x-mixed-replace; boundary=frame", False),
        ("application/octet-stream", False),
        ("application/wasm", False),
        ("text/css", False),
        ("text/javascript", False),
        ("application/javascript", False),
        # The two earned by requirement 3.3, and the ones the earlier allowlist
        # missed: the PWA manifest and the frontend shell. The companion app
        # fetches both on every connect and cannot start without them.
        ("application/manifest+json", False),
        ("text/html", False),
        ("text/html; charset=utf-8", False),
        # Outside the set. `application/json` reaches this branch only when it
        # was too large or too malformed to parse -- `_filter_http_body` returns
        # `filterable=True` for anything it can read, so a parseable JSON body
        # never gets here at all.
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        # The third one the earlier allowlist missed, and the one that must not
        # be exempted by type: a rendered template is entity state in plain
        # text. The plain-text paths requirement 3.3 protects are covered by
        # provenance and by the upstream-error rule instead, both at the call
        # site.
        ("text/plain", True),
        ("text/plain; charset=utf-8", True),
        # A spread of shapes nobody enumerated, each of which could carry state.
        # Defaulting to refusal is what makes these safe without naming them.
        ("application/xml", True),
        ("text/xml", True),
        ("text/csv", True),
        ("text/event-stream", True),
        ("application/x-yaml", True),
        ("application/graphql-response+json", True),
        ("application/vnd.api+json", True),
        ("", True),
        ("application/JSON", True),
    ],
)
def test_only_shapes_without_a_state_slot_are_exempt(
    content_type: str, carries: bool
) -> None:
    """Refusal is the default; a shape earns its exemption or is refused.

    The rule this replaces asked whether the type was exactly
    `application/json`, which emptied the guard rather than tightening it:
    parseable JSON never reaches this branch, so answering "no" for everything
    else forwarded every non-JSON carrier of entity state unfiltered. The rule
    before that tried to enumerate the harmless types and missed three, which is
    why the exemptions here are a closed set and the default is refusal.
    """
    assert _carries_entity_data(content_type) is carries


@pytest.mark.parametrize(
    ("path", "status", "content_type", "marker"),
    [
        # Requirement 3.3, and the shapes measured on the live instance.
        (
            "/manifest.json",
            HTTPStatus.OK,
            "application/manifest+json",
            "Home Assistant",
        ),
        ("/", HTTPStatus.OK, "text/html", "Home Assistant"),
        # Home Assistant's own 404, which is what `/api/onboarding` answers once
        # onboarding is done. It must arrive as the 404 it is: the companion app
        # reads anything else as an auth failure and loops on token refresh.
        ("/api/onboarding", HTTPStatus.NOT_FOUND, "text/plain", "404"),
        # Requirement 3.5, provenance: `text/plain` off disk, which no
        # content-type exemption covers.
        ("/rbac_static/note.txt", HTTPStatus.OK, "text/plain", "a note on disk"),
    ],
)
async def test_unfilterable_but_harmless_reaches_a_restricted_user(
    proxy_env: dict[str, Any],
    path: str,
    status: HTTPStatus,
    content_type: str,
    marker: str,
) -> None:
    """A restricted user gets these back, with their own status and type.

    Each is unfilterable and named no resources, so each reaches the refusal
    branch: the decision for a plain GET that names nothing is
    `allowed=True, resources=[], filter_response=True`. What lets them through
    is an earned exemption -- shape, provenance, or Home Assistant's own error
    framing -- not a 403.
    """
    await _bind(proxy_env["store"], proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{proxy_env['base']}{path}",
            headers={"Authorization": f"Bearer {token}"},
        ) as response,
    ):
        body = await response.text()
        assert response.status == status, body
        assert response.headers["Content-Type"].startswith(content_type)
        assert marker in body


async def test_unfilterable_entity_state_is_refused(
    proxy_env: dict[str, Any],
) -> None:
    """The fail-open is closed: a non-exempt unfilterable body is refused.

    `/rbac_rendered` is a rendered template -- entity state in a 200
    `text/plain` body, served by a view rather than off disk. The request names
    no resources, so the resource gate checked nothing, and the response cannot
    be parsed, so the filter checked nothing either. Under the rule this
    replaces it was forwarded, handing a restricted user state her role denies.
    """
    await _bind(proxy_env["store"], proxy_env["read_only_user"], ROLE_READ_ONLY)
    token = proxy_env["read_only_token"]

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{proxy_env['base']}/rbac_rendered",
            headers={"Authorization": f"Bearer {token}"},
        ) as response,
    ):
        body = await response.text()
        assert response.status == HTTPStatus.FORBIDDEN, body
        assert "light.bedroomlight" not in body


async def test_a_small_response_keeps_its_content_length(
    proxy_env: dict[str, Any],
) -> None:
    """Small replies are buffered so their original framing survives.

    Streaming drops the Content-Length and aiohttp delimits the body with
    chunked transfer-encoding instead. iOS's URLSession reuses one connection
    hard and mis-frames a chunked reply on a reused connection often enough
    that one of the ~20 token refreshes the companion app fires on login is
    lost, which hangs the app after the password is entered.
    """
    await _bind(proxy_env["store"], proxy_env["read_only_user"], ROLE_READ_ONLY)

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{proxy_env['base']}/rbac_small",
            headers={"Authorization": f"Bearer {proxy_env['read_only_token']}"},
        ) as response,
    ):
        body = await response.read()

    assert response.status == HTTPStatus.OK
    assert len(body) == 1024
    assert response.headers.get("Content-Length") == "1024"


async def test_a_large_response_streams_instead_of_being_buffered(
    proxy_env: dict[str, Any],
) -> None:
    """Preserving framing must not mean holding a whole download in memory.

    Every backup and media file Home Assistant serves with a Content-Length
    comes through this path, for admins as much as for anyone else, so
    buffering on the strength of a Content-Length alone turns a multi-gigabyte
    download into a multi-gigabyte allocation on hardware that does not have
    it. The framing this protects belongs to small replies sent back to back;
    a large body is one long transfer where chunked costs nothing.
    """
    await _bind(proxy_env["store"], proxy_env["read_only_user"], ROLE_READ_ONLY)

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{proxy_env['base']}/rbac_big",
            headers={"Authorization": f"Bearer {proxy_env['read_only_token']}"},
        ) as response,
    ):
        body = await response.read()

    assert response.status == HTTPStatus.OK
    # It arrives whole either way; what is being pinned is how.
    assert len(body) == MAX_BUFFERED_RESPONSE_SIZE + 1
    assert response.headers.get("Content-Length") is None
    assert response.headers.get("Transfer-Encoding") == "chunked"


def _read_nothing_session(hass: Any) -> _WsSession:
    """Return a relayed session whose role may read no entity at all."""
    nothing = Permissions(roles=[])
    session = _WsSession.__new__(_WsSession)
    session._hass = hass
    session._pending = OrderedDict({1: "subscribe_entities"})
    session._streaming = {}
    session._endpoints = OrderedDict()
    session._highest_id = 1
    session._permissions = nothing
    session._evaluator = SimpleNamespace(async_permissions=lambda _user: nothing)
    session._ingress = None
    session._client = _RecordingClient()
    session._user = None
    return session


async def test_the_opening_snapshot_reaches_a_role_that_may_read_nothing(
    hass: HomeAssistant,
) -> None:
    """A role that can read nothing must still be told that states have loaded.

    `subscribe_entities` opens with one frame carrying every entity's initial
    state, and the frontend sits on a spinner until it arrives. A role that may
    read nothing -- which a history-only grant makes a sensible configuration --
    filters that frame down to nothing, and an event filtered to nothing is not
    forwarded, so the session never finished loading. Reproduced against a live
    instance: the result came back and then no event frame at all.
    """
    hass.states.async_set("lock.front", "locked")
    session = _read_nothing_session(hass)

    opening = session._filter_outbound(
        {"id": 1, "type": "event", "event": {"a": {"lock.front": {"s": "locked"}}}}
    )

    assert opening is not None, "the frame the frontend waits on must be sent"
    assert opening["event"] == {"a": {}}, "empty, and the shape Home Assistant sends"


async def test_later_empty_diffs_do_not_become_an_activity_clock(
    hass: HomeAssistant,
) -> None:
    """Only the opening frame is substituted; an emptied diff is still dropped.

    Answering every diff that filters to nothing with a bare frame hands the
    role a clock: one frame per state change anywhere in the house, denied
    entities included, arriving the moment it happens. Measured on a test
    instance before this was narrowed, five deliberate toggles of a light the
    role could not read produced five frames -- a real-time activity oracle for
    entities the role is not supposed to know exist.
    """
    hass.states.async_set("lock.front", "locked")
    session = _read_nothing_session(hass)

    session._filter_outbound(
        {"id": 1, "type": "event", "event": {"a": {"lock.front": {"s": "locked"}}}}
    )
    later = session._filter_outbound(
        {"id": 1, "type": "event", "event": {"c": {"lock.front": {"+": {"s": "open"}}}}}
    )

    assert later is None, "nothing survived the filter, so nothing is sent"


async def test_only_subscribe_entities_gets_an_opening_frame(
    hass: HomeAssistant,
) -> None:
    """Another subscription's first frame is not substituted.

    The frontend blocks on `subscribe_entities` and on nothing else, so a frame
    is invented for that one subscription only. Every other emptied frame is
    dropped, first or not.
    """
    hass.states.async_set("lock.front", "locked")
    session = _read_nothing_session(hass)
    session._pending = OrderedDict({1: "subscribe_events"})

    first = session._filter_outbound(
        {
            "id": 1,
            "type": "event",
            "event": {
                "event_type": "state_changed",
                "data": {"entity_id": "lock.front"},
            },
        }
    )

    assert first is None


@pytest.mark.parametrize(
    ("path", "expected_type", "expected_body"),
    [
        ("/rbac_probe", "text/plain; charset=utf-8", b"ok"),
        (
            "/rbac_camera",
            'multipart/x-mixed-replace; boundary="frame"',
            b"--frame--\r\n",
        ),
    ],
)
async def test_preserves_upstream_content_type_parameters(
    proxy_env: dict[str, Any], path: str, expected_type: str, expected_body: bytes
) -> None:
    """Preserve charset on buffered replies and multipart boundaries on streams."""
    async with (
        aiohttp.ClientSession() as session,
        session.get(f"{proxy_env['base']}{path}") as response,
    ):
        assert response.status == HTTPStatus.OK
        assert response.headers.getall("Content-Type") == [expected_type]
        assert await response.read() == expected_body
