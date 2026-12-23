"""Static checks on the admin panel.

The panel is one plain ES module with no build step and no JavaScript test
runner, so nothing here executes it. These cover the mistakes that take the
whole panel down while leaving the file syntactically valid -- the ones that
reach a browser looking fine and render a blank page.
"""

import pathlib
import re

_INTEGRATION = pathlib.Path(__file__).parent.parent / "custom_components" / "ha_rbac"
PANEL = _INTEGRATION / "frontend" / "ha-rbac-panel.js"
CONST = _INTEGRATION / "const.py"


def _template_literal(name: str) -> str:
    """Return the contents of a top-level ``const <name> = `...`;`` literal."""
    source = PANEL.read_text()
    opening = f"const {name} = `"
    start = source.index(opening) + len(opening)
    return source[start : source.index("`;", start)]


def test_the_stylesheet_contains_no_backtick() -> None:
    """One backtick in the CSS ends the template literal and the panel dies.

    A comment reading "same grid as `.rule`" did exactly that: the file still
    parsed, so neither `node --check` nor anything in this suite noticed, and
    what followed was parsed as a tagged template. The panel rendered as a blank
    page with one TypeError in a console nobody was looking at.
    """
    assert "`" not in _template_literal("STYLES")


def test_every_element_the_panel_looks_up_is_one_it_renders() -> None:
    """A renamed id fails silently: `querySelector` returns null and stops.

    The ids are written in one place and read in another, so this pins them
    together. It is a text search, not a DOM, so it only knows about ids that
    appear literally in both -- which is all of them today.
    """
    source = PANEL.read_text()
    # In the markup, and set on an element built in code -- `row.id = "x"`.
    rendered = set(re.findall(r'\sid="([a-z0-9-]+)"', source))
    rendered |= set(re.findall(r'\.id = "([a-z0-9-]+)"', source))
    # `.getElementById("x")` and `.querySelector("#x")`, ignoring compound
    # selectors like "#caps ha-checkbox" which name a child, not the id.
    looked_up = set(re.findall(r'getElementById\("([a-z0-9-]+)"\)', source))
    looked_up |= set(re.findall(r'querySelector\("#([a-z0-9-]+)"\)', source))

    assert looked_up <= rendered, (
        f"looked up but never rendered: {looked_up - rendered}"
    )


def test_deleting_a_role_asks_first() -> None:
    """Delete is the one button in the panel that cannot be taken back.

    Its holders fall back to their Home Assistant group the moment it lands, so
    a misplaced click hands someone the whole instance. Every other action here
    is editable afterwards, which is why this is the only one pinned: the
    confirmation is easy to drop in a refactor and nothing else would notice.
    """
    source = PANEL.read_text()
    start = source.index("_deleteRole() {")
    body = source[start : source.index('"roles/delete"', start)]

    assert "_confirm(" in body, "_deleteRole must confirm before it calls the API"


def test_every_editable_rule_list_is_read_back_when_a_role_is_saved() -> None:
    """A section that renders but is never saved looks like it works and does not.

    Each rule list is read out of the role into a draft, rendered, and written
    back on save. Miss the last step and the panel accepts the edit, redraws it,
    and drops it -- which for an access-control rule reads as "I restricted
    that" when nothing was restricted. Pinned as a set so a section added later
    is caught by the same check.
    """
    source = PANEL.read_text()
    drafts = set(
        re.findall(r"(\w+): read(?:Attribute|Choice|Schedule)?\w*\(role\)", source)
    )
    assert {"attrRules", "choiceRules"} <= drafts, drafts

    saved = source[source.index("_payload()") :]
    for draft in drafts:
        assert f"this._draft.{draft}" in saved, f"{draft} is edited but never saved"

    # The grant sections are declared as a list rather than one function call
    # each, so they are read back through the list. Every `draft:` key in it has
    # to be written on save, the same requirement by a different route.
    grant_drafts = set(re.findall(r'draft: "(\w+)"', source))
    assert grant_drafts, "the grant section descriptors disappeared"
    assert "this._draft[section.draft]" in saved, (
        "the grant sections are edited but never saved"
    )


def test_the_panel_offers_an_editor_for_every_grant_section() -> None:
    """A grant section with no editor is a grant nobody can write.

    The sections are declared twice by necessity -- once in const.py for the
    schema and the gates, once in the panel for the editor -- so they are pinned
    against each other. A section added to const.py with no descriptor here
    validates, compiles and enforces, while being invisible and unwritable in the
    only interface anybody uses.
    """
    source = PANEL.read_text()
    declared = set(re.findall(r'\{\s*\n\s*id: "(\w+)",\s*\n\s*draft: "\w+"', source))
    assert declared, "the grant section descriptors disappeared"

    # const.py is read rather than imported: nothing in this file executes the
    # integration, and a regex over the tuple is enough to compare two lists of
    # names.
    const = CONST.read_text()
    tuple_body = const.split("GRANT_SECTIONS: Final[tuple[str, ...]] = (", 1)[1]
    in_python = {
        name.lower() for name in re.findall(r"GRANT_(\w+)", tuple_body.split(")", 1)[0])
    }

    assert declared == in_python, (
        f"panel sections {sorted(declared)} do not match const.py {sorted(in_python)}"
    )


def test_the_tab_strip_is_a_real_tablist() -> None:
    """The ARIA tabs pattern is all-or-nothing, so its pieces are pinned together.

    A `role=tablist` whose buttons are not `role=tab`, or tabs that do not point
    at a panel, or a strip where every button is in the tab order, is a strip
    that reads as four unrelated buttons to a screen reader. Each piece is easy
    to drop in a refactor of the markup and nothing else would notice.
    """
    source = PANEL.read_text()

    assert 'role="tablist"' in source
    assert 'role="tab"' in source
    assert 'role="tabpanel"' in source
    assert "aria-controls=" in source, "a tab has to name the panel it controls"
    assert 'tabindex="${selected ? "0" : "-1"}"' in source, (
        "roving tabindex: Tab reaches the strip once, not once per tab"
    )
    for key in ("ArrowRight", "ArrowLeft", "Home", "End"):
        assert key in source, f"the tabs pattern needs {key}"


def test_keyboard_tab_selection_focuses_after_the_render_not_before() -> None:
    """Arrow-keying onto a tab must not drop keyboard focus.

    `_selectTab` cannot focus the new tab button itself. Denials and Settings
    fetch their own data and re-render when it lands, which is after the call
    returns, so a button focused there is thrown away by that render and focus
    falls back to the body -- one arrow key into the strip. The tab to focus is
    recorded and `_render` consumes it once the buttons exist.
    """
    source = PANEL.read_text()

    select = source[source.index("async _selectTab(") : source.index("  _wire() {")]
    assert "this._focusTab = tab" in select, "the tab to focus is recorded"
    assert ".focus()" not in select, (
        "_selectTab must not focus a button that a later render will replace"
    )

    render = source[source.index("  _render() {") : source.index("  _chrome() {")]
    assert "this._focusTab" in render and ".focus()" in render, (
        "_render is where the recorded tab is focused"
    )


def test_every_way_out_of_an_unsaved_role_edit_asks_first() -> None:
    """The draft lives only in the panel, so every exit has to be guarded.

    There are three: picking another role, leaving the Roles tab, and creating a
    role. Guarding only the first is the shape this started as, and it leaves the
    other two silently dropping an access-control change that reads as applied.
    """
    source = PANEL.read_text()

    assert "_confirmDiscard()" in source
    switch = source[source.index("async _switchRole(") :][:400]
    assert "_confirmDiscard()" in switch, "picking another role"

    select = source[source.index("async _selectTab(") : source.index("  _wire() {")]
    assert "_confirmDiscard()" in select, "leaving the Roles tab"

    wire = source[source.index("  _wire() {") :]
    new_role = wire[wire.index('on("new-role"') :][:200]
    assert "_confirmDiscard()" in new_role, "creating a role"


def test_the_confirmation_dialog_does_not_go_through_show_dialog() -> None:
    """Reaching `dialog-box` through `show-dialog` breaks every later dialog.

    The manager caches by tag: `element: dialogImport().then(() => createElement(tag))`,
    then awaits it. A panel cannot fetch the content-hashed chunk that defines
    `dialog-box`, so the promise never settles -- the dialog never opens, and the
    cache entry hangs every subsequent `dialog-box` for the life of the page, so
    the next "Restart Home Assistant?" silently does nothing.

    This pins the panel to its own dialog instead. If somebody reaches for
    `show-dialog` again, this is the test that says why not.
    """
    source = PANEL.read_text()

    # The name appears in the comment on `_confirm` explaining why not, so what
    # is pinned is that it is never used as an event name in code.
    assert '"show-dialog"' not in source, (
        "see _confirm: show-dialog poisons the frontend's dialog cache"
    )
    assert 'role="alertdialog"' in source, "the panel's own dialog"
    assert 'aria-modal="true"' in source


def test_the_dialog_survives_a_render() -> None:
    """A render replaces the shadow root, and one can fire while a dialog is open.

    The record poll re-renders on a timer. If that wiped the overlay, the dialog
    would vanish mid-question and its promise would never settle, so whatever was
    awaiting the answer would hang for ever.
    """
    source = PANEL.read_text()
    render = source[source.index("  _render() {") : source.index("  _chrome() {")]
    assert "this._modal" in render, "_render has to put an open dialog back"


def test_the_denials_table_can_be_filtered_and_says_when() -> None:
    """The Denials tab exists to find one row out of a hundred.

    Filtering in place matters as much as filtering at all: re-rendering the tab
    on every keystroke takes focus off the field mid-word, which makes the filter
    unusable with a keyboard.
    """
    source = PANEL.read_text()

    assert "_denialMatches(" in source
    assert "timeAgo(" in source, "a denial says how long ago it happened"
    # The field's own listener only, not the chip handlers below it: a chip click
    # holds no focus, so that one does re-render.
    wiring = source[source.index('getElementById("denial-filter")') :]
    listener = wiring[: wiring.index("});") + 3]
    assert "_refreshDenialRows()" in listener, (
        "typing must redraw the rows in place, not re-render the tab"
    )
    assert "_render()" not in listener, "a full render would steal focus mid-word"


def test_roles_can_be_reordered_from_the_list() -> None:
    """Only custom roles get move controls, and moving does not open the role."""
    source = PANEL.read_text()

    roles_view = source[source.index("_rolesView() {") :]
    roles_view = roles_view[: roles_view.index("_mountEditor()")]
    assert "role.system_generated\n          ? \"\"" in roles_view
    assert 'data-move="up"' in roles_view
    assert 'data-move="down"' in roles_view
    assert "roles/reorder" in source

    wiring = source[source.index('root.querySelectorAll("[data-move]")') :]
    wiring = wiring[: wiring.index("const on =")]
    assert "stopPropagation" in wiring, "a move button must not also select the role"
    assert "_moveRole(" in wiring

    move = source[source.index("async _moveRole(") :]
    move = move[: move.index("_createRole(")]
    assert "system_generated" in move, "moving must refuse predefined roles"


def test_every_box_that_denies_an_app_is_read_back_when_a_role_is_saved() -> None:
    """`apps.deny` is one list written from two tables, and only one was read.

    The apps section has a checkbox per app; the Dashboards table carries each
    dashboard's as its "Can open" column. Saving rebuilt the list from
    `[data-app]` alone, so unticking "Can open" redrew unticked and granted the
    dashboard back, and a url_path added through the role API vanished the next
    time anyone touched an unrelated checkbox (#73).

    A text check, not a DOM: it pins that both selectors are read where the
    list is built, and that nothing goes back to rebuilding it inline.
    """
    source = PANEL.read_text()

    builder = source[source.index("_deniedApps(root) {") :]
    builder = builder[: builder.index("\n  }\n")]
    assert "[data-app]" in builder, builder
    assert '[data-dash][data-level="open"]' in builder, builder
    # A denial the form draws no box for -- a system panel, a stopped add-on, a
    # deleted dashboard -- has nothing to read, so it has to be carried.
    assert "this._draft.appDenied" in builder, builder

    payload = source[source.index("_payload()") : source.index("_deniedApps(root) {")]
    apps = payload[payload.index("apps: {") :]
    assert "this._deniedApps(root)" in apps, apps
    assert "[data-app]" not in apps, "the deny list is built in one place only"


def test_an_allow_list_the_form_cannot_edit_survives_a_save() -> None:
    """`apps.allow` has no control in the editor, so saving must carry it.

    It used to be written back as `[]` on every save. An allow list is the
    strictest thing a role can carry -- everything not named is refused -- so
    clearing it silently widened the role to whatever the tier gate let
    through, and the role editor did it on an unrelated edit (#73).
    """
    source = PANEL.read_text()
    assert "appAllow: [...((role.apps || {}).allow || [])]" in source, (
        "the stored allow list is never read into the draft"
    )
    payload = source[source.index("_payload()") :]
    apps = payload[payload.index("apps: {") :]
    allow = apps[apps.index("allow:") : apps.index("deny:")]
    assert "this._draft.appAllow" in allow, allow
    assert "[]" not in allow, "an empty allow list would widen the role"


def test_the_new_role_button_uses_an_attribute_this_frontend_reads() -> None:
    """Emphasis on the New role button has to use `appearance`, not `raised`.

    `raised` is the old mwc-button attribute. This frontend's `ha-button` takes
    `appearance` (filled/plain/accent), and an attribute it does not know is
    silently ignored -- so `raised` renders a plain button and the empty state's
    "press this" emphasis quietly does nothing.
    """
    source = PANEL.read_text()
    tag_start = source.index('<ha-button id="new-role"')
    tag = source[tag_start : source.index(">", tag_start) + 1]
    assert "appearance=" in tag, tag
    assert "raised" not in tag, tag


def test_the_dialog_waits_for_its_button_before_focusing_it() -> None:
    """`ha-button` has no inner <button> until its first update.

    Calling `focus()` straight after appending the overlay threw "this.button is
    null" out of the promise executor, so the dialog rejected instead of ever
    answering and deleting a role did nothing at all.
    """
    source = PANEL.read_text()
    confirm = source[
        source.index("  _confirm({") : source.index("  async _confirmDiscard")
    ]
    assert "updateComplete" in confirm
    assert 'querySelector("#modal-cancel").focus()' not in confirm


def test_the_panel_uses_no_element_home_assistant_has_removed() -> None:
    """Home Assistant 2026.11 removed ha-formfield (#83).

    An undefined element still renders its children, so every checkbox stayed
    on screen and simply lost its name: the panel looked half-drawn rather than
    broken, on the role editor, the users tab and the settings switches alike.
    A label is plain markup now, which no frontend release can take away.
    """
    source = PANEL.read_text()
    assert "<ha-formfield" not in source
    assert 'class="check-label"' in source
