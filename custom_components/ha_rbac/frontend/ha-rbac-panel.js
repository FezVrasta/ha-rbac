/**
 * Admin panel for RBAC access control.
 *
 * A plain custom element with no build step: Lit is not reliably importable
 * from a custom panel without bundling, and this is small enough not to need it.
 * Home Assistant sets `hass`, `narrow` and `panel` as properties.
 *
 * The chrome and the controls are Home Assistant's own components rather than
 * hand-styled markup. `ha-top-app-bar-fixed` supplies the header, and because
 * its `navigationIcon` slot falls back to `ha-menu-button`, leaving that slot
 * empty is what gives a narrow screen its way back to the sidebar. Those
 * components live in chunks the frontend loads on demand, which is fine: an
 * element already in the DOM upgrades itself the moment its definition lands,
 * and `loadCardHelpers` is awaited first to pull the common ones in.
 *
 * The role editor presents a policy as a base level plus a list of exceptions,
 * because that is how people describe access out loud -- "they can see
 * everything except the locks". The stored shape is still a Home Assistant
 * policy; `readRules` and `writeRules` convert between the two, and anything
 * the rules cannot express stays editable as raw policy under Advanced.
 */

const ACCESS = [
  { value: "none", label: "No access" },
  { value: "read", label: "Read only" },
  { value: "control", label: "Read and control" },
];

// Red, blue, green: refused, allowed to look, allowed to touch. The stripe is
// the fastest way to read a list of exceptions, so it says the same thing the
// Access dropdown beside it says.
const TONE = { none: "deny", read: "read", control: "control", full: "control" };

const BASE = [
  { value: "none", label: "No access" },
  { value: "read", label: "Read only" },
  { value: "control", label: "Read and control" },
  // Distinct from "control": this is the policy Home Assistant itself treats as
  // unrestricted, and it lets the proxy skip filtering entirely. Collapsing it
  // into "control" would quietly cost a clone of Administrator that fast path.
  { value: "full", label: "Unfiltered" },
];

const LOCATION_MODES = [
  { value: "in", label: "Only while inside these zones" },
  { value: "not_in", label: "Only while outside these zones" },
];

// Where each kind of exception lives in a stored policy.
// The domains whose entities carry a list of options a rule can narrow. Kept
// in step with SELECT_DOMAINS in decide.py.
const SELECT_DOMAINS = ["input_select", "select"];

const TARGETS = [
  { value: "area_ids", label: "Areas", block: "entities", selector: { area: { multiple: true } } },
  { value: "domains", label: "Domains", block: "entities", selector: null },
  { value: "entity_ids", label: "Entities", block: "entities", selector: { entity: { multiple: true } } },
  { value: "device_ids", label: "Devices", block: "entities", selector: { device: { multiple: true } } },
  { value: "label_ids", label: "Labels", block: "root", selector: { label: { multiple: true } } },
  { value: "floor_ids", label: "Floors", block: "root", selector: { floor: { multiple: true } } },
];


// Home Assistant's own list of panels that are internal and are kept out of
// user-facing navigation. Nobody is choosing whether a role may open
// "notfound", so they are not offered.
const SYSTEM_PANELS = ["_my_redirect", "notfound", "app"];

// The panel is mounted here, and everything after it is ours to route on.
const PANEL_PATH = "/rbac";
const TABS = ["roles", "users", "denials", "settings"];

const DAYS = [
  { value: "mon", label: "Mon" },
  { value: "tue", label: "Tue" },
  { value: "wed", label: "Wed" },
  { value: "thu", label: "Thu" },
  { value: "fri", label: "Fri" },
  { value: "sat", label: "Sat" },
  { value: "sun", label: "Sun" },
];

// The reasons a request is refused, in words. One list so the Denials table
// and its filter chips read a denial the same way. Order is deliberate: the
// gates run roughly in this order, so the chips do too.
const REASONS = [
  ["tier", "Not allowed to use that command"],
  ["resource", "No access to that entity"],
  ["app", "No access to that dashboard, add-on or screen"],
  ["unbounded", "Request did not say what it would touch"],
  ["degraded", "Permission derivation unavailable"],
];
const REASON_LABELS = Object.fromEntries(REASONS);

// mdiClose, mdiPlus: inlined because @mdi/js is a build-time import.
const ICON_CLOSE =
  "M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z";

// Layout only. Anything that decides how a control looks is the component's
// own business, and restating it here is how a panel drifts out of step with
// the rest of Home Assistant.
const STYLES = `
  /* Home Assistant constrains its own settings pages rather than letting
     fields stretch across a wide monitor. */
  .wrap { max-width: 1040px; margin: 0 auto;
          padding: max(16px, var(--safe-area-inset-left)) 16px 64px; }
  .layout { display: grid; grid-template-columns: minmax(200px, 280px) 1fr; gap: 16px; align-items: start; }
  @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
  ha-card { margin-bottom: 16px; }
  .card-content { padding: 16px; }
  /* First-paint loading: centre a spinner with room around it, so an empty
     panel reads as loading rather than broken. */
  .loading { display: flex; flex-direction: column; align-items: center;
             justify-content: center; gap: 12px; padding: 64px 16px;
             color: var(--secondary-text-color); }
  .loading .hint { margin: 0; }
  .spinner { width: 40px; height: 40px; border-radius: 50%;
             border: 3px solid var(--divider-color);
             border-top-color: var(--primary-color);
             animation: rbac-spin 0.9s linear infinite; }
  @keyframes rbac-spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .spinner { animation-duration: 2.4s; } }
  h2 { margin: 0 0 4px; font-size: var(--ha-font-size-l, 1.15rem);
       font-weight: var(--ha-font-weight-medium, 500); }
  h3 { margin: 28px 0 4px; font-size: var(--ha-font-size-m, .95rem);
       font-weight: var(--ha-font-weight-medium, 500); }
  .hint { color: var(--secondary-text-color); font-size: var(--ha-font-size-s, .85rem);
          margin: 0 0 12px; line-height: 1.45; }
  .field { display: block; margin: 12px 0; }
  ha-input, ha-select, ha-selector { display: block; width: 100%; }
  .tabs { display: flex; gap: 4px; padding: 0 8px; overflow-x: auto; }
  .tabs button {
    background: none; border: 0; cursor: pointer; font: inherit;
    color: var(--app-header-text-color, #fff); opacity: .72;
    padding: 12px 16px; border-bottom: 2px solid transparent; white-space: nowrap;
  }
  .tabs button[aria-selected="true"] { opacity: 1; border-bottom-color: currentColor; }
  /* Keyboard focus has to be visible for arrow-key navigation to be usable;
     the mouse never lands here so a visible ring on focus is not noise. */
  .tabs button:focus-visible { opacity: 1; outline: 2px solid currentColor;
                               outline-offset: -2px; border-radius: 4px; }
  /* The picker is a control in its own right, wide enough to hold a list of
     entities, so it gets its own line rather than fighting the dropdowns for
     room. The dropdowns keep the top line, where their labels line up. */
  .rule {
    display: grid; gap: 12px; align-items: start;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 48px;
    grid-template-areas: "target detail remove" "picker picker picker";
    padding: 12px 0 12px 12px;
    border-inline-start: 2px solid transparent;
    border-bottom: 1px solid var(--divider-color);
  }
  .rule:last-child { border-bottom: 0; }
  .rule .f-target { grid-area: target; }
  .rule .f-detail { grid-area: detail; }
  .rule .f-remove { grid-area: remove; justify-self: end; }
  .rule .picker { grid-area: picker; min-width: 0; }
  @media (max-width: 700px) {
    .rule { grid-template-columns: minmax(0, 1fr) 48px;
            grid-template-areas: "target remove" "detail detail" "picker picker"; }
  }
  .rule.deny { border-inline-start-color: var(--error-color, #db4437); }
  .rule.read { border-inline-start-color: var(--info-color, #039be5); }
  .rule.control { border-inline-start-color: var(--success-color, #43a047); }
  /* What happens to everything the rows below do not name. Deliberately looks
     like a row and deliberately is not one: a setting shown where it takes
     effect beats one inferred from a control further up the page. */
  /* Same grid as a rule row, so the access it sets sits in the same column as
     the access on every row that overrides it. */
  .fallback { display: grid; gap: 12px; align-items: center;
              grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 48px;
              padding: 12px 0 12px 12px;
              border-inline-start: 2px dashed var(--divider-color);
              border-bottom: 1px solid var(--divider-color);
              color: var(--secondary-text-color); }
  .fallback .what { min-width: 0; }
  .fallback .value { font-weight: 500; color: var(--primary-text-color); }
  .fallback .note { display: block; margin-top: 2px;
                    font-size: var(--ha-font-size-s, .85rem); }
  /* Dashed, in the same colour: the rule the rows below are exceptions to. */
  .fallback.deny { border-inline-start-color: var(--error-color, #db4437); }
  .fallback.read { border-inline-start-color: var(--info-color, #039be5); }
  .fallback.control { border-inline-start-color: var(--success-color, #43a047); }
  .fallback ha-select { width: 100%; }
  @media (max-width: 700px) {
    .fallback { grid-template-columns: minmax(0, 1fr); }
  }
  /* The diagnostic under a denial's reason -- the exact command, tier or entity
     ids. Secondary to the plain sentence above it, and allowed to break
     anywhere, because a long REST path has no spaces to wrap on. */
  td .detail { display: block; margin-top: 2px; color: var(--secondary-text-color);
               font-size: var(--ha-font-size-s, .85rem); overflow-wrap: anywhere; }
  /* The "When" column is a short relative time and reads better unbroken; the
     full timestamp is on the cell's title. */
  td.nowrap, th.nowrap { white-space: nowrap; }
  /* The denials filter: a search field over a row of reason chips. The field
     takes the width it needs and the chips wrap under it on a narrow screen. */
  .denial-tools { display: flex; flex-direction: column; gap: 12px; margin: 4px 0 8px; }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .chip {
    font: inherit; font-size: var(--ha-font-size-s, .85rem); cursor: pointer;
    border: 1px solid var(--divider-color); border-radius: 16px;
    padding: 5px 12px; background: none; color: var(--primary-text-color);
  }
  .chip:hover { background: var(--secondary-background-color); }
  .chip[aria-pressed="true"] {
    background: var(--primary-color); color: var(--text-primary-color, #fff);
    border-color: var(--primary-color);
  }
  .actions { display: flex; gap: 8px; margin-top: 20px; flex-wrap: wrap; align-items: center; }
  .actions .spacer { flex: 1; }
  /* Unsaved changes: the Save button's label changes to "Save changes" and it
     gains weight, so the state is carried by text and not by colour alone. */
  ha-button.dirty { font-weight: 600; }
  /* The panel's own confirmation dialog. Home Assistant's dialog-box cannot be
     reached from a custom panel (the reasoning is on _confirm), so this is built
     here and themed from the same variables as everything else. */
  .modal-backdrop {
    position: fixed; inset: 0; z-index: 10; display: flex;
    align-items: center; justify-content: center; padding: 16px;
    background: rgba(0, 0, 0, .4);
  }
  .modal {
    background: var(--card-background-color, #fff);
    color: var(--primary-text-color);
    border-radius: var(--ha-border-radius-md, 8px);
    box-shadow: 0 8px 24px rgba(0, 0, 0, .3);
    padding: 20px; max-width: 420px; width: 100%;
  }
  .modal h2 { margin: 0 0 8px; }
  .modal p { margin: 0; color: var(--secondary-text-color); }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 20px; }
  .modal-actions ha-button.destructive { --mdc-theme-primary: var(--error-color, #db4437); }
  ul.roles { list-style: none; margin: 0; padding: 0; }
  ul.roles li {
    padding: 12px; border-radius: var(--ha-border-radius-md, 8px); cursor: pointer;
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
  }
  ul.roles li:hover { background: var(--secondary-background-color); }
  ul.roles li[aria-selected="true"] {
    background: var(--primary-color); color: var(--text-primary-color, #fff);
  }
  .role-label { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .role-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .reorder { display: flex; gap: 2px; flex: 0 0 auto; }
  .reorder button {
    background: none; border: 0; color: inherit; cursor: pointer;
    font: inherit; width: 28px; height: 28px; padding: 0;
    display: inline-flex; align-items: center; justify-content: center;
    border-radius: 50%; opacity: .75;
  }
  .reorder button:hover:not(:disabled) { opacity: 1;
                                        background: rgba(128, 128, 128, .18); }
  .reorder button:disabled { opacity: .25; cursor: default; }
  .reorder button:focus-visible { opacity: 1; outline: 2px solid currentColor;
                                  outline-offset: -2px; }
  .badge { font-size: var(--ha-font-size-xs, .68rem); opacity: .8;
           border: 1px solid currentColor; border-radius: 10px;
           padding: 1px 6px; white-space: nowrap; }
  table { width: 100%; border-collapse: collapse; font-size: var(--ha-font-size-m, .9rem); }
  th, td { text-align: start; padding: 12px 8px; vertical-align: top;
           border-bottom: 1px solid var(--divider-color); }
  th { color: var(--secondary-text-color); font-weight: var(--ha-font-weight-medium, 500); }
  code { font-family: var(--ha-font-family-code, monospace); font-size: .82rem; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  @media (max-width: 700px) { .grid2 { grid-template-columns: 1fr; } }
  .checks { display: grid; gap: 4px 16px; align-items: center;
            grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); }
  /* A control with its label beside it. This used to be ha-formfield, which
     Home Assistant 2026.11 removed: an undefined element renders its children
     but not its label attribute, so every checkbox lost its name (#83). Plain
     markup has no frontend version to fall out of step with; a click on the
     label is handled once, in the constructor. */
  .check { display: flex; align-items: center; gap: 4px; min-height: 40px; }
  .check-label { cursor: pointer; }
  /* The checkbox sits beside a single text column holding both the title and
     the description, so the two line up by construction. Offsetting the
     description by a guess at the checkbox's width did not: the label's real
     offset came from ha-formfield, and the two numbers were never equal. */
  .cap { display: flex; align-items: flex-start; gap: 4px; }
  .cap-text { min-width: 0; }
  /* No invented heights: the box and the first line of text are both about
     20px, so flex-start lines their centres up on its own. Forcing the title
     into a 40px line box put its centre 10px below the box's. */
  .cap-title { cursor: pointer; }
  .cap .hint { margin: 2px 0 12px; }
  .cap.indent { margin-left: 28px; }
  /* The recording offer is part of the role, not page furniture, so it sits in
     the form with a border of its own rather than loose above the title. */
  .record { display: flex; align-items: center; gap: 16px; margin: 4px 0 20px;
            padding: 12px 16px; border: 1px solid var(--divider-color, #e0e0e0);
            border-radius: 12px; background: var(--card-background-color); }
  .record-text { flex: 1; min-width: 0; }
  .record-text strong { display: flex; align-items: center; gap: 8px; }
  .record .hint { margin: 2px 0 0; }
  .record-actions { display: flex; align-items: center; gap: 4px;
                    flex-wrap: wrap; justify-content: flex-end; }
  .record.recording { border-color: var(--warning-color, #ffa726);
                      background: color-mix(in srgb,
                                  var(--warning-color, #ffa726) 8%,
                                  var(--card-background-color)); }
  .record .seen { margin: 8px 0 0; font-size: var(--ha-font-size-s, .85rem); }
  .record .dot { width: 9px; height: 9px; border-radius: 50%; flex: 0 0 auto;
                 background: var(--warning-color, #ffa726);
                 animation: rbac-pulse 1.8s ease-in-out infinite; }
  .record ha-button.quiet { --mdc-theme-primary: var(--secondary-text-color); }
  @keyframes rbac-pulse { 50% { opacity: .25; } }
  @media (prefers-reduced-motion: reduce) { .record .dot { animation: none; } }
  @media (max-width: 600px) {
    .record { flex-direction: column; align-items: stretch; }
    .record-actions { justify-content: flex-start; }
  }
  /* Seven three-letter labels do not need the width an app name does. */
  /* A time picker is hh:mm, a meridiem dropdown and a clear button, which is
     wider than it looks; four controls abreast clipped it. Days take the first
     line with the remove button, the two times share the second. */
  .srule {
    display: grid; gap: 12px 16px; align-items: start;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 48px;
    grid-template-areas: "days days remove" "from until .";
    padding: 12px 0 12px 12px;
    border-inline-start: 2px solid var(--divider-color);
    border-bottom: 1px solid var(--divider-color);
    margin-bottom: 16px;
  }
  .srule:last-of-type { border-bottom: 0; }
  @media (max-width: 700px) {
    .srule { grid-template-columns: minmax(0, 1fr) 48px;
             grid-template-areas: "days remove" "from from" "until until"; }
  }
  .srule .f-days { grid-area: days; }
  .srule .f-from { grid-area: from; }
  .srule .f-until { grid-area: until; }
  .srule .f-remove { grid-area: remove; justify-self: end; }
  ha-alert { display: block; margin-bottom: 16px; }
  /* The summary row ships with no vertical padding, so a stack of collapsed
     sections runs together as one wall of text. A rule between them and room
     to breathe is most of what makes the list readable. */
  ha-expansion-panel {
    display: block; margin: 0;
    border-bottom: 1px solid var(--divider-color);
    --expansion-panel-summary-padding: 14px 8px;
    --expansion-panel-content-padding: 0 8px 8px;
  }
  ha-expansion-panel:last-of-type { border-bottom: 0; }
  .sec-header { padding: 2px 0; min-width: 0; }
  .sec-title { font-weight: var(--ha-font-weight-medium, 500); }
  .sec-state { font-weight: 400; color: var(--secondary-text-color); }
  /* The gap this whole arrangement exists for, and a measure short enough that
     prose stays readable on a monitor that has room for far more. */
  .sec-blurb { margin: 6px 0 0; max-width: 88ch;
               color: var(--secondary-text-color);
               font-size: var(--ha-font-size-s, .85rem); line-height: 1.45; }
  .actions.expand-all { margin: 20px 0 4px; justify-content: flex-end; }
  ha-expansion-panel .card-content { padding: 4px 0 12px; }
`;

/** Read the open tab and role back out of the address bar. */
function readUrl() {
  const parts = window.location.pathname
    .slice(PANEL_PATH.length)
    .split("/")
    .filter(Boolean);
  const tab = TABS.includes(parts[0]) ? parts[0] : "roles";
  return {
    tab,
    role: tab === "roles" && parts[1] ? decodeURIComponent(parts[1]) : null,
  };
}

const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
  );

/**
 * How long ago a denial happened, in words. "just now", "5 min ago", "3 h ago",
 * then a plain date once it is old enough that the exact day matters more than
 * the elapsed time. A denial with no timestamp -- one recorded before the log
 * carried them -- says nothing rather than "55 years ago".
 */
function timeAgo(ts) {
  if (!ts) return "";
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  if (days < 7) return `${days} d ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

/** Turn a stored permission value into one of none/read/control. */
function accessOf(value) {
  if (value === true) return "control";
  if (!value || typeof value !== "object") return "none";
  if (value.control) return "control";
  if (value.read) return "read";
  return "none";
}

/** Turn none/read/control back into a stored permission value. */
function valueOf(access) {
  if (access === "control") return { read: true, control: true };
  if (access === "read") return { read: true };
  return {};
}

/** Read a role's schedule into editable rows, whichever shape it is stored in. */
function readSchedule(role) {
  const schedule = role.schedule || {};
  const rules = (schedule.rules || []).map((rule) => ({
    days: [...(rule.days || [])],
    start: rule.start || "",
    end: rule.end || "",
  }));
  // The original shape held one window inline. Show it as the first row.
  if ((schedule.days || []).length || schedule.start || schedule.end) {
    rules.unshift({
      days: [...(schedule.days || [])],
      start: schedule.start || "",
      end: schedule.end || "",
    });
  }
  return rules;
}

/** Read a role's choices section into editable rows. */
function readChoiceRules(role) {
  return ((role.choices || {}).rules || []).map((rule) => ({
    target: rule.target || "domains",
    ids: [...(rule.ids || [])],
    options: [...(rule.options || [])],
  }));
}

/**
 * The role sections that grant reading an entity's recorded past.
 *
 * Mirrors `GRANT_SECTIONS` in const.py. One descriptor each, because the two
 * sections differ only in the words around them: same rule shape, same editor,
 * same read-back. `draft` is the key the rows live under on the draft, and
 * `follows` is what the fallback row says when there are none.
 */
const GRANT_SECTIONS = [
  {
    id: "history",
    draft: "historyRules",
    title: "History",
    button: "Grant history",
    follows: "History follows read",
    hint: `History is the past of an entity's state. A role sees the history of
      whatever it can read above &mdash; this is for the entity you want it to see
      the <em>trend</em> of without handing over the live value everywhere else:
      the living-room thermostat on a shared dashboard, say. Pick the entities (or
      a whole domain, area, label or floor) whose history this role may read. A
      denial above still wins &mdash; history never brings back what a role is
      forbidden to see. Leave it empty and history follows exactly what the role
      can read.`,
  },
  {
    id: "logbook",
    draft: "logbookRules",
    title: "Logbook",
    button: "Grant logbook",
    follows: "Logbook follows read",
    hint: `The logbook is the timeline of what happened &mdash; when a light came
      on, who unlocked a door. A role sees the logbook of whatever it can read
      above; this is for an entity you want it to see the <em>history of
      events</em> for without handing over the live value everywhere else. Pick
      the entities (or a whole domain, area, label or floor) whose logbook this
      role may read. A denial above still wins, and an entry caused by an entity
      the role cannot see is withheld whole &mdash; so who came home is not
      disclosed through a door it may watch. Independent of the History grant:
      leave it empty and the logbook follows exactly what the role can read.`,
  },
];

/** Read one of a role's grant sections into editable rows. */
function readGrantRules(role, section) {
  return ((role[section.id] || {}).rules || []).map((rule) => ({
    target: rule.target || "domains",
    ids: [...(rule.ids || [])],
  }));
}

/** Read a role's attribute section into editable rows. */
function readAttributeRules(role) {
  const attributes = role.attributes || {};
  const rules = (attributes.rules || []).map((rule) => ({
    target: rule.target || "domains",
    ids: [...(rule.ids || [])],
    names: [...(rule.names || [])],
  }));
  // The original shape withheld names from everything; show it as such.
  if ((attributes.deny || []).length) {
    rules.push({ target: "domains", ids: [], names: [...attributes.deny] });
  }
  return rules;
}

/** Read a policy pair into a base level plus a flat list of exceptions. */
function readRules(role) {
  const allow = role.allow || {};
  const deny = role.deny || {};
  const base =
    allow.entities === true ? "full" : accessOf((allow.entities || {}).all);
  const rules = [];

  const collect = (policy, denying) => {
    for (const target of TARGETS) {
      const entities = policy.entities === true ? {} : policy.entities || {};
      const bucket =
        target.block === "entities" ? entities[target.value] : policy[target.value];
      if (!bucket || typeof bucket !== "object") continue;
      // Group ids that share an access level so one row can hold several.
      const byAccess = {};
      for (const [id, value] of Object.entries(bucket)) {
        const access = denying ? "none" : accessOf(value);
        (byAccess[access] ||= []).push(id);
      }
      for (const [access, ids] of Object.entries(byAccess)) {
        rules.push({ target: target.value, ids, access });
      }
    }
  };
  collect(allow, false);
  collect(deny, true);
  return { base, rules };
}

/** Write a base level and exception list back into a policy pair. */
function writeRules(base, rules) {
  const deny = { entities: {} };
  if (base === "full") {
    // Nothing narrows an unrestricted baseline except a denial, so exceptions
    // that grant are meaningless here and are dropped rather than half-applied.
    const allow = { entities: true };
    for (const rule of rules.filter((r) => r.access === "none")) {
      const target = TARGETS.find((t) => t.value === rule.target);
      if (!target || !rule.ids || !rule.ids.length) continue;
      const holder =
        target.block === "entities"
          ? (deny.entities[target.value] ||= {})
          : (deny[target.value] ||= {});
      for (const id of rule.ids) holder[id] = true;
    }
    if (!Object.keys(deny.entities).length) delete deny.entities;
    return { allow, deny };
  }

  const allow = { entities: {} };
  if (base !== "none") allow.entities.all = valueOf(base);

  for (const rule of rules) {
    if (!rule.ids || !rule.ids.length) continue;
    const target = TARGETS.find((t) => t.value === rule.target);
    if (!target) continue;
    const policy = rule.access === "none" ? deny : allow;
    const holder =
      target.block === "entities"
        ? (policy.entities[target.value] ||= {})
        : (policy[target.value] ||= {});
    for (const id of rule.ids) {
      holder[id] = rule.access === "none" ? true : valueOf(rule.access);
    }
  }
  if (!Object.keys(allow.entities).length) delete allow.entities;
  if (!Object.keys(deny.entities).length) delete deny.entities;
  return { allow, deny };
}

class HaRbacPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    // Clicking a row's label toggles its control, as ha-formfield used to.
    // Delegated, because the rows are re-rendered wholesale.
    this.shadowRoot.addEventListener("click", (event) => {
      const label = event.target.closest && event.target.closest(".check-label");
      const control =
        label && label.parentElement.querySelector("ha-checkbox, ha-switch");
      if (!control || control.disabled) return;
      control.checked = !control.checked;
      control.dispatchEvent(new Event("change"));
    });
    const opened = readUrl();
    this._tab = opened.tab;
    this._urlRole = opened.role;
    this._roles = [];
    this._bindings = [];
    this._denials = [];
    this._catalog = null;
    this._recording = {};
    this._recordTimer = null;
    // Denials tab: a free-text needle and an optional reason to narrow the
    // list to. The table can hold a hundred rows and the whole point of it is
    // to find one, so it is filtered rather than only scrolled.
    this._denialFilter = "";
    this._denialReason = "";
    // Which sections are open, kept across renders: saving a role should
    // not fold away the section you were working in.
    this._open = new Set();
    this._selected = null;
    this._draft = null;
    // The role as it was loaded, serialized, so an edit can be told from it.
    // Null while nothing editable is mounted.
    this._baseline = null;
    // An open confirmation dialog, kept so a render can put it back.
    this._modal = null;
    // A tab whose button should take focus after the next render.
    this._focusTab = null;
    this._notice = null;
    // Set by an action that edited the draft rather than the stored role.
    this._pending = null;
    this._loaded = false;
    // False until the first fetch has resolved. The panel can be the first
    // thing on screen when reached by its URL, and its data arrives over four
    // websocket calls after `loadCardHelpers`; without this the element sits
    // blank until they land, which reads as a broken page rather than a
    // loading one.
    this._ready = false;
    this._narrow = false;
  }

  set narrow(value) {
    this._narrow = value;
    const bar = this.shadowRoot && this.shadowRoot.querySelector("ha-top-app-bar-fixed");
    if (bar) bar.narrow = value;
  }

  get narrow() {
    return this._narrow;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._loaded) {
      this._loaded = true;
      this._boot();
    }
  }

  /**
   * Home Assistant loads its components in chunks, and a panel reached by its
   * URL rather than from a dashboard may be the first thing on screen. This
   * pulls the common ones in; anything already rendered upgrades itself.
   */
  async _boot() {
    try {
      if (window.loadCardHelpers) await window.loadCardHelpers();
    } catch (err) {
      // Not fatal: the elements arrive with any other panel the user opens.
    }
    await this._refresh();
  }

  connectedCallback() {
    this._onPopState = () => {
      const opened = readUrl();
      this._tab = opened.tab;
      if (opened.role && opened.role !== this._selected) {
        this._selected = opened.role;
        this._loadDraft();
      }
      this._render();
      this._loadForTab();
    };
    window.addEventListener("popstate", this._onPopState);
  }

  disconnectedCallback() {
    if (this._onPopState) window.removeEventListener("popstate", this._onPopState);
    if (this._recordTimer) clearInterval(this._recordTimer);
    this._recordTimer = null;
  }

  /**
   * Put the open tab and role in the address bar.
   *
   * `location-changed` is how a custom panel tells Home Assistant's router that
   * the address moved under it; pushing state without it leaves the two
   * disagreeing about where you are.
   */
  _syncUrl(replace = false) {
    const path =
      this._tab === "roles" && this._selected
        ? `${PANEL_PATH}/roles/${encodeURIComponent(this._selected)}`
        : `${PANEL_PATH}/${this._tab}`;
    if (window.location.pathname === path) return;
    window.history[replace ? "replaceState" : "pushState"](null, "", path);
    this.dispatchEvent(
      new CustomEvent("location-changed", { bubbles: true, composed: true })
    );
  }

  _call(type, extra = {}) {
    return this._hass.callWS({ type: `ha_rbac/${type}`, ...extra });
  }

  async _refresh(keepDraft = false) {
    try {
      const [roles, bindings, catalog, recording] = await Promise.all([
        this._call("roles/list"),
        this._call("bindings/list"),
        this._call("catalog"),
        this._call("record/status"),
      ]);
      this._roles = roles;
      this._bindings = bindings;
      this._catalog = catalog;
      this._recording = recording || {};
      if (this._urlRole && roles.some((role) => role.id === this._urlRole)) {
        // A link or a reload asked for this one.
        this._selected = this._urlRole;
      }
      this._urlRole = null;
      if (!this._selected && roles.length) this._selected = roles[0].id;
      this._syncUrl(true);
      if (!keepDraft) this._loadDraft();
    } catch (err) {
      this._notice = { kind: "error", text: err.message || String(err) };
    }
    // The first fetch has now either landed or failed; either way there is
    // something to show other than a spinner (the data, or an error banner).
    this._ready = true;
    this._render();
    // A reload or a link can land straight on a tab that fetches its own data,
    // which until now only happened when the tab was clicked.
    this._loadForTab();
  }

  /** Fetch whatever the current tab needs and is not already loaded with. */
  _loadForTab() {
    if (this._tab === "denials") this._loadDenials();
    else if (this._tab === "settings") this._loadSettings();
  }

  _loadDraft() {
    const role = this._roles.find((r) => r.id === this._selected);
    this._draft = role
      ? {
          ...role,
          ...readRules(role),
          appDenied: [...((role.apps || {}).deny || [])],
          // Carried rather than edited: the form offers no control for an allow
          // list, and writing an empty one back on every save silently widened
          // a role that had one.
          appAllow: [...((role.apps || {}).allow || [])],
          dashboardLevels: { ...((role.apps || {}).dashboards || {}) },
          dashboardEdit: [...((role.apps || {}).dashboard_edit || [])],
          reportAsAdmin: !!((role.apps || {}).report_as_admin),
          schedule: readSchedule(role),
          location: {
            zones: [...((role.location || {}).zones || [])],
            mode: (role.location || {}).mode || "in",
          },
          capabilities: [...(role.capabilities || [])],
          tierAllow: [...((role.tiers || {}).allow || [])],
          tierDeny: [...((role.tiers || {}).deny || [])],
          attrRules: readAttributeRules(role),
          choiceRules: readChoiceRules(role),
          ...Object.fromEntries(
            GRANT_SECTIONS.map((section) => [
              section.draft,
              readGrantRules(role, section),
            ])
          ),
        }
      : null;
  }

  _render() {
    if (!this.shadowRoot) return;
    this.shadowRoot.innerHTML = `<style>${STYLES}</style>${this._chrome()}`;
    const bar = this.shadowRoot.querySelector("ha-top-app-bar-fixed");
    if (bar) bar.narrow = this._narrow;
    if (this._tab === "roles") this._mountEditor();
    else if (this._tab === "settings") this._mountSettings();
    this._wire();
    this._syncRecordPoll();
    // A render replaces the whole shadow root, so an open confirmation has to be
    // put back or it vanishes mid-question and its promise never settles.
    if (this._modal) this.shadowRoot.appendChild(this._modal);
    // Focus a tab only once the render that rebuilt it has happened; see
    // `_selectTab`.
    if (this._focusTab) {
      const button = this.shadowRoot.getElementById(`tab-${this._focusTab}`);
      this._focusTab = null;
      if (button) button.focus();
    }
  }

  _chrome() {
    let banners = "";
    if (this._catalog && this._catalog.degraded) {
      banners += `<ha-alert alert-type="warning">Permission derivation is not
        working on this Home Assistant version, so every request is being denied
        rather than quietly allowed. This usually means an upstream change to how
        <code>require_admin</code> works.</ha-alert>`;
    }
    if (this._notice) {
      const type = this._notice.kind === "ok" ? "success" : this._notice.kind;
      banners += `<ha-alert alert-type="${esc(type)}">${esc(this._notice.text)}</ha-alert>`;
    }

    // A proper ARIA tablist, not just styled buttons: each tab carries its
    // role and an id, points at the panel it controls, and takes itself out of
    // the tab order unless it is the selected one (roving tabindex). The arrow
    // keys move between them, wired in `_wire`. Without this a screen reader
    // reads four unrelated buttons and Tab stops on every one of them.
    const tabs = [
      ["roles", "Roles"],
      ["users", "Users"],
      ["denials", "Denials"],
      ["settings", "Settings"],
    ]
      .map(([id, label]) => {
        const selected = this._tab === id;
        return `<button role="tab" id="tab-${id}" data-tab="${id}"
          aria-controls="rbac-tabpanel" aria-selected="${selected}"
          tabindex="${selected ? "0" : "-1"}">${label}</button>`;
      })
      .join("");

    let body = "";
    if (!this._ready) {
      // Before the first fetch lands. The header and tabs are already up, so
      // the page reads as loading rather than broken. The spinner is CSS of
      // our own rather than a Home Assistant element: the name of the built-in
      // one changed across versions (ha-circular-progress -> ha-spinner), and
      // a spinner that silently renders nothing is worse than none.
      body = `<div class="loading">
        <div class="spinner" role="progressbar" aria-label="Loading"></div>
        <p class="hint">Loading&hellip;</p>
      </div>`;
    } else if (this._tab === "roles") body = this._rolesView();
    else if (this._tab === "users") body = this._usersView();
    else if (this._tab === "settings") body = this._settingsView();
    else body = this._denialsView();

    // The navigationIcon slot is deliberately left empty: ha-top-app-bar-fixed
    // falls back to ha-menu-button, which is the sidebar toggle a narrow
    // screen needs and which this panel had no way of offering before.
    //
    // The panel is labelled by its active tab and focusable, so moving into it
    // from the tab strip lands somewhere and a screen reader announces which
    // tab it belongs to.
    return `
      <ha-top-app-bar-fixed>
        <div slot="title">Access Control</div>
        <div slot="subRow" class="tabs" role="tablist"
          aria-label="Access control sections">${tabs}</div>
        <div class="wrap" id="rbac-tabpanel" role="tabpanel"
          tabindex="0" aria-labelledby="tab-${this._tab}">${banners}${body}</div>
      </ha-top-app-bar-fixed>`;
  }

  _rolesView() {
    const last = this._roles.length - 1;
    const firstCustom = this._roles.findIndex(
      (role) => !role.system_generated
    );
    const list = this._roles
      .map((role, index) => {
        const name = esc(role.name);
        const id = esc(role.id);
        // Predefined roles come from code and are fixed, like their edit and
        // delete buttons are absent. Only custom roles can be moved.
        const controls = role.system_generated
          ? ""
          : `<span class="reorder">
            <button type="button" data-move="up" data-move-id="${id}"
              aria-label="Move ${name} up" title="Move up"
              ${index === firstCustom ? "disabled" : ""}>&#8593;</button>
            <button type="button" data-move="down" data-move-id="${id}"
              aria-label="Move ${name} down" title="Move down"
              ${index === last ? "disabled" : ""}>&#8595;</button>
          </span>`;
        return `
        <li data-role="${id}" aria-selected="${this._selected === role.id}">
          <div class="role-label">
            <span class="role-name">${name}</span>
            ${role.system_generated ? '<span class="badge">built in</span>' : ""}
          </div>
          ${controls}
        </li>`;
      })
      .join("");

    // With no roles the bare list is just empty space above a button, which
    // does not say the button is the thing to press. Say it.
    const rolesBlock = this._roles.length
      ? `<ul class="roles">${list}</ul>`
      : `<p class="hint">No roles yet. Create one to start deciding what
         people can see and do.</p>`;

    return `
      <div class="layout">
        <ha-card>
          <div class="card-content">
            <h2>Roles</h2>
            ${rolesBlock}
            <div class="actions">
              <!-- Filled rather than plain, so with no roles yet the button reads
                   as the thing to press. appearance is what this frontend's
                   ha-button takes; raised is the old mwc-button attribute and is
                   silently ignored, which made the emphasis a no-op. -->
              <ha-button id="new-role" appearance="filled">New role</ha-button>
            </div>
          </div>
        </ha-card>
        <ha-card><div class="card-content" id="editor"></div></ha-card>
      </div>`;
  }

  /** The editor is built as nodes, not markup: the pickers hold their own state. */
  _mountEditor() {
    const host = this.shadowRoot.getElementById("editor");
    if (!host) return;
    const draft = this._draft;
    if (!draft) {
      // No role selected. Which of the two reasons it is decides what to say:
      // there are none to select, or there are and none is picked.
      host.innerHTML = this._roles.length
        ? "<p class='hint'>Select a role from the list to edit it.</p>"
        : "<p class='hint'>Create a role to begin.</p>";
      return;
    }
    const locked = draft.system_generated;

    host.innerHTML = `
      <h2>${esc(draft.name)}</h2>
      <p class="hint">${
        locked
          ? "Built-in roles cannot be edited. Clone this one to start from its settings."
          : "Changes apply as soon as you save. No restart, no reload for the people affected."
      }</p>

      <div class="field">
        <ha-input id="name" label="Name" value="${esc(draft.name)}"
          ${locked ? "disabled" : ""}></ha-input>
      </div>

      <div id="record-host"></div>

      <div class="actions expand-all">
        <ha-button id="toggle-sections">Expand all</ha-button>
      </div>

      <ha-expansion-panel data-section="apps" data-title="Where this role can go"
        header="Where this role can go">
        <div class="card-content">      <p class="hint">Every dashboard, add-on and built-in screen in the sidebar.
        Unticking one hides it and refuses the requests behind it. This decides
        which screens they can reach, not what appears on them: a dashboard they
        can open still shows only the entities allowed below.</p>
      <div class="checks" id="apps">${this._visibleApps()
        .filter((app) => app.kind !== "lovelace")
        .map(
          (app) => `<div class="check">
            <ha-checkbox data-app="${esc(app.url_path)}"
              ${draft.appDenied.includes(app.url_path) ? "" : "checked"}
              ${locked ? "disabled" : ""}></ha-checkbox>
            <span class="check-label">${esc(app.label)}${
              app.addon ? " (add-on)" : ""
            }</span>
          </div>`
        )
        .join("")}</div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="dashboards" data-title="Dashboards"
        header="Dashboards">
        <div class="card-content">      <p class="hint">A dashboard can be opened empty, which shows only what the
        role is allowed elsewhere, or it can carry its own contents with it.
        Those are read from the dashboard whenever a request is judged, so
        editing a dashboard changes what its holders see without anyone
        reopening the role. A denial elsewhere still wins. The "also grants"
        column only adds entities the role could not read already: a role that
        reads everything, like Read only, shows every entity on any dashboard it
        can open, whatever it says. "Can edit" is a different thing from the two
        before it: it says whether this role may change the dashboard's own
        layout -- its views and cards -- not what the role sees drawn on it.
        This alone only decides what the proxy will let through; see below for
        whether Home Assistant's own editor actually offers the button.</p>
      <table id="dashboards">
        <thead><tr>
          <th>Dashboard</th><th>Can open</th><th>Also grants what is on it</th><th>Can edit</th>
        </tr></thead>
        <tbody>${this._visibleApps()
          .filter((app) => app.kind === "lovelace")
          .map((app) => {
            const denied = draft.appDenied.includes(app.url_path);
            const level = draft.dashboardLevels[app.url_path] || "empty";
            const canEdit = draft.dashboardEdit.includes(app.url_path);
            const box = (which, on) =>
              `<ha-checkbox data-dash="${esc(app.url_path)}" data-level="${which}"
                 ${on ? "checked" : ""} ${locked ? "disabled" : ""}></ha-checkbox>`;
            return `<tr>
              <td>${esc(app.label)}</td>
              <td>${box("open", !denied)}</td>
              <td>${box("content", !denied && level !== "empty")}</td>
              <td>${box("edit", !denied && canEdit)}</td>
            </tr>`;
          })
          .join("")}</tbody>
      </table>
      <div class="cap">
        <ha-checkbox id="report-as-admin"
          ${draft.reportAsAdmin ? "checked" : ""}
          ${locked ? "disabled" : ""}></ha-checkbox>
        <div class="cap-text">
          <div class="cap-title">Let this role reach Home Assistant's own dashboard editor</div>
          <p class="hint">Home Assistant shows or hides its dashboard editor
            -- and its whole Settings sidebar alongside it -- by one flag:
            whether it believes the signed-in person is an administrator.
            There is nothing finer underneath it, so this is the only way to
            make the "Edit" button it offers actually appear. Ticking it
            reports this role as an administrator to Home Assistant's
            frontend for that reason alone; every check below still runs
            exactly as it did, so Settings pages this role was not otherwise
            granted will show in the menu but refuse everything inside them.
            Leave it off and a dashboard marked "Can edit" above is still
            enforced on the wire -- it is only the editor's own button that
            will not appear for it.</p>
        </div>
      </div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="entities" data-title="Entities: what this role can see"
        header="Entities: what this role can see">
        <div class="card-content">      <p class="hint">The first row is where every entity starts. Add rows below
        it to override that for particular areas, domains, labels, floors or
        devices — most roles are one of each: see everything, except the locks.
        This decides what a role sees wherever it goes, including on the screens
        chosen above.</p>
      <div id="sees-nothing"></div>
      <div id="rules"></div>
      <div class="actions">
        <ha-button id="add-rule" ${locked ? "disabled" : ""}>Add exception</ha-button>
      </div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="details" data-title="Details to withhold"
        header="Details to withhold">
        <div class="card-content">      <p class="hint">An entity someone can see, they see in full: every
        attribute it reports. Hide the ones you did not mean to share: where
        someone is, an access code, an IP address, a serial number. Rules are
        targeted, so hiding <code>latitude</code> on people leaves the zones
        that define where home is working. Comma separated;
        <code>gps_*</code> matches a group, and an empty picker means every
        entity.</p>
      <div id="attr-rules"></div>
      <div class="actions">
        <ha-button id="add-attr" ${locked ? "disabled" : ""}>Hide an attribute</ha-button>
      </div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="choices" data-title="Choices on a select"
        header="Choices on a select">
        <div class="card-content">      <p class="hint">Being allowed to work a
        dropdown is being allowed to pick anything on it. Where the options are
        people &mdash; who is announcing, whose room this is &mdash; that is
        usually too much. Pick the options this role may choose and the rest are
        refused, while the entity itself stays as permitted as you left it
        above. The list offered is what those selects say they hold; an option
        is matched exactly, so pick rather than type wherever you can. Leave a
        select unnamed here and nothing about it changes.</p>
      <div id="choice-rules"></div>
      <div class="actions">
        <ha-button id="add-choice" ${locked ? "disabled" : ""}>Limit a select</ha-button>
      </div>
        </div>
      </ha-expansion-panel>

      ${GRANT_SECTIONS.map(
        (section) => `
      <ha-expansion-panel data-section="${section.id}" data-title="${section.title}"
        header="${section.title}">
        <div class="card-content">
          <p class="hint">${section.hint}</p>
          <div id="${section.id}-rules"></div>
          <div class="actions">
            <ha-button id="add-${section.id}" ${locked ? "disabled" : ""}>${
              section.button
            }</ha-button>
          </div>
        </div>
      </ha-expansion-panel>`
      ).join("")}

      <ha-expansion-panel data-section="admin" data-title="Administration: what this role can change"
        header="Administration: what this role can change">
        <div class="card-content">      <p class="hint">Everything in this section is an administrator's job.
        Ticked, it is a job this role does too. Leave them all off and the role
        can live in the house without changing how it works: it reads and
        controls the entities allowed above and reaches no settings at all.
        Tick any job in this section and Home Assistant's Settings sidebar
        appears for this role, since that's where the job is done. Notifications
        stay in the bell, so they do not add it. Settings pages it wasn't given
        show in the menu and refuse everything inside them.</p>
      <div class="cap">
        <ha-checkbox id="tier-admin"
          ${(draft.tiers || {}).max === "admin" ? "checked" : ""}
          ${locked ? "disabled" : ""}></ha-checkbox>
        <div class="cap-text">
          <div class="cap-title">A full administrator</div>
          <p class="hint">Every job below, plus the ones nobody has grouped and
            anything Home Assistant adds in future.</p>
        </div>
      </div>
      <div id="caps">${this._capabilityRows("administration")}</div>
      <ha-alert alert-type="warning">Automations, scripts and scenes run as Home
        Assistant itself, not as the person who wrote them — exactly as they do
        without this integration. So whoever can write one can make it do
        anything, whatever the rest of their role says. Grant those three to
        someone you trust, not to someone you are trying to contain.</ha-alert>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="additional" data-title="Additional permissions"
        header="Additional permissions">
        <div class="card-content">      <p class="hint">These are allowed without opening Home Assistant's
        Settings. Custom dashboards and the Companion app use them: render
        templates in custom cards, subscribe to the notification bell, and fire
        events. Ticking one here does not report the role as an administrator or
        add the Settings sidebar.</p>
      <div id="additional-caps">${this._capabilityRows("additional")}</div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="hours" data-title="When this role applies"
        header="When this role applies">
        <div class="card-content">      <p class="hint">Leave this empty and the role is always in force. Add a
        window and it applies only inside it; add several and any one of them is
        enough, so "Monday and Tuesday, 10:00 to 12:00 and 15:00 to 19:00" is two
        rows. Outside them the person holds no role at all, which means no access
        rather than their old access. An end before the start runs through
        midnight, so 22:00 to 06:00 is the night.</p>
      <div id="schedule"></div>
      <div class="actions">
        <ha-button id="add-window" ${locked ? "disabled" : ""}>Add a window</ha-button>
      </div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel data-section="location" data-title="Where the user must be"
        header="Where the user must be">
        <div class="card-content">      <p class="hint">Leave this empty and the role applies anywhere. Choose one or
        more zones and it is held only while the person bound to this role is
        inside them — or, in the other mode, only while they are outside them, for
        access you want to grant just when someone is away. If Home Assistant does
        not know where they are, the role is not held.</p>
      <div id="location"></div>
        </div>
      </ha-expansion-panel>

      <ha-expansion-panel header="Advanced">
        <div class="card-content">
          <p class="hint">Overrides by command name, and the raw policy this role
            stores. Anything the exception list above cannot express lives here.</p>
          <div class="grid2">
            <div id="adv-allow"></div>
            <div id="adv-deny"></div>
          </div>
          <div class="field" id="adv-raw"></div>
        </div>
      </ha-expansion-panel>

      <div class="actions">
        <ha-button id="save" ${locked ? "disabled" : ""}>Save</ha-button>
        <ha-button id="clone">Clone</ha-button>
        <span class="spacer"></span>
        <ha-button id="delete" ${locked ? "disabled" : ""}>Delete</ha-button>
      </div>`;

    host.querySelector("#record-host").innerHTML = this._recordSection(locked);

    host.querySelectorAll("[data-section]").forEach((panel) => {
      // The section's own explanation belongs to the header, not to the body:
      // it is most wanted while the section is shut and you are deciding
      // whether to open it. Lifted from the markup so it is written once.
      //
      // Built into the header *slot* rather than handed over as `secondary`,
      // because the component renders those two lines hard against each other
      // inside its shadow, where nothing out here can put a gap between them.
      const blurb = panel.querySelector(".card-content > p.hint");
      if (blurb && !panel.querySelector('[slot="header"]')) {
        const header = document.createElement("div");
        header.slot = "header";
        header.className = "sec-header";
        header.innerHTML = `<div class="sec-title">${esc(panel.dataset.title)}
            <span class="sec-state"></span></div>
          <p class="sec-blurb">${esc(
            blurb.textContent.replace(/\s+/g, " ").trim()
          )}</p>`;
        panel.insertBefore(header, panel.firstChild);
        blurb.remove();
      }
      panel.expanded = this._open.has(panel.dataset.section);
      panel.addEventListener("expanded-changed", (event) => {
        event.stopPropagation();
        const open = event.detail ? event.detail.expanded : panel.expanded;
        if (open) this._open.add(panel.dataset.section);
        else this._open.delete(panel.dataset.section);
        // Summaries come from the draft, so they are recomputed here rather
        // than on every keystroke: by the time a section is folded away, its
        // header is the only thing left saying what is in it.
        this._refreshSummaries();
      });
    });
    this._refreshSummaries();

    host.querySelector("#adv-allow").appendChild(
      this._multiline(draft.tierAllow.join("\n"), "Always allow (one pattern per line)", locked, (value) => {
        this._draft.tierAllow = value.split("\n").map((l) => l.trim()).filter(Boolean);
      })
    );
    host.querySelector("#adv-deny").appendChild(
      this._multiline(draft.tierDeny.join("\n"), "Always deny (one pattern per line)", locked, (value) => {
        this._draft.tierDeny = value.split("\n").map((l) => l.trim()).filter(Boolean);
      })
    );
    const raw = this._multiline(
      JSON.stringify(writeRules(draft.base, draft.rules), null, 2),
      "Stored policy",
      true,
      () => {}
    );
    raw.id = "raw";
    host.querySelector("#adv-raw").appendChild(raw);

    host.querySelector("#tier-admin").addEventListener("change", () =>
      this._refreshCapabilities()
    );
    host.querySelectorAll(".cap").forEach((row) => {
      const box = row.querySelector("ha-checkbox");
      row.querySelector(".cap-title").addEventListener("click", () => {
        if (box.disabled) return;
        box.checked = !box.checked;
        box.dispatchEvent(new Event("change"));
      });
    });
    host.querySelectorAll("[data-cap]").forEach((box) => {
      box.addEventListener("change", () => {
        const chosen = new Set(this._draft.capabilities || []);
        if (box.checked) chosen.add(box.dataset.cap);
        else chosen.delete(box.dataset.cap);
        this._draft.capabilities = [...chosen];
      });
    });
    this._refreshCapabilities();

    this._wireDashboards(locked);
    this._mountSchedule(host.querySelector("#schedule"), locked);
    this._mountLocation(host.querySelector("#location"), locked);
    this._mountRules(host.querySelector("#rules"), locked);
    this._mountAttrRules(host.querySelector("#attr-rules"), locked);
    this._mountChoiceRules(host.querySelector("#choice-rules"), locked);
    for (const section of GRANT_SECTIONS) {
      this._mountGrantRules(
        section,
        host.querySelector(`#${section.id}-rules`),
        locked
      );
    }

    // Snapshot the role as it was loaded, so an edit can be told from the
    // stored value. Built-in roles cannot be edited, so they are never dirty
    // and need no baseline. Taken after every control is mounted, because a
    // few of them (the name, the app checkboxes) live in the DOM until
    // `_payload` reads them, and the snapshot has to see the same source the
    // comparison later will.
    this._baseline = locked ? null : this._serializeDraft();
    if (!locked) {
      // One set of listeners over the whole editor rather than one per
      // control: the only question here is whether the payload now differs
      // from the baseline. `input`/`change` cover the plain fields and
      // checkboxes; `value-changed` and `selected` are what Home Assistant's
      // own selectors and dropdowns fire instead.
      //
      // Listened for in the *capture* phase, because every one of those
      // control handlers calls `stopPropagation()` in the bubble phase --
      // capture runs first, top-down, and reaches here before the target
      // stops the event. A microtask defers the check to after the control's
      // own handler has written the new value onto the draft.
      const mark = () => Promise.resolve().then(() => this._refreshDirty());
      for (const type of ["input", "change", "value-changed", "selected"]) {
        host.addEventListener(type, mark, true);
      }
    }
    this._refreshDirty();
  }

  /**
   * A stable string form of the current draft, for telling an edited role from
   * a stored one. It is the save payload, which is exactly what a save would
   * write, so anything that would not change the stored role does not count as
   * a change -- reordering that serialises the same, a rule left half-filled
   * that `_payload` drops.
   */
  _serializeDraft() {
    try {
      return JSON.stringify(this._payload());
    } catch (err) {
      // `_payload` reads from the mounted editor; if it is not there, there is
      // nothing to have changed.
      return null;
    }
  }

  /** Whether the draft differs from the role as it was loaded. */
  _isDirty() {
    if (this._baseline == null) return false;
    return this._serializeDraft() !== this._baseline;
  }

  /**
   * Reflect unsaved changes on the Save button, so it is clear there is
   * something to save and clear once there is not.
   */
  _refreshDirty() {
    const save = this.shadowRoot.getElementById("save");
    if (!save) return;
    const dirty = this._isDirty();
    // The label carries the state, so it is not colour or weight alone that
    // says there is something unsaved.
    save.textContent = dirty ? "Save changes" : "Save";
    save.classList.toggle("dirty", dirty);
  }

  /**
   * The capability checkboxes for one editor section. Which section a
   * capability belongs to is the catalogue's call, so a capability whose job
   * is not done in Settings can sit somewhere other than Administration
   * without a second list to keep in step.
   */
  _capabilityRows(section) {
    const draft = this._draft || {};
    const locked = draft.system_generated;
    return (this._catalog ? this._catalog.capabilities || [] : [])
      .filter((cap) => (cap.section || "administration") === section)
      .map(
        (cap) => `<div class="cap indent">
            <ha-checkbox data-cap="${esc(cap.id)}"
              ${(draft.capabilities || []).includes(cap.id) ? "checked" : ""}
              ${locked ? "disabled" : ""}></ha-checkbox>
            <div class="cap-text">
              <div class="cap-title">${esc(cap.title)}</div>
              <p class="hint">${esc(cap.description)}</p>
            </div>
          </div>`
      )
      .join("");
  }

  /** The capabilities this role holds in one editor section. */
  _chosenCapabilities(section) {
    const chosen = (this._draft || {}).capabilities || [];
    return (this._catalog ? this._catalog.capabilities || [] : [])
      .filter((cap) => (cap.section || "administration") === section)
      .map((cap) => cap.id)
      .filter((id) => chosen.includes(id));
  }

  /**
   * How much of the settings a role reaches is one question, so it is one
   * list: "All settings" over the parts it covers. It began as a dropdown
   * beside the list, which read as two controls that could contradict each
   * other, and then as a row that hid the rest, which lost sight of what had
   * been picked. Ticking the parent now ticks the children, which is what a
   * parent checkbox is expected to do.
   */
  _refreshCapabilities() {
    const root = this.shadowRoot;
    const everything = root.getElementById("tier-admin");
    if (!everything) return;
    const locked = (this._draft || {}).system_generated;
    const chosen = this._draft.capabilities || [];
    // "A full administrator" is the Settings ceiling, so it covers the
    // Administration list only. Additional permissions stay independent: the
    // templates capability is still needed to judge a custom card's render as
    // a read even when the ceiling is already administrative.
    root.querySelectorAll("#caps [data-cap]").forEach((box) => {
      // While "All settings" is on, the children show what it covers rather
      // than what was picked. The pick itself is held on the draft, so turning
      // it off again puts the ticks back where they were.
      box.checked = everything.checked || chosen.includes(box.dataset.cap);
      box.disabled = locked || everything.checked;
    });
  }

  /**
   * Writing a role blind means restricting something and finding out days later
   * that a dashboard is empty. This turns it round: hand the role out, watch
   * what its holder actually reaches for, and keep that.
   *
   * The banner is deliberately hard to ignore. While it runs, everyone holding
   * the role has full access.
   */
  _recordSection(locked) {
    if (locked) return "";
    const live = this._recording[this._selected];
    if (!live) {
      return `<div class="record">
        <div class="record-text">
          <strong>Not sure what to allow?</strong>
          <p class="hint">Hand the role out and let them use Home Assistant
            normally for a few minutes. Everything they touch is added here when
            you stop.</p>
        </div>
        <ha-button id="record-start">Record</ha-button>
      </div>`;
    }
    const counts = [
      [live.entities ? Object.keys(live.entities).length : 0, "entity", "entities"],
      [live.apps ? live.apps.length : 0, "app", "apps"],
      [live.capabilities ? live.capabilities.length : 0, "setting", "settings"],
    ]
      .filter(([n]) => n)
      .map(([n, one, many]) => `${n} ${n === 1 ? one : many}`)
      .join(", ");
    return `<div class="record recording">
        <div class="record-text">
          <strong><span class="dot"></span>Recording</strong>
          <p class="hint">Everyone holding this role has full access until you
            stop, and nothing is enforced for them.</p>
          <p class="seen">Seen so far: ${esc(counts || "nothing yet")}</p>
        </div>
        <div class="record-actions">
          <ha-button id="record-stop">Stop and keep</ha-button>
          <ha-button id="record-discard" class="quiet">Discard</ha-button>
        </div>
      </div>`;
  }

  /**
   * Keep the running total in step with what the recording has actually seen.
   *
   * A recording only fills up while somebody else is using Home Assistant, so
   * the panel has nothing to re-render on: without this the count sits at
   * whatever it was when the page loaded, and the only way to move it is to
   * save the role, which reloads everything as a side effect. Only
   * `record/status` is fetched, so an unsaved draft is never read back over.
   */
  _syncRecordPoll() {
    const running = this._tab === "roles" && Object.keys(this._recording).length;
    if (!running) {
      if (this._recordTimer) clearInterval(this._recordTimer);
      this._recordTimer = null;
      return;
    }
    if (this._recordTimer) return;
    this._recordTimer = setInterval(() => this._pollRecording(), 5000);
  }

  async _pollRecording() {
    let status;
    try {
      status = await this._call("record/status");
    } catch (err) {
      // A dropped connection is the panel's problem, not the recording's;
      // the next tick picks it up again.
      return;
    }
    const was = Object.keys(this._recording).length;
    this._recording = status || {};
    // A restart ends every recording, and stopping one from another tab ends
    // that one. Either way the editor is now out of date, so re-read it.
    if (was && !Object.keys(this._recording).length) {
      this._syncRecordPoll();
      await this._refresh();
      return;
    }
    this._mountRecordSection();
  }

  /** Redraw the recording block alone, leaving the rest of the form alone. */
  _mountRecordSection() {
    const host = this.shadowRoot && this.shadowRoot.getElementById("record-host");
    if (!host || !this._draft) return;
    host.innerHTML = this._recordSection(this._draft.system_generated);
    const on = (id, handler) => {
      const el = host.querySelector(`#${id}`);
      if (el) el.addEventListener("click", handler);
    };
    on("record-start", () => this._record("start"));
    on("record-stop", () => this._record("keep"));
    on("record-discard", () => this._record("discard"));
  }

  async _record(action) {
    let message = "";
    await this._guard(
      async () => {
        if (action === "start") {
          await this._call("record/start", { role_id: this._selected });
          message = "Recording. Everyone holding this role is unrestricted.";
          return;
        }
        const result = await this._call("record/stop", {
          role_id: this._selected,
          apply: action === "keep",
        });
        const seen = result.seen || {};
        if (!result.applied) {
          message = "Recording discarded. The role is unchanged.";
          return;
        }
        // A recording notes three kinds of thing, and only ever names an
        // entity a request actually carried. Just viewing dashboards names
        // none, so reporting entities alone reads as "nothing recorded" even
        // when apps or capabilities were granted. Count all three.
        const parts = [];
        const entities = seen.entities ? Object.keys(seen.entities).length : 0;
        const apps = seen.apps ? seen.apps.length : 0;
        const caps = seen.capabilities ? seen.capabilities.length : 0;
        if (entities) parts.push(`${entities} ${entities === 1 ? "entity" : "entities"}`);
        if (apps) parts.push(`${apps} ${apps === 1 ? "app" : "apps"}`);
        if (caps) parts.push(`${caps} ${caps === 1 ? "capability" : "capabilities"}`);
        message = parts.length
          ? `Added ${parts.join(", ")} to this role.`
          : "Recording captured nothing: its holders did not open or touch " +
            "anything a role controls while it ran.";
        // Within a role a denial vetoes, so an entity recorded under a `deny`
        // rule is added and then immediately overruled. The server works out
        // which ones and says so rather than dropping the denial on somebody's
        // behalf; saying nothing here would leave them to find out from a
        // dashboard that is still empty after a recording that looked fine.
        const blocked = result.blocked || [];
        if (blocked.length) {
          const one = blocked.length === 1;
          const named = blocked.slice(0, 5).join(", ");
          const rest = blocked.length - 5;
          message +=
            ` ${one ? "One entity was" : `${blocked.length} entities were`} added,` +
            ` but a deny rule on this role still overrules ${one ? "it" : "them"}:` +
            ` ${named}${rest > 0 ? ` and ${rest} more` : ""}.`;
        }
        // The same for screens. Granting an app only ever grows this role's own
        // allow list, so a denial on it still wins, and a sidebar that is still
        // missing the screen is a worse way to find that out.
        const blockedApps = result.blocked_apps || [];
        if (blockedApps.length) {
          const one = blockedApps.length === 1;
          message +=
            ` ${one ? "One screen is" : `${blockedApps.length} screens are`}` +
            ` still denied by a rule on this role:` +
            ` ${blockedApps.slice(0, 5).join(", ")}` +
            `${blockedApps.length > 5 ? ` and ${blockedApps.length - 5} more` : ""}.`;
        }
      },
      () => message
    );
  }

  /**
   * A role with no baseline and no granting exception can open every dashboard
   * and find all of them empty, because the app list decides which screens
   * exist and this decides what is on them. That is the first thing people get
   * caught by, so it says so rather than leaving them to work it out.
   */
  _refreshSeesNothing() {
    const host = this.shadowRoot.getElementById("sees-nothing");
    if (!host) return;
    const draft = this._draft;
    const grants =
      draft.base !== "none" ||
      draft.rules.some((rule) => rule.access !== "none" && rule.ids.length) ||
      Object.keys(draft.dashboardLevels).length > 0;
    host.innerHTML = grants
      ? ""
      : `<ha-alert alert-type="info">This role can see no entities, so its
         dashboards will open but come up empty. Add an exception below to let
         it see something. Ticking a dashboard under "Where this role can go"
         decides whether the screen is reachable, not what is on it.</ha-alert>`;
  }

  /** One line per section, so a folded form still says what it holds. */
  _summary(section) {
    const draft = this._draft;
    switch (section) {
      case "apps": {
        const hidden = this._visibleApps().filter((a) =>
          draft.appDenied.includes(a.url_path)
        );
        return hidden.length ? `${hidden.length} hidden` : "Everything visible";
      }
      case "dashboards": {
        const levels = Object.values(draft.dashboardLevels || {});
        const editable = (draft.dashboardEdit || []).length;
        let summary = levels.length
          ? `${levels.length} carrying contents`
          : "Open only, no contents";
        if (editable) summary += `, ${editable} editable`;
        if (editable && draft.reportAsAdmin) summary += " (reports as admin)";
        return summary;
      }
      case "entities": {
        const base = (BASE.find((o) => o.value === draft.base) || {}).label || "";
        const rules = draft.rules.filter((r) => r.ids && r.ids.length).length;
        return rules ? `${base}, ${rules} exception${rules === 1 ? "" : "s"}` : base;
      }
      case "details": {
        const rules = draft.attrRules.filter((r) => r.names.length).length;
        return rules ? `${rules} rule${rules === 1 ? "" : "s"}` : "Nothing hidden";
      }
      case "choices": {
        const rules = draft.choiceRules.filter((r) => r.options.length).length;
        return rules ? `${rules} select${rules === 1 ? "" : "s"}` : "Anything on any";
      }
      case "history":
      case "logbook": {
        const key = section === "history" ? "historyRules" : "logbookRules";
        const rules = draft[key].filter((r) => r.ids.length).length;
        return rules ? `${rules} grant${rules === 1 ? "" : "s"}` : "Follows read";
      }
      case "admin": {
        if ((draft.tiers || {}).max === "admin") return "A full administrator";
        const n = this._chosenCapabilities("administration").length;
        return n ? `${n} of the settings` : "No settings";
      }
      case "additional": {
        const n = this._chosenCapabilities("additional").length;
        return n ? `${n} allowed` : "Nothing allowed";
      }
      case "hours": {
        const windows = draft.schedule.filter(
          (w) => w.days.length || w.start || w.end
        ).length;
        return windows
          ? `${windows} window${windows === 1 ? "" : "s"}`
          : "Always in force";
      }
      case "location": {
        const zones = (draft.location.zones || []).length;
        if (!zones) return "Anywhere";
        const word = draft.location.mode === "not_in" ? "away from" : "inside";
        return `${word} ${zones} zone${zones === 1 ? "" : "s"}`;
      }
      default:
        return "";
    }
  }

  _refreshSummaries() {
    if (!this._draft) return;
    this.shadowRoot.querySelectorAll("[data-section]").forEach((panel) => {
      const summary = this._summary(panel.dataset.section);
      const state = panel.querySelector(".sec-state");
      if (state) state.textContent = summary ? `— ${summary}` : "";
      else panel.header = summary
        ? `${panel.dataset.title} — ${summary}`
        : panel.dataset.title;
    });
    this._refreshToggleLabel();
  }

  _refreshToggleLabel() {
    const button = this.shadowRoot.getElementById("toggle-sections");
    if (!button) return;
    const sections = this.shadowRoot.querySelectorAll("[data-section]");
    const allOpen = sections.length > 0 && this._open.size >= sections.length;
    button.textContent = allOpen ? "Collapse all" : "Expand all";
  }

  _toggleSections() {
    const sections = [...this.shadowRoot.querySelectorAll("[data-section]")];
    const open = this._open.size < sections.length;
    this._open = new Set(open ? sections.map((s) => s.dataset.section) : []);
    sections.forEach((panel) => {
      panel.expanded = open;
    });
    this._refreshSummaries();
  }

  /**
   * The rule the rows below are exceptions to. It sits first because that is
   * the order it is read in -- start here, then override -- which is also why
   * it says "every entity" rather than "every other": at the top, "other" has
   * nothing to be other than yet.
   */
  _fallbackRow(what, value, note, id) {
    const row = document.createElement("div");
    row.className = "fallback";
    if (id) row.id = id;
    row.innerHTML = `<span class="what">${esc(what)}${
      note ? `<span class="note">${esc(note)}</span>` : ""
    }</span>
      <span class="value">${esc(value)}</span>`;
    return row;
  }

  /** The row every other row is an exception to, and where its value is set. */
  _baselineRow(locked) {
    const row = this._fallbackRow(
      "Every entity",
      "",
      "Unless a row below says otherwise",
      "baseline-row"
    );
    row.className = `fallback ${TONE[this._draft.base] || ""}`;
    row.querySelector(".value").remove();
    row.appendChild(
      this._select(BASE, this._draft.base, locked, "Access", (value) => {
        this._draft.base = value;
        row.className = `fallback ${TONE[value] || ""}`;
        this._refreshSeesNothing();
        this._syncRaw();
      })
    );
    return row;
  }

  _mountRules(host, locked) {
    host.innerHTML = "";
    this._refreshSeesNothing();
    host.appendChild(this._baselineRow(locked));
    this._draft.rules.forEach((rule, index) => {
      host.appendChild(this._ruleRow(rule, index, locked));
    });
  }

  _mountSchedule(host, locked) {
    host.innerHTML = "";
    if (!this._draft.schedule.length) {
      host.appendChild(
        this._fallbackRow("Every hour of every day", "In force")
      );
      return;
    }
    this._draft.schedule.forEach((window, index) => {
      host.appendChild(this._windowRow(window, index, locked));
    });
  }

  _mountLocation(host, locked) {
    host.innerHTML = "";
    const loc = this._draft.location;

    // Built through the same helper as every other dropdown here. A bare
    // `ha-selector` renders from its `value` property and nothing wrote the new
    // one back, so picking the other option re-rendered the old one and the
    // choice never stuck.
    const mode = this._select(
      LOCATION_MODES,
      loc.mode || "in",
      locked,
      "When to apply",
      (value) => {
        loc.mode = value || "in";
        this._refreshSummaries();
      }
    );

    const zones = document.createElement("ha-selector");
    zones.hass = this._hass;
    zones.selector = { entity: { filter: { domain: "zone" }, multiple: true } };
    zones.label = "Zones (anywhere if empty)";
    zones.required = false;
    zones.value = loc.zones.slice();
    zones.disabled = locked;
    zones.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      const value = event.detail.value;
      loc.zones = Array.isArray(value) ? value : value ? [value] : [];
      this._refreshSummaries();
    });

    // `.field` is what every other stacked control here uses for its spacing;
    // appended bare, the two sat flush against each other.
    for (const el of [mode, zones]) {
      const field = document.createElement("div");
      field.className = "field";
      field.append(el);
      host.append(field);
    }
  }

  _windowRow(window, index, locked) {
    const row = document.createElement("div");
    row.className = "srule";

    const days = document.createElement("ha-selector");
    days.hass = this._hass;
    days.selector = { select: { multiple: true, options: DAYS } };
    days.label = "Days (any if empty)";
    days.required = false;
    days.value = window.days.slice();
    days.disabled = locked;
    days.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      const value = event.detail.value;
      window.days = Array.isArray(value) ? value : value ? [value] : [];
    });

    const from = this._time(window.start, "From", locked, (value) => {
      window.start = value;
    });
    const until = this._time(window.end, "Until", locked, (value) => {
      window.end = value;
    });
    const remove = this._removeButton(locked, () => {
      this._draft.schedule.splice(index, 1);
      this._mountSchedule(this.shadowRoot.getElementById("schedule"), locked);
    });

    days.classList.add("f-days");
    from.classList.add("f-from");
    until.classList.add("f-until");
    remove.classList.add("f-remove");
    row.append(days, from, until, remove);
    return row;
  }

  _mountAttrRules(host, locked) {
    host.innerHTML = "";
    host.appendChild(
      this._fallbackRow(
        "Every detail",
        "Shown in full",
        "Unless a rule below hides it"
      )
    );
    this._draft.attrRules.forEach((rule, index) => {
      host.appendChild(this._attrRow(rule, index, locked));
    });
  }

  /**
   * `ha-select` renders its own items from an `options` property. Slotted
   * children are ignored unless they are `ha-dropdown-item`s, which is why a
   * list of `ha-list-item`s showed the raw value and selected nothing.
   *
   * It is also controlled: choosing an item announces the new value but does
   * not adopt it, so the value has to be written back. Without that the draft
   * changed while the box went on showing the old choice -- which reads as a
   * broken dropdown, and is worse than one, because saving then applied a
   * setting the screen said was not selected.
   */
  _select(options, value, locked, label, onChange, id) {
    const el = document.createElement("ha-select");
    if (id) el.id = id;
    el.label = label;
    el.options = options.map((o) => ({ value: o.value, label: o.label }));
    el.value = value;
    el.disabled = locked;
    el.addEventListener("selected", (event) => {
      event.stopPropagation();
      const next = event.detail ? event.detail.value : el.value;
      if (next === undefined || next === null) return;
      el.value = next;
      onChange(next);
    });
    return el;
  }

  /** A clock time, stored as HH:MM. */
  _time(value, label, disabled, onChange) {
    const el = document.createElement("ha-selector");
    el.hass = this._hass;
    el.selector = { time: { no_second: true } };
    el.label = label;
    el.required = false;
    el.value = value || undefined;
    el.disabled = disabled;
    el.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      // The selector hands back HH:MM:SS; the seconds are noise here.
      const next = event.detail.value;
      onChange(next ? String(next).split(":").slice(0, 2).join(":") : "");
    });
    return el;
  }

  /** A multi-line field, rendered through the selector Home Assistant uses. */
  _multiline(value, label, disabled, onChange) {
    const el = document.createElement("ha-selector");
    el.hass = this._hass;
    el.selector = { text: { multiline: true } };
    el.label = label;
    // The selector marks its field required by default, which puts a "*" on a
    // label for something that is perfectly fine left empty.
    el.required = false;
    el.value = value;
    el.disabled = disabled;
    el.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      onChange(event.detail.value == null ? "" : String(event.detail.value));
    });
    return el;
  }

  _removeButton(locked, onClick) {
    const button = document.createElement("ha-icon-button");
    button.label = "Remove";
    button.path = ICON_CLOSE;
    button.disabled = locked;
    button.addEventListener("click", onClick);
    return button;
  }

  _mountChoiceRules(host, locked) {
    if (!host) return;
    host.innerHTML = "";
    host.appendChild(
      this._fallbackRow(
        "Every option",
        "Free to choose",
        "Unless a rule below narrows it"
      )
    );
    this._draft.choiceRules.forEach((rule, index) => {
      host.appendChild(this._choiceRow(rule, index, locked));
    });
  }

  /**
   * The options the selects a choice rule targets actually offer.
   *
   * Read off the entities rather than typed, because a rule is matched
   * exactly: "jan" where the select says "Jan" is a rule that reads as
   * restricting one option and in fact permits none, and neither saving it nor
   * being refused by it says so. The options are the shortest list in the
   * house and the panel already has them.
   *
   * Kept in the order each select declares, which is the order its dropdown
   * shows. A target the panel cannot resolve to entities on its own -- an
   * area, a label, a floor -- offers every select's options instead, and the
   * field takes a value that is on no list either way.
   */
  _optionsOffered(rule) {
    const states = (this._hass || {}).states || {};
    const isSelect = (id) => SELECT_DOMAINS.includes(id.split(".")[0]);

    let ids;
    if (rule.target === "entity_ids") {
      ids = rule.ids;
    } else if (rule.target === "domains") {
      ids = Object.keys(states).filter((id) => rule.ids.includes(id.split(".")[0]));
    } else {
      ids = Object.keys(states).filter(isSelect);
    }

    const offered = [];
    const add = (option) => {
      if (typeof option === "string" && option && !offered.includes(option)) {
        offered.push(option);
      }
    };
    ids.forEach((id) => (((states[id] || {}).attributes || {}).options || []).forEach(add));
    // Whatever the rule already says stays on the list even if no select
    // offers it now, or opening the editor would quietly drop it.
    rule.options.forEach(add);
    return offered;
  }

  _choiceRow(rule, index, locked) {
    const row = document.createElement("div");
    row.className = "rule deny";

    const target = this._select(TARGETS, rule.target, locked, "Applies to", (value) => {
      rule.target = value;
      rule.ids = [];
      this._mountChoiceRules(this.shadowRoot.getElementById("choice-rules"), locked);
    });

    const remount = () =>
      this._mountChoiceRules(this.shadowRoot.getElementById("choice-rules"), locked);

    const picker = document.createElement("div");
    picker.className = "picker";
    // Which selects the rule covers decides what there is to choose from, so
    // the option field is rebuilt whenever that changes.
    picker.appendChild(this._pickerFor(rule, locked, remount));

    const options = document.createElement("ha-selector");
    options.hass = this._hass;
    options.selector = {
      select: {
        multiple: true,
        // A target the panel cannot resolve to entities still has to be
        // expressible, and so does an option a select does not offer yet.
        custom_value: true,
        options: this._optionsOffered(rule).map((o) => ({ value: o, label: o })),
      },
    };
    options.label = "Options they may choose";
    options.required = false;
    options.value = rule.options.slice();
    options.disabled = locked;
    options.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      const value = event.detail.value;
      rule.options = Array.isArray(value) ? value : value ? [value] : [];
    });

    const remove = this._removeButton(locked, () => {
      this._draft.choiceRules.splice(index, 1);
      this._mountChoiceRules(this.shadowRoot.getElementById("choice-rules"), locked);
    });

    target.classList.add("f-target");
    options.classList.add("f-detail");
    remove.classList.add("f-remove");
    row.append(target, picker, options, remove);
    return row;
  }

  _attrRow(rule, index, locked) {
    const row = document.createElement("div");
    row.className = "rule deny";

    const target = this._select(TARGETS, rule.target, locked, "Applies to", (value) => {
      rule.target = value;
      rule.ids = [];
      this._mountAttrRules(this.shadowRoot.getElementById("attr-rules"), locked);
    });

    const picker = document.createElement("div");
    picker.className = "picker";
    picker.appendChild(this._pickerFor(rule, locked));

    const names = document.createElement("ha-input");
    names.label = "Attributes";
    names.value = rule.names.join(", ");
    names.placeholder = "latitude, longitude, gps_*";
    names.disabled = locked;
    names.addEventListener("change", () => {
      rule.names = names.value.split(",").map((n) => n.trim()).filter(Boolean);
    });

    const remove = this._removeButton(locked, () => {
      this._draft.attrRules.splice(index, 1);
      this._mountAttrRules(this.shadowRoot.getElementById("attr-rules"), locked);
    });

    target.classList.add("f-target");
    names.classList.add("f-detail");
    remove.classList.add("f-remove");
    row.append(target, picker, names, remove);
    return row;
  }

  _mountGrantRules(section, host, locked) {
    if (!host) return;
    host.innerHTML = "";
    host.appendChild(
      this._fallbackRow(
        "The role's own entities",
        section.follows,
        "Unless a rule below adds one"
      )
    );
    this._draft[section.draft].forEach((rule, index) => {
      host.appendChild(this._grantRow(section, rule, index, locked));
    });
  }

  _grantRow(section, rule, index, locked) {
    const row = document.createElement("div");
    // A grant only ever widens reading, so it reads as an allowance.
    row.className = "rule allow";

    const remount = () =>
      this._mountGrantRules(
        section,
        this.shadowRoot.getElementById(`${section.id}-rules`),
        locked
      );

    const target = this._select(TARGETS, rule.target, locked, "Applies to", (value) => {
      rule.target = value;
      rule.ids = [];
      remount();
    });

    const picker = document.createElement("div");
    picker.className = "picker";
    picker.appendChild(this._pickerFor(rule, locked, remount));

    const remove = this._removeButton(locked, () => {
      this._draft[section.draft].splice(index, 1);
      remount();
    });

    target.classList.add("f-target");
    remove.classList.add("f-remove");
    row.append(target, picker, remove);
    return row;
  }

  _ruleRow(rule, index, locked) {
    const row = document.createElement("div");
    row.className = `rule ${TONE[rule.access] || ""}`;

    const target = this._select(TARGETS, rule.target, locked, "Applies to", (value) => {
      rule.target = value;
      rule.ids = [];
      this._mountRules(this.shadowRoot.getElementById("rules"), locked);
      this._syncRaw();
    });

    const picker = document.createElement("div");
    picker.className = "picker";
    picker.appendChild(this._pickerFor(rule, locked));

    const access = this._select(ACCESS, rule.access, locked, "Access", (value) => {
      rule.access = value;
      row.className = `rule ${TONE[value] || ""}`;
      this._refreshSeesNothing();
      this._syncRaw();
    });

    const remove = this._removeButton(locked, () => {
      this._draft.rules.splice(index, 1);
      this._mountRules(this.shadowRoot.getElementById("rules"), locked);
      this._syncRaw();
    });

    target.classList.add("f-target");
    access.classList.add("f-detail");
    remove.classList.add("f-remove");
    row.append(target, picker, access, remove);
    return row;
  }

  _pickerFor(rule, locked, onChange) {
    const target = TARGETS.find((t) => t.value === rule.target);

    // Domains have no Home Assistant picker, so one is built from the domains
    // this instance actually has.
    const selector = target.selector || {
      select: {
        multiple: true,
        options: [...new Set(Object.keys(this._hass.states).map((e) => e.split(".")[0]))]
          .sort()
          .map((d) => ({ value: d, label: d })),
      },
    };

    const el = document.createElement("ha-selector");
    el.hass = this._hass;
    el.selector = selector;
    el.value = rule.ids.slice();
    el.disabled = locked;
    el.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      const value = event.detail.value;
      rule.ids = Array.isArray(value) ? value : value ? [value] : [];
      this._refreshSeesNothing();
      this._syncRaw();
      if (onChange) onChange();
    });
    return el;
  }

  _syncRaw() {
    const raw = this.shadowRoot.getElementById("raw");
    if (raw) {
      raw.value = JSON.stringify(writeRules(this._draft.base, this._draft.rules), null, 2);
    }
  }

  _usersView() {
    const rows = this._bindings
      .map((user) => {
        // Checkboxes rather than a single select: a person can hold more than
        // one role, and a single select would quietly drop the others on save.
        const boxes = this._roles
          .map(
            (role) => `<div class="check">
              <ha-checkbox data-user="${esc(user.user_id)}"
                value="${esc(role.id)}"
                ${user.role_ids.includes(role.id) ? "checked" : ""}
                ${user.is_owner ? "disabled" : ""}></ha-checkbox>
              <span class="check-label">${esc(role.name)}</span>
            </div>`
          )
          .join("");
        const note = user.is_owner
          ? '<span class="badge">owner, always unrestricted</span>'
          : "";
        const fallback = user.role_ids.length
          ? ""
          : `<div class="hint" style="margin:6px 0 0">Unassigned, so they keep the
             access Home Assistant already gives them (${user.is_admin ? "Administrator" : "User"}).</div>`;
        return `<tr>
          <td>${esc(user.name || user.user_id)} ${note}</td>
          <td><div class="checks">${boxes}</div>${fallback}</td>
        </tr>`;
      })
      .join("");

    return `<ha-card>
      <div class="card-content">
        <h2>Users</h2>
        <p class="hint">Anyone unassigned keeps exactly the
          access Home Assistant already gives them, so you can roll this out one
          person at a time. The owner is always unrestricted, and that is the way
          back in if a role locks you out.</p>
        <table><thead><tr><th>Person</th><th>Role</th></tr></thead><tbody>${rows}</tbody></table>
        <div class="actions"><ha-button id="save-bindings">Save</ha-button></div>
      </div>
    </ha-card>`;
  }

  _settingsView() {
    const s = this._settings;
    if (!s)
      return `<ha-card><div class="card-content"><p class="hint">Loading.</p></div></ha-card>`;

    // Home Assistant has an options flow for these and no way to open it: the
    // Configure gear goes to this panel instead, and there is no second way in.
    // So they live here, where everything else about this is administered.
    //
    // The inputs are mounted in code rather than written as markup, like every
    // other field in this panel: they are Home Assistant's own components and
    // take their value as a property, not an attribute.
    return `<ha-card>
      <div class="card-content">
        <h2>Where this answers</h2>
        <p class="hint">Changing any of these restarts the listener, which drops
          the connection this page is using. Reload afterwards.</p>
        <div id="settings-fields"></div>

        <h3>Network lockdown</h3>
        <p class="hint">When enabled, Home Assistant is moved to answer only on
          its own machine and restarted. The proxy becomes the only way in from
          the network, which is what makes the roles enforceable. Without this,
          anyone can bypass the proxy by connecting to the upstream port
          directly.</p>
        <div class="field">
          <div class="check">
            <ha-switch id="set-manage-http" ${s.manage_http ? "checked" : ""}></ha-switch>
            <span class="check-label">Manage HTTP configuration</span>
          </div>
        </div>

        <h3>Dashboards</h3>
        <p class="hint">A dashboard's contents decide what the roles holding it
          can see, and they are re-read whenever Home Assistant says one
          changed. This is for when you would rather not take its word for it.</p>
        <div class="actions">
          <ha-button id="refresh-dashboards">Re-read dashboards</ha-button>
        </div>

        ${
          s.moved
            ? `<h3>Uninstalling</h3>
        <p class="hint">This integration moved Home Assistant to answer only on
          its own machine. If it is removed or disabled and nothing puts that
          back, Home Assistant is left off the network, and getting in again
          needs a shell on the machine it runs on.</p>
        <div class="field">
          <div class="check">
            <ha-switch id="set-restore" ${s.restore_network_on_removal ? "checked" : ""}></ha-switch>
            <span class="check-label">Put Home Assistant back if this is removed</span>
          </div>
        </div>`
            : ""
        }

        <div class="actions">
          <ha-button id="save-settings" raised>Save</ha-button>
        </div>
      </div>
    </ha-card>`;
  }

  /** Build the address fields, writing straight back into the loaded settings. */
  _mountSettings() {
    const host = this.shadowRoot.getElementById("settings-fields");
    if (!host || !this._settings) return;
    host.innerHTML = "";

    const port = { number: { min: 1, max: 65535, step: 1, mode: "box" } };
    const text = { text: {} };
    const fields = [
      ["proxy_port", "Proxy port", port, "The port browsers connect to."],
      [
        "bind_address",
        "Bind address",
        text,
        "Which network to answer on. 0.0.0.0 means all of them.",
      ],
      [
        "upstream_host",
        "Home Assistant host",
        text,
        "Where Home Assistant itself listens. Leave this as 127.0.0.1.",
      ],
      [
        "upstream_port",
        "Home Assistant port",
        port,
        "Where Home Assistant answers instead. Nothing you use needs to know about it.",
      ],
    ];

    for (const [key, label, selector, hint] of fields) {
      const el = document.createElement("ha-selector");
      el.hass = this._hass;
      el.selector = selector;
      el.label = label;
      el.required = false;
      el.value = this._settings[key];
      el.addEventListener("value-changed", (event) => {
        event.stopPropagation();
        this._settings[key] = event.detail.value;
      });

      const field = document.createElement("div");
      field.className = "field";
      field.append(el);
      const note = document.createElement("p");
      note.className = "hint";
      note.style.margin = "4px 0 0";
      note.textContent = hint;
      field.append(note);
      host.append(field);
    }
  }

  /** Does a denial match the current text needle and reason chip? */
  _denialMatches(d) {
    if (this._denialReason && d.reason !== this._denialReason) return false;
    const needle = this._denialFilter.trim().toLowerCase();
    if (!needle) return true;
    // Match on everything the row shows, so what you can read you can search:
    // person, command, reason in words, diagnostic and the entities.
    const hay = [
      d.user_name,
      d.user_id,
      d.name,
      this._reason(d.reason),
      d.detail,
      (d.resources || []).join(" "),
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(needle);
  }

  _denialsView() {
    // The reasons actually present, so a chip never offers a filter that would
    // empty the table. Kept in the order the const lists them for stability.
    const present = new Set(this._denials.map((d) => d.reason));
    const chips = [["", "All"]]
      .concat(REASONS.filter(([id]) => present.has(id)))
      .map(
        ([id, label]) =>
          `<button class="chip" data-reason="${esc(id)}"
             aria-pressed="${this._denialReason === id}">${esc(label)}</button>`
      )
      .join("");

    const shown = this._denials.filter((d) => this._denialMatches(d));
    const body = this._denialRowsHtml(shown);

    return `<ha-card>
      <div class="card-content">
        <h2>Recent denials</h2>
        <p class="hint">The person is told only that they do not have permission,
          and which accessory when it is one they can already see. Everything
          else &mdash; the command, the tier, the entities &mdash; would describe
          the policy to them, so it is kept here instead. This is where to look
          when someone says something stopped working.</p>
        <div class="denial-tools">
          <ha-input id="denial-filter" type="search"
            label="Filter denials"
            placeholder="Person, command, entity&hellip;"
            value="${esc(this._denialFilter)}"></ha-input>
          <div class="chips" id="denial-reasons">${chips}</div>
        </div>
        <div class="actions" style="margin-top:0">
          <ha-button id="load-denials">Refresh</ha-button>
          ${
            this._denials.length
              ? `<span class="hint" id="denial-count" style="margin:0">Showing ${shown.length} of ${this._denials.length}.</span>`
              : ""
          }
        </div>
        <table>
          <thead><tr><th class="nowrap">When</th><th>Person</th><th>Request</th><th>Why</th><th>Entities</th></tr></thead>
          <tbody id="denial-rows">${body}</tbody>
        </table>
      </div>
    </ha-card>`;
  }

  /** The table body for a set of denials, with the three empty states. */
  _denialRowsHtml(shown) {
    const rows = shown
      .map(
        (d) => `<tr>
          <td class="nowrap" title="${esc(
            d.ts ? new Date(d.ts * 1000).toLocaleString() : ""
          )}">${timeAgo(d.ts) ? esc(timeAgo(d.ts)) : "&mdash;"}</td>
          <td>${esc(d.user_name || d.user_id)}</td>
          <td><code>${esc(d.name)}</code>${
            d.count > 1 ? ` <span class="hint">&times;${d.count}</span>` : ""
          }</td>
          <td>${esc(this._reason(d.reason))}${
            // Absent on denials recorded before this was logged, and on the
            // few refusals that carry no diagnostic worth showing.
            d.detail ? `<span class="detail">${esc(d.detail)}</span>` : ""
          }</td>
          <td class="hint" style="margin:0">${esc(d.resources.join(", "))}</td>
        </tr>`
      )
      .join("");
    if (rows) return rows;
    // Two distinct empty states: nothing was ever refused, or everything was
    // filtered out. They mean different things to whoever is looking.
    return this._denials.length
      ? '<tr><td colspan="5" class="hint">No denials match this filter.</td></tr>'
      : '<tr><td colspan="5" class="hint">Nothing refused yet.</td></tr>';
  }

  /**
   * Redraw the denials table body and the count in place, leaving the filter
   * field alone so typing into it never loses focus.
   */
  _refreshDenialRows() {
    const root = this.shadowRoot;
    const tbody = root.getElementById("denial-rows");
    if (!tbody) return;
    const shown = this._denials.filter((d) => this._denialMatches(d));
    tbody.innerHTML = this._denialRowsHtml(shown);
    const count = root.getElementById("denial-count");
    if (count) count.textContent = `Showing ${shown.length} of ${this._denials.length}.`;
  }

  /**
   * Built-in panels carry a translation key in `title` rather than a name, so
   * the sidebar reads it through `localize`. Two of them key off `url_path`
   * instead. Dashboards and add-ons have a real title and fall through.
   */
  _appTitle(app) {
    const key =
      app.url_path === "profile" || app.url_path === "notfound"
        ? `panel.${app.url_path}`
        : `panel.${app.title}`;
    const localize = this._hass && this._hass.localize;
    return (localize && localize(key)) || app.title || app.url_path;
  }

  _visibleApps() {
    return (this._catalog ? this._catalog.apps : [])
      .filter((app) => !SYSTEM_PANELS.includes(app.url_path))
      .map((app) => ({ ...app, label: this._appTitle(app) }))
      .sort((a, b) => a.label.localeCompare(b.label));
  }

  _reason(reason) {
    return REASON_LABELS[reason] || reason;
  }

  /**
   * Switch to a tab, from a click or an arrow key. Shared so both routes leave
   * the same state behind.
   *
   * `focus` asks for the newly selected tab button to take focus, which is what
   * keyboard navigation needs since the button it was on has just been replaced.
   * It is recorded rather than done here: the Denials and Settings tabs fetch
   * their own data and re-render when it lands, which is *after* this function
   * returns, so focusing now would focus a button that is about to be thrown
   * away -- and keyboard focus would land back on the body, one arrow key into
   * the strip. `_render` consumes the flag once the buttons it names exist.
   *
   * Leaving the Roles tab abandons the draft, so it asks first, the same way
   * picking another role does.
   */
  async _selectTab(tab, focus = false) {
    if (tab === this._tab && !focus) return;
    if (this._tab === "roles" && tab !== "roles" && !(await this._confirmDiscard())) {
      return;
    }
    this._tab = tab;
    this._notice = null;
    this._syncUrl();
    if (focus) this._focusTab = tab;
    // Denials and settings fetch their own data, and `_loadForTab` re-renders
    // once it lands; everything else renders now.
    if (tab === "denials" || tab === "settings") this._loadForTab();
    else this._render();
  }

  /**
   * Move to another role, asking first if the current one has unsaved edits.
   * The draft lives only in the panel, so switching away without saving drops it
   * silently -- which for an access-control change reads as "I set that" when
   * nothing was set.
   */
  async _switchRole(roleId) {
    if (roleId === this._selected) return;
    if (!(await this._confirmDiscard())) return;
    this._selected = roleId;
    this._syncUrl();
    this._loadDraft();
    this._render();
  }

  _wire() {
    const root = this.shadowRoot;
    const tabButtons = [...root.querySelectorAll('[role="tab"]')];
    tabButtons.forEach((b, index) => {
      b.onclick = () => this._selectTab(b.dataset.tab);
      // The WAI-ARIA tabs pattern: Left/Right move along the strip and wrap,
      // Home/End jump to the ends. Activation follows focus (the common
      // "automatic" variant), which is also what a click does, so the two
      // ways in behave the same.
      b.onkeydown = (event) => {
        const last = tabButtons.length - 1;
        let next = null;
        if (event.key === "ArrowRight") next = index === last ? 0 : index + 1;
        else if (event.key === "ArrowLeft") next = index === 0 ? last : index - 1;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = last;
        if (next === null) return;
        event.preventDefault();
        // `true` asks for the new tab button to take focus once the render that
        // creates it has run. It cannot be focused here: the button that exists
        // now is about to be replaced, and for a tab that fetches its own data
        // the replacement happens after an await.
        this._selectTab(tabButtons[next].dataset.tab, true);
      };
    });
    root.querySelectorAll("[data-role]").forEach((item) => {
      item.onclick = () => this._switchRole(item.dataset.role);
    });
    root.querySelectorAll("[data-move]").forEach((button) => {
      button.addEventListener("click", (event) => {
        // The whole row opens the role, so moving it must not also open it.
        event.stopPropagation();
        this._moveRole(
          button.dataset.moveId,
          button.dataset.move === "up" ? -1 : 1
        );
      });
    });

    const on = (id, handler) => {
      const el = root.getElementById(id);
      if (el) el.addEventListener("click", handler);
    };
    // Creating a role selects the new one, so it abandons the draft too.
    on("new-role", async () => {
      if (await this._confirmDiscard()) this._createRole();
    });
    on("toggle-sections", () => this._toggleSections());
    on("record-start", () => this._record("start"));
    on("record-stop", () => this._record("keep"));
    on("record-discard", () => this._record("discard"));
    on("save", () => this._saveRole());
    on("clone", () => this._cloneRole());
    on("delete", () => this._deleteRole());
    on("save-bindings", () => this._saveBindings());
    on("load-denials", () => this._loadDenials());

    // The denials filter updates the table in place rather than re-rendering
    // the tab: a full render on every keystroke would take focus off the field
    // mid-word. The chips do re-render, since a click does not hold focus.
    const filter = root.getElementById("denial-filter");
    if (filter) {
      filter.addEventListener("input", () => {
        this._denialFilter = filter.value || "";
        this._refreshDenialRows();
      });
    }
    root.querySelectorAll("[data-reason]").forEach((chip) => {
      chip.addEventListener("click", () => {
        this._denialReason = chip.dataset.reason;
        this._render();
      });
    });
    on("save-settings", () => this._saveSettings());
    on("refresh-dashboards", () => this._refreshDashboards());
    on("add-window", () => {
      this._draft.schedule.push({ days: [], start: "", end: "" });
      this._mountSchedule(root.getElementById("schedule"), false);
    });
    on("add-choice", () => {
      this._draft.choiceRules.push({ target: "entity_ids", ids: [], options: [] });
      this._mountChoiceRules(root.getElementById("choice-rules"), false);
    });
    on("add-attr", () => {
      this._draft.attrRules.push({ target: "domains", ids: [], names: [] });
      this._mountAttrRules(root.getElementById("attr-rules"), false);
    });
    for (const section of GRANT_SECTIONS) {
      on(`add-${section.id}`, () => {
        this._draft[section.draft].push({ target: "entity_ids", ids: [] });
        this._mountGrantRules(
          section,
          root.getElementById(`${section.id}-rules`),
          false
        );
      });
    }
    on("add-rule", () => {
      this._draft.rules.push({ target: "area_ids", ids: [], access: "none" });
      this._mountRules(root.getElementById("rules"), false);
      this._syncRaw();
    });

  }

  /**
   * The two boxes describe one level, not two independent ones, so ticking the
   * deeper one implies the shallower and unticking the shallower one drops what
   * it carried.
   *
   * There was a third, "can control it", which granted control of whatever the
   * dashboard showed. Dashboards are editable, so it was a way to hand out
   * control the role's entity list never gave; control now comes from that list
   * alone. A role still holding the old level reads as this one.
   *
   * "Can edit" is unrelated to either: it governs the dashboard's own layout,
   * not what the role sees or controls on it, so it only implies "open" and
   * is otherwise independent of the level.
   */
  _wireDashboards(locked) {
    if (locked) return;
    const root = this.shadowRoot;
    for (const box of root.querySelectorAll("[data-dash]")) {
      box.addEventListener("change", () => {
        const path = box.dataset.dash;
        const row = [...root.querySelectorAll(`[data-dash="${path}"]`)];
        const at = (which) => row.find((b) => b.dataset.level === which);
        const on = box.checked;
        const which = box.dataset.level;

        if (which === "open" && !on) {
          at("content").checked = false;
          at("edit").checked = false;
        } else if (which === "content" && on) {
          at("open").checked = true;
        } else if (which === "edit" && on) {
          at("open").checked = true;
        }

        const denied = !at("open").checked;
        const level = at("content").checked ? "content" : "empty";
        this._draft.appDenied = this._draft.appDenied.filter((p) => p !== path);
        if (denied) this._draft.appDenied.push(path);
        if (level === "empty") delete this._draft.dashboardLevels[path];
        else this._draft.dashboardLevels[path] = level;
        this._draft.dashboardEdit = this._draft.dashboardEdit.filter((p) => p !== path);
        if (at("edit").checked) this._draft.dashboardEdit.push(path);
        this._refreshSeesNothing();
      });
    }
  }

  async _refreshDashboards() {
    await this._guard(async () => {
      const result = await this._call("dashboards/refresh");
      const counts = result.dashboards || {};
      const names = Object.keys(counts);
      this._pending = names.length
        ? `Re-read ${names.length} dashboard${names.length === 1 ? "" : "s"}: ${names
            .map((n) => `${n} (${counts[n]})`)
            .join(", ")}.`
        : "No dashboards with a stored config to read.";
    });
  }

  _payload() {
    const root = this.shadowRoot;
    const { allow, deny } = writeRules(this._draft.base, this._draft.rules);
    return {
      name: root.getElementById("name").value.trim(),
      allow,
      deny,
      capabilities: [...(this._draft.capabilities || [])],
      tiers: {
        max: root.getElementById("tier-admin").checked ? "admin" : "user",
        allow: [...this._draft.tierAllow],
        deny: [...this._draft.tierDeny],
      },
      attributes: {
        deny: [],
        rules: this._draft.attrRules
          .filter((rule) => rule.names.length)
          .map((rule) => ({
            target: rule.target,
            ids: rule.ids,
            names: rule.names,
          })),
      },
      choices: {
        // A rule naming no option would read as "nothing may be chosen", which
        // the deny side says more clearly, so it is not written at all.
        rules: this._draft.choiceRules
          .filter((rule) => rule.options.length)
          .map((rule) => ({
            target: rule.target,
            ids: rule.ids,
            options: rule.options,
          })),
      },
      // A rule naming nothing has selected no entity yet; it grants nothing, so
      // it is not written -- and the compiler drops one that arrives anyway,
      // because an unfinished rule read as "everything" is how a blank rule came
      // to hand over the history of a whole instance. A whole domain, area, label
      // or floor is a rule that names those ids, so it is kept.
      ...Object.fromEntries(
        GRANT_SECTIONS.map((section) => [
          section.id,
          {
            rules: this._draft[section.draft]
              .filter((rule) => rule.ids.length)
              .map((rule) => ({ target: rule.target, ids: rule.ids })),
          },
        ])
      ),
      schedule: {
        // Written as a list, and the older inline window is cleared so a role
        // saved after an upgrade does not carry both shapes at once.
        rules: this._draft.schedule.filter(
          (window) => window.days.length || window.start || window.end
        ),
        days: [],
        start: "",
        end: "",
      },
      location: {
        zones: [...this._draft.location.zones],
        mode: this._draft.location.mode,
      },
      apps: {
        dashboards: { ...this._draft.dashboardLevels },
        dashboard_edit: [...this._draft.dashboardEdit],
        report_as_admin: root.getElementById("report-as-admin").checked,
        allow: [...this._draft.appAllow],
        deny: this._deniedApps(root),
      },
    };
  }

  /**
   * The apps a role may not open, read back off the form.
   *
   * One list, written from two tables: the apps section has a box per app, and
   * the Dashboards table carries each dashboard's as its "Can open" column.
   * Reading only the first silently dropped every dashboard denial on save --
   * unticking "Can open" redrew unticked and granted the dashboard back, and a
   * url_path added through the role API disappeared the next time anyone
   * touched an unrelated checkbox.
   *
   * A denial the form draws no box for is carried rather than rebuilt: the
   * system panels, which are never offered, and anything a stored role names
   * that is not installed right now -- a stopped add-on, a deleted dashboard.
   * Those have no box to read, so rebuilding from boxes alone would grant them
   * back the moment the role was saved on an instance where they are missing.
   */
  _deniedApps(root) {
    const boxes = [
      ...root.querySelectorAll("[data-app]"),
      ...root.querySelectorAll('[data-dash][data-level="open"]'),
    ];
    // A checkbox with no value attribute reports "on", so read the dataset
    // rather than falling back to it.
    const path = (box) => box.dataset.app || box.dataset.dash;
    const offered = new Set(boxes.map(path));
    return [
      ...boxes.filter((box) => !box.checked).map(path),
      ...this._draft.appDenied.filter((denied) => !offered.has(denied)),
    ];
  }

  async _guard(action, done) {
    let keepDraft = false;
    try {
      this._notice = null;
      this._pending = null;
      await action();
      if (this._pending) {
        // The action edited the draft rather than the stored role, so the
        // refresh below must not read it back over the top.
        this._notice = { kind: "ok", text: this._pending };
        keepDraft = true;
      } else if (done) {
        this._notice = {
          kind: "ok",
          text: typeof done === "function" ? done() : done,
        };
      }
    } catch (err) {
      this._notice = { kind: "error", text: err.message || String(err) };
      keepDraft = this._pending !== null;
    }
    this._pending = null;
    await this._refresh(keepDraft);
  }

  async _moveRole(roleId, delta) {
    // Built-in roles are pinned above every custom role, and editing a role
    // is a separate action from moving it, so only custom rows can move.
    const current = this._roles.find((role) => role.id === roleId);
    const ids = this._roles.map((role) => role.id);
    const from = ids.indexOf(roleId);
    const to = from + delta;
    if (
      !current ||
      current.system_generated ||
      from < 0 ||
      to < 0 ||
      to >= ids.length ||
      this._roles[to].system_generated
    ) {
      return;
    }
    [ids[from], ids[to]] = [ids[to], ids[from]];
    try {
      this._notice = null;
      this._roles = await this._call("roles/reorder", { role_ids: ids });
      this._notice = { kind: "ok", text: "Role order saved." };
    } catch (err) {
      // Keep the list as it was: the stored order is what a reload reads.
      this._notice = { kind: "error", text: err.message || String(err) };
    }
    // Re-rendering remounts the editor, which would otherwise look at the
    // draft as a fresh baseline and hide unsaved edits.
    const baseline = this._baseline;
    this._render();
    this._baseline = baseline;
    this._refreshDirty();
    // Put focus back on the same role's control, using the opposite one when
    // the move reached an end and disabled it, so keyboard moves can repeat.
    const buttons = [...this.shadowRoot.querySelectorAll("[data-move]")];
    const forRole = buttons.filter((button) => button.dataset.moveId === roleId);
    const direction = delta < 0 ? "up" : "down";
    const target =
      forRole.find(
        (button) => button.dataset.move === direction && !button.disabled
      ) || forRole.find((button) => !button.disabled);
    if (target) target.focus();
  }

  _createRole() {
    this._guard(async () => {
      const role = await this._call("roles/create", { role: { name: "New role" } });
      this._selected = role.id;
    }, "Role created.");
  }

  _saveRole() {
    this._guard(async () => {
      await this._call("roles/update", {
        role_id: this._selected,
        changes: this._payload(),
      });
    }, "Saved. Anyone with this role is affected immediately.");
  }

  _cloneRole() {
    this._guard(async () => {
      const source = this._roles.find((r) => r.id === this._selected);
      const role = await this._call("roles/create", {
        role: {
          name: `${source.name} copy`,
          allow: source.allow,
          deny: source.deny,
          tiers: source.tiers,
          capabilities: source.capabilities,
          apps: source.apps,
          attributes: source.attributes,
          choices: source.choices,
          ...Object.fromEntries(
            GRANT_SECTIONS.map((section) => [section.id, source[section.id]])
          ),
          schedule: source.schedule,
        },
      });
      this._selected = role.id;
    }, "Cloned.");
  }

  /**
   * Ask before doing something that cannot be taken back, in a dialog built
   * from this panel's own markup and Home Assistant's theme variables.
   *
   * Not `show-dialog`. That event is how the rest of the frontend opens
   * `dialog-box`, and reaching it from a custom panel looks like it should work
   * and cannot: the manager only calls the `dialogImport` you hand it if the tag
   * is not already in its cache, and what it does with the result is
   * `element: dialogImport().then(() => createElement(tag))` followed by an
   * `await` on that promise. A custom panel has no way to fetch the chunk that
   * defines `dialog-box` -- the filename is content-hashed per release -- and
   * `customElements.whenDefined("dialog-box")` never resolves, because nothing
   * is going to define it. So the dialog never opens, *and* the manager's cache
   * is left holding a promise that will never settle, which hangs every later
   * `dialog-box` in the whole frontend for the life of the page: the next
   * "Restart Home Assistant?" or "Delete this automation?" silently does
   * nothing. Verified against the dialog manager in this version's bundle.
   *
   * So the dialog is ours. It uses `ha-button`, which this panel already relies
   * on, and the same CSS variables as everything else here, so it is themed
   * without depending on a chunk we cannot load. Escape and the backdrop
   * cancel, focus moves into the dialog and back out to wherever it came from,
   * and `window.confirm` is the fallback if the DOM is not there to put it in.
   */
  _confirm({ title, text, confirmText, dismissText, destructive = true }) {
    const root = this.shadowRoot;
    if (!root) return Promise.resolve(window.confirm(`${title}\n\n${text}`));

    return new Promise((resolve) => {
      const previous = root.activeElement;
      const overlay = document.createElement("div");
      overlay.className = "modal-backdrop";
      overlay.innerHTML = `
        <div class="modal" role="alertdialog" aria-modal="true"
          aria-labelledby="modal-title" aria-describedby="modal-text">
          <h2 id="modal-title">${esc(title)}</h2>
          <p id="modal-text">${esc(text)}</p>
          <div class="modal-actions">
            <ha-button id="modal-cancel">${esc(dismissText || "Cancel")}</ha-button>
            <ha-button id="modal-confirm" class="${destructive ? "destructive" : ""}"
              >${esc(confirmText || "Delete")}</ha-button>
          </div>
        </div>`;

      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        document.removeEventListener("keydown", onKey, true);
        overlay.remove();
        this._modal = null;
        // Put focus back where it was, unless that element has since gone.
        if (previous && previous.isConnected) {
          try {
            previous.focus();
          } catch (_) {
            // Focus is a courtesy; the answer must still go out.
          }
        }
        resolve(value);
      };

      const onKey = (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          finish(false);
        }
      };

      overlay.addEventListener("click", (event) => {
        if (event.target === overlay) finish(false);
      });
      document.addEventListener("keydown", onKey, true);

      // Kept on the instance so `_render` can put it back: a render replaces the
      // whole shadow root, and the record poll can fire one while this is open.
      this._modal = overlay;
      root.appendChild(overlay);
      overlay.querySelector("#modal-cancel").addEventListener("click", () =>
        finish(false)
      );
      overlay.querySelector("#modal-confirm").addEventListener("click", () =>
        finish(true)
      );
      // The cancelling button takes focus, so Return on an unread dialog is the
      // answer that changes nothing. An `ha-button` builds its inner <button> on
      // its first update, and `focus()` before that throws out of this executor,
      // which leaves the promise rejected and the confirmation unable to answer.
      const cancel = overlay.querySelector("#modal-cancel");
      Promise.resolve(cancel.updateComplete)
        .then(() => cancel.focus())
        .catch(() => {});
    });
  }

  /**
   * Ask before throwing away an unsaved role edit, and answer True if it is
   * fine to go ahead. Every way out of the editor goes through this: picking
   * another role, leaving the Roles tab, and creating a role.
   */
  async _confirmDiscard() {
    if (!this._isDirty()) return true;
    return this._confirm({
      title: "Unsaved changes",
      text:
        "This role has edits that have not been saved. Leave them behind?",
      confirmText: "Discard",
      dismissText: "Keep editing",
      destructive: false,
    });
  }

  async _deleteRole() {
    const role = this._roles.find((r) => r.id === this._selected);
    const name = role ? role.name : this._selected;
    const ok = await this._confirm({
      title: `Delete the role "${name}"?`,
      text:
        "Anyone who had it falls back to their Home Assistant group. " +
        "This cannot be undone.",
      confirmText: "Delete",
    });
    if (!ok) return;
    this._guard(async () => {
      await this._call("roles/delete", { role_id: this._selected });
      this._selected = null;
    }, "Role deleted; anyone who had it falls back to their Home Assistant group.");
  }

  _saveBindings() {
    this._guard(async () => {
      const byUser = {};
      for (const box of this.shadowRoot.querySelectorAll("[data-user]")) {
        (byUser[box.dataset.user] ||= []);
        if (box.checked) byUser[box.dataset.user].push(box.getAttribute("value"));
      }
      for (const [userId, roleIds] of Object.entries(byUser)) {
        await this._call("bindings/set", { user_id: userId, role_ids: roleIds });
      }
    }, "Assignments saved.");
  }

  async _loadSettings() {
    try {
      this._settings = await this._call("settings/get");
    } catch (err) {
      this._notice = { kind: "error", text: err.message || String(err) };
    }
    this._render();
  }

  async _saveSettings() {
    const root = this.shadowRoot;
    const s = this._settings;
    const changes = {
      proxy_port: Number(s.proxy_port),
      bind_address: String(s.bind_address || "").trim(),
      upstream_host: String(s.upstream_host || "").trim(),
      upstream_port: Number(s.upstream_port),
    };
    const restore = root.getElementById("set-restore");
    if (restore) changes.restore_network_on_removal = restore.checked;
    const manageHttp = root.getElementById("set-manage-http");
    if (manageHttp) changes.manage_http = manageHttp.checked;

    try {
      const result = await this._call("settings/set", changes);
      if (result && result.warning) {
        this._notice = { kind: "warning", text: result.warning };
      } else {
        // The reload takes this connection with it, so there is no result worth
        // waiting for beyond the acknowledgement.
        this._notice = {
          kind: "ok",
          text: "Saved. The listener is restarting, so reload this page.",
        };
      }
    } catch (err) {
      this._notice = { kind: "error", text: err.message || String(err) };
    }
    this._render();
  }

  async _loadDenials() {
    try {
      this._denials = await this._call("denials/recent", { limit: 100 });
    } catch (err) {
      this._notice = { kind: "error", text: err.message || String(err) };
    }
    this._render();
  }
}

// The module can be fetched more than once in a session -- the URL carries a
// version, so a reload after an upgrade pulls a second copy -- and defining a
// name twice throws.
if (!customElements.get("ha-rbac-panel")) {
  customElements.define("ha-rbac-panel", HaRbacPanel);
}
