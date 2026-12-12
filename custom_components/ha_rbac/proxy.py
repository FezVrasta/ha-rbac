"""The filtering reverse proxy.

Modelled on `homeassistant/components/hassio/ingress.py`, which is the working
reverse proxy already in the tree.

Two constraints shape everything here. The proxy must be mounted at `/` and must
not touch paths or query strings, because signed URLs (`authSig`) are an HMAC
over the exact path and the ordered list of non-safe query parameters, and the
signing secret lives in `hass.data` where it cannot be re-created. And the
proxy must never send a command upstream on a client's websocket, because
message ids have to increase strictly per connection -- being in-process, it
reads the registries directly instead.
"""

import asyncio
import base64
import json
import logging
from collections import OrderedDict
from collections.abc import Callable
from http import HTTPStatus
from ipaddress import ip_address, ip_network
from typing import Any

import aiohttp
from aiohttp import (
    ClientSession,
    ClientTimeout,
    ClientWebSocketResponse,
    TCPConnector,
    hdrs,
    web,
)
from aiohttp.helpers import must_be_empty_body
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.async_ import create_eager_task
from homeassistant.util.json import json_loads
from multidict import CIMultiDict
from yarl import URL

from .decide import (
    KIND_HTTP,
    KIND_WS,
    REASON_APP,
    REASON_UNBOUNDED,
    Decider,
    Decision,
)
from .denylog import Denial, DenyLog
from .filters import (
    REGISTRY,
    FilterContext,
    filter_rest_history,
    filter_rest_logbook,
    filter_rest_lovelace,
    opening_frame,
    strip_denied_addons,
)
from .http_config import LOOPBACK
from .ingress import (
    SESSION_COMMAND,
    SESSION_COOKIE,
    SESSION_ENDPOINT,
    VALIDATE_COMMAND,
    VALIDATE_ENDPOINT,
    IngressGuard,
    IngressUnavailable,
    session_from,
    token_from,
)
from .policy import Evaluator

_LOGGER = logging.getLogger(__name__)

# How long to let in-flight requests land when the listener stops. Bounded
# because the request that stops it is usually one of them.
SHUTDOWN_DRAIN = 5

# Retries for binding the listening port, to ride out the brief window on a
# reload where the previous socket is still closing.
BIND_RETRIES = 6
BIND_RETRY_DELAY = 0.5

INIT_HEADERS_FILTER = {
    hdrs.CONTENT_LENGTH,
    hdrs.CONTENT_ENCODING,
    hdrs.TRANSFER_ENCODING,
    # Ask upstream for plain text so responses can be inspected.
    hdrs.ACCEPT_ENCODING,
    hdrs.SEC_WEBSOCKET_EXTENSIONS,
    hdrs.SEC_WEBSOCKET_PROTOCOL,
    hdrs.SEC_WEBSOCKET_VERSION,
    hdrs.SEC_WEBSOCKET_KEY,
    # Whatever the client claims about its own origin is discarded. Home
    # Assistant trusts these from a configured proxy, so relaying a
    # client-supplied value would let anyone spoof their source address past IP
    # banning and the trusted_networks auth provider. The proxy sets them itself
    # when it is trusted, and sends none at all when it is not.
    hdrs.X_FORWARDED_FOR,
    hdrs.X_FORWARDED_HOST,
    hdrs.X_FORWARDED_PROTO,
}
RESPONSE_HEADERS_FILTER = {
    hdrs.TRANSFER_ENCODING,
    hdrs.CONTENT_LENGTH,
    hdrs.CONTENT_TYPE,
    hdrs.CONTENT_ENCODING,
}

MAX_WEBSOCKET_MESSAGE_SIZE = 16 * 1024 * 1024
# Correlations outlive their result, so the map needs a ceiling.
MAX_PENDING_IDS = 8192
# Supervisor calls in flight on one connection: a handful, not a stream.
MAX_ENDPOINTS = 64
# Bodies above this are not filtered, and are refused rather than forwarded.
MAX_FILTERABLE_RESPONSE_SIZE = 16 * 1024 * 1024
# Bodies above this keep their original framing by being buffered and sent back
# with their Content-Length; larger ones stream, so that a backup or a media
# file is never held in memory whole.
MAX_BUFFERED_RESPONSE_SIZE = 4 * 1024 * 1024
DISABLED_TIMEOUT = ClientTimeout(total=None)

WS_PATH = "/api/websocket"

# Websocket message types from the auth handshake.
TYPE_AUTH = "auth"
TYPE_AUTH_REQUIRED = "auth_required"
TYPE_AUTH_OK = "auth_ok"
TYPE_RESULT = "result"
TYPE_EVENT = "event"

# REST paths whose response shape the command-keyed registry cannot reach: each
# carries a timestamp, so there is no static key to register, and each needs a
# filter the generic walk cannot stand in for. `/api/history/period` answers as a
# list of lists with the entity id on the first sample of each series alone, and
# `/api/logbook` names an entity under `context_entity_id` as well as
# `entity_id`. Matched by prefix, longest first, so a longer path cannot be
# shadowed by a shorter one it starts with.
REST_FILTERS: tuple[tuple[str, "Callable[[FilterContext, Any], Any]"], ...] = tuple(
    sorted(
        (
            ("/api/history/period", filter_rest_history),
            ("/api/logbook", filter_rest_logbook),
            ("/api/lovelace/dashboard/", filter_rest_lovelace),
        ),
        key=lambda row: len(row[0]),
        reverse=True,
    )
)

ERR_UNAUTHORIZED = "unauthorized"


# Home Assistant's signed-path parameter.
SIGN_QUERY_PARAM = "authSig"


def _unverified_issuer(signature: str) -> str | None:
    """Return the refresh-token id a signed path claims, without verifying it.

    Verification is Home Assistant's job and happens upstream; this only needs
    to know whose permissions to apply, and a forged claim resolves to a token
    whose signature check then fails there.
    """
    try:
        payload = signature.split(".")[1]
        padded = payload + "=" * (-len(payload) % 4)
        claims = json_loads(base64.urlsafe_b64decode(padded))
    except (ValueError, IndexError, TypeError):
        return None
    issuer = claims.get("iss") if isinstance(claims, dict) else None
    return issuer if isinstance(issuer, str) else None


# Content types with no representation for entity state. A body in one of these
# shapes cannot be a disguised state dump: there is nowhere in the format to put
# an entity id and a value. Families first, because every member of them is a
# byte stream a codec reads.
_NO_STATE_FAMILIES = ("image/", "video/", "audio/", "font/", "multipart/")
_NO_STATE_TYPES = frozenset(
    {
        # Opaque bytes and compiled code.
        "application/octet-stream",
        "application/wasm",
        # Stylesheets and scripts. Static assets the frontend loads by the
        # hundred; none is generated per user.
        "text/css",
        "text/javascript",
        "application/javascript",
        # A spec-defined document with fixed keys and no entity slot. Earned by
        # requirement 3.3: the companion app fetches `/manifest.json` on every
        # connect and cannot start without it.
        "application/manifest+json",
        # The frontend shell. Home Assistant renders state client-side, and the
        # index is its own `AbstractResource`, so `build_statics` skips it and
        # provenance cannot cover it. See the residual risk below.
        "text/html",
    }
)


def _carries_entity_data(content_type: str) -> bool:
    """Return True unless this shape provably cannot disclose entity state.

    The default is refusal. An unfilterable response for a request that named
    no resources is the one case where nothing has been checked at all -- not
    the request, because it named nothing, and not the response, because it
    could not be parsed -- so the only safe answer is to refuse unless the shape
    itself rules entity state out.

    Two earlier forms of this both failed, in opposite directions:

    - "Is this textual?", refusing everything textual outside a short allowlist.
      The allowlist named `text/css` and `application/javascript` but not
      `application/manifest+json`, `text/plain` or `text/html`, so a restricted
      user got a 403 for the PWA manifest, `/api/onboarding` and the frontend
      index. The companion app fetches those on every connect and hung on the
      loading screen after login.
    - "Is this exactly `application/json`?", which emptied the guard instead of
      tightening it. `_filter_http_body` already returns `filterable=True` for
      parseable `application/json`, so a JSON body never reaches the refusal
      branch; what reaches it is oversized or unparseable JSON plus every
      genuinely non-JSON body. Answering "no" for all of those forwarded them
      unfiltered -- a fail-open.

    So each exemption is earned rather than assumed, and this function is only
    half of it. The other half is provenance, at the call site: a body Home
    Assistant handed straight off disk cannot carry live entity state whatever
    its content type, which is what stays closed as Home Assistant adds new
    static content types. This function answers only for shapes.

    `text/plain` is deliberately absent, because plain text is a perfectly good
    carrier of entity state -- a rendered template is exactly that. The
    plain-text responses requirement 3.3 protects are covered without exempting
    the type: `/local/` and `/frontend_latest/` are directory listings served off
    disk, so provenance covers them, and `/api/onboarding` on an onboarded
    instance is Home Assistant's own `404: Not Found`, which the call site
    forwards as an upstream error rather than as a body worth trusting. A 200
    `text/plain` body from a view stays refused.

    Known residual risk, per the design: `text/html` is exempt on the strength
    of Home Assistant rendering state client-side, so a custom integration that
    rendered entity state into HTML would be forwarded. Narrowable later by
    scoping that entry to non-`/api/` paths if it proves to matter.
    """
    base = content_type.partition(";")[0].strip().lower()
    if base in _NO_STATE_TYPES:
        return False
    return not base.startswith(_NO_STATE_FAMILIES)


def _is_upstream_error(content_type: str, status: int) -> bool:
    """Return True for Home Assistant's own plain-text error framing.

    Every path Home Assistant does not serve comes back as `404: Not Found` with
    a `text/plain` body -- measured, not assumed. Refusing those would turn each
    one into a 403, which is requirement 3.2's whole failure mode: the companion
    app requests `/api/ios/config` on every launch, reads anything but the 404 as
    an auth failure, and loops on token refresh until onboarding hangs. It is
    also what `/api/onboarding` answers on an onboarded instance, which is the
    only way a restricted user can see that path at all -- during onboarding
    proper there is no signed-in user, so the response is never filtered.

    Scoped to error statuses on purpose, so it cannot excuse a body a view
    produced: an error body is Home Assistant's framing, and the residual risk
    is a view that reported entity state in a plain-text error, which none in
    core does. `text/plain` at 200 is still refused.
    """
    return (
        status >= HTTPStatus.BAD_REQUEST
        and content_type.partition(";")[0].strip().lower() == "text/plain"
    )


# The charsets a judged request body may declare. The gate reads a body as
# UTF-8, and so do the Home Assistant views that parse their own bytes, but the
# services view and every `request.json()` caller decode with whatever charset
# the Content-Type names. A body in UTF-16 was unreadable here, judged as
# naming nothing -- so `POST /api/services/lock/unlock` came down to whether
# the role controls *some* lock -- and Home Assistant then decoded it and
# unlocked the one the role denies.
#
# Decoding it here the way the services view does would only move the gap to
# the views that read raw bytes, since the same body would then mean one thing
# to the gate and another to them. JSON is UTF-8 by definition (RFC 8259) and
# no Home Assistant client says otherwise, so another charset is refused rather
# than interpreted. ASCII is a subset of UTF-8 and reads identically.
_JUDGED_BODY_CHARSETS = frozenset({"utf-8", "utf8", "us-ascii", "ascii"})


def _undecidable_charset(request: web.Request) -> str | None:
    """Return the charset a body declares if the gate cannot read it as declared."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    charset = request.charset
    if charset is None or charset.strip().lower() in _JUDGED_BODY_CHARSETS:
        return None
    return charset


def _is_websocket(request: web.Request) -> bool:
    """Return True if a request is a websocket upgrade."""
    headers = request.headers
    return bool(
        "upgrade" in headers.get(hdrs.CONNECTION, "").lower()
        and headers.get(hdrs.UPGRADE, "").lower() == "websocket"
    )


class RbacProxy:
    """Serves Home Assistant with per-user filtering applied."""

    def __init__(
        self,
        hass: HomeAssistant,
        evaluator: Evaluator,
        decider: Decider,
        denylog: DenyLog,
        *,
        upstream_host: str,
        upstream_port: int,
        bind_address: str,
        port: int,
        forward_client_ip: bool = False,
        trusted_proxies: "list[str] | None" = None,
    ) -> None:
        """Initialise the proxy."""
        self._hass = hass
        self._evaluator = evaluator
        self._decider = decider
        self._denylog = denylog
        self._base = URL.build(scheme="http", host=upstream_host, port=upstream_port)
        self._bind_address = bind_address
        self._port = port
        # Home Assistant rejects forwarded headers outright from a peer that is
        # not in `trusted_proxies`, and attributing every login to the proxy
        # would let one bad password ban every user. The caller checks the
        # configuration and leaves this off unless it is safe.
        self._forward_client_ip = forward_client_ip
        # Which peers may contribute a forwarded chain, mirroring Home
        # Assistant's own `trusted_proxies`. Unparseable entries are dropped
        # rather than raised on: the list is Home Assistant's to validate.
        self._trusted_proxies: list[Any] = []
        for position, entry in enumerate(trusted_proxies or []):
            try:
                self._trusted_proxies.append(ip_network(str(entry), strict=False))
            except ValueError:
                # The entry itself is not written out. It arrives from Home
                # Assistant's HTTP config, which is also where the SSL key
                # lives, and nothing here needs to be the thing that copies any
                # part of that into a log file. Its position is enough to find
                # it under Settings > System > Network.
                _LOGGER.debug(
                    "Ignoring unparseable trusted proxy at position %d", position
                )
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._websession: ClientSession | None = None
        self._ingress = IngressGuard(hass)

    async def async_start(self) -> None:
        """Bind the listener."""
        self._websession = ClientSession(connector=TCPConnector(limit=0))
        app = web.Application(client_max_size=1024**3)
        # Mounted at "/" with no prefix: signed paths are an HMAC over the exact
        # path, so any rewriting breaks every camera snapshot and download link.
        app.router.add_route("*", "/{path:.*}", self._handle)

        # `shutdown_timeout` belongs on the runner; aiohttp accepts it on the
        # site and warns, which is the deprecation this was tripping.
        self._runner = web.AppRunner(
            app, handler_cancellation=True, shutdown_timeout=SHUTDOWN_DRAIN
        )
        await self._runner.setup()
        await self._bind_with_retry()
        _LOGGER.info(
            "RBAC proxy listening on %s:%s, forwarding to %s",
            self._bind_address,
            self._port,
            self._base,
        )
        if self._forward_client_ip:
            await self._confirm_forwarding()

    async def _bind_with_retry(self) -> None:
        """Bind the listener, retrying briefly if the port is momentarily held.

        A reload is unload-then-setup in one process, so this runs moments after
        the previous listener let the port go. `async_stop` makes that ordering
        deterministic and these retries are not what fixes the reload lockout --
        they cover what it cannot: something outside this integration, an
        external health check or the previous process, still holding the port as
        Home Assistant comes up. Failing setup there strands the instance with
        nothing on its public port, which is worth a few seconds of waiting to
        avoid. `reuse_address` is what asyncio already defaults to on POSIX,
        said out loud because binding straight back depends on it.

        A fresh site each attempt: a TCPSite can only be started once, and the
        runner refuses to re-register the same one. `self._site` is only set on
        success, so a failed attempt leaves nothing for `async_stop` to find.
        """
        assert self._runner is not None
        last: OSError | None = None
        for attempt in range(BIND_RETRIES):
            site = web.TCPSite(
                self._runner, self._bind_address, self._port, reuse_address=True
            )
            try:
                await site.start()
            except OSError as err:
                last = err
                if attempt + 1 < BIND_RETRIES:
                    await asyncio.sleep(BIND_RETRY_DELAY)
            else:
                self._site = site
                return
        raise last if last is not None else OSError("could not bind the proxy")

    async def _confirm_forwarding(self) -> None:
        """Prove Home Assistant accepts a forwarded header before sending any.

        The stored config says it should. This asks. Reading a config is not
        evidence of what the running server does with it, and the failure is not
        a degraded feature: Home Assistant answers 400 to *every* request
        carrying a header it does not trust, so getting this wrong takes the
        whole instance off the network with no route back through the proxy.
        The same reasoning as the move itself, where binding a port is not
        accepted as evidence of serving a request.
        """
        target = self._base.with_path("/manifest.json")
        try:
            async with self._websession.get(
                target,
                headers={hdrs.X_FORWARDED_FOR: LOOPBACK},
                timeout=ClientTimeout(total=10),
            ) as response:
                accepted = response.status == 200
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Could not check forwarded headers: %s", err)
            accepted = False
        if accepted:
            return
        self._forward_client_ip = False
        _LOGGER.warning(
            "Home Assistant did not accept a forwarded client address from this "
            "proxy, so requests will be attributed to %s. IP bans and the "
            "trusted_networks auth provider cannot tell users apart until "
            "use_x_forwarded_for and trusted_proxies are set under Settings > "
            "System > Network",
            LOOPBACK,
        )

    async def async_stop(self) -> None:
        """Release the listening port, and drain what is left without waiting.

        Removing, disabling or reloading this integration is itself a request,
        and it arrives through this proxy. So the connection asking for it is
        one of the ones `cleanup()` drains before returning, and it cannot
        complete until the unload awaiting `cleanup()` returns. That is a cycle.
        Worse, the drain was being cancelled at the timeout partway through
        aiohttp's shutdown, which left the listening socket open: a reload's
        setup half then could not re-bind, setup raised ConfigEntryNotReady, and
        the instance was left with nothing on the public port -- the reported
        reload lockout, which needed a power cycle to clear.

        So the two halves are separated. The site is stopped here and awaited,
        which closes the listening socket and nothing else: by the time this
        returns the port is free, and a reload's setup half can take it straight
        back. The drain is then handed to a background task, so the request
        driving the unload is free to finish -- breaking the cycle rather than
        timing out of it -- and the runner and its session are still closed
        once it has, instead of being left behind for the life of the process.

        Backgrounding matters for correctness too, not just for tidiness. The
        handlers on that runner close over the policy objects from before the
        reload, so a connection left on it indefinitely would go on being
        judged against the configuration that has just been replaced.
        """
        if self._site is not None:
            site, self._site = self._site, None
            try:
                await site.stop()
            except (RuntimeError, OSError) as err:
                _LOGGER.debug("Could not stop the proxy site cleanly: %s", err)

        runner, self._runner = self._runner, None
        session, self._websession = self._websession, None
        if runner is None and session is None:
            return
        self._hass.async_create_background_task(
            self._drain(runner, session), "ha_rbac proxy drain", eager_start=False
        )

    async def _drain(
        self, runner: web.AppRunner | None, session: ClientSession | None
    ) -> None:
        """Finish the requests still in flight, then close what served them.

        The session goes last: a request being drained is still using it.
        """
        try:
            if runner is not None:
                async with asyncio.timeout(SHUTDOWN_DRAIN):
                    await runner.cleanup()
        except TimeoutError:
            _LOGGER.debug(
                "Gave up draining connections after %ss; a request through "
                "this proxy is most likely the one that asked it to stop",
                SHUTDOWN_DRAIN,
            )
        finally:
            if session is not None:
                await session.close()

    @callback
    def _upstream_url(self, request: web.Request) -> URL:
        """Return the upstream URL, preserving path and query byte for byte.

        The path is anchored to a single leading slash first. `join` resolves
        its argument against the base the way a browser resolves a link, so a
        request path beginning with two slashes is a *protocol-relative URL*:
        `//example.com/x` names a host, and joining it replaced the upstream
        entirely. The proxy would then fetch `http://example.com/x` from the
        Home Assistant machine and relay the answer -- reaching anything that
        host can reach, including the rest of the home network and a cloud
        instance's metadata endpoint, and doing it before any user is resolved,
        so no login was needed.

        Collapsing the slashes is what `join` already does to three or more of
        them (`///x` resolves to `/x`), so this only makes the two-slash case
        agree with the rest rather than changing any path Home Assistant
        serves. Everything after the first segment is left byte for byte, which
        the signed-path HMAC depends on.
        """
        raw = request.rel_url.raw_path_qs
        return self._base.join(URL("/" + raw.lstrip("/"), encoded=True))

    @callback
    def _request_headers(self, request: web.Request) -> CIMultiDict[str]:
        """Build the upstream request headers."""
        headers = CIMultiDict(
            (name, value)
            for name, value in request.headers.items()
            if name not in INIT_HEADERS_FILTER
        )
        # Only meaningful when Home Assistant trusts this proxy; the caller
        # checks `trusted_proxies` and disables this otherwise, because
        # untrusted forwarded headers make HA reject the request outright.
        if self._forward_client_ip:
            peer = request.remote or ""
            # Home Assistant reads the chain right to left, skipping addresses
            # it trusts, and takes the first it does not. So an outer reverse
            # proxy's chain is *appended to* rather than replaced -- overwriting
            # it would report that proxy as the client and lose the real one.
            #
            # Only a peer Home Assistant itself trusts may contribute a chain.
            # From anyone else the header is just something the client typed,
            # and honouring it would let them forge their way past IP banning
            # and the `trusted_networks` auth provider.
            trusted = self._peer_is_trusted(peer)
            chain = request.headers.get(hdrs.X_FORWARDED_FOR, "").strip()
            chain = chain if trusted else ""
            headers[hdrs.X_FORWARDED_FOR] = f"{chain}, {peer}" if chain else peer
            # The same goes for the scheme and host the client actually used. A
            # reverse proxy that terminates TLS talks plain HTTP to us, so our
            # own scheme would tell Home Assistant every request came in over
            # http, and every absolute URL it builds (OAuth discovery among
            # them) would point there.
            outer_host = request.headers.get(hdrs.X_FORWARDED_HOST, "").strip()
            headers[hdrs.X_FORWARDED_HOST] = (
                outer_host.rsplit(",", 1)[-1].strip()
                if trusted and outer_host
                else request.headers.get(hdrs.HOST, "")
            )
            headers[hdrs.X_FORWARDED_PROTO] = self._forwarded_proto(
                request, chain if trusted else None
            )
        return headers

    @staticmethod
    def _forwarded_proto(request: web.Request, chain: str | None) -> str:
        """Return the X-Forwarded-Proto to send, given a trusted peer's chain.

        Always a single scheme: Home Assistant accepts one whatever the length
        of X-Forwarded-For, and integrations that read the header themselves
        (MCP proxies building OAuth discovery URLs) expect exactly one. The
        leftmost entry is the scheme the client itself used.
        """
        own = request.scheme
        if chain is None:
            return own
        outer = request.headers.get(hdrs.X_FORWARDED_PROTO, "")
        first = outer.split(",", 1)[0].strip().lower()
        return first if first in ("http", "https") else own

    def _peer_is_trusted(self, peer: str) -> bool:
        """Return True if Home Assistant would trust a chain from this peer."""
        if not peer:
            return False
        try:
            address = ip_address(peer)
        except ValueError:
            return False
        return any(address in network for network in self._trusted_proxies)

    async def _resolve_user(self, request: web.Request) -> User | None:
        """Identify the user behind a request.

        In-process, so this is a single in-memory call. An external proxy could
        not do it at all: the access token carries only `{iss, iat, exp}` and is
        signed with a per-refresh-token secret.
        """
        if (auth := request.headers.get(hdrs.AUTHORIZATION)) and auth.startswith(
            "Bearer "
        ):
            token = auth.removeprefix("Bearer ")
            if refresh_token := self._hass.auth.async_validate_access_token(token):
                return refresh_token.user
        # A signed path authenticates on its own, with no Authorization header.
        # Treating one as anonymous forwarded it ungoverned and unfiltered.
        if (signature := request.query.get(SIGN_QUERY_PARAM)) and (
            token_id := _unverified_issuer(signature)
        ):
            if refresh_token := self._hass.auth.async_get_refresh_token(token_id):
                return refresh_token.user
        return None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        """Route a request to the websocket relay or the HTTP passthrough."""
        # Add-ons speak websocket over their own ingress path, so the gate has
        # to run before the upgrade is dispatched: checking it only on the HTTP
        # side left a denied add-on's terminal and editor reachable.
        if (refusal := await self._refuse_ingress(request)) is not None:
            return refusal
        if _is_websocket(request):
            return await self._handle_websocket(request)
        return await self._handle_http(request)

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        """Proxy one HTTP request, filtering the response where needed."""
        user = await self._resolve_user(request)
        permissions = self._evaluator.async_permissions(user)

        decision = Decision(allowed=True)
        if user is None:
            # Anonymous traffic is the login flow, the static frontend, and
            # webhooks. All of it is forwarded for Home Assistant to
            # authenticate as it always has.
            #
            # Webhooks were refused here at first, on the grounds that a request
            # naming no user cannot be reasoned about and the companion app's
            # webhook can call any service. Running it against a real household
            # showed what that costs: every mobile_app registration talks over
            # `/api/webhook/{id}`, so the proxy took the phones offline the
            # moment it became the only way in.
            #
            # The reasoning was wrong as well as expensive. A webhook id is an
            # unguessable secret that Home Assistant treats as the credential
            # for that endpoint, and the body may be encrypted end to end, so
            # there is nothing for this layer to read even when the owner is
            # known -- `mobile_app` does record a `user_id`. Refusing them
            # protects nobody who already holds the id and breaks everyone who
            # holds it legitimately. Webhooks sit outside this boundary, in the
            # same place as automations and add-ons, and DESIGN.md says so.
            pass
        elif not permissions.full_access or self._decider.is_recording(permissions):
            # A full-access user is normally forwarded unjudged, but a recording
            # has to see what an unrestricted user touches, so `decide` is still
            # consulted: it notes the request and allows it rather than refusing.
            name = f"{request.method} {request.path}"
            if (
                not permissions.full_access
                and (charset := _undecidable_charset(request)) is not None
            ):
                decision = Decision(
                    allowed=False,
                    reason=REASON_UNBOUNDED,
                    detail=(
                        f"request body declares charset {charset!r}, which the "
                        "gate cannot read the way Home Assistant would"
                    ),
                )
                self._record(user, KIND_HTTP, name, decision)
                return web.json_response({"message": "Unauthorized"}, status=401)
            body = await self._peek_json(request)
            decision = self._decider.decide(
                permissions, KIND_HTTP, name, body, query=request.query
            )
            if not decision.allowed:
                self._record(user, KIND_HTTP, name, decision)
                return web.json_response(
                    {"message": decision.message or "Unauthorized"}, status=401
                )

        try:
            return await self._forward_http(request, permissions, decision)
        except aiohttp.ClientError as err:
            _LOGGER.debug("Upstream error for %s: %s", request.path, err)
            raise web.HTTPBadGateway from None

    async def _refuse_ingress(self, request: web.Request) -> web.Response | None:
        """Refuse an add-on's ingress route the caller may not open.

        Home Assistant serves these unauthenticated, so there is no bearer
        token to resolve and the ordinary path cannot judge them. The
        `ingress_session` cookie is the only identity, and the proxy knows who
        each session was issued to because it saw the command that minted it.
        """
        if (token := token_from(request.path)) is None:
            return None

        try:
            slug = await self._ingress.async_slug_for(token)
        except IngressUnavailable:
            return web.json_response({"message": "Unauthorized"}, status=401)

        if slug is None:
            # Not an add-on this installation has. Home Assistant answers 404.
            return None

        user_id = self._ingress.user_id_for(request.cookies.get(SESSION_COOKIE))
        user = await self._hass.auth.async_get_user(user_id) if user_id else None
        if user is not None:
            permissions = self._evaluator.async_permissions(user)
            if permissions.full_access or permissions.app_allowed(slug):
                return None
            decision = Decision(
                allowed=False,
                reason=REASON_APP,
                detail=f"no access to the {slug} add-on",
            )
        else:
            decision = Decision(
                allowed=False,
                reason=REASON_APP,
                detail=(
                    "ingress session was not issued through this proxy, so the "
                    "add-on it opens cannot be checked against a role"
                ),
            )

        name = f"{request.method} {request.path}"
        self._record(user, KIND_HTTP, name, decision)
        return web.json_response({"message": "Unauthorized"}, status=401)

    async def _peek_json(self, request: web.Request) -> dict[str, Any]:
        """Read a JSON body without consuming it for the upstream request."""
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return {}
        try:
            raw = await request.read()
        except aiohttp.ClientError:
            return {}
        if not raw:
            return {}
        try:
            parsed = json_loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {"_body": parsed}

    async def _forward_http(
        self,
        request: web.Request,
        permissions: Any,
        decision: Decision,
    ) -> web.StreamResponse:
        """Send the request upstream and relay the response."""
        method = request.method
        data = None if method in ("GET", "HEAD") else await request.read()

        async with self._websession.request(
            method,
            self._upstream_url(request),
            headers=self._request_headers(request),
            allow_redirects=False,
            data=data,
            timeout=DISABLED_TIMEOUT,
            skip_auto_headers={hdrs.CONTENT_TYPE},
        ) as result:
            headers = CIMultiDict(
                (name, value)
                for name, value in result.headers.items()
                if name not in RESPONSE_HEADERS_FILTER
            )

            # content type is used for classification by filter rules, but
            # the original header must be forwarded unmodified to retain
            # extra parameters like "boundary" of `multipart/x-mixed-replace`.

            content_type_header = result.headers.get(
                hdrs.CONTENT_TYPE, "application/octet-stream"
            )
            content_type = content_type_header.partition(";")[0].strip()


            if must_be_empty_body(method, result.status):
                return web.Response(headers=headers, status=result.status)

            if decision.filter_response:
                filtered, filterable = await self._filter_http_body(
                    result, permissions, request, content_type
                )
                if filterable:
                    return web.json_response(
                        filtered, status=result.status, headers=headers
                    )
                # A request that named its resources has already been checked
                # against them by the resource gate, so an unfilterable response
                # to it discloses nothing new. Refusal is for the unbounded case,
                # where the response was the only thing left to check.
                #
                # Three ways out of the refusal, and each has to be earned:
                # the shape cannot hold entity state (`_carries_entity_data`),
                # Home Assistant handed the body straight off disk so it is not
                # live state at all whatever its type (`serves_a_file` -- this is
                # the half that stays closed as new static content types
                # appear), or the body is Home Assistant's own error framing,
                # where manufacturing a 403 is what breaks the companion app.
                if (
                    not decision.resources
                    and _carries_entity_data(content_type)
                    and not self._decider.catalog.serves_a_file(method, request.path)
                    and not _is_upstream_error(content_type, result.status)
                ):
                    # A size limit is a performance guard, not a correctness
                    # boundary: streaming here would hand a restricted user every
                    # entity in a large response, silently.
                    _LOGGER.warning(
                        "Refusing %s %s: response could not be filtered "
                        "(content-type %s, length %s)",
                        request.method,
                        request.path,
                        content_type,
                        result.headers.get(hdrs.CONTENT_LENGTH, "unknown"),
                    )
                    return web.json_response(
                        {"message": "Response too large to filter"}, status=403
                    )

            # What reaches here either was not judged as this user's at all, or
            # earned one of the exemptions above -- images, streams and static
            # assets, whose shape or provenance rules entity state out.
            #
            # A response the upstream framed with a Content-Length is sent back
            # the same way: buffered, with that length restored. Streaming it
            # instead drops the length (it was stripped above) and aiohttp then
            # delimits the body with chunked transfer-encoding. Most clients
            # cope, but iOS's URLSession -- which keeps one connection and
            # reuses it hard -- mis-frames a chunked reply on a reused
            # connection often enough that a burst of small requests loses one
            # to "the network connection was lost" (-1005). The companion app
            # fires ~20 `/auth/token` refreshes back to back on login; one such
            # drop there fails onboarding and hangs the app after the password
            # is entered. Preserving the original framing keeps the connection
            # reusable.
            #
            # Buffering is capped, because the framing this protects is a
            # property of small replies sent back to back -- the token
            # refreshes, the manifest, a frontend chunk. A large body is a
            # single long transfer where chunked costs nothing, and buffering
            # it would hold the whole thing in memory: every backup download
            # and media file Home Assistant serves with a Content-Length goes
            # through here, for admins too, and on the hardware this runs on
            # that is the difference between a proxy and an outage. Over the
            # cap, and for a genuinely unbounded body (no Content-Length, e.g.
            # a camera stream), it streams as before.
            length = result.headers.get(hdrs.CONTENT_LENGTH)
            if length is not None and int(length) <= MAX_BUFFERED_RESPONSE_SIZE:
                body = await result.read()
                headers[hdrs.CONTENT_TYPE] = content_type_header
                return web.Response(
                    body=body,
                    status=result.status,
                    headers=headers,
                )

            response = web.StreamResponse(status=result.status, headers=headers)
            response.headers[hdrs.CONTENT_TYPE] = content_type_header
            await response.prepare(request)
            try:
                async for chunk, _ in result.content.iter_chunks():
                    await response.write(chunk)
            except (aiohttp.ClientError, ConnectionResetError, ConnectionError) as err:
                _LOGGER.debug("Stream error for %s: %s", request.path, err)
            return response

    async def _filter_http_body(
        self,
        result: aiohttp.ClientResponse,
        permissions: Any,
        request: web.Request,
        content_type: str,
    ) -> tuple[Any, bool]:
        """Filter a JSON body.

        Returns the filtered payload and whether filtering was possible at all,
        so the caller can refuse rather than fall back to streaming.
        """
        if content_type != "application/json":
            return None, False

        length = result.headers.get(hdrs.CONTENT_LENGTH)
        if length is not None and int(length) > MAX_FILTERABLE_RESPONSE_SIZE:
            return None, False

        raw = await result.read()
        if not raw:
            return None, False
        if len(raw) > MAX_FILTERABLE_RESPONSE_SIZE:
            return None, False
        try:
            payload = json_loads(raw)
        except ValueError:
            return None, False

        ctx = FilterContext.for_user(self._hass, permissions)
        for prefix, rest_filter in REST_FILTERS:
            if request.path.startswith(prefix):
                return rest_filter(ctx, payload), True
        return (
            REGISTRY.filter_result(f"{request.method} {request.path}", ctx, payload),
            True,
        )

    @callback
    def _record(
        self, user: User | None, kind: str, name: str, decision: Decision
    ) -> None:
        """Note a denial so an operator can see why a UI broke."""
        self._denylog.async_record(
            Denial(
                user_id=user.id if user else "",
                user_name=user.name or "" if user else "",
                kind=kind,
                name=name,
                reason=decision.reason,
                resources=decision.resources,
                detail=decision.detail,
            )
        )

    async def _handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        """Relay a websocket connection, inspecting every message."""
        protocols = [
            proto.strip()
            for proto in request.headers.get(hdrs.SEC_WEBSOCKET_PROTOCOL, "").split(",")
            if proto.strip()
        ]
        client_ws = web.WebSocketResponse(
            protocols=protocols,
            autoclose=False,
            # Pings are relayed explicitly; letting aiohttp answer upstream
            # would keep Home Assistant believing a dead client is alive.
            autoping=False,
            max_msg_size=MAX_WEBSOCKET_MESSAGE_SIZE,
        )
        await client_ws.prepare(request)

        try:
            # Connect upstream eagerly. Home Assistant sends `auth_required`
            # immediately and gives the client ten seconds to answer, so a lazy
            # connect would start that clock late.
            async with self._websession.ws_connect(
                self._upstream_url(request),
                headers=self._request_headers(request),
                protocols=protocols,
                autoclose=False,
                autoping=False,
                max_msg_size=MAX_WEBSOCKET_MESSAGE_SIZE,
            ) as server_ws:
                session = _WsSession(
                    self._hass,
                    self._evaluator,
                    self._decider,
                    self._record,
                    client_ws,
                    server_ws,
                    self._ingress,
                )
                pumps = [
                    create_eager_task(session.pump_inbound()),
                    create_eager_task(session.pump_outbound()),
                ]
                try:
                    await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    # The surviving pump holds a reference to the session and
                    # would otherwise dangle for the life of the process.
                    for pump in pumps:
                        pump.cancel()
                    await asyncio.gather(*pumps, return_exceptions=True)
                    session.close()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Websocket proxy error: %s", err)

        return client_ws


class _WsSession:
    """One proxied websocket connection.

    Holds the per-connection state the filtering depends on: which user
    authenticated, which request id asked for what, and whether the client
    negotiated coalesced framing.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        evaluator: Evaluator,
        decider: Decider,
        record: "Callable[[User | None, str, str, Decision], None]",
        client_ws: web.WebSocketResponse,
        server_ws: ClientWebSocketResponse,
        ingress: IngressGuard,
    ) -> None:
        """Initialise the session."""
        self._hass = hass
        self._evaluator = evaluator
        self._decider = decider
        self._record = record
        self._client = client_ws
        self._server = server_ws
        self._user: User | None = None
        self._permissions = evaluator.async_permissions(None)
        # Correlates a result or event back to the command that asked for it.
        # Without it an outbound frame cannot be filtered, so an unknown id is
        # dropped rather than forwarded.
        self._ingress = ingress
        # Supervisor endpoints by request id. The command name alone does not
        # say which add-on a `supervisor/api` call reaches, and the reply has
        # to be judged by the endpoint that asked for it.
        self._endpoints: OrderedDict[int, str] = OrderedDict()
        # Correlations for one-shot commands, bounded because a long-lived
        # session issues a lot of them.
        self._pending: OrderedDict[int, str] = OrderedDict()
        # Ids that have streamed at least one event are subscriptions. They are
        # kept out of the bounded map: they are few, they live for the whole
        # connection, and evicting one silently stops the UI updating.
        self._streaming: dict[int, str] = {}
        # Home Assistant requires ids to increase strictly, so the highest one
        # seen is all that is needed to reject a repeat. Checking membership of
        # the bounded map instead let an attacker evict the entry first and then
        # reuse the id to re-label which filter applied.
        self._highest_id = 0
        self._coalesced = False
        self._unsubscribe_revoke: Any = None

    @callback
    def _remember(self, msg_id: int, msg_type: str) -> None:
        """Record an id correlation, discarding the oldest when full."""
        self._pending[msg_id] = msg_type
        self._highest_id = max(self._highest_id, msg_id)
        while len(self._pending) > MAX_PENDING_IDS:
            self._pending.popitem(last=False)

    @callback
    def _remember_ingress(self, message: dict[str, Any]) -> None:
        """Tie an ingress session to the user whose connection minted it."""
        if not message.get("success") or self._user is None:
            return
        if (session := session_from(message.get("result"))) is None:
            return
        self._ingress.remember_session(session, self._user.id)

    @callback
    def _note_endpoint(self, message: dict[str, Any]) -> str | None:
        """Return the Supervisor endpoint a reply answers, recording sessions."""
        msg_id = message.get("id")
        if not isinstance(msg_id, int):
            return None
        endpoint = self._endpoints.pop(msg_id, None)
        if endpoint == SESSION_ENDPOINT:
            self._remember_ingress(message)
        return endpoint

    @callback
    def _correlate(self, msg_id: int) -> str | None:
        """Return the command an id belongs to."""
        return self._streaming.get(msg_id) or self._pending.get(msg_id)

    @callback
    def close(self) -> None:
        """Release anything registered for the lifetime of the connection."""
        if self._unsubscribe_revoke is not None:
            self._unsubscribe_revoke()
            self._unsubscribe_revoke = None

    @property
    def _full_access(self) -> bool:
        """Return True if this connection needs no inspection at all."""
        return self._permissions.full_access

    @property
    def _unfiltered(self) -> bool:
        """Return True if replies on this connection go back untouched.

        Either because the role is unrestricted, or because it is being
        recorded. A recording is a temporary grant of full access, so it has to
        reach the responses too: the requests are already allowed, and
        filtering what comes back against the very rules being suspended leaves
        the person with an empty screen and the recording with nothing to see.
        """
        return self._full_access or self._decider.is_recording(self._permissions)

    async def pump_inbound(self) -> None:
        """Relay client -> Home Assistant, deciding on each command."""
        try:
            async for msg in self._client:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    await self._on_client_text(msg.data)
                elif msg.type is aiohttp.WSMsgType.BINARY:
                    # The first byte is a per-connection handler id negotiated
                    # in an earlier result; the payload is opaque. Relayed as-is.
                    await self._server.send_bytes(msg.data)
                elif msg.type is aiohttp.WSMsgType.PING:
                    await self._server.ping(msg.data)
                elif msg.type is aiohttp.WSMsgType.PONG:
                    await self._server.pong(msg.data)
                else:
                    break
        except (RuntimeError, ConnectionResetError, asyncio.CancelledError):
            pass

    async def pump_outbound(self) -> None:
        """Relay Home Assistant -> client, filtering results and events."""
        try:
            async for msg in self._server:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    await self._on_server_text(msg.data)
                elif msg.type is aiohttp.WSMsgType.BINARY:
                    await self._client.send_bytes(msg.data)
                elif msg.type is aiohttp.WSMsgType.PING:
                    await self._client.ping(msg.data)
                elif msg.type is aiohttp.WSMsgType.PONG:
                    await self._client.pong(msg.data)
                else:
                    break
        except (RuntimeError, ConnectionResetError, asyncio.CancelledError):
            pass

    async def _on_client_text(self, raw: str) -> None:
        """Handle one inbound text frame, which may be a coalesced batch."""
        try:
            parsed = json_loads(raw)
        except ValueError:
            await self._server.send_str(raw)
            return

        messages = parsed if isinstance(parsed, list) else [parsed]
        forward: list[dict[str, Any]] = []

        for message in messages:
            if not isinstance(message, dict):
                continue
            if await self._intercept(message):
                forward.append(message)

        if not forward:
            return
        # Preserve the framing the client chose.
        if isinstance(parsed, list):
            await self._server.send_str(json.dumps(forward))
        else:
            await self._server.send_str(json.dumps(forward[0]))

    @callback
    def _refresh_permissions(self) -> None:
        """Re-resolve this connection's permissions.

        A websocket stays open for hours, which is the same span a role's
        schedule covers, so permissions read once at authentication would keep
        a role in force long after its hours ended. The evaluator caches on the
        set of roles currently in force, so this is a dictionary lookup until
        that set actually changes.
        """
        if self._user is not None:
            self._permissions = self._evaluator.async_permissions(self._user)

    async def _intercept(self, message: dict[str, Any]) -> bool:
        """Return True if a command should reach Home Assistant."""
        self._refresh_permissions()
        msg_type = message.get("type")
        msg_id = message.get("id")

        # Correlate first. An outbound frame whose id is not in this map is
        # dropped, so a forwarded command that was never recorded would have its
        # reply swallowed and hang the client.
        #
        # Never *re*-label an id, though. Home Assistant requires ids to
        # increase strictly and rejects a repeat outright, so a second use is
        # always an attack: sending [{"id":5,"get_states"},{"id":5,"get_config"}]
        # in one coalesced frame would relabel the pending id, and the
        # get_states result would then be matched to get_config's pass-through
        # filter and forwarded in full.
        if isinstance(msg_id, int) and isinstance(msg_type, str):
            # The highest id seen, not membership of the bounded map: an
            # attacker who first pushes the entry out with filler commands
            # could otherwise reuse the id and re-label which filter applies.
            if msg_id <= self._highest_id:
                await self._deny(
                    msg_id,
                    Decision(
                        allowed=False,
                        reason="id_reuse",
                        detail="Message id reused on this connection",
                        # Not a permission problem, so it must not read as one.
                        # A reused id means this connection is out of step, and
                        # reconnecting is the thing that fixes it.
                        message=(
                            "Lost track of this connection. "
                            "Reload the page to continue."
                        ),
                    ),
                )
                return False
            self._remember(msg_id, msg_type)

        # Note the ingress command whose reply mints a session, so the
        # unauthenticated ingress route can be tied back to this user. The
        # renewal carries its session in the request instead of the reply, so
        # it is handled here rather than on the way back.
        endpoint = message.get("endpoint")
        session_data = message.get("data")
        # The dedicated ingress commands stand for the same two endpoints and
        # are tracked as them, so the reply that mints a session is recorded
        # by the same code whichever way the frontend asked for it.
        if msg_type == SESSION_COMMAND:
            endpoint = SESSION_ENDPOINT
        elif msg_type == VALIDATE_COMMAND:
            endpoint, session_data = VALIDATE_ENDPOINT, message
        if isinstance(endpoint, str) and isinstance(msg_id, int):
            # Evicting a live correlation would leave its reply unjudged, and a
            # Supervisor listing would then arrive with every denied add-on in
            # it. Refuse the new call instead of forgetting an older one.
            if not self._full_access and len(self._endpoints) >= MAX_ENDPOINTS:
                decision = Decision(
                    allowed=False,
                    reason=REASON_APP,
                    detail="too many Supervisor calls in flight to judge this one",
                    # Also not a permission problem: the same request will work
                    # once the queue drains, so do not tell them their role is
                    # at fault and send them to an administrator for nothing.
                    message="Home Assistant is busy. Try that again in a moment.",
                )
                self._record(self._user, KIND_WS, str(msg_type), decision)
                self._pending.pop(msg_id, None)
                await self._deny(msg_id, decision)
                return False
            self._endpoints[msg_id] = endpoint
            while len(self._endpoints) > MAX_ENDPOINTS:
                self._endpoints.popitem(last=False)
        if (
            self._user is not None
            and endpoint == VALIDATE_ENDPOINT
            and (session := session_from(session_data))
        ):
            self._ingress.touch_session(session)

        if msg_type == TYPE_AUTH:
            await self._on_auth(message)
            return True

        if msg_type == "supported_features":
            features = message.get("features") or {}
            if isinstance(features, dict) and features.get("coalesce_messages"):
                self._coalesced = True
            return True

        # A full-access connection needs no inspection, unless one of its roles
        # is being recorded: a recording has to see what an unrestricted user
        # touches, so it is routed into `decide`, which notes the request and
        # allows it rather than short-circuiting here.
        if not isinstance(msg_type, str) or (
            self._full_access and not self._decider.is_recording(self._permissions)
        ):
            return True

        decision = self._decider.decide(self._permissions, KIND_WS, msg_type, message)
        if decision.allowed:
            return True

        self._record(self._user, KIND_WS, msg_type, decision)
        if isinstance(msg_id, int):
            self._pending.pop(msg_id, None)
        await self._deny(msg_id, decision)
        return False

    async def _on_auth(self, message: dict[str, Any]) -> None:
        """Learn who the connection belongs to from its auth frame."""
        # A connection authenticates once. A second frame would re-point the
        # permissions mid-stream while Home Assistant carries on as the first
        # user, and would leak the earlier revoke-callback registration.
        if self._user is not None:
            return
        token = message.get("access_token")
        if not isinstance(token, str):
            return
        refresh_token = self._hass.auth.async_validate_access_token(token)
        if refresh_token is None:
            return
        self._user = refresh_token.user
        self._permissions = self._evaluator.async_permissions(self._user)
        # A revoked token must not leave a filtered connection alive, since the
        # permissions were resolved once at authentication time.
        self._unsubscribe_revoke = self._hass.auth.async_register_revoke_token_callback(
            refresh_token.id, self._on_token_revoked
        )

    @callback
    def _on_token_revoked(self) -> None:
        """Tear the connection down when its refresh token is revoked."""
        self._hass.async_create_task(self._client.close())

    async def _deny(self, msg_id: Any, decision: Decision) -> None:
        """Answer a refused command in Home Assistant's own error shape.

        Home Assistant never sees the id, which is harmless: it rejects reuse of
        an id, not a gap in the sequence.
        """
        await self._client.send_str(
            json.dumps(
                {
                    "id": msg_id,
                    "type": TYPE_RESULT,
                    "success": False,
                    "error": {
                        "code": ERR_UNAUTHORIZED,
                        # The person gets the plain sentence; `detail` names
                        # commands and entity ids and goes to the deny log.
                        "message": decision.message or "Unauthorized",
                    },
                }
            )
        )

    async def _on_server_text(self, raw: str) -> None:
        """Handle one outbound text frame, which may be a coalesced batch."""
        # Subscriptions push without the client asking, so a connection that
        # only listens would never re-check its schedule on the inbound side.
        self._refresh_permissions()
        try:
            parsed = json_loads(raw)
        except ValueError:
            await self._client.send_str(raw)
            return

        messages = parsed if isinstance(parsed, list) else [parsed]

        if self._unfiltered:
            # Nothing is filtered here, but the ingress session still has to be
            # tied to its user: this connection is the only place the command
            # that mints one is visible, and an unrecorded session is refused
            # when the add-on's own route is opened.
            for message in messages:
                if isinstance(message, dict):
                    self._note_endpoint(message)
            await self._client.send_str(raw)
            return

        kept: list[dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            if (filtered := self._filter_outbound(message)) is not None:
                kept.append(filtered)

        if not kept:
            return
        if isinstance(parsed, list):
            await self._client.send_str(json.dumps(kept))
        else:
            await self._client.send_str(json.dumps(kept[0]))

    def _filter_outbound(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Filter one server message, or return None to drop it."""
        msg_type = message.get("type")

        # Handshake frames carry no user data and must pass through untouched.
        if msg_type in (TYPE_AUTH_REQUIRED, TYPE_AUTH_OK, "auth_invalid", "pong"):
            return message

        msg_id = message.get("id")
        if not isinstance(msg_id, int):
            return message

        endpoint = self._note_endpoint(message)

        command = self._correlate(msg_id)
        if command is None:
            # A frame that cannot be correlated cannot be filtered, and
            # forwarding it unfiltered is exactly the leak this exists to stop.
            _LOGGER.debug("Dropping websocket frame with uncorrelated id %s", msg_id)
            return None

        ctx = FilterContext.for_user(self._hass, self._permissions)

        if msg_type == TYPE_RESULT:
            # The correlation is deliberately kept after the result. Many
            # subscriptions are not spelled `subscribe_*` -- history/stream,
            # logbook/event_stream and weather/subscribe_forecast among them --
            # and dropping the entry by name meant their event frames arrived
            # uncorrelated and were discarded, so history graphs never updated.
            # The map is bounded instead, in _remember.
            if message.get("success") and "result" in message:
                filtered = REGISTRY.filter_result(command, ctx, message["result"])
                if endpoint is not None:
                    filtered = strip_denied_addons(ctx, endpoint, filtered)
                return {**message, "result": filtered}
            return message

        if msg_type == TYPE_EVENT and "event" in message:
            # First event proves this id is a subscription; move it somewhere it
            # cannot be evicted, or the UI would quietly stop updating. Whether
            # this is that first event is read before recording it, because the
            # opening frame of a `subscribe_entities` subscription is the one
            # frame that has to arrive even when it is empty.
            opening = msg_id not in self._streaming
            self._streaming.setdefault(msg_id, command)
            filtered = REGISTRY.filter_event(command, ctx, message["event"])
            if filtered is None:
                # A client waits on a subscription's first frame before it stops
                # showing a spinner, so a role that may see nothing in it is sent
                # the empty frame Home Assistant would have sent anyway. Later
                # frames are still dropped: answering every emptied one would tell
                # the role the instant any entity changed, including the ones it
                # is hidden from.
                if (
                    opening
                    and (empty := opening_frame(command, message["event"])) is not None
                ):
                    return {**message, "event": empty}
                return None
            return {**message, "event": filtered}

        return message
