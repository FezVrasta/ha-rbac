"""The decision procedure.

Four gates, in order of cost: a pass-through fast path, the tier gate derived
from Home Assistant's own decorators, a resource check, and the boundedness rule.

The shape of the whole thing follows from one observation: reads and mutations
fail differently. A read leaks through its *response*, so it can be allowed and
its response filtered -- a command returning nothing resource-shaped needs no
classification at all. A mutation's damage is not visible in the response, so it
has to be judged up front.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    group as group_helper,
)

from .catalog import Catalog
from .const import (
    CAPABILITY_PATTERNS,
    GRANT_HISTORY,
    GRANT_LOGBOOK,
    MAX_WALK_DEPTH,
    RESOURCE_KEYS,
    TIER_ADMIN,
    TIER_OPEN,
)
from .extract import Extracted, entity_ids_in, extract, is_bounded
from .filters import FilterRegistry
from .ingress import INGRESS_COMMAND_PREFIX
from .policy import Permissions

if TYPE_CHECKING:
    from .record import Recorder, Recording

KIND_WS = "ws"
KIND_HTTP = "http"

# Home Assistant spells some resources differently in query strings.
QUERY_RESOURCE_ALIASES = {
    "filter_entity_id": "entity_id",
    "entity": "entity_id",
}

# Keys that mean "invoke something", wherever they appear in a payload.
SERVICE_KEYS = frozenset({"service", "action"})

# How a Home Assistant template reaches an entity's attributes.
ATTRIBUTE_TEMPLATE_MARKERS = ("state_attr", ".attributes", "attributes[")

REASON_TIER = "tier"
REASON_RESOURCE = "resource"
REASON_UNBOUNDED = "unbounded"
REASON_DEGRADED = "degraded"
REASON_APP = "app"

# Panels registered by Lovelace: every dashboard, sharing one set of commands.
DASHBOARD_KIND = "lovelace"

# Never a real entity; it makes a domain-level policy rule answer for a call
# that names no particular entity.
DOMAIN_PROBE = "_rbac_probe"

# Services that write a log line and touch nothing else. The frontend reports
# its own unhandled errors through this one, so a role that cannot reach it
# turns every JavaScript error into a permission denial -- filling the deny log
# with entries that name no entity and describe nothing the person did.
WRITES_ONLY_TO_THE_LOG = frozenset({"system_log.write"})

# The Settings panel, whose url path is also the namespace every
# registry command lives under.
CONFIG_PANEL = "config"


@dataclass(frozen=True, slots=True)
class PastGrant:
    """What one grant section widens, and the panel it belongs to.

    A role may deny the panel wholesale yet still be granted the recorded past of
    specific entities, in which case the section's reads are let through to the
    per-entity response filter rather than refused at the app gate. The filter
    then narrows the answer to the granted entities, so letting them through
    discloses nothing wider.
    """

    # The role section the grant is written in, and the panel it hides behind.
    # The same string, because a section is named after its panel.
    section: str
    # Websocket commands the grant widens, matched by name.
    commands: frozenset[str]
    # REST path the grant widens, matched by prefix because the path carries a
    # timestamp tail and there is no static key to match whole.
    rest_prefix: str


# Statistics ride with history: the same grant covers a trend whether it is read
# as raw history or as a downsampled statistic, and refusing the downsampled one
# would leave a granted chart half drawn.
PAST_GRANTS: tuple[PastGrant, ...] = (
    PastGrant(
        section=GRANT_HISTORY,
        commands=frozenset(
            {
                "history/history_during_period",
                "history/stream",
                "history/statistics_during_period",
                "recorder/statistics_during_period",
            }
        ),
        rest_prefix="/api/history/period",
    ),
    PastGrant(
        section=GRANT_LOGBOOK,
        commands=frozenset({"logbook/get_events", "logbook/event_stream"}),
        rest_prefix="/api/logbook",
    ),
)

PAST_GRANT_BY_PANEL: dict[str, PastGrant] = {
    grant.section: grant for grant in PAST_GRANTS
}


def _widened_by(kind: str, name: str) -> "PastGrant | None":
    """Return the grant section a request belongs to, if any widens it."""
    if kind == KIND_HTTP:
        # `name` is "<METHOD> <path>"; only the path half is matched.
        parts = name.split(" ", 1)
        if len(parts) != 2:
            return None
        return next(
            (g for g in PAST_GRANTS if parts[1].startswith(g.rest_prefix)), None
        )
    return next((g for g in PAST_GRANTS if name in g.commands), None)


def _reads_attributes(node: Any, depth: int = 0) -> bool:
    """Return True if a payload contains a template that reads attributes.

    A rendered template reports the entities it read but not the attributes, so
    there is nothing in the response to check. These markers are how Home
    Assistant templates reach an attribute.
    """
    if depth > MAX_WALK_DEPTH:
        return True
    if isinstance(node, str):
        return any(marker in node for marker in ATTRIBUTE_TEMPLATE_MARKERS)
    if isinstance(node, dict):
        return any(_reads_attributes(value, depth + 1) for value in node.values())
    if isinstance(node, list):
        return any(_reads_attributes(item, depth + 1) for item in node)
    return False


def _named_attributes(node: Any, depth: int = 0) -> "Iterator[tuple[str, str]]":
    """Yield each (entity id, attribute) a payload reads by name.

    A `state` or `numeric_state` condition or trigger reads an attribute with
    a plain `attribute:` key, no template involved, and answers whether it
    matches: an oracle that bisects a number in a handful of requests. A
    `numeric_state` on a text attribute is worse, since the error it raises
    quotes the value. Nested conditions and script steps are walked the same.
    """
    if depth > MAX_WALK_DEPTH:
        return
    if isinstance(node, list):
        for item in node:
            yield from _named_attributes(item, depth + 1)
        return
    if not isinstance(node, dict):
        return
    attribute = node.get("attribute")
    if isinstance(attribute, str):
        entity_ids = node.get("entity_id")
        if isinstance(entity_ids, str):
            entity_ids = [part.strip() for part in entity_ids.split(",")]
        if isinstance(entity_ids, list):
            for entity_id in entity_ids:
                if isinstance(entity_id, str):
                    yield entity_id.strip().lower(), attribute
    for value in node.values():
        yield from _named_attributes(value, depth + 1)


def _invokes_a_service(node: Any, depth: int = 0) -> bool:
    """Return True if a payload calls a service anywhere inside it.

    Home Assistant spells a call as `service` or, more recently, `action`, and
    `execute_script` buries it inside a sequence -- so the whole payload is
    searched rather than just the top level.

    The value has to look like a service though. Lovelace writes
    `{"action": "toggle"}` for a tap action, and treating that as a service call
    would deny reads of any dashboard containing a button.
    """
    if depth > MAX_WALK_DEPTH:
        # A payload too deep to inspect is assumed to act, not to observe.
        return True
    if isinstance(node, dict):
        for key in SERVICE_KEYS:
            value = node.get(key)
            # `light.turn_on`, or `turn_on` alongside an explicit domain.
            if isinstance(value, str) and ("." in value or "domain" in node):
                return True
        return any(_invokes_a_service(value, depth + 1) for value in node.values())
    if isinstance(node, list):
        return any(_invokes_a_service(item, depth + 1) for item in node)
    return False


# What a refused person is told. `detail` beside it stays a diagnostic for the
# deny log: it names commands, tiers and entity ids, which is noise to the
# person reading it and an existence oracle to anyone probing.
#
# Deliberately vague about *why*. "Your role does not include that screen" and
# "you cannot control that" are both answers a restricted user can act on --
# ask whoever runs the house -- without describing the shape of the policy.
USER_MESSAGES = {
    REASON_TIER: "That is a Home Assistant setting your role does not include.",
    REASON_APP: "Your role does not include that screen.",
    REASON_RESOURCE: "You do not have permission to do that.",
    REASON_UNBOUNDED: "Your role does not allow that action.",
    REASON_DEGRADED: (
        "Access control cannot check permissions right now, so this was "
        "refused. Ask an administrator to check the logs."
    ),
}
DEFAULT_USER_MESSAGE = "You do not have permission to do that."


# Selects, and the services that move them. `select_option` names the option it
# wants; the cycling four do not name one at all and would walk to any option in
# the list, which is the same reach by another route.
SELECT_DOMAINS = frozenset({"input_select", "select"})
CHOOSE_SERVICE = "select_option"
CYCLE_SERVICES = frozenset(
    {"select_next", "select_previous", "select_first", "select_last"}
)
# Rewrites the list of options itself, so a rule naming permitted options could
# be satisfied by first making the forbidden one permitted.
REWRITE_SERVICE = "set_options"


def _select_services(node: Any, depth: int = 0) -> "list[tuple[str, str]]":
    """Return every (domain, service) on a select that a payload invokes.

    Walked rather than read off the top level, because `execute_script` carries
    its calls in a sequence and a role allowed to run one could otherwise put
    the call it wanted inside it.
    """
    if depth > MAX_WALK_DEPTH:
        return [("", "")]
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key in SERVICE_KEYS:
            value = node.get(key)
            if not isinstance(value, str):
                continue
            domain, _, service = value.partition(".")
            if not service:
                domain, service = str(node.get("domain") or ""), value
            if domain in SELECT_DOMAINS:
                found.append((domain, service))
        for value in node.values():
            found.extend(_select_services(value, depth + 1))
    elif isinstance(node, list):
        for item in node:
            found.extend(_select_services(item, depth + 1))
    return found


def _requested_options(node: Any, depth: int = 0) -> set[str]:
    """Return every value a payload offers as the option to select."""
    if depth > MAX_WALK_DEPTH:
        return set()
    found: set[str] = set()
    if isinstance(node, dict):
        option = node.get("option")
        if isinstance(option, str):
            found.add(option)
        for value in node.values():
            found |= _requested_options(value, depth + 1)
    elif isinstance(node, list):
        for item in node:
            found |= _requested_options(item, depth + 1)
    return found


@dataclass(slots=True)
class Decision:
    """The verdict on one request, and why."""

    allowed: bool
    reason: str = ""
    detail: str = ""
    # What the person is shown. Defaulted from `reason` rather than written at
    # each refusal, so a gate added later cannot leak its diagnostic by anyone
    # forgetting to set this.
    message: str = ""
    # Entities the request named, for the deny log and for response filtering.
    resources: list[str] = None  # type: ignore[assignment]
    filter_response: bool = False

    def __post_init__(self) -> None:
        """Default the resource list and the message shown to the person."""
        if self.resources is None:
            self.resources = []
        if not self.allowed and not self.message:
            self.message = USER_MESSAGES.get(self.reason, DEFAULT_USER_MESSAGE)


# How an entity says which other entities it acts on. Every group platform
# publishes its members as `entity_id`, and so does a stored scene -- the list
# of what it puts back. `group_members` is the same thing for a speaker group.
MEMBER_ATTRIBUTES = ("entity_id", "group_members")


@callback
def _expand_members(hass: HomeAssistant, entities: set[str]) -> set[str]:
    """Add the entities that working a group or a scene reaches through it.

    Home Assistant expands an old-style `group.` entity before the service runs,
    which is why `expand_entity_ids` is enough for those. Nothing expands the
    rest: a group helper is an ordinary `light.` or `media_player.` entity whose
    own handler forwards the call to its members, and `scene.turn_on` puts back
    whatever the scene stored. Both happen inside Home Assistant, after this
    layer has already answered, so a member reachable that way was never judged
    -- and a light denied outright went off when the group it sits in was
    switched, a read-only select took a new value from a scene, and a read-only
    speaker took a new volume from the group above it.

    Read off the state rather than the registry because that is where every
    group platform, the old ones and the helpers alike, publishes its members,
    and a member that is not in the state machine is not something the call can
    reach. Followed transitively, since a group can hold a group.
    """
    reached = set(entities)
    pending = list(entities)
    seen: set[str] = set()

    while pending:
        entity_id = pending.pop()
        if entity_id in seen:
            continue
        seen.add(entity_id)
        if (state := hass.states.get(entity_id)) is None:
            continue
        for attribute in MEMBER_ATTRIBUTES:
            value = state.attributes.get(attribute)
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, (list, tuple, set)):
                continue
            for member in value:
                if (
                    isinstance(member, str)
                    and member not in reached
                    and hass.states.get(member) is not None
                ):
                    reached.add(member)
                    pending.append(member)

    return reached


@callback
def expand_to_entities(hass: HomeAssistant, found: Extracted) -> set[str]:
    """Resolve every referenced resource to concrete entity ids.

    Ids that do not resolve in the matching registry are dropped rather than
    treated as denied resources. A `device_id` in a Z-Wave payload is a Z-Wave
    node id, not a Home Assistant device -- guessing otherwise would deny
    unrelated commands. Those commands are covered by the tier gate instead.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)

    entities = set(found.entities)

    for device_id in found.devices:
        if dev_reg.async_get(device_id) is None:
            continue
        entities.update(
            entry.entity_id
            for entry in er.async_entries_for_device(
                ent_reg, device_id, include_disabled_entities=True
            )
        )

    areas = set(found.areas)
    for floor_id in found.floors:
        areas.update(area.id for area in ar.async_entries_for_floor(area_reg, floor_id))

    for area_id in areas:
        if area_reg.async_get_area(area_id) is None:
            continue
        entities.update(
            entry.entity_id for entry in er.async_entries_for_area(ent_reg, area_id)
        )
        for device in dr.async_entries_for_area(dev_reg, area_id):
            entities.update(
                entry.entity_id
                for entry in er.async_entries_for_device(
                    ent_reg, device.id, include_disabled_entities=True
                )
                if entry.area_id is None
            )

    for label_id in found.labels:
        entities.update(
            entry.entity_id for entry in er.async_entries_for_label(ent_reg, label_id)
        )
        for device in dr.async_entries_for_label(dev_reg, label_id):
            entities.update(
                entry.entity_id
                for entry in er.async_entries_for_device(
                    ent_reg, device.id, include_disabled_entities=True
                )
            )

    # Home Assistant expands group members server-side when a service targets a
    # group, so a denied entity reachable through a group must be checked here
    # too -- otherwise `lock.unlock` aimed at a group containing a denied lock
    # slips past, the group id being an allowed entity of its own. Expand last,
    # over the whole set, since a targeted area can itself contain a group. This
    # is the same helper the service framework uses, so the expansion matches.
    entities.update(group_helper.expand_entity_ids(hass, entities))

    # And the ones Home Assistant does not expand, which it reaches from inside
    # the entity instead. Last, and over the whole set, for the same reason.
    return _expand_members(hass, entities)


class Decider:
    """Applies the gates to inbound requests."""

    def __init__(
        self,
        hass: HomeAssistant,
        catalog: Catalog,
        filter_registry: FilterRegistry,
        recorder: "Recorder | None" = None,
    ) -> None:
        """Initialise the decider."""
        self._hass = hass
        self._catalog = catalog
        self._filters = filter_registry
        self._recorder = recorder

    @property
    def catalog(self) -> Catalog:
        """Return the catalogue this decider judges against.

        The proxy needs it on the way back as well as on the way in: whether a
        response came straight off disk is a question only the catalogue can
        answer, and the answer has to be the same one the request was judged
        with. Handing it out here keeps the two halves on one catalogue instead
        of giving the proxy a second reference that could drift out of step.
        """
        return self._catalog

    @callback
    def is_recording(self, permissions: Permissions) -> bool:
        """Return True if a recording covers this user.

        The proxy needs this on the way back as well as on the way in. A
        recording allows every request and filters no response, and the two
        halves have to agree: allowing the request and then filtering the reply
        against rules the recording is meant to be suspending shows the person
        an empty Home Assistant, which is nothing like the one they use.
        """
        if self._recorder is None:
            return False
        return self._recorder.for_permissions(permissions) is not None

    @callback
    def _resource_message(
        self, permissions: Permissions, denied: list[str], key: str
    ) -> str:
        """Say what was refused, in the words the person sees on their screen.

        Only entities the role may *see* are named. Someone refused control of
        the porch light already has it on their dashboard, so naming it tells
        them nothing they did not know and saves them guessing which tap failed.
        Naming one they cannot see would hand over the existence of a thing that
        is otherwise entirely hidden from them, so those stay anonymous.
        """
        names = []
        for entity_id in denied:
            if not permissions.check_entity(entity_id, POLICY_READ):
                continue
            state = self._hass.states.get(entity_id)
            friendly = state.attributes.get("friendly_name") if state else None
            names.append(str(friendly) if friendly else entity_id)

        verb = "control" if key == POLICY_CONTROL else "see"
        if not names:
            return f"You do not have permission to {verb} that."
        if len(names) == 1:
            return f"You do not have permission to {verb} {names[0]}."
        # Long lists help nobody; the count carries the same meaning.
        if len(names) > 3:
            return f"You do not have permission to {verb} {len(names)} of those."
        return (
            f"You do not have permission to {verb} "
            f"{', '.join(names[:-1])} or {names[-1]}."
        )

    @callback
    def decide(
        self,
        permissions: Permissions,
        kind: str,
        name: str,
        payload: dict[str, Any],
        query: "Mapping[str, str] | None" = None,
    ) -> Decision:
        """Return the verdict for one request."""
        # A role being recorded is unrestricted while the recording runs, and
        # every request is noted instead of judged. It sits above every gate
        # deliberately, the pass-through below included: a recording that only
        # saw what the role already allows would tell nobody anything, and a
        # recording is itself a temporary grant of full access -- so the role
        # most worth recording is one that already has it, and short-circuiting
        # first is how a recording came to note nothing at all.
        if self._recorder is not None and (
            recording := self._recorder.for_permissions(permissions)
        ):
            return self._observe(recording, kind, name, payload, query)

        # 1. Pass-through. Owner, system users and full-access roles skip every
        #    parse, which is what keeps the proxy cheap for administrators.
        if permissions.full_access:
            return Decision(allowed=True)

        # If tier derivation has stopped working, every command would look
        # unrestricted. Refuse rather than fail open.
        if self._catalog.degraded:
            return Decision(
                allowed=False,
                reason=REASON_DEGRADED,
                detail="permission derivation is not working on this HA version",
            )

        # 2. Tier gate. Covers everything Home Assistant already marks
        #    require_admin without naming a single command. REST routes are
        #    derived separately -- looking a path up in the websocket catalogue
        #    would make every request unknown, and therefore admin.
        method, path = self._split_http(name) if kind == KIND_HTTP else ("", "")
        tier = (
            self._catalog.tier_for_request(method, path)
            if kind == KIND_HTTP
            else self._catalog.tier_for(name, payload)
        )
        dashboard_edit = self._dashboard_edit_allowed(permissions, kind, name, payload)
        # Only the layout save is bounded by the edit grant. Keep the usual
        # resource and mutation checks for all other dashboard commands.
        dashboard_bound = dashboard_edit and name == "lovelace/config/save"
        if not permissions.tier_allowed(name, tier) and not dashboard_edit:
            return Decision(
                allowed=False,
                reason=REASON_TIER,
                detail=f"role does not permit {tier}-tier request {name!r}",
            )

        # 2b. App gate. Hiding an app from the sidebar is cosmetic on its own --
        #     the address bar still works -- so the ways into a denied one are
        #     refused as well.
        if (
            app_decision := self._decide_app(permissions, kind, name, payload)
        ) is not None:
            return app_decision

        # 2c. A template reports which entities it read, but not which
        #     attributes -- so a role that withholds any cannot let one through.
        if permissions.hides_attributes and _reads_attributes(payload):
            return Decision(
                allowed=False,
                reason=REASON_UNBOUNDED,
                detail=(
                    "a template that reads attributes cannot be checked against "
                    "a role that withholds them"
                ),
            )

        # 2d. The same attributes, read by name instead of through a template.
        if permissions.hides_attributes:
            for entity_id, attribute in _named_attributes(payload):
                if permissions.attribute_hidden(entity_id, attribute):
                    return Decision(
                        allowed=False,
                        reason=REASON_UNBOUNDED,
                        detail=(
                            f"request reads attribute {attribute!r} of "
                            f"{entity_id}, which the role withholds"
                        ),
                    )

        found = extract(payload)
        if kind == KIND_HTTP:
            # A path parameter is a resource reference the body never carries.
            for key, value in self._catalog.path_resources(method, path).items():
                self._merge_named_resource(found, key, value)
            # So is a query parameter. `?filter_entity_id=lock.front` names its
            # own target, and with `minimal_response` the entity id appears only
            # on the first history sample, so the response filter cannot recover
            # what the request gave away.
            for key, value in (query or {}).items():
                self._merge_query_resource(found, key, value)
        entities = expand_to_entities(self._hass, found)
        # A payload can also name an entity where no resource key reaches: as a
        # mapping key, which is how `scene.apply` says which states to
        # reproduce, or in the tail of a `media-source://` URI. Only the
        # registry can tell either from an ordinary string, so these are
        # confirmed against it rather than assumed -- and they are added to the
        # check without counting as a bound, so a payload that names nothing a
        # schema recognises stays unbounded.
        entities |= entity_ids_in(payload, self._entity_exists)
        if kind == KIND_HTTP:
            # And an integration's own route names its own things: Frigate asks
            # for `/recording/{camera}/...`, which is `camera.bedroom` spelled
            # the way that integration spells it. Same resolution, same registry
            # confirmation, so a segment naming nothing costs a failed lookup.
            entities |= entity_ids_in(
                self._catalog.path_variables(method, path), self._entity_exists
            )
        # Putting an entity on a dashboard shows it; it confers no control. So a
        # dashboard-edit save asks only that every entity it names be readable.
        if dashboard_bound:
            key = POLICY_READ
        else:
            key = (
                POLICY_CONTROL
                if self._is_mutation(kind, name, payload)
                else POLICY_READ
            )
        # A role holding the templates capability may render a template even
        # when its payload carries something that looks service-shaped. Custom
        # cards put arbitrary keys in `variables`, and `_invokes_a_service`
        # reads those as a call, which classified this read as a mutation and
        # refused it as unbounded. `render_template` is judged by its response:
        # every result reports the entities the render actually read, and the
        # filter narrows them to what the role may see. The read gates below
        # still run, attribute hiding included.
        template_read = (
            kind == KIND_WS
            and name == "render_template"
            and permissions.allows_unbounded_templates
        )
        mutation = self._is_mutation(kind, name, payload) and not template_read
        key = POLICY_CONTROL if mutation else POLICY_READ

        # 3. Resource gate. Every entity the request names must be permitted.
        #    A read of the recorded past is the one read a grant widens: an
        #    entity a role may see the trend or the timeline of, without being
        #    able to read its live state, must pass here or the grant never
        #    reaches the response filter. A grant only ever adds read-shaped
        #    access, so it applies to reads alone -- a mutation is judged by
        #    `check_entity` as before.
        widened = _widened_by(kind, name) if key == POLICY_READ else None
        denied = sorted(
            entity_id
            for entity_id in entities
            if not permissions.check_entity(entity_id, key)
            and not (
                widened is not None
                and permissions.past_allowed(widened.section, entity_id)
            )
        )
        if denied:
            return Decision(
                allowed=False,
                reason=REASON_RESOURCE,
                detail=f"no {key} access to {', '.join(denied[:5])}",
                message=self._resource_message(permissions, denied, key),
                resources=denied,
            )

        # 3b. Choice gate. A role may be allowed to work a select without
        #     being allowed to choose every option on it -- "these people may
        #     put their own name on the announcer, and nobody else's".
        if (
            choice_decision := self._decide_choices(
                permissions,
                payload,
                entities,
                self._catalog.path_service(method, path) if kind == KIND_HTTP else None,
            )
        ) is not None:
            return choice_decision

        # 4. Boundedness. A payload that names nothing, or that carries a
        #    template, does not constrain its own command.
        #
        #    Except a save under a per-dashboard edit grant, which is bounded by
        #    the dashboard it names: it changes that one layout and nothing else.
        #    Lovelace names entities under its own `entity`/`entities` keys, which
        #    no resource walk recognises, so a real dashboard always looked like
        #    a mutation naming nothing (upstream #102); and a Jinja template in a
        #    card is only stored here, to be rendered later under the viewer's own
        #    permissions by `render_template`, which is gated on its own. The
        #    entities the config does name were checked for read in step 3.
        if not dashboard_bound and not is_bounded(found):
            # A service call that names no entity is not unbounded, it is bound
            # by the service. `persistent_notification.create`, `notify.*` and
            # `homeassistant.restart` all target nothing, and refusing the lot
            # left a role unable to make a notification.
            if not template_read and (
                service_decision := self._decide_service(
                    permissions,
                    payload,
                    self._catalog.path_service(method, path)
                    if kind == KIND_HTTP
                    else None,
                )
            ) is not None:
                return service_decision

            if mutation:
                return Decision(
                    allowed=False,
                    reason=REASON_UNBOUNDED,
                    detail=f"{name!r} mutates without naming what it affects",
                )
            if found.templated and not self._filters.has(name):
                # A template reaches past whatever its request names, so it can
                # only be allowed where the response says what it actually read.
                # `render_template` reports that in every result it streams; a
                # template smuggled into another command's payload does not, and
                # stays refused.
                return Decision(
                    allowed=False,
                    reason=REASON_UNBOUNDED,
                    detail=(
                        f"{name!r} carries a template, whose reach is not limited "
                        "to the entities named"
                    ),
                )
            # Otherwise it is a read that named nothing, which is the ordinary
            # case: `get_panels`, `person/list`, `energy/info` and most of a
            # frontend's boot sequence. Allow it and filter the response --
            # leakage from a read is in the response by definition, and a
            # payload carrying nothing resource-shaped has nothing to leak.
            #
            # Requiring an explicit response filter here instead was tried, to
            # catch commands like `conversation/process` that act on free text.
            # It denied 17 of the 27 commands a real frontend issues on load, so
            # those few are named in the predefined roles' tier denials, where an
            # administrator can see and change them.

        return Decision(allowed=True, resources=sorted(entities), filter_response=True)

    @callback
    def _dashboard_edit_allowed(
        self,
        permissions: Permissions,
        kind: str,
        name: str,
        payload: dict[str, Any],
    ) -> bool:
        """Return True if a per-dashboard edit grant covers this command.

        Scoped tightly to the handful of commands a dashboard's own layout is
        changed through, matched the same way the "dashboards" capability
        matches them -- so a role granted one dashboard cannot use the same
        override to reach something else that merely shares no other gate.
        Only the dashboard the command actually names is consulted: holding
        one dashboard is not holding all of them.

        The grant raises a ceiling that is too low and never defeats an explicit
        deny: `dashboard_edit_allowed` only counts a role whose own deny globs do
        not match the command.
        """
        if kind != KIND_WS:
            return False
        if not any(
            fnmatch(name, pattern) for pattern in CAPABILITY_PATTERNS["dashboards"]
        ):
            return False
        url_path = payload.get("url_path")
        return isinstance(url_path, str) and permissions.dashboard_edit_allowed(
            name, url_path
        )

    @callback
    def _decide_app(
        self,
        permissions: Permissions,
        kind: str,
        name: str,
        payload: dict[str, Any],
    ) -> Decision | None:
        """Refuse a request that reaches into an app the role cannot see.

        Hiding an app from the sidebar is cosmetic on its own -- the address bar
        still works -- so the routes behind it are refused too. Three ways in,
        in order of precision:

        * the request names the app outright, which is how dashboards work:
          `lovelace/config` carries the dashboard's own `url_path`;
        * an add-on is reached through the Supervisor API, which names its slug;
        * anything else, by the convention that an app's data comes from
          commands sharing its name.
        """
        denied = [
            app
            for app in self._catalog.apps()
            if not permissions.app_allowed(app["url_path"])
        ]
        if not denied:
            return None

        for app in denied:
            if not self._app_named(app, kind, name, payload):
                continue
            # A role can deny the History or Logbook panel yet still be granted
            # the recorded past of specific entities. The panel stays hidden, but
            # its commands must reach the response filter rather than be refused
            # here, or the filter never runs and the grant is dead letter.
            if (grant := PAST_GRANT_BY_PANEL.get(app["url_path"])) is not None and (
                permissions.grants_any_past(grant.section)
            ):
                continue
            what = f"the {app['title']} add-on" if app.get("addon") else app["title"]
            return Decision(
                allowed=False, reason=REASON_APP, detail=f"no access to {what}"
            )
        return None

    @callback
    def _app_named(
        self, app: dict[str, Any], kind: str, name: str, payload: dict[str, Any]
    ) -> bool:
        """Return True if a request reaches into one app.

        Kept apart from the decision because a recording needs the same answer
        for the opposite purpose: to note which app was opened rather than to
        refuse it. Two copies of this that had to agree would be the defect,
        not the duplication.
        """
        url_path = app["url_path"]

        named = payload.get("url_path")
        if isinstance(named, str) and named == url_path:
            return True

        if slug := app.get("addon"):
            # The dedicated ingress commands name the add-on in a field of its
            # own; read only there, every other command keeps its endpoint rule.
            if kind == KIND_WS and name.startswith(INGRESS_COMMAND_PREFIX):
                return payload.get("slug") == slug
            endpoint = payload.get("endpoint")
            return isinstance(endpoint, str) and f"/{slug}" in endpoint

        # Dashboards all share the `lovelace/` commands, so the prefix rule
        # would take every dashboard down with one of them. They are covered by
        # the `url_path` check above instead -- and over REST, where the
        # dashboard is named in the path rather than the payload.
        if app.get("kind") == DASHBOARD_KIND:
            if kind == KIND_HTTP:
                _, _, path = name.partition(" ")
                rest_prefix = "/api/lovelace/dashboard/"
                if path.startswith(rest_prefix):
                    return path[len(rest_prefix) :].split("/", 1)[0] == url_path
            return False

        prefix = url_path.replace("-", "_")
        if kind != KIND_HTTP and name.startswith(f"{prefix}/"):
            # `config/` is not the Settings panel's own namespace, it is Home
            # Assistant's namespace for every registry, and the area, device,
            # entity and floor lists behind it are what any dashboard reads
            # before it can draw anything at all. Denying Settings emptied the
            # whole interface. So for this one panel the convention is narrowed
            # to requests that change something; its reads are filtered like any
            # other, and the tier gate already refuses the administrative half
            # outright.
            return url_path != CONFIG_PANEL or self._is_mutation(kind, name, payload)
        return False

    @callback
    def apps_named(
        self, kind: str, name: str, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Return every app a request reaches into, denied or not."""
        return [
            app
            for app in self._catalog.apps()
            if self._app_named(app, kind, name, payload)
        ]

    @callback
    def _decide_service(
        self,
        permissions: Permissions,
        payload: dict[str, Any],
        called: "tuple[str, str] | None" = None,
    ) -> Decision | None:
        """Judge a service call that named no entity, or None if not one.

        The service itself is the bound. Home Assistant already records which
        services it considers administrative, so that is read rather than
        listed; anything else is allowed to a role that may control the domain
        -- unless the service names its own target, which is the script case
        below and the more precise answer where it applies.

        `called` carries the service a REST path names, since `POST
        /api/services/script/night_lights` puts it in the URL rather than in the
        body. Without it the same call was bounded over the websocket and
        unbounded over REST, so an agent driving the HTTP API could not run a
        script the person who set it up had granted.
        """
        if called is not None:
            domain, service = called
            # A REST body *is* the service data, so a resource named in it is
            # named at the top level. One that names any is not this shape: the
            # resource gate has already seen it, or -- for `entity_id: all` --
            # has deliberately let it stand as unbounded.
            if payload.get("target") or any(key in payload for key in RESOURCE_KEYS):
                return None
        else:
            domain = payload.get("domain")
            service = payload.get("service")
            if not isinstance(domain, str) or not isinstance(service, str):
                return None
            service_data = payload.get("service_data")
            if payload.get("target") or (
                isinstance(service_data, dict) and service_data.get("entity_id")
            ):
                return None

        named = f"{domain}.{service}"
        if self._catalog.service_is_admin_only(domain, service):
            if not permissions.tier_allowed(named, TIER_ADMIN):
                return Decision(
                    allowed=False,
                    reason=REASON_TIER,
                    detail=(f"{domain}.{service} is an administrative service"),
                )
            return Decision(allowed=True, filter_response=True)

        # A role may forbid a service Home Assistant does not consider
        # administrative -- one that names no entity, so nothing else here would
        # catch it. Asked at the lowest tier, so the ranked comparison passes
        # and only an explicit rule decides: a denial refuses, an allowance
        # grants, and a role that says nothing about it is unaffected.
        if not permissions.tier_allowed(named, TIER_OPEN):
            return Decision(
                allowed=False,
                reason=REASON_TIER,
                detail=f"role does not permit the {named} action",
            )

        # A service can name its own target instead of taking one. Home
        # Assistant registers `script.night_lights` for the script entity of
        # that name -- which is what a dashboard button and an automation both
        # call -- and a notifier gets a service per notifier the same way. The
        # call carries no target, but the entity is right there in the service
        # name, so that entity is the bound and answers for the call.
        #
        # Without this the domain probe answered instead, and a role granted
        # one script could not run it: granting a script meant granting every
        # script, which is not what the person ticking one box asked for.
        if (target := self._entity_behind(domain, service)) is not None:
            if not permissions.check_entity(target, POLICY_CONTROL):
                return Decision(
                    allowed=False,
                    reason=REASON_RESOURCE,
                    detail=f"no {POLICY_CONTROL} access to {target}",
                    message=self._resource_message(
                        permissions, [target], POLICY_CONTROL
                    ),
                    resources=[target],
                )
            return Decision(allowed=True, resources=[target], filter_response=True)

        # Writing to the log changes nothing in the house, and core lets any
        # signed-in user do it. Checked after the tier gate, so a role that
        # denies it outright still wins.
        if named in WRITES_ONLY_TO_THE_LOG:
            return Decision(allowed=True, filter_response=True)

        # The probe is never a real entity; it makes the domain-level rule in
        # the policy answer for a call that names no particular one.
        if not permissions.check_entity(f"{domain}.{DOMAIN_PROBE}", POLICY_CONTROL):
            return Decision(
                allowed=False,
                reason=REASON_RESOURCE,
                detail=f"no control access to the {domain} domain",
            )
        return Decision(allowed=True, filter_response=True)

    @callback
    def _entity_behind(self, domain: Any, service: Any) -> str | None:
        """Return the entity a service is named after, if it is named after one.

        Kept in one place because a recording needs the same answer for the
        opposite purpose: to write the script down rather than to judge it. Two
        copies that had to agree would leave a recorded role unable to press the
        button it was recorded pressing.
        """
        if not isinstance(domain, str) or not isinstance(service, str):
            return None
        entity_id = f"{domain}.{service}"
        return entity_id if self._entity_exists(entity_id) else None

    @callback
    def _decide_choices(
        self,
        permissions: Permissions,
        payload: dict[str, Any],
        entities: set[str],
        called: "tuple[str, str] | None" = None,
    ) -> "Decision | None":
        """Refuse a select the role may work but may not set to this option.

        Entity permission is the wrong granularity for a select whose options
        are people. Control of `input_select.announcing` is control of every
        name on it, and a role that may announce for one person should not be
        able to announce as another. So a rule narrows the options rather than
        the entity, and the entity grant stays what it was.

        Three ways to reach an option, and all three are judged. `select_option`
        names the one it wants. The cycling four name none and would walk to any
        option in the list, so they are refused outright for a covered entity --
        there is no way to tell where they will land without tracking the
        entity's current position, and guessing would be guessing in the
        permissive direction. `set_options` rewrites the list itself, which
        would let a forbidden option be made permitted first.

        Judged against every covered entity the payload names rather than
        matching each call to its own target: a payload naming two selects and
        one option is asking for that option on both as far as anything here
        can tell, and refusing is the direction to be wrong in.

        `called` is the service a REST path names. `POST
        /api/services/input_select/select_option` is the same request as a
        `call_service` command with the two halves of the name in the URL,
        where walking the body cannot reach them -- and a gate that read only
        the body let one curl choose any option a role was refused.
        """
        if not permissions.restricts_options:
            return None
        calls = _select_services(payload)
        if called is not None and called[0] in SELECT_DOMAINS:
            calls.append(called)
        if not calls:
            return None

        covered = {
            entity_id: allowed
            for entity_id in entities
            if (allowed := permissions.options_allowed(entity_id)) is not None
        }
        if not covered:
            return None

        services = {service for _, service in calls}
        blocked = services & (CYCLE_SERVICES | {REWRITE_SERVICE})
        if blocked:
            return Decision(
                allowed=False,
                reason=REASON_RESOURCE,
                detail=(
                    f"{', '.join(sorted(blocked))} can reach any option on "
                    f"{', '.join(sorted(covered))}"
                ),
                message="You can only choose certain options there.",
                resources=sorted(covered),
            )

        if CHOOSE_SERVICE not in services:
            return None

        permitted = set.intersection(*covered.values()) if covered else set()
        if refused := sorted(_requested_options(payload) - permitted):
            return Decision(
                allowed=False,
                reason=REASON_RESOURCE,
                detail=f"option {', '.join(refused)} not permitted on "
                f"{', '.join(sorted(covered))}",
                message="You can only choose certain options there.",
                resources=sorted(covered),
            )
        return None

    @callback
    def _observe(
        self,
        recording: "Recording",
        kind: str,
        name: str,
        payload: dict[str, Any],
        query: "Mapping[str, str] | None",
    ) -> Decision:
        """Note what a request needed and allow it.

        The same extraction the resource gate runs, used to write down rather
        than to refuse. Nothing is filtered on the way back either -- a
        recording that trimmed the response would be recording a smaller Home
        Assistant than the one the person is actually using.
        """
        found = extract(payload)
        method, path = self._split_http(name) if kind == KIND_HTTP else ("", "")
        if kind == KIND_HTTP:
            for key, value in self._catalog.path_resources(method, path).items():
                self._merge_named_resource(found, key, value)
            for key, value in (query or {}).items():
                self._merge_query_resource(found, key, value)

        entities = expand_to_entities(self._hass, found)
        entities |= entity_ids_in(payload, self._entity_exists)
        # A service named after an entity *is* that entity: someone pressing a
        # script button sends nothing else the extractor can see, so without
        # this the recording would not write the script down and the role built
        # from it could not press the button it was recorded pressing.
        called = self._catalog.path_service(method, path) if kind == KIND_HTTP else None
        domain, service = called or (payload.get("domain"), payload.get("service"))
        if (target := self._entity_behind(domain, service)) is not None:
            entities.add(target)

        key = POLICY_CONTROL if self._is_mutation(kind, name, payload) else POLICY_READ
        for entity_id in entities:
            recording.note_entity(entity_id, key)

        for app in self.apps_named(kind, name, payload):
            recording.apps.add(app["url_path"])

        tier = (
            self._catalog.tier_for_request(method, path)
            if kind == KIND_HTTP
            else self._catalog.tier_for(name)
        )
        if tier == TIER_ADMIN:
            for capability, patterns in CAPABILITY_PATTERNS.items():
                if any(fnmatch(name, pattern) for pattern in patterns):
                    recording.capabilities.add(capability)

        return Decision(allowed=True, resources=sorted(entities))

    @callback
    def _entity_exists(self, entity_id: str) -> bool:
        """Return True if an entity id names something on this instance.

        The registry is consulted as well as the state machine, so a disabled or
        not-yet-loaded entity is still recognised rather than read as an
        ordinary string.
        """
        return (
            self._hass.states.get(entity_id) is not None
            or er.async_get(self._hass).async_get(entity_id) is not None
        )

    @staticmethod
    @callback
    def _split_http(name: str) -> tuple[str, str]:
        """Split a `"METHOD /path"` request name."""
        method, _, path = name.partition(" ")
        return method.upper(), path or "/"

    @staticmethod
    @callback
    def _merge_named_resource(found: Extracted, key: str, value: str) -> None:
        """Fold a resource named in the URL into the extracted set."""
        found.buckets[RESOURCE_KEYS[key]].add(value.lower())

    @staticmethod
    @callback
    def _merge_query_resource(found: Extracted, key: str, value: str) -> None:
        """Fold a resource named in the query string into the extracted set.

        Home Assistant spells some of these differently in query strings than in
        bodies, so the recognised names are normalised rather than assumed.
        """
        normalised = QUERY_RESOURCE_ALIASES.get(key, key)
        if (kind := RESOURCE_KEYS.get(normalised)) is None:
            return
        for item in value.split(","):
            if cleaned := item.strip().lower():
                found.buckets[kind].add(cleaned)

    @callback
    def _is_mutation(self, kind: str, name: str, payload: dict[str, Any]) -> bool:
        """Return True if a request changes state rather than reading it."""
        if kind == KIND_HTTP:
            return name.split(" ", 1)[0].upper() not in ("GET", "HEAD", "OPTIONS")

        if (info := self._catalog.info_for(name)) is not None and info.is_write:
            return True
        # `call_service` is the mutation with no write-shaped name, and
        # `execute_script` hides the same shape inside a sequence -- checking
        # only the top level asked for READ access to entities it then controls.
        return _invokes_a_service(payload)
