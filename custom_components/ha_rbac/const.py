"""Constants for the RBAC access control integration."""

from typing import TYPE_CHECKING, Final

from homeassistant.util.hass_dict import HassKey

if TYPE_CHECKING:
    from .models import RbacData

DOMAIN: Final = "ha_rbac"

STORAGE_KEY: Final = "ha_rbac.roles"
STORAGE_VERSION: Final = 1

CONF_PROXY_PORT: Final = "proxy_port"
CONF_BIND_ADDRESS: Final = "bind_address"
CONF_UPSTREAM_HOST: Final = "upstream_host"
CONF_UPSTREAM_PORT: Final = "upstream_port"
# Whether this integration moves Home Assistant's own listener for you.
CONF_MANAGE_HTTP: Final = "manage_http"
# Put Home Assistant back where it was if this integration is removed or
# disabled. On by default: leaving it on loopback with nothing in front of it
# takes the instance off the network entirely.
CONF_RESTORE_ON_REMOVAL: Final = "restore_network_on_removal"
DEFAULT_RESTORE_ON_REMOVAL: Final = True

LOOPBACK_BIND_WARNING: Final = (
    "The proxy is set to answer only on this machine while also moving Home "
    "Assistant here, so nothing on the network reaches either unless a reverse "
    "proxy or tunnel on this host forwards to it. If there is no such thing in "
    "front, use 0.0.0.0 to answer on every interface."
)
# What the HTTP config looked like before the move, recorded on the config entry
# at the moment it is staged. Without it there is nothing to put back.
DATA_PREVIOUS_HTTP: Final = "previous_http"

DEFAULT_PROXY_PORT: Final = 8123
DEFAULT_BIND_ADDRESS: Final = "0.0.0.0"
DEFAULT_UPSTREAM_HOST: Final = "127.0.0.1"
DEFAULT_UPSTREAM_PORT: Final = 8124

PANEL_URL_PATH: Final = "rbac"
STATIC_URL_PATH: Final = "/ha_rbac_static"

EVENT_RBAC_DENIED: Final = "rbac_denied"
DENYLOG_SIZE: Final = 500

# Tiers, ordered least to most privileged. Derived from HA's own decorators;
# never enumerated per command.
TIER_OPEN: Final = "open"
TIER_USER: Final = "user"
TIER_ADMIN: Final = "admin"
TIER_ORDER: Final = (TIER_OPEN, TIER_USER, TIER_ADMIN)

# Predefined role ids. system_generated, not editable, but cloneable.
ROLE_ADMIN: Final = "admin"
ROLE_EDITOR: Final = "editor"
ROLE_USER: Final = "user"
ROLE_READ_ONLY: Final = "read_only"

# A capability for dashboards and phones rather than Home Assistant's Settings
# pages. Custom cards render templates, the Companion app fires events, and the
# notification bell subscribes over the websocket. Each request is refused today
# for a different reason -- a withheld namespace, a boundedness rule that
# mistakes a template for a mutation, and an administrative tier -- so they are
# grouped here rather than left to be granted one raw glob at a time.
CAPABILITY_TEMPLATES: Final = "templates"

# Named parts of the administrative surface, so that granting one does not mean
# writing a glob. The commands themselves are still derived -- this only says
# which of them belong together under a name an administrator recognises,
# because a role editor offering four hundred command names is not a role
# editor.
#
# Patterns match the same request name the tier gate sees: a websocket command,
# or `"METHOD /path"` for REST, which is why the ones with a space in them match
# a URL. A namespace nobody has grouped stays behind the `admin` ceiling, which
# is the conservative direction -- it is withheld rather than handed out.
CAPABILITIES: Final = (
    {
        "id": "automations",
        "title": "Automations",
        "description": "Create, edit, debug and run automations and blueprints.",
        "patterns": (
            "automation/*",
            "blueprint/*",
            "trace/*",
            "validate_config",
            "test_condition",
            "subscribe_trigger",
            "subscribe_condition",
            "execute_script",
            "* /api/config/automation/config/*",
        ),
    },
    {
        "id": "scripts",
        "title": "Scripts",
        "description": "Create and edit scripts.",
        "patterns": ("script/*", "* /api/config/script/config/*"),
    },
    {
        "id": "scenes",
        "title": "Scenes",
        "description": "Create and edit scenes.",
        "patterns": ("scene/*", "* /api/config/scene/config/*"),
    },
    {
        "id": "dashboards",
        "title": "Dashboards",
        "description": (
            "Create, edit and delete dashboards. Loading custom resources into "
            "everyone's frontend stays with administrators."
        ),
        # `lovelace/resources/*` is deliberately absent: a resource is
        # JavaScript loaded into every browser including an owner's, so granting
        # it hands over a good deal more than dashboards.
        # The frontend reads the same config over REST
        # (`GET /api/lovelace/dashboard/<url_path>`); without the REST spelling
        # the capability grants the data over one transport and refuses it over
        # the other.
        "patterns": (
            "lovelace/config/*",
            "lovelace/dashboards/*",
            "* /api/lovelace/dashboard/*",
        ),
    },
    {
        "id": "helpers",
        "title": "Helpers",
        "description": "Create and edit helpers, timers, schedules and tags.",
        "patterns": (
            "input_boolean/*",
            "input_button/*",
            "input_datetime/*",
            "input_number/*",
            "input_select/*",
            "input_text/*",
            "counter/*",
            "timer/*",
            "schedule/*",
            "image/*",
            "tag/*",
        ),
    },
    {
        "id": "organisation",
        "title": "Areas, floors and labels",
        "description": "Rename and rearrange how the house is organised.",
        "patterns": (
            "config/area_registry/*",
            "config/floor_registry/*",
            "config/label_registry/*",
            "config/category_registry/*",
        ),
    },
    {
        "id": "devices",
        "title": "Devices and integrations",
        "description": "Add, configure and remove integrations, devices and entities.",
        "patterns": (
            "config_entries/*",
            "config/device_registry/*",
            "config/entity_registry/*",
            "diagnostics/*",
            "homeassistant/expose_entity*",
            "homeassistant/expose_new_entities/*",
            "* /api/config/config_entries/*",
        ),
    },
    {
        "id": "users",
        "title": "Users",
        "description": "Create users, change their passwords and delete them.",
        "patterns": ("config/auth/*", "config/auth_provider/*"),
    },
    {
        "id": "backups",
        "title": "Backups",
        "description": "Create, download and restore backups.",
        "patterns": ("backup/*",),
    },
    {
        "id": CAPABILITY_TEMPLATES,
        "title": "Templates and client tools",
        "description": (
            "Let dashboards and the Companion app render templates, subscribe "
            "to the notification bell, and fire events. Custom cards such as "
            "card_mod need this."
        ),
        # Deliberately exact. `persistent_notification/*` would hand over the
        # whole bell, including notifications the role was never refused, and
        # this capability exists to unblock the three requests named above. The
        # bell's `subscribe` command is not repeated here: it is a narrow
        # release from the Notifications capability, below.
        "patterns": ("render_template", "fire_event"),
        # The switch lives under Additional permissions rather than
        # Administration, because the job is done in a dashboard or on a phone.
        # Holding it must not report the user as an administrator, which would
        # offer every Settings page.
        "settings": False,
        "section": "additional",
    },
    {
        "id": "notifications",
        "title": "Notifications",
        "description": (
            "Read and dismiss the notifications in the bell. They are free text "
            "that integrations and automations write, and no entity list can "
            "narrow them, so a role gets none unless it holds this."
        ),
        "patterns": ("persistent_notification/*",),
        # Unlike the others this one is open to every role at the user tier, so
        # not holding it has to refuse it rather than merely not grant it.
        "default_deny": True,
    },
)

# What a role that neither holds a `default_deny` capability nor explicitly
# names one of its commands may not run.
WITHHELD_UNLESS_GRANTED: Final[dict[str, tuple[str, ...]]] = {
    capability["id"]: capability["patterns"]
    for capability in CAPABILITIES
    if capability.get("default_deny")
}

# Commands a capability releases from a namespace another capability owns.
# Kept out of `patterns` so that a command still belongs to one group in the
# editor: `persistent_notification/subscribe` is the bell's command, and the
# templates switch is allowed to unblock that one without claiming the bell.
CAPABILITY_RELEASES: Final[dict[str, tuple[str, ...]]] = {
    CAPABILITY_TEMPLATES: ("persistent_notification/subscribe",),
}

# The capabilities whose job is done in Home Assistant's Settings pages. Holding
# one is useless without the Settings sidebar, which the frontend shows only to
# a user it believes is an administrator. Notifications live in the bell, and
# templates and events live in the dashboard or the phone, so neither counts.
SETTINGS_CAPABILITIES: Final[frozenset[str]] = frozenset(
    capability["id"]
    for capability in CAPABILITIES
    if capability.get("settings", True) and not capability.get("default_deny")
)

# The patterns a capability actually stands for, including the narrow releases
# it is allowed to make from another group. The catalogue still lists only
# `patterns`, so a command keeps one owner in the editor.
CAPABILITY_PATTERNS: Final[dict[str, tuple[str, ...]]] = {
    capability["id"]: (
        *capability["patterns"],
        *CAPABILITY_RELEASES.get(capability["id"], ()),
    )
    for capability in CAPABILITIES
}

# Other names accepted for the same switch. A role stores capability names
# rather than the patterns they expand to, and a role written by a client that
# spelled this one differently must keep working. They are aliases rather than
# separate entries: the panel shows one switch, and each name reaches exactly
# the same three requests.
CAPABILITY_ALIASES: Final[dict[str, str]] = {
    CAPABILITY_TEMPLATES: CAPABILITY_TEMPLATES,
    "template": CAPABILITY_TEMPLATES,
    "render_template": CAPABILITY_TEMPLATES,
    "client_tools": CAPABILITY_TEMPLATES,
    "raw": CAPABILITY_TEMPLATES,
    "raw_access": CAPABILITY_TEMPLATES,
    "developer": CAPABILITY_TEMPLATES,
    "developer_tools": CAPABILITY_TEMPLATES,
    "api": CAPABILITY_TEMPLATES,
    "api_access": CAPABILITY_TEMPLATES,
}

# Role sections that grant reading an entity's recorded *past* without granting
# its live state: the trend on a chart, the timeline of what happened. Both work
# the same way, so they share one rule shape, one compiler and one union at the
# `Permissions` level, and the section name is what distinguishes them -- adding
# a third means naming it here and giving it a row in `decide.PAST_GRANTS`.
#
# A grant is additive and read-only. It can only ever widen reading, never
# control, and a denial still wins: the household-wide deny vetoes it outright,
# and within a role its own deny clause does. The section name is also the
# Home Assistant panel the grant belongs to, which is what lets a role hide the
# panel while still being handed one entity out of it.
GRANT_HISTORY: Final = "history"
GRANT_LOGBOOK: Final = "logbook"
GRANT_SECTIONS: Final[tuple[str, ...]] = (GRANT_HISTORY, GRANT_LOGBOOK)

# Resource keys the extractor collects. Each accepts str | list[str].
KEY_ENTITY: Final = "entity"
KEY_DEVICE: Final = "device"
KEY_AREA: Final = "area"
KEY_LABEL: Final = "label"
KEY_FLOOR: Final = "floor"

RESOURCE_KEYS: Final[dict[str, str]] = {
    "entity_id": KEY_ENTITY,
    "entity_ids": KEY_ENTITY,
    "device_id": KEY_DEVICE,
    "device_ids": KEY_DEVICE,
    "area_id": KEY_AREA,
    "area_ids": KEY_AREA,
    "label_id": KEY_LABEL,
    "label_ids": KEY_LABEL,
    "floor_id": KEY_FLOOR,
    "floor_ids": KEY_FLOOR,
}

# cv.entity_ids accepts these sentinels; "all" means the command is unbounded.
SENTINEL_ALL: Final = "all"
SENTINEL_NONE: Final = "none"

# An execute_script payload is attacker-controlled JSON, so the walk is capped.
MAX_WALK_DEPTH: Final = 12
MAX_WALK_NODES: Final = 5000

DATA_RBAC: "HassKey[RbacData]" = HassKey(DOMAIN)
# aiohttp routes cannot be removed, so the static path is registered once for
# the lifetime of the process rather than per config entry.
DATA_STATIC_PATH_REGISTERED: HassKey[bool] = HassKey(f"{DOMAIN}_static")
# The internal URL this integration set, so a later correction can tell its own
# work from a person's. Kept outside `DATA_RBAC` because it has to survive the
# unload that reads it: the value is put back as the entry goes away.
DATA_SET_INTERNAL_URL: HassKey[str] = HassKey(f"{DOMAIN}_internal_url")
