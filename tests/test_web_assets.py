"""Checks on the served UI.

These do not run the UI — there is no JS toolchain in this project on purpose;
`node`, where there is one, only parses the scripts.
What they can prove honestly is the contract between the three files: the page
is self-contained, the editor is vendored, the assets are served, and every
static selector app.js reaches for actually exists in index.html. That last one
catches the failure this pairing really has: a class renamed in the markup,
leaving the script to throw at runtime with a green test suite.

Behaviour that needs a browser is verified by hand — see the plan, Task 8.
"""

import math
import re
import shutil
import subprocess
import tomllib
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from odoo_sheller.api import create_app

WEB = Path(__file__).resolve().parent.parent / "odoo_sheller" / "web"
UNMASKED_WARNING = "unmasked"
LOCAL = "http://127.0.0.1:8765"


@pytest.mark.skipif(shutil.which("node") is None, reason="no node to parse with")
@pytest.mark.parametrize("script", [
    "odoo_sheller/web/app.js",
    "odoo-sheller-app/src/shell.js",
    "odoo-sheller-app/src/highlight.js",
])
def test_the_script_parses(script):
    """Every other check here reads the source as text, so a syntax error —
    a blank screen — passed them all."""
    run = subprocess.run(
        ["node", "--check", str(WEB.parent.parent / script)],
        capture_output=True, text=True, check=False,
    )

    assert run.returncode == 0, run.stderr


class _Markup(HTMLParser):
    """Collects every class, id and data attribute in the page, templates included."""

    def __init__(self):
        super().__init__()
        self.classes: set[str] = set()
        self.ids: set[str] = set()
        self.data_attributes: set[str] = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name == "class" and value:
                self.classes.update(value.split())
            elif name == "id" and value:
                self.ids.add(value)
            elif name.startswith("data-"):
                self.data_attributes.add(name)


@pytest.fixture(scope="module")
def markup() -> _Markup:
    parser = _Markup()
    parser.feed((WEB / "index.html").read_text(encoding="utf-8"))

    return parser


@pytest.fixture(scope="module")
def app_js() -> str:

    return (WEB / "app.js").read_text(encoding="utf-8")


def test_page_makes_no_external_requests():
    """The UI is self-contained: no CDN. The wordmark may link out to GitHub."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert not re.search(
        r"<(?:script|link|img|iframe|source)\b[^>]*(?:src|href)=[\"']https?://",
        html,
        re.IGNORECASE,
    )
    assert "http://" not in html
    assert re.findall(r'https://[^"\s>]+', html) == [
        "https://github.com/romi477/odoo_sheller"
    ]


def test_wordmark_carries_the_package_version(markup):
    """Version sits after odoo-sheller., as vX.Y.Z from pyproject, not a second brand mark."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    pyproject = tomllib.loads((WEB.parent.parent / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert "app-mark" not in markup.classes
    assert f'class="wordmark">odoo-sheller.<sub>v{version}</sub>' in html
    assert re.search(
        r'<a[^>]*class="brand"[^>]*href="https://github.com/romi477/odoo_sheller"',
        html,
    )
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".app-mark" not in css
    sub = re.search(r"\.wordmark sub\s*\{([^}]*)\}", css)
    assert sub is not None
    assert "vertical-align" in sub.group(1)


def test_page_warns_that_journals_are_unmasked(markup):
    html = (WEB / "index.html").read_text(encoding="utf-8").lower()
    assert UNMASKED_WARNING in html, "the journals screen must carry a standing warning"
    assert "warning" in markup.classes


def test_unmasked_warning_is_pale_rose_not_amber():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    warning = re.search(r"(?<![a-z-])\.warning\s*\{([^}]*)\}", css)
    assert warning is not None
    assert "var(--red)" in warning.group(1)
    assert "var(--warning)" not in warning.group(1)
    assert "var(--amber)" not in warning.group(1)


def _classes_created_by_script(app_js: str) -> set[str]:
    """Classes app.js puts on elements it builds itself, so it may query them too."""
    created: set[str] = set()
    for value in re.findall(r"""class=["']([^"']+)["']""", app_js):
        # Template literals interpolate a state class after the static ones:
        # class="journal-owner ${owner.kind}" — keep the part that is fixed.
        created.update(value.split("${")[0].split())
    for value in re.findall(r"""className\s*=\s*[`'"]([^`'"{}]+)[`'"]""", app_js):
        created.update(value.split())
    for value in re.findall(r"""classList\.(?:add|toggle)\(\s*['"]([^'"]+)['"]""", app_js):
        created.add(value)

    return created


def test_every_static_selector_in_app_js_exists_in_the_markup(markup, app_js):
    """A renamed class in index.html must fail here, not silently at runtime."""
    selectors = re.findall(r"""querySelector(?:All)?\(\s*['"]([^'"]+)['"]\s*\)""", app_js)
    assert selectors, "expected app.js to query the DOM"

    known_classes = markup.classes | _classes_created_by_script(app_js)
    missing = []
    for selector in selectors:
        for token in re.findall(r"[.#][A-Za-z0-9_-]+", selector):
            name = token[1:]
            known = markup.ids if token[0] == "#" else known_classes
            if name not in known:
                missing.append(selector)

    assert not missing, f"selectors with no matching element anywhere: {sorted(set(missing))}"


def test_cell_timer_updates_without_a_full_rerender(app_js):
    """The elapsed counter must not redraw the panel: that drops the caret."""
    body = re.search(r"const timer = setInterval\(.*?\}, 250\);", app_js, re.DOTALL)
    assert body is not None
    assert "updateCellDuration" in body.group(0)
    assert "renderSessions" not in body.group(0)


def test_session_age_ticks_without_a_full_rerender(app_js):
    """A 1s header tick that called renderSessions would fight the editor the same way."""
    body = re.search(r"function tickSessionAges\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "paintSessionAge" in body.group(0)
    assert "renderSessions" not in body.group(0)
    assert "setInterval(tickSessionAges" in app_js


def test_session_age_uses_history_or_a_local_stamp(app_js):
    """GET /api/sessions has no opened_at; history does, and a tab that opened it knows when."""
    history = re.search(r"function applyHistory\(.*?\n\}", app_js, re.DOTALL)
    assert history is not None
    assert "opened_at" in history.group(0)
    assert "openedAt" in history.group(0)
    attach = re.search(r"function attachSession\(.*?\n\}", app_js, re.DOTALL)
    assert attach is not None
    assert "openedAt" in attach.group(0)
    assert "reattached" in attach.group(0)


def test_editor_is_refreshed_after_being_reattached(app_js):
    assert "record.editor?.refresh()" in app_js


def test_the_database_picker_is_never_folded_away(app_js):
    """It used to open with Open session and fold on a click elsewhere: a click
    to reach the database, another to copy its name, a third to Start. The
    picker is on the card whenever there is a database to pick."""
    for gone in ("closeAllPickers", "openPicker", "syncPickerActions"):
        assert gone not in app_js, gone
    build = re.search(r"function buildContainerCard\(.*?\n\}", app_js, re.DOTALL)
    assert build is not None
    body = build.group(0)
    assert "'.open'" not in body, "there is no second button to open the picker with"
    # A click on the picker is the user choosing or copying, never a dismissal.
    assert "closest('.picker')" in body
    # What the click on a card still does: put a failed start away.
    assert "stopStartup(name)" in body


def test_the_picker_is_shown_while_the_probe_found_an_odoo(app_js):
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    assert "const targeted = " in body
    shown = re.search(r"'\.picker'\)\.hidden = !targeted", body)
    assert shown is not None, "hidden exactly when there is nothing to start"
    assert "fillPicker(card, container)" in body
    # and Open session is gated by the same answer
    assert "start.disabled = !targeted" in body


def test_a_failed_start_does_not_reopen_without_an_odoo(app_js):
    """After a failed start Open session stayed live whatever the probe said. A
    Refresh blanks every probe, and a click in that window read the hidden
    picker's stale database and `container.probe.odoo_bin` off a null probe: a
    TypeError on the card, and the offline banner with it."""
    render = _js_function(app_js, "renderContainers")
    assert "start.disabled = !startup.failed || !targeted;" in render
    start = _js_function(app_js, "startSession")
    guard = re.search(
        r"if \(!container\?\.probe\?\.ok \|\| !container\.probe\.supported\) \{(.*?)\n  \}",
        start,
        re.DOTALL,
    )
    assert guard is not None
    assert "return;" in guard.group(1)
    assert start.index("container?.probe?.ok") < start.index("state.startups.set(")


def test_a_typed_database_name_is_left_to_the_user(app_js):
    """The text field is filled with the default once. After that it is the user's:
    every render used to put the default back into a field they had just cleared,
    and trim the space they were typing."""
    build = _js_function(app_js, "buildContainerCard")
    assert re.search(
        r"querySelector\('\.database-manual'\)\.addEventListener\('input', \(event\) => \{\s*"
        r"event\.target\.dataset\.touched = 'true';",
        build,
    )
    fill = _js_function(app_js, "fillPicker")
    assert "if (!manual.dataset.touched && manual.value !== (preferred || '')) {" in fill


def test_the_commit_switch_shows_what_was_asked_while_the_answer_is_out(app_js):
    """The lock redraws the card at once, and the redraw put the old state back
    on the box the user had just ticked: it read as a refused click."""
    toggle = re.search(r"async function toggleAgentCommit\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "container.agentCommitWanted = !container.agent_commit;" in toggle
    assert toggle.index("agentCommitWanted = ") < toggle.index("whileBusy(")
    assert re.search(r"finally \{\s*delete container\.agentCommitWanted;", toggle)
    render = _js_function(app_js, "renderContainers")
    assert "showAgentCommit(card, Boolean(container.agentCommitWanted ?? container.agent_commit));" in render


def test_a_card_gives_the_focus_back_to_the_control_that_had_it(app_js):
    """`inert` takes the focus of whatever it covers, and the key that locked the
    card is usually the one that has it; a remote card is rebuilt on every render
    and loses it the same way. The control is remembered by what it is, and the
    focus goes back to it once it can take it — only from nowhere, never from
    where the user has put it since."""
    assert "cardFocus: null," in app_js
    controls = re.search(r"const CARD_CONTROLS = \[(.*?)\];", app_js, re.DOTALL)
    assert controls is not None
    for selector in (".start", ".reprobe", ".close-connected", ".forget", ".edit", ".agent-commit input"):
        assert f"'{selector}'" in controls.group(1), selector
    note = _js_function(app_js, "noteCardFocus")
    assert "CARD_CONTROLS.find(" in note and "state.cardFocus = {key: " in note
    restore = _js_function(app_js, "restoreCardFocus")
    assert "active !== document.body" in restore
    # The browser moves the focus off an inert control only at its next update:
    # in the render that locks the card, the focus is still on the key pressed,
    # and that is not the user putting it somewhere.
    assert "!active.closest('[inert]')" in restore
    assert "control.closest('[inert]')" in restore and "control.disabled" in restore
    assert "control.focus();" in restore
    for name in ("renderContainers", "renderRemoteCards"):
        body = _js_function(app_js, name)
        assert body.index("noteCardFocus(list)") < body.index("lockCard(card, "), name
        assert body.rindex("restoreCardFocus(list)") > body.rindex("lockCard(card, "), name
    assert "state.cardFocus = null;" in _js_function(app_js, "showScreen")


def test_no_comment_describes_the_folding_picker_or_start(app_js):
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "it is the user's to open and close" not in app_js
    assert "away from Start" not in css


def test_a_render_keeps_the_database_the_user_chose(app_js):
    """The picker is filled by every render now. A render that put the default
    back would throw away a choice made a second ago, and rebuilding the list
    under an open dropdown would close it."""
    fill = re.search(r"function fillPicker\(.*?\n\}", app_js, re.DOTALL)
    assert fill is not None
    text = fill.group(0)
    assert "select.value" in text and "manual.value" in text, "what is chosen now is read first"
    assert "sameList" in text, "an unchanged list is not rebuilt"


def test_run_is_disabled_unless_the_session_is_ready(app_js):
    assert "rollback.disabled = !accepting" in app_js
    assert "commit.disabled = !accepting" in app_js
    assert "record.info.state === 'ready'" in app_js
    assert "'Cmd-Enter'" in app_js
    assert "'Ctrl-Enter'" in app_js


def test_reattached_sessions_ask_the_daemon_for_their_history(app_js):
    """Wiring, not wording: reattach must pull the feed back from the journal."""
    reattach = re.search(r"async function reattachSessions\(.*?\n\}", app_js, re.DOTALL)
    assert reattach is not None
    assert "loadSessionHistory" in reattach.group(0)

    loader = re.search(r"async function loadSessionHistory\(.*?\n\}", app_js, re.DOTALL)
    assert loader is not None
    assert "/api/sessions/${id}/history" in loader.group(0)


def test_session_id_button_copies_the_id(app_js, markup):
    assert "session-id" in markup.classes
    handler = re.search(
        r"sessionId\.addEventListener\('click'.*?\n    \}\);", app_js, re.DOTALL
    )
    assert handler is not None
    assert "copyText(id)" in handler.group(0)


def test_a_log_line_does_not_redraw_the_whole_session(app_js):
    """Odoo emits hundreds of lines at startup; each one must stay cheap."""
    handler = re.search(
        r"socket\.addEventListener\('message'.*?\n  \}\);", app_js, re.DOTALL
    )
    assert handler is not None
    stderr_branch = handler.group(0).split("message.kind === 'stderr'")[1]
    assert "appendLogLine" in stderr_branch
    assert "renderSessions" not in stderr_branch.split("return;")[0]


def test_log_tail_follows_only_when_the_reader_is_at_the_bottom(app_js):
    assert "function isLogPinned" in app_js
    for name in ("renderLogs", "appendLogLine"):
        body = re.search(rf"function {name}\(.*?\n\}}", app_js, re.DOTALL)
        assert body is not None, name
        assert "isLogPinned" in body.group(0), name
        assert re.search(r"if \(pinned\) \{", body.group(0)), name


def test_log_focus_hides_the_editor_and_cell_feed(app_js, markup):
    """Focus is for reading the log at full size: neither the editor nor the feed belongs there."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "logs-focus" in markup.classes
    assert html.find("logs-head-end") < html.find('class="logs-focus')
    assert html.find('class="log-filter"') < html.find('class="logs-focus')
    button = re.search(
        r'<button[^>]*class="[^"]*logs-focus[^"]*"[^>]*>\s*</button>', html
    )
    assert button is not None
    assert "fold-mark" in button.group(0)
    assert re.search(r'class="logs-focus"[^>]*\bhidden\b', html) or "hidden" in button.group(0)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hidden_feed = re.search(r"\.session\.logs-focused\s+\.feed\s*\{([^}]*)\}", css)
    assert hidden_feed is not None
    assert "display: none" in hidden_feed.group(1)
    hidden_editor = re.search(r"\.session\.logs-focused\s+\.editor-pane\s*\{([^}]*)\}", css)
    assert hidden_editor is not None, "the editor must go away too, not just the feed"
    assert "display: none" in hidden_editor.group(1)
    # .logs's own `margin-top: auto` resolves to 0 once flex-grow claims all the
    # free space, so with the editor gone the log's top border would land right
    # under the session keyboard instead of where the editor's did.
    logs_margin = re.search(r"\.session\.logs-focused\s+\.logs\s*\{([^}]*)\}", css)
    assert logs_margin is not None, "the log must restate the editor's own top margin"
    assert "margin-top: var(--session-stack)" in logs_margin.group(1)
    assert "logsFocused: false" in app_js
    bind = re.search(r"function bindLogs\(.*?\n\}", app_js, re.DOTALL)
    assert bind is not None
    assert ".logs-focus" in bind.group(0)
    assert "logsFocused" in bind.group(0)
    render = re.search(r"function renderLogs\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    assert "logs-focused" in render.group(0)
    assert "focus.hidden" in render.group(0)
    assert "classList.toggle('expand'" in render.group(0)
    assert "classList.toggle('collapse'" in render.group(0)
    assert "show cells" not in render.group(0)
    assert "focus.textContent" not in render.group(0)


def test_unseen_log_tail_is_empty_when_nothing_is_unseen(app_js):
    """slice(-0) returns the whole array — the empty case must be explicit."""
    body = re.search(r"function updateLogCount\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "record.unseenLogs ?" in body.group(0)


def test_log_bar_chrome_is_amber():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    toggle = re.search(r"\.logs-toggle\s*\{([^}]*)\}", css)
    assert toggle is not None
    assert "var(--amber)" in toggle.group(1)
    # The new-line count is white, not amber: it reads as a plain number, and
    # the alert variant below still turns it red for an unseen warning/error.
    count = re.search(r"(?m)^\.log-count\s*\{([^}]*)\}", css)
    assert count is not None
    assert "oklch(1 0 0)" in count.group(1)
    alert = re.search(r"\.log-count\.alert\s*\{([^}]*)\}", css)
    assert alert is not None
    assert "var(--red)" in alert.group(1)
    filt = re.search(r"\.log-filter\s*\{([^}]*)\}", css)
    assert filt is not None
    assert "var(--amber)" in filt.group(1)
    assert "border: 0" in filt.group(1)
    assert "120px" not in filt.group(1)
    assert "min-width: 0" in filt.group(1)
    assert re.search(r"width:\s*calc\(11ch", filt.group(1))
    # Anchored at line start: a lookbehind alone also matched the compound
    # `.session.logs-focused .logs` rule, since the character right before
    # `.logs` there is just a space, not one of the excluded ones.
    logs = re.search(r"(?m)^\.logs\s*\{([^}]*)\}", css)
    assert logs is not None
    # The edge belongs to the header now, which draws it as a tab: round on
    # top, square at the bottom where the log continues from it.
    assert "border" not in logs.group(1)
    head = re.search(r"\.logs-head\s*\{([^}]*)\}", css)
    assert head is not None
    # A tab in both states — round on top, square at the bottom. Only the edge
    # colour changes: ordinary while it is shut, brighter once it carries a body.
    assert "border: 1px solid var(--border);" in head.group(1)
    assert "border-bottom: 0;" in head.group(1)
    assert re.search(r"border-radius:\s*\d+px\s+\d+px\s+0\s+0;", head.group(1))
    opened = re.search(r"\.session\.logs-open \.logs-head,\n[^{]*\{([^}]*)\}", css)
    assert opened is not None
    assert "border-color: var(--chrome-edge);" in opened.group(1)
    assert "border-radius" not in opened.group(1)
    assert "border-strong" not in logs.group(1)


def test_open_logs_show_a_close_mark_and_white_type(app_js, markup):
    """Open logs: × to close, white type. The label itself stays amber, open or not."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "logs-close" in markup.classes
    close = re.search(
        r'<button[^>]*class="[^"]*logs-close[^"]*"[^>]*>×</button>', html
    )
    assert close is not None
    assert "hidden" in close.group(0)
    render = re.search(r"function renderLogs\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    assert "logs-close" in render.group(0)
    assert "close.hidden" in render.group(0)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    lines = re.search(r"\.session\.logs-open\s+\.log-lines\s*\{([^}]*)\}", css)
    assert lines is not None
    assert "oklch(1 0 0)" in lines.group(1)
    toggle = re.search(r"(?m)^\.logs-toggle\s*\{([^}]*)\}", css)
    assert toggle is not None
    assert "var(--amber)" in toggle.group(1)
    assert re.search(r"\.session\.logs-open\s+\.logs-toggle[^{]*\{", css) is None, (
        "the label must not turn white when the log opens"
    )
    filt = re.search(r"\.session\.logs-open\s+\.log-filter[^{]*\{([^}]*)\}", css)
    assert filt is not None
    assert "oklch(1 0 0)" in filt.group(1)
    assert "border-color" not in filt.group(1)


def test_open_logs_fill_to_the_editor_when_the_feed_is_empty():
    """No cells: logs meet the editor. Many cells: the feed keeps a 40% strip."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    capped = re.search(r"\.session\.logs-open \.feed\s*\{([^}]*)\}", css)
    assert capped is not None
    assert "max-height: 40%" in capped.group(1)
    empty = re.search(
        r"\.session\.logs-open \.feed:has\(\.empty\)\s*\{([^}]*)\}", css
    )
    assert empty is not None
    assert "display: none" in empty.group(1)


def test_observer_open_logs_clear_the_keyboard():
    """Watching hides the editor; the first log open must not sit on the keyboard."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hidden = re.search(r"\.observer \.editor-pane\s*\{([^}]*)\}", css)
    assert hidden is not None
    assert "display: none" in hidden.group(1)
    # Same collapse of `margin-top: auto` as `.session.logs-focused .logs`:
    # with the editor gone and logs growing, auto is 0. Focus restacks; the
    # first open in observer mode has to, too.
    observer = re.search(r"\.observer\.logs-open \.logs\s*\{([^}]*)\}", css)
    assert observer is not None
    assert "margin-top: var(--session-stack)" in observer.group(1)


def test_ui_help_lives_in_the_markup(app_js, markup):
    """One place per control: no parallel table of titles in the script."""
    assert "BUTTON_HELP" not in app_js
    assert "applyButtonHelp" not in app_js
    html = (WEB / "index.html").read_text(encoding="utf-8")
    for control in ('class="session-key commit"', 'class="session-key kill"', 'class="reprobe"'):
        index = html.index(control)
        assert "title=" in html[index:html.index(">", index)], control


def test_stylesheet_is_linked_without_a_hand_maintained_cache_buster():
    """Assets are served no-store; a ?v= tag is dead weight nobody will bump."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'href="/static/style.css"' in html
    assert 'src="/static/app.js"' in html


def test_toolbar_is_a_separate_rounded_bar():
    """macOS-style chrome: tabs sit in the middle of a bar that is not the body."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.index('id="top"') < html.index('class="shell"')
    assert 'class="nav-tabs"' in html
    assert 'class="app"' in html
    css = (WEB / "style.css").read_text(encoding="utf-8")
    app = re.search(r"\.app\s*\{([^}]*)\}", css)
    assert app is not None
    assert "gap:" in app.group(1)
    top = re.search(r"#top\s*\{([^}]*)\}", css)
    assert top is not None
    assert "border-radius:" in top.group(1)
    assert "grid-template-columns:" in top.group(1)
    # The canvas's own outline, not the cyan-lit one: two framed surfaces in
    # two different edge colours read as two panels arguing about which is the
    # subject. `--chrome-edge` is still what the session tabs hang from.
    assert "border: 1px solid var(--border);" in top.group(1)
    assert "var(--chrome-edge)" not in top.group(1)
    shell = re.search(r"\.shell\s*\{([^}]*)\}", css)
    assert shell is not None
    assert "border: 1px solid var(--border);" in shell.group(1)
    chrome = re.search(r"--chrome-edge:\s*([^;]+);", css)
    assert chrome is not None
    assert "1px" not in chrome.group(1)
    assert "var(--cyan)" in chrome.group(1)
    assert "38%" in chrome.group(1)
    active = re.search(r"#top button\.active\s*\{([^}]*)\}", css)
    assert active is not None
    assert "color: var(--cyan)" in active.group(1)
    assert "var(--cyan-dark)" not in active.group(1)
    press = re.search(
        r"button:active:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert press is not None
    assert "translateY" in press.group(1)
    assert "inset" in press.group(1)
    assert "a.brand:active" in css
    assert "#api-docs:active" in css
    assert ".journal-export-links a:active" in css
    lift = re.search(
        r"\.nav-tabs button:hover:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert lift is not None
    assert "translateY(-" in lift.group(1)
    assert "box-shadow" not in lift.group(1)


def test_containers_that_cannot_host_a_session_are_folded_away(app_js):
    """A database container beside its Odoo is the ordinary case, not an error."""
    assert "const NOT_A_TARGET = ['no_python', 'no_odoo_bin'];" in app_js
    fold = re.search(r"function foldedContainers\(.*?\n\}", app_js, re.DOTALL)
    assert fold is not None
    # Folded, and the fold remembers whether it was opened.
    assert "localStorage.setItem('osShowNonOdoo'" in fold.group(0)
    assert "details.open = localStorage.getItem('osShowNonOdoo') === '1';" in fold.group(0)
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    assert "(notATarget(container) ? aside : rendered).push(card)" in render.group(0)
    # And quiet: the red class belongs to failures somebody can act on.
    quiet = render.group(0)[render.group(0).index("} else if (notATarget(container)) {"):]
    assert quiet.index("not an Odoo container") < quiet.index("note.classList.add('error')")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".card.not-a-target" in css


def test_cell_actions_belong_to_whoever_holds_the_key(app_js):
    """Watching an agent's session, re-run and edit are offers it would refuse."""
    assert "const mine = Boolean(keyFor(id));" in app_js
    assert "${mine ? `<span class=\"cell-actions\">" in app_js
    for verb in ("copy-code", "copy-output", "edit", "rerun"):
        assert f'class="{verb}"' in app_js
    # Three dividers for four verbs, and the listeners are bound only when the
    # row was drawn at all.
    assert app_js.count('<span class="action-sep" aria-hidden="true"></span>') == 3
    assert "if (mine) {\n      element.querySelector('.copy-code')" in app_js
    css = (WEB / "style.css").read_text(encoding="utf-8")
    sep = re.search(r"\.action-sep\s*\{([^}]*)\}", css)
    assert sep is not None
    assert "width: 1px;" in sep.group(1)
    hover = re.search(r"\.cell-actions button:hover:not\(:disabled\)\s*\{([^}]*)\}", css)
    assert hover is not None
    assert "color: var(--amber);" in hover.group(1)


def test_edit_hands_the_code_back_to_the_editor(app_js):
    """Re-run repeats a command; edit is how you work from one."""
    body = re.search(r"function editInEditor\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "record.editor.setValue(code);" in body.group(0)
    assert "record.editor.focus();" in body.group(0)
    # The log may have taken the pane the editor lives in.
    assert "record.logsFocused = false;" in body.group(0)
    assert "editInEditor(id, cell.code)" in app_js


def _js_function(app_js: str, name: str) -> str:
    found = re.search(rf"(?:async )?function {name}\(.*?\n\}}", app_js, re.DOTALL)
    assert found is not None, name

    return found.group(0)


def test_a_finished_command_clears_only_the_code_it_sent(app_js):
    """The editor stays usable while a command runs (ui-guide), so what is in it
    when the result lands may be the next command. Clearing it unconditionally
    threw that away."""
    run = _js_function(app_js, "runCommand")
    assert "record.editor?.setValue('');" not in run
    assert re.search(
        r"if \(explicitCode === undefined && record\.editor\?\.getValue\(\) === typed\) \{\s*"
        r"record\.editor\.setValue\(''\);",
        run,
    )


def test_history_keeps_the_draft_it_leaves(app_js):
    """Up from an unsent draft used to replace it for good, and Down at the end of
    the buffer replaced it with nothing."""
    assert "draft: ''," in _js_function(app_js, "newSessionRecord")
    move = _js_function(app_js, "historyMove")
    # Leaving the draft keeps it; coming back down finds it.
    assert "record.draft = editor.getValue();" in move
    assert "next === record.history.length ? record.draft" in move
    # Below the newest there is nothing: Down there is not a command to clear.
    assert re.search(
        r"if \(direction > 0 && record\.historyIndex === record\.history\.length\) \{\s*return;",
        move,
    )
    # Above the oldest there is nothing either; the entry and its edits stay.
    assert re.search(r"if \(next === record\.historyIndex\) \{\s*return;", move)


def test_tab_indents_with_spaces(app_js):
    """CodeMirror's own Tab types a real tab, while the indent after a colon is
    four spaces, and Python refuses the mix with a TabError."""
    editor = _js_function(app_js, "createEditor")
    assert "indentWithTabs: false," in editor
    assert re.search(
        r"Tab: \(instance\) => \(instance\.somethingSelected\(\)\s*"
        r"\? instance\.indentSelection\('add'\)\s*"
        r": instance\.execCommand\('insertSoftTab'\)\)",
        editor,
    )
    assert "'Shift-Tab': 'indentLess'," in editor


def test_a_late_result_is_fetched_when_it_lands(app_js):
    """Past its ceiling a command keeps running and the session stays busy. Its
    result came back only after a reload: the socket fetches history on `ready`
    for a page that is waiting for one, and nothing said this one was."""
    run = _js_function(app_js, "runCommand")
    timeout = re.search(r"error\.status === 504\) \{(.*?)\} else", run, re.DOTALL)
    assert timeout is not None
    assert "record.awaitingInFlight = true;" in timeout.group(1)
    # Ready may arrive before the 504 itself does.
    assert re.search(
        r"if \(record\.awaitingInFlight && record\.info\.state === 'ready'\) \{\s*"
        r"loadSessionHistory\(id\);",
        run,
    )


def test_a_refused_run_says_so(app_js):
    """ui-guide: running while busy is refused visibly, before you even try,
    never a silent no-op. The hint says what the key does now, and a press that is
    refused shows."""
    hint = _js_function(app_js, "editorHint")
    assert "`${RUN_KEY} to run · ↑↓ history`" in hint
    assert "`${state} — ${RUN_KEY} waits for ready · ↑↓ history`" in hint
    assert "record.info.state" in hint
    bind = _js_function(app_js, "bindSessionPanel")
    assert "panel.querySelector('.editor-label .hint'), editorHint(record, accepting)" in bind
    run = _js_function(app_js, "runCommand")
    busy = re.search(
        r"if \(record\.info\.state === 'busy' \|\| record\.info\.state === 'starting'\) \{(.*?)\n  \}",
        run,
        re.DOTALL,
    )
    assert busy is not None
    assert "refuseRun(record);" in busy.group(1)
    refuse = _js_function(app_js, "refuseRun")
    assert "classList.add('refused')" in refuse
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.editor-pane\.refused \.hint\s*\{[^}]*color: var\(--amber\);", css)


def test_a_finished_command_leaves_focus_where_the_user_put_it(app_js):
    """A command can run for minutes. Typing into the log filter meanwhile ended up
    in the code buffer when it finished."""
    run = _js_function(app_js, "runCommand")
    assert "const focused = document.activeElement;" in run
    assert "record.editor?.focus();\n  }" not in run
    assert re.search(
        r"if \(\[focused, document\.body, null\]\.includes\(document\.activeElement\)\) \{\s*"
        r"record\.editor\?\.focus\(\);",
        run,
    )


def test_indented_code_is_dedented_before_it_is_sent(app_js):
    """Lines pasted out of a method body arrive indented, and Python reads that as
    an IndentationError."""
    dedent = _js_function(app_js, "dedentCode")
    assert "line.match(/^[ \\t]*/)[0]" in dedent
    run = _js_function(app_js, "runCommand")
    assert "const code = dedentCode(typed);" in run
    assert re.search(r"api\.post\(`/api/sessions/\$\{id\}/exec`, \{code\}", run)


def test_code_with_a_triple_quoted_string_is_sent_as_typed(app_js):
    """Dedenting would take the margin off the lines inside the string too, and
    send a text that differs from what was typed."""
    dedent = _js_function(app_js, "dedentCode")
    guard = "if (code.includes('\"\"\"') || code.includes(\"'''\")) {"
    assert guard in dedent
    assert dedent.index(guard) < dedent.index("const lines = code.split")


def test_command_w_closes_the_session_in_view(app_js):
    """The same path the button takes, confirmation and all."""
    blocks = [
        block
        for block in re.findall(
            r"document\.addEventListener\('keydown', \(event\) => \{\n(.*?)\n\}\);",
            app_js,
            re.DOTALL,
        )
        if "'w'" in block
    ]
    assert len(blocks) == 1
    body = blocks[0]
    assert "!event.metaKey || event.altKey || event.shiftKey || event.ctrlKey" in body
    # Only on the sessions screen, and only when there is one in view.
    assert "state.screen !== 'sessions'" in body
    assert "closeSession(id, false);" in body
    # And the button says so, for anyone who never tries a key.
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "End the session, or \u2318W" in html


def test_the_session_count_is_an_exponent(markup):
    """A count that belongs to the word, not a list item beside it."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    # Hidden in the markup too: the first render only happens on the sessions
    # screen, and until then a nought would sit there on its own.
    assert '>Sessions<sup id="session-count" hidden>0</sup>' in html
    assert "Sessions \u00b7 " not in html
    css = (WEB / "style.css").read_text(encoding="utf-8")
    count = re.search(r"#session-count\s*\{([^}]*)\}", css)
    assert count is not None
    assert "vertical-align: super;" in count.group(1)
    # `sup` on its own stretches the line it sits in.
    assert "line-height: 0;" in count.group(1)
    # And nothing at all when there is nothing to count.
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "count.hidden = state.sessions.size === 0;" in app_js


def test_the_editor_height_control_is_set_apart_and_answers_amber():
    """It sits at the end of a hint; without a divider it reads as more hint."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    actions = re.search(r'<span class="editor-label-actions">(.*?)</span>\s*</div>', html, re.DOTALL)
    assert actions is not None
    assert actions.group(1).index('class="action-sep"') < actions.group(1).index('class="editor-height"')
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hover = re.search(r"\.editor-height:hover:not\(:disabled\)\s*\{([^}]*)\}", css)
    assert hover is not None
    assert "color: var(--amber);" in hover.group(1)


def test_a_render_that_changes_nothing_builds_nothing(app_js):
    """`renderSessions` runs on every message; the feed and the log are the cost."""
    feed = re.search(r"function renderFeed\(.*?\n\}", app_js, re.DOTALL)
    assert feed is not None
    assert "if (record.feedSignature === signature" in feed.group(0)
    sig = re.search(r"function feedSignature\(.*?\n\}", app_js, re.DOTALL)
    assert sig is not None
    # Everything the feed draws has to be in it, ownership included: the action
    # row appears and disappears with the write key.
    assert "keyFor(id) ? 'mine' : 'watching'" in sig.group(0)
    for part in ("cell.status", "cell.collapsed", "cell.abandoned", "cell.result"):
        assert part in sig.group(0)
    logs = re.search(r"function renderLogs\(.*?\n\}", app_js, re.DOTALL)
    assert logs is not None
    assert "if (record.logSignature === signature" in logs.group(0)
    # `appendLogLine` keeps the panel current one row at a time, so it owns the
    # signature too — otherwise the next render rebuilds every row it added.
    append = re.search(r"function appendLogLine\(.*?\n\}", app_js, re.DOTALL)
    assert append is not None
    assert "record.logSignature = logSignature(record," in append.group(0)


def test_control_shift_arrows_move_between_session_tabs(app_js):
    """One modifier away from the screens, and the same route into the frame."""
    body = re.search(r"function stepSession\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    # A ring, like every other tab strip here, and only when there are two.
    assert "ids.length < 2" in body.group(0)
    assert "(index + step + ids.length) % ids.length" in body.group(0)
    # The tabs are on one screen, so moving between them brings that screen.
    assert "showScreen('sessions')" in body.group(0)
    keys = [
        block
        for block in re.findall(
            r"document\.addEventListener\('keydown', \(event\) => \{\n(.*?)\n\}\);",
            app_js,
            re.DOTALL,
        )
        if "ArrowLeft" in block
    ]
    assert len(keys) == 1
    assert "event.ctrlKey && event.shiftKey && !event.metaKey && !event.altKey" in keys[0]
    message = re.search(
        r"window\.addEventListener\('message', \(event\) => \{\n(.*?)\n\}\);",
        app_js,
        re.DOTALL,
    )
    assert message is not None
    assert "data?.type === 'os-session'" in message.group(1)


def test_the_live_screen_is_underlined():
    """Cyan against muted grey is a weak signal at 13px; a line is not."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    mark = re.search(r"#top button\.active::after\s*\{([^}]*)\}", css)
    assert mark is not None
    assert "height: 2px;" in mark.group(1)
    # Amber is "live" everywhere else in this UI, and the underline is the one
    # mark that says which screen is.
    assert "background: var(--amber);" in mark.group(1)
    assert re.search(r"#top button\s*\{[^}]*position: relative;", css) is not None


def test_option_command_arrows_move_between_screens():
    """The browser's own tab keys, and in the app they arrive from the menu."""
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    # Several keydown listeners live in this file; this is the one about arrows.
    keys = [
        block
        for block in re.findall(
            r"document\.addEventListener\('keydown', \(event\) => \{\n(.*?)\n\}\);",
            app_js,
            re.DOTALL,
        )
        if "ArrowLeft" in block
    ]
    assert len(keys) == 1
    body = keys[0]
    assert "event.altKey && event.metaKey && !event.shiftKey && !event.ctrlKey" in body
    # Framed, the page never sees the key — the menu takes it first — so the
    # in-page handler stands down rather than racing the message below.
    assert "window.parent !== window" in body
    message = re.search(
        r"window\.addEventListener\('message', \(event\) => \{\n(.*?)\n\}\);",
        app_js,
        re.DOTALL,
    )
    assert message is not None
    # Only the parent frame is heard. Screen and session steps, and the admin
    # key the window read from disk — not an HTTP response.
    assert "event.source !== window.parent" in message.group(1)
    assert "data?.type === 'os-screen'" in message.group(1)
    assert "data?.type === 'os-admin-key'" in message.group(1)
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.count("\u2325\u2318\u2190/\u2192 switches tabs.") == 3
    assert "\u21e7\u2190" not in html
def test_toolbar_tabs_hover_amber():
    """Any of Connect / Sessions / Journals turns amber on hover, not only the current tab."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hover = re.search(
        r"#top button:hover:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert hover is not None
    assert "color: var(--amber)" in hover.group(1)
    muted = re.search(r"#top button\s*\{([^}]*)\}", css)
    assert muted is not None
    assert "color: var(--muted)" in muted.group(1)


def test_screens_share_a_sixteen_pixel_start():
    """Connect, Sessions and Journals start on the same line; switching tabs must not jump."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "--screen-start: 16px" in css
    screens = re.findall(r"(?<![.#\w-])\.screen\s*\{([^}]*)\}", css)
    assert screens
    for body in screens:
        assert "var(--screen-start)" in body
    sessions = re.search(r"#screen-sessions\s*\{([^}]*)\}", css)
    assert sessions is not None
    assert "var(--screen-start)" in sessions.group(1)
    assert re.search(
        r"padding:\s*var\(--screen-start\)\s+var\(--screen-gutter\)\s+0",
        sessions.group(1),
    )


def test_screens_share_a_forty_pixel_gutter():
    """Connect, Journals and Sessions share one column; the tab rule stops at its edges."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "--screen-gutter: 40px" in css
    screens = re.findall(r"(?<![.#\w-])\.screen\s*\{([^}]*)\}", css)
    assert screens
    for body in screens:
        assert "var(--screen-gutter)" in body
        assert "8vw" not in body
    sessions = re.search(r"#screen-sessions\s*\{([^}]*)\}", css)
    assert sessions is not None
    assert "var(--screen-gutter)" in sessions.group(1)
    workspace = re.search(r"(?<![.#\w-])\.session\s*\{([^}]*)\}", css)
    assert workspace is not None
    assert "var(--screen-gutter)" not in workspace.group(1)
    listed = re.search(r"\.session-tab-list\s*\{([^}]*)\}", css)
    assert listed is not None
    assert "10px" not in listed.group(1)
    editor = re.search(r"\.editor-pane\s*\{([^}]*)\}", css)
    assert editor is not None
    assert "16px" not in editor.group(1)
    feed = re.search(r"(?<![.#\w-])\.feed\s*\{([^}]*)\}", css)
    assert feed is not None
    assert "16px" not in feed.group(1)


def test_start_button_is_amber_label_with_cyan_hover_ring():
    """Rest: no outline. Hover: cyan outline, label stays amber."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    start = re.search(r"(?<![.#\w-])\.primary\s*\{([^}]*)\}", css)
    assert start is not None
    assert "var(--amber)" in start.group(1)
    assert "border-color: transparent" in start.group(1)
    assert "var(--cyan)" not in start.group(1)
    hover = re.search(
        r"\.primary:hover:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert hover is not None
    assert "var(--cyan)" in hover.group(1)
    assert "var(--amber)" in hover.group(1)


def test_open_session_is_amber_label_with_cyan_hover_ring():
    """Rest: no extra ring. Hover: cyan outline, label stays amber. One button
    now, so it is `.primary` and the second `.open` look is gone."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"(?<![.#\w-])\.open\s*\{", css) is None
    primary = re.search(r"\.primary\s*\{([^}]*)\}", css)
    assert primary is not None
    assert "var(--amber)" in primary.group(1)
    assert "var(--cyan)" not in primary.group(1)
    hover = re.search(r"\.primary:hover:not\(:disabled\)\s*\{([^}]*)\}", css)
    assert hover is not None
    assert "var(--cyan)" in hover.group(1)
    assert "var(--amber)" in hover.group(1)


def test_connected_badge_sits_with_the_container_name():
    """The badge rides on the name line, a double space after the container name."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    template = html.split('id="container-card"', 1)[1].split("</template>", 1)[0]
    identity = re.search(r'<div class="identity">(.*?)</div>', template, re.DOTALL)
    assert identity is not None
    block = identity.group(1)
    assert 'class="name-line"' in block
    assert 'class="badge connected"' in block
    assert block.find("name mono") < block.find("badge connected")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    line = re.search(r"\.name-line\s*\{([^}]*)\}", css)
    assert line is not None
    assert "display: flex" in line.group(1)
    assert "2ch" in line.group(1)
    assert ".card:has(.connected:not([hidden])) .identity" not in css
    assert ".card:has(.connected:not([hidden])) .connected" not in css


def test_container_facts_sit_together_below_the_name():
    """Image/uptime and the probe sit as one block under the name, not inside it."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    template = html.split('id="container-card"', 1)[1].split("</template>", 1)[0]
    identity = re.search(r'<div class="identity">(.*?)</div>', template, re.DOTALL)
    assert identity is not None
    assert "class=\"meta\"" not in identity.group(1)
    facts = re.search(r'<div class="card-facts">(.*?)</div>', template, re.DOTALL)
    assert facts is not None
    block = facts.group(1)
    assert 'class="meta"' in block
    assert "probe-note" in block
    assert block.find("meta") < block.find("probe-note")
    assert template.find("card-facts") < template.find("class=\"picker\"")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    group = re.search(r"\.card-facts\s*\{([^}]*)\}", css)
    assert group is not None
    assert "margin-top" in group.group(1)
    assert "gap: 0" in group.group(1)
    inner = re.search(r"\.card-facts \.meta,\s*\.card-facts \.probe-note\s*\{([^}]*)\}", css)
    assert inner is not None
    assert "margin: 0" in inner.group(1)


def test_a_badge_never_wraps():
    """A badge broken over two lines took the card's keys with it."""
    rule = re.search(r"\n\.badge \{([^}]*)\}", (WEB / "style.css").read_text(encoding="utf-8"))
    assert rule is not None
    assert "white-space: nowrap" in rule.group(1)


def test_connected_card_and_ready_badge_use_cyan_not_green():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    # Every card has the cyan edge now, connected or not; the badge says which.
    assert "var(--green)" not in re.search(
        r"\n#containers \.card:not\(\.not-a-target\),[^{]*\{([^}]*)\}", css
    ).group(1)
    badge = re.search(
        r"\.badge\.ready,\s*\.badge\.connected,\s*\.badge\.committed\s*\{([^}]*)\}",
        css,
    )
    assert badge is not None
    assert "var(--cyan)" in badge.group(1)
    assert "var(--green)" not in badge.group(1)
    status = re.search(r"\.journal-status\.committed\s*\{([^}]*)\}", css)
    assert status is not None
    assert "var(--cyan)" in status.group(1)
    assert "var(--green)" not in status.group(1)
    commit_mark = re.search(r"\.boundary\.commit\s*\{([^}]*)\}", css)
    assert commit_mark is not None
    assert "var(--cyan)" in commit_mark.group(1)
    assert "var(--green)" not in commit_mark.group(1)
    rollback_mark = re.search(r"\.boundary\.rollback\s*\{([^}]*)\}", css)
    assert rollback_mark is not None
    assert "var(--amber)" in rollback_mark.group(1)
    live = re.search(r"\.journal-live\s*\{([^}]*)\}", css)
    assert live is not None
    assert "var(--cyan)" in live.group(1)
    assert "var(--green)" not in live.group(1)


def test_journal_transcript_is_outlined_in_cyan():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    view = re.search(r"#journal-view\s*\{([^}]*)\}", css)
    assert view is not None
    assert "--cyan" in view.group(1)


def test_ui_assets_tell_the_browser_not_to_cache_them():
    with TestClient(create_app(), base_url=LOCAL) as client:
        for path in ("/web", "/static/style.css", "/static/app.js"):
            assert client.get(path).headers["cache-control"] == "no-store"


def test_session_tabs_are_chrome_islands(app_js):
    """A rule under every tab; the active one sits on it, top-rounded, square below."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    strip = re.search(r"#session-tabs\s*\{([^}]*)\}", css)
    assert strip is not None
    body = strip.group(1)
    assert "align-items: stretch" in body
    assert "border-bottom:" in body
    assert "1px solid var(--chrome-edge)" in body
    assert re.search(r"padding:[^;]*\s0;", body)
    assert "overflow-x: auto" not in body
    tab = re.search(r"\.session-tab\s*\{([^}]*)\}", css)
    assert tab is not None
    assert "8px 8px 0 0" in tab.group(1)
    assert "color: var(--cyan)" in tab.group(1)
    assert "var(--muted)" not in tab.group(1)
    active = re.search(r"\.session-tab\.active\s*\{([^}]*)\}", css)
    assert active is not None
    assert "color: var(--amber)" in active.group(1)
    assert "border-color: var(--chrome-edge)" in active.group(1)
    assert "margin-bottom: -1px" in active.group(1)
    scoop = re.search(r"\.session-tab\.active::before\s*\{([^}]*)\}", css)
    assert scoop is not None
    assert "radial-gradient" in scoop.group(1)
    listed = re.search(r"\.session-tab-list\s*\{([^}]*)\}", css)
    assert listed is not None
    assert "overflow-x: auto" in listed.group(1)
    assert "session-tab-list" in app_js
    assert "tabs.replaceChildren(list)" in app_js
    assert "tabs.replaceChildren(list, add)" not in app_js
    assert "new-session" not in app_js
    assert ".new-session" not in css
    # A test run does not recolor the tab. Idle stays cyan, selected stays
    # amber; the signal is a lamp on the tab, not a rose wash.
    assert re.search(r"\.session-tab\.testing\s*\{", css) is None
    assert "tab-lamp" in app_js
    lamp = re.search(r"\.tab-lamp\s*\{([^}]*)\}", css)
    assert lamp is not None
    assert "border-radius: 50%" in lamp.group(1)
    assert "var(--red)" in lamp.group(1)
    assert "animation:" in lamp.group(1)
    assert re.search(r"@keyframes\s+testing-lamp\s*\{", css)
    assert re.search(
        r"@media\s+\(prefers-reduced-motion:\s*reduce\)\s*\{[^}]*"
        r"\.tab-lamp[^}]*animation:\s*none",
        css,
        re.DOTALL,
    )
    assert "sessionIsTesting" in app_js
    assert "TESTING_HOLD_MS" in app_js
    assert "info.activity = message.activity" in app_js


def test_the_cells_heading_folds_every_card_to_its_header(app_js):
    """Collapse all leaves headers visible; it does not hide the feed."""
    assert "feedCollapsed" not in app_js
    assert "cards.hidden" not in app_js
    handler = re.search(
        r"querySelector\('\.feed-fold'\)\.addEventListener\('click'.*?\n    \}\);",
        app_js,
        re.DOTALL,
    )
    assert handler is not None
    assert "cell.collapsed" in handler.group(0)
    render = re.search(r"function renderFeed\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    assert "Collapse all" in render.group(0)
    assert "Expand all" in render.group(0)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".session.feed-collapsed" not in css
    head = re.search(r"\.feed-head\s*\{([^}]*)\}", css)
    assert head is not None
    assert "var(--cyan)" in head.group(1)


def test_the_whole_cell_header_folds_the_card(app_js):
    """The dot is the affordance; the header around it is the target."""
    render = re.search(r"function renderFeed\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    handler = re.search(
        r"querySelector\('\.cell-head'\)\.addEventListener\('click'.*?\n    \}\);",
        body,
        re.DOTALL,
    )
    assert handler is not None
    assert "cell.collapsed = !cell.collapsed" in handler.group(0)
    assert ".cell-actions" in handler.group(0), "copy and re-run must not fold the card"
    # The dot sits inside the header, so a second listener would fire twice.
    assert "querySelector('.cell-fold').addEventListener" not in body
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rules = {
        selector.strip(): body
        for selector, body in re.findall(r"([^{}]*)\{([^{}]*)\}", css)
    }
    assert "cursor: pointer" in rules[".cell-head"]
    actions = re.search(r"\.cell-actions\s*\{([^}]*)\}", css)
    assert actions is not None
    assert "cursor: default" in actions.group(1), "the gaps between buttons are not a fold"
    buttons = re.search(r"\.cell-actions button\s*\{([^}]*)\}", css)
    assert buttons is not None
    assert "border: 0" in buttons.group(1)
    hover = re.search(
        r"\.cell-actions button:hover:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert hover is not None
    assert "border-color: transparent" in hover.group(1)


def test_the_fold_dot_keeps_its_two_colours(app_js):
    """Amber means it folds, cyan means it opens — the header click must not grey it."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    collapse = re.search(r"\.fold-mark\.collapse\s*\{([^}]*)\}", css)
    expand = re.search(r"\.fold-mark\.expand\s*\{([^}]*)\}", css)
    assert collapse is not None and expand is not None
    assert "var(--amber)" in collapse.group(1)
    assert "var(--cyan)" in expand.group(1)
    assert "var(--green)" not in expand.group(1)
    mark = re.search(r"\.fold-mark\.expand::before,\s*\.fold-mark\.expand::after\s*\{([^}]*)\}", css)
    assert mark is not None
    assert "var(--cyan" in mark.group(1)
    assert "var(--green" not in mark.group(1)
    render = re.search(r"function renderFeed\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "classList.add(cell.collapsed ? 'expand' : 'collapse')" in render


def test_agent_authored_cells_start_collapsed(app_js):
    """An agent filling the feed must not open every card; a human command still does."""
    restore = re.search(r"function cellsFromHistory\(.*?\n\}", app_js, re.DOTALL)
    assert restore is not None
    body = restore.group(0)
    assert "function cellsFromHistory(data, previous)" in body
    assert "actor.kind === 'agent'" in body
    assert "folds.has(entry.ordinal)" in body
    apply = re.search(r"function applyHistory\(.*?\n\}", app_js, re.DOTALL)
    assert apply is not None
    assert "cellsFromHistory(data, record.cells)" in apply.group(0)
    run = re.search(
        r"async function runCommand\(.*?const cell = \{.*?\n  \};",
        app_js,
        re.DOTALL,
    )
    assert run is not None
    assert "collapsed: false" in run.group(0)


def test_cell_head_leads_with_ordinal_then_status(app_js):
    """Identity first, outcome last: #1 browser 0.04s / done."""
    render = re.search(r"function renderFeed\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    head = re.search(r'<header class="cell-head">(.*?)</header>', render.group(0), re.DOTALL)
    assert head is not None
    order = re.findall(r'class="(cell-[a-z]+)', head.group(1))
    assert order[:6] == [
        "cell-fold",
        "cell-ordinal",
        "cell-actor",
        "cell-when",
        "cell-duration",
        "cell-status",
    ]
    duration_at = head.group(1).find("cell-duration")
    status_at = head.group(1).find("cell-status")
    assert "/" in head.group(1)[duration_at:status_at]


def test_clipboard_failure_does_not_touch_the_offline_banner(app_js):
    body = re.search(r"async function copyText\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "setOffline" not in body.group(0)


def test_caret_and_selection_are_visible_on_the_dark_background():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    cursor = re.search(r"\.CodeMirror-cursor\s*\{([^}]*)\}", css)
    assert cursor is not None, "CodeMirror's default caret is black and invisible here"
    assert "var(--" in cursor.group(1)
    assert re.search(r"\.CodeMirror-selected\s*\{", css) is not None


def test_editor_height_toggle_has_no_outline():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    toggle = re.search(r"\.editor-height\s*\{([^}]*)\}", css)
    assert toggle is not None
    assert "border: 0" in toggle.group(1)
    hover = re.search(
        r"\.editor-height:hover:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert hover is not None
    assert "border-color: transparent" in hover.group(1)


def test_vendored_editor_is_present():
    assert (WEB / "vendor" / "codemirror.min.js").stat().st_size > 10_000
    assert (WEB / "vendor" / "python.min.js").exists()


def test_assets_are_served():
    with TestClient(create_app(), base_url=LOCAL) as client:
        assert client.get("/web").status_code == 200
        assert client.get("/", follow_redirects=False).status_code == 307
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/style.css").status_code == 200
        logo = client.get("/static/logo.svg")
        assert logo.status_code == 200
        assert "image/svg+xml" in logo.headers["content-type"]
        assert client.get("/favicon.ico").status_code == 200
        assert client.get("/vendor/codemirror.min.js").status_code == 200


def test_page_uses_the_local_svg_as_favicon():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'rel="icon"' in html
    assert 'href="/static/logo.svg"' in html
    assert (WEB / "logo.svg").read_text(encoding="utf-8").lstrip().startswith("<svg")


def test_nav_links_to_swagger_docs():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'href="/docs"' in html
    assert 'id="api-docs"' in html


def test_swagger_link_hovers_amber():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hover = re.search(r"#api-docs:hover\s*\{([^}]*)\}", css)
    assert hover is not None
    assert "color: var(--amber)" in hover.group(1)


def markup_or_script_classes(markup, app_js):

    return markup.classes | _classes_created_by_script(app_js)


def test_journal_rows_lead_with_time_owner_and_id(app_js, markup):
    """Who ran a session and which one it was are the first things you look for."""
    row = re.search(r"row\.innerHTML = `(.*?)`;", app_js, re.DOTALL)
    assert row is not None
    columns = re.findall(r'<span class="([a-z-]+)', row.group(1))
    assert columns[:3] == ["journal-stamp", "journal-owner", "journal-id"]
    assert "journal-status" in columns
    assert "journal-owner" in markup_or_script_classes(markup, app_js)


def test_the_ui_never_calls_the_browser_dialogs(app_js):
    """`window.confirm` and `window.alert` do nothing inside the desktop app.

    WKWebView draws no JavaScript dialog unless the host implements the
    WKUIDelegate panels, and wry implements only the file-upload and
    media-permission ones. `confirm()` came back without asking and the caller
    went ahead — a commit, and a discard of uncommitted work, on one click —
    and `alert()` swallowed every failure message. The page draws its own.
    """
    # Comment lines are dropped first: the block above `confirmDialog` names
    # both functions to explain why they are not used, and a test that cannot
    # tell prose from a call would forbid saying so.
    code = "\n".join(
        line for line in app_js.splitlines() if not line.lstrip().startswith("//")
    )
    for call in re.findall(r"(?<![.\w])(confirm|alert|prompt)\s*\(", code):
        raise AssertionError(f"app.js calls window.{call}(), which is silent in the app")
    assert "function confirmDialog(" in app_js
    assert "function noticeDialog(" in app_js
    assert "showModal()" in app_js


def test_a_refused_journal_delete_says_so(app_js):
    """A 409 from a live session must not read as a click that did nothing."""
    single = re.search(r"async function deleteJournal\(.*?\n\}", app_js, re.DOTALL)
    assert single is not None
    assert "catch" in single.group(0), "the trash button discards the promise"
    assert "noticeDialog(" in single.group(0)
    assert "authHeaders" in single.group(0), "the endpoint takes the admin key"
    # withAdminRetry, not a bare request: the key is asked for once, on refusal.
    assert "withAdminRetry" in single.group(0)
    group = re.search(r"async function deleteJournalGroup\(.*?\n\}", app_js, re.DOTALL)
    assert group is not None
    # One report for the batch, not one dialog per id.
    assert "failures" in group.group(0)
    assert "noticeDialog(" in group.group(0)


def test_the_journal_count_rides_in_the_heading(app_js, markup):
    """Journals / 42 rows — one title line, not a heading and a stray count above."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert re.search(
        r'<h1>Journals\s*<span class="journal-index-count" hidden></span></h1>', html
    )
    assert "journal-index-head" not in markup.classes
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".journal-index-head" not in css
    rule = re.search(r"\.journal-index-count\s*\{([^}]*)\}", css)
    assert rule is not None
    # The heading is 17px and bold; the count must not inherit either.
    assert "font-size: 12px" in rule.group(1)
    assert "font-weight: 400" in rule.group(1)
    layout = re.search(r"function applyJournalLayout\(.*?\n\}", app_js, re.DOTALL)
    assert layout is not None
    assert "count.hidden = !rows" in layout.group(0), "an empty list has no badge"
    assert "row${rows === 1 ? '' : 's'}" in layout.group(0)


def test_the_journal_list_names_its_columns(app_js, markup):
    """Seven columns of mono text say nothing about themselves without a header."""
    header = re.search(r"function journalColumns\(.*?\n\}", app_js, re.DOTALL)
    assert header is not None
    labels = re.findall(r"<span[^>]*>([a-z ]+)</span>", header.group(0))
    assert labels == [
        "opened", "owner", "session", "duration", "commands", "outcome", "size", "export",
    ]
    assert "journal-delete-col" in header.group(0)
    assert "journal-columns" in markup_or_script_classes(markup, app_js)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    # The header only stays aligned by sharing the row's grid — in every layout,
    # including the narrow one, which drops columns.
    tracks = [
        selector for selector, body in re.findall(r"([^{}]*)\{([^{}]*)\}", css)
        if "grid-template-columns" in body and ".journal-row" in selector
    ]
    assert tracks, "the row grid must be findable"
    for selector in tracks:
        assert ".journal-columns" in selector, selector.strip()
    pinned = [
        body for selector, body in re.findall(r"([^{}]*)\{([^{}]*)\}", css)
        if ".journal-columns" in selector and "position: sticky" in body
    ]
    assert pinned, "the header must survive scrolling"
    # Rows scroll under a sticky header; a transparent one shows them through.
    assert "background:" in pinned[0]


def test_the_narrow_layout_keeps_a_row_on_one_line(app_js):
    """Below 760px a row once wrapped its export links and trash onto a
    second line, in tracks a few characters wide. It drops the cells a row
    can do without instead, so every cell left has a track of its own and
    the header still names them."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    narrow = re.search(r"@container journals \(max-width: [\d.]+px\) \{(.*?)\n\}", css, re.DOTALL)
    assert narrow is not None
    block = re.sub(r"/\*.*?\*/", "", narrow.group(1), flags=re.DOTALL)
    rules = re.findall(r"([^{}]*)\{([^{}]*)\}", block)
    hidden = [
        selector for selector, body in rules
        if ".journal-wide" in selector and "display: none" in body
    ]
    assert hidden, "the cells a narrow row drops need a rule"
    tracks = next(
        body for selector, body in rules
        if ".journal-row" in selector and "grid-template-columns" in body
    )
    count = len(re.findall(
        r"[\d.]+(?:rem|ch|px)|auto|minmax\([^)]*\)",
        tracks.split("grid-template-columns:")[1].split(";")[0],
    ))
    row = re.search(r"function journalRow\(.*?\n\}", app_js, re.DOTALL).group(0)
    cells = re.search(r"row\.innerHTML = `(.*?)`;", row, re.DOTALL).group(1)
    shown = [
        span for span in re.findall(r"<span[^>]*>", cells) if "journal-wide" not in span
    ]
    # One more for the trash, appended after the export links.
    assert count == len(shown) + 1
    header = re.search(r"function journalColumns\(.*?\n\}", app_js, re.DOTALL).group(0)
    labels = re.findall(r"<span([^>]*)>([a-z ]*)</span>", header)
    assert [text for attrs, text in labels if "journal-wide" in attrs] == [
        "session", "duration", "size",
    ]
    assert not [
        body for selector, body in rules
        if selector.strip() == ".journal-columns" and "display: none" in body
    ], "the header names the narrow row's columns too"


def test_the_journal_column_header_is_not_a_clickable_row(app_js):
    """It must not be counted as a journal, nor answer to a preview click."""
    body = re.search(r"function journalColumns\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "addEventListener" not in body
    assert "journal-row" not in body


def test_a_journal_without_an_owner_is_not_claimed_for_anyone(app_js):
    """Journals written before ownership existed must not read as human-run."""
    body = re.search(r"function journalOwner\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "'unknown'" in body.group(0)
    assert "'shared'" in body.group(0), "a handover must be visible in the list"


def test_focus_mode_hides_the_index_and_keeps_the_title(app_js, markup):
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "journal-view-title" in markup.classes
    assert "journal-focus" in markup.classes
    focus = re.search(
        r'<button[^>]*class="[^"]*journal-focus[^"]*"[^>]*>\s*</button>', html
    )
    assert focus is not None
    assert "fold-mark" in focus.group(0)
    close = re.search(
        r'<button[^>]*class="[^"]*journal-close[^"]*"[^>]*>', html
    )
    assert close is not None
    assert "fold-mark" not in close.group(0)
    body = re.search(r"function setJournalFocus\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "journal-focused" in body.group(0)
    assert "classList.toggle('expand'" in body.group(0)
    assert "classList.toggle('collapse'" in body.group(0)
    assert "textContent" not in body.group(0)
    assert "show list" not in body.group(0)

    css = (WEB / "style.css").read_text(encoding="utf-8")
    hidden = re.search(
        r"#screen-journals\.journal-focused[^{]*\{\s*display: none", css, re.DOTALL
    )
    assert hidden is not None, "focus mode must hide the list, not just shrink it"


def test_journal_groups_start_collapsed(app_js):
    """Groups open folded; expanding one is remembered until a full reload."""
    assert "expandedJournalGroups" in app_js
    assert "collapsedJournalGroups" not in app_js
    load = re.search(r"async function loadJournals\(.*?\n\}", app_js, re.DOTALL)
    assert load is not None
    assert "toggleJournalGroup" in load.group(0)
    assert "addEventListener('click'" in load.group(0)
    assert re.search(r"!state\.expandedJournalGroups\.has\(key\)", load.group(0))
    assert "classList.add('collapsed')" in load.group(0)
    toggle = re.search(r"function toggleJournalGroup\(.*?\n\}", app_js, re.DOTALL)
    assert toggle is not None
    assert "expandedJournalGroups.add" in toggle.group(0)
    assert "expandedJournalGroups.delete" in toggle.group(0)
    assert "classList.toggle('collapsed'" in toggle.group(0)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hidden = re.search(
        r"\.journal-group\.collapsed\s+\.journal-row\s*\{([^}]*)\}", css
    )
    assert hidden is not None
    assert "display: none" in hidden.group(1)


def test_toolbar_tab_survives_a_reload(app_js):
    """Connect / Sessions / Journals come back after a refresh; the transcript does not."""
    show = re.search(r"function showScreen\(.*?\n\}", app_js, re.DOTALL)
    assert show is not None
    assert "localStorage.setItem('osScreen'" in show.group(0)
    assert "localStorage.getItem('osScreen')" in app_js
    assert "restoreScreen" in app_js
    restore = re.search(r"function restoreScreen\(.*?\n\}", app_js, re.DOTALL)
    assert restore is not None
    body = restore.group(0)
    assert "connect" in body and "sessions" in body and "journals" in body
    assert "showScreen(saved)" in body
    tail = app_js.rsplit("connectRegistrySocket();", 1)[-1]
    assert "restoreScreen()" in tail
    assert "activeJournalId" not in restore.group(0)


def test_journal_list_shows_every_row_until_a_preview_opens(app_js, markup):
    """Full list on the empty form; six visible rows once a transcript is open."""
    assert "JOURNAL_LIST_LINES" not in app_js
    assert "journalListExpanded" not in app_js
    assert "journal-list-toggle" not in markup.classes
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "list-expanded" not in css
    default = re.search(r"#journal-groups\s*\{([^}]*)\}", css)
    assert default is not None
    assert "6 *" not in default.group(1)
    capped = re.search(
        r"#screen-journals\.preview-open #journal-groups\s*\{([^}]*)\}", css
    )
    assert capped is not None
    assert "6 *" in capped.group(1)


def test_journal_list_hides_its_scrollbar():
    """Trackpad still scrolls; a visible bar sits on the row trash."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    groups = re.search(r"#journal-groups\s*\{([^}]*)\}", css)
    assert groups is not None
    assert "overflow: auto" in groups.group(1)
    assert "scrollbar-width: none" in groups.group(1)
    webkit = re.search(r"#journal-groups::-webkit-scrollbar\s*\{([^}]*)\}", css)
    assert webkit is not None
    assert "display: none" in webkit.group(1)


def test_cell_feed_hides_its_scrollbar():
    """Trackpad still scrolls; a visible bar sits on Collapse all."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    feed = re.search(r"\.feed\s*\{([^}]*)\}", css)
    assert feed is not None
    assert "overflow: auto" not in feed.group(1)
    cards = re.search(r"\.feed-cards\s*\{([^}]*)\}", css)
    assert cards is not None
    assert "overflow: auto" in cards.group(1)
    assert "scrollbar-width: none" in cards.group(1)
    assert "grid-auto-rows: min-content" in cards.group(1), (
        "a definite-height grid shrinks overflow:hidden cells; unfold then shows nothing"
    )
    webkit = re.search(r"\.feed-cards::-webkit-scrollbar\s*\{([^}]*)\}", css)
    assert webkit is not None
    assert "display: none" in webkit.group(1)


def test_closing_the_journal_preview_returns_to_the_list(app_js, markup):
    assert "journal-close" in markup.classes
    body = re.search(r"function closeJournalPreview\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "activeJournalId = null" in body.group(0)
    assert "setJournalFocus(false)" in body.group(0)



def test_the_ui_watches_the_registry_for_sessions_it_did_not_open(app_js):
    """An agent's session must appear without the human reloading the page."""
    body = re.search(r"function connectRegistrySocket\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "/ws/sessions`" in body.group(0)
    assert "session_opened" in body.group(0)
    assert "session_closed" in body.group(0)
    assert "loadSessionHistory" in body.group(0), "a new tab needs its feed filled in"
    assert "connectRegistrySocket()" in app_js


def test_attaching_the_same_session_twice_does_not_open_two_sockets(app_js):
    body = re.search(r"function attachSession\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    head = body.group(0).split("const record = newSessionRecord")[0]
    assert "state.sessions.get(info.id)" in head
    assert "return;" in head


def test_a_watcher_follows_commands_it_did_not_run(app_js):
    """Results reach the owner over HTTP; a watcher has to pull them itself."""
    handler = re.search(
        r"socket\.addEventListener\('message'.*?\n  \}\);", app_js, re.DOTALL
    )
    assert handler is not None
    assert "!keyFor(id)" in handler.group(0)
    assert "withLogs: false" in handler.group(0), "logs already stream over the socket"


def test_a_journal_row_offers_a_clipboard_copy(app_js, markup):
    body = re.search(r"async function copyJournal\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "fmt=markdown" in body.group(0)
    assert "copyText" in body.group(0)
    assert "'copied'" in body.group(0), "a silent clipboard failure is worse than none"
    assert "journal-copy" in _classes_created_by_script(app_js) | markup.classes


def test_journal_row_export_controls_lift_cyan_without_a_ring():
    """copy/.jsonl/.md: no outline, cyan + 2px lift on hover."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    copy = re.search(r"\.journal-copy\s*\{([^}]*)\}", css)
    assert copy is not None
    assert "border: 0" in copy.group(1)
    hover = re.search(
        r"\.journal-export-links a:hover,\s*\.journal-copy:hover:not\(:disabled\)\s*\{([^}]*)\}",
        css,
    )
    assert hover is not None
    assert "var(--cyan)" in hover.group(1)
    assert "translateY(-2px)" in hover.group(1)
    assert "box-shadow" not in hover.group(1)


def test_clicking_a_row_control_does_not_also_open_the_preview(app_js):
    row = re.search(r"row\.addEventListener\('click'.*?\n  \}\);", app_js, re.DOTALL)
    assert row is not None
    assert "closest('a, button')" in row.group(0)


def test_journal_row_delete_is_immediate_and_skips_live_sessions(app_js):
    """Trash sits off the export links. A live session has no button. No confirm."""
    row = re.search(r"function journalRow\(.*?\n\}", app_js, re.DOTALL)
    assert row is not None
    assert "journal-delete" in row.group(0)
    assert "journalTrashButton" in row.group(0)
    assert "state.sessions.has" in row.group(0)
    assert "<svg" in app_js
    delete = re.search(r"async function deleteJournal\(.*?\n\}", app_js, re.DOTALL)
    assert delete is not None
    body = delete.group(0)
    assert "confirm(" not in body
    assert "api.del" in body
    assert "/api/journals/" in body
    assert "closeJournalPreview" in body
    assert "loadJournals" in body


def test_journal_group_delete_asks_before_removing_finished_files(app_js):
    """Group trash confirms; live journals in the group stay on disk."""
    load = re.search(r"async function loadJournals\(.*?\n\}", app_js, re.DOTALL)
    assert load is not None
    assert "journal-group-delete" in load.group(0)
    helper = re.search(r"function journalTrashButton\(.*?\n\}", app_js, re.DOTALL)
    assert helper is not None
    assert "stopPropagation" in helper.group(0)
    group = re.search(r"async function deleteJournalGroup\(.*?\n\}", app_js, re.DOTALL)
    assert group is not None
    body = group.group(0)
    assert "confirmDialog(" in body
    assert "deleteJournal" in body
    assert "state.sessions.has" in body


def test_journal_delete_sits_apart_from_export_and_turns_red():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    row = re.search(
        r"\.journal-row,\s*\.journal-columns\s*\{([^}]*)\}", css
    )
    assert row is not None
    columns = re.findall(r"[\d.]+rem|auto", row.group(1).split("grid-template-columns")[-1])
    assert len(columns) >= 8
    trash = re.search(r"\.journal-delete\s*\{([^}]*)\}", css)
    assert trash is not None
    assert "margin-left" in trash.group(1)
    assert "border: 0" in trash.group(1)
    hover = re.search(
        r"\.journal-delete:hover:not\(:disabled\)\s*\{([^}]*)\}", css
    )
    assert hover is not None
    assert "var(--red)" in hover.group(1)


def test_download_all_is_gone(app_js):
    """One journal at a time; a bulk download nobody asked for is just risk."""
    assert "download-all" not in app_js


def test_a_dropped_session_socket_comes_back(app_js):
    """State, stderr and the process dying are delivered on that socket only."""
    body = re.search(r"function connectSocket\(.*?\n\}\n", app_js, re.DOTALL)
    assert body is not None
    assert "connectSocket(id);" in body.group(0), "no retry"
    assert "resyncSession(id);" in body.group(0), "no resync after the gap"
    resync = re.search(r"async function resyncSession\(.*?\n\}\n", app_js, re.DOTALL)
    assert resync is not None
    # A session the daemon no longer lists is gone, tab and all.
    assert "forgetSession(id);" in resync.group(0)


def test_the_log_panel_has_a_ceiling(app_js):
    """A session left open overnight must not turn the page into a wall."""
    assert "const LOG_BUFFER =" in app_js
    push = re.search(r"function pushLogLine\(.*?\n\}", app_js, re.DOTALL)
    assert push is not None
    assert "splice(0, record.logLines.length - LOG_BUFFER)" in push.group(0)
    # Every path that fills the buffer respects it, including the two that
    # assign the array outright.
    assert app_js.count("slice(-LOG_BUFFER)") >= 3
    assert "current.logLines.push(" not in app_js
    append = re.search(r"function appendLogLine\(.*?\n\}", app_js, re.DOTALL)
    assert append is not None
    assert "lines.firstElementChild.remove();" in append.group(0)


def test_a_collapsed_log_panel_builds_no_rows(app_js):
    """`renderSessions` comes through here on every state message."""
    body = re.search(r"function renderLogs\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    head, _, tail = body.group(0).partition("if (!open) {")
    assert tail, "no early return for a hidden panel"
    # The rows are only built after that guard.
    assert "forEach((line) => lines.append(logRow(line)))" not in head


def test_the_session_header_does_not_offer_a_manual_resync(app_js, markup):
    """The registry socket already keeps tabs in sync; a second control is noise."""
    assert "session-refresh" not in markup.classes
    assert "async function refreshSession(" not in app_js


def test_closing_a_foreign_session_asks_for_the_admin_key(app_js):
    """A 403 must lead somewhere, not leave a tab that refuses to go away."""
    body = re.search(r"async function closeSession\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    # The same retry every other admin act uses. Its own copy of it asked for
    # the key only when none was stored and never dropped a refused one, so a
    # mistyped key made Close and Kill fail for good.
    assert "withAdminRetry(send)" in body.group(0)
    assert "ensureAdminKey" not in body.group(0)


def test_the_admin_key_prompt_says_where_to_find_it(app_js):
    """A key you cannot locate is a dead end, and this one is never served."""
    body = re.search(r"async function askForAdminKey\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "~/.odoo-sheller/admin.key" in body.group(0)
    assert "cat ~/.odoo-sheller/admin.key" in body.group(0)


def test_the_admin_key_prompt_names_every_card_it_guards(app_js):
    """It was written when an odoo.sh build was the only card there was."""
    body = re.search(r"async function askForAdminKey\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    prompt = body.group(0)
    assert "odoo.sh build" in prompt
    assert "server" in prompt, "a server's card is written, probed and removed with it too"


def test_a_refused_admin_key_is_offered_back_for_correction(app_js):
    """One typo must not be permanent: nothing else in the UI can clear it."""
    body = re.search(r"async function askForAdminKey\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    # The stored value goes into the field, so the prompt is a second attempt
    # rather than a repeat of the first.
    assert "const stored = adminKey();" in body.group(0)
    assert "promptDialog(" in body.group(0)
    assert "stored," in body.group(0)
    retry = re.search(r"async function withAdminRetry\(.*?\n\}", app_js, re.DOTALL)
    assert retry is not None
    assert "askForAdminKey()" in retry.group(0)
    assert "localStorage.removeItem('osAdminKey')" in retry.group(0)


def test_a_dialog_answers_without_waiting_for_the_close_event(app_js):
    """The queue is shared, so one dialog that never settles silences them all."""
    body = re.search(r"function ask\(message.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    # Each button resolves the answer itself; `close` is only how Esc arrives.
    assert "const onOk = () => settle(true);" in body.group(0)
    assert "const onCancel = () => settle(false);" in body.group(0)
    assert "const onClose = () => settle(false);" in body.group(0)
    # Idempotent, because more than one of those can fire for one answer.
    assert "if (settled) {" in body.group(0)
    # A dialog that cannot be shown answers like Cancel instead of hanging.
    assert "dialog.showModal();" in body.group(0)
    assert "} catch (error) {" in body.group(0)


def test_owner_actions_only_ask_for_the_admin_key_when_refused(app_js):
    """Handing over your own session must not demand a second secret."""
    for name in ("handOver", "takeBack", "grantCommit"):
        body = re.search(rf"async function {name}\(.*?\n\}}", app_js, re.DOTALL)
        assert body is not None, name
        assert "withAdminRetry" in body.group(0), name
        head = body.group(0).split("try {")[0]
        assert "ensureAdminKey" not in head, f"{name} asks up front"


def test_a_handover_keeps_a_close_only_key(app_js):
    """You gave up typing, not the ability to stop what you started."""
    body = re.search(r"async function handOver\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "rememberCloseKey" in body.group(0)
    assert "forgetKey(id)" in body.group(0), "it must not stay a write key"
    assert "JSON.stringify" in body.group(0)
    assert "session_id" in body.group(0)
    assert "write_key" in body.group(0)
    # copyDialog is what copies now — one button, and no answer to lose the
    # key on. That it reaches copyText is its own test.
    assert "copyDialog" in body.group(0)

    closer = re.search(r"function closeKeyFor\(.*?\n\}", app_js, re.DOTALL)
    assert closer is not None
    assert "loadCloseKeys()" in closer.group(0)

    close = re.search(r"async function closeSession\(.*?\n\}", app_js, re.DOTALL)
    assert close is not None
    assert "closeKeyFor(id)" in close.group(0)


def test_a_handover_marker_is_not_labelled_a_transaction(app_js):
    body = re.search(r"function markerText\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "owner_changed" in body.group(0)
    assert "Handed over" in body.group(0)
    assert "Commit granted" in body.group(0)


def test_a_rejected_admin_key_is_not_kept(app_js):
    """A wrong key in storage would make every later attempt fail identically."""
    body = re.search(r"async function withAdminRetry\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "localStorage.removeItem('osAdminKey')" in body.group(0)


def test_the_framed_ui_takes_the_admin_key_from_the_parent(app_js):
    """The window reads the file; an endpoint that returned it would hand it
    to anything that can fetch a page. Memory, because the iframe does not
    keep localStorage. A paste in a browser tab still uses localStorage, and
    that paste wins — a refused native copy has to be overridable."""
    assert "let nativeAdminKey" in app_js
    admin = re.search(r"function adminKey\(\) \{\n(.*?)\n\}", app_js, re.DOTALL)
    assert admin is not None
    assert "localStorage.getItem('osAdminKey') || nativeAdminKey" in admin.group(1)
    message = re.search(
        r"window\.addEventListener\('message', \(event\) => \{\n(.*?)\n\}\);",
        app_js,
        re.DOTALL,
    )
    assert message is not None
    assert "data?.type === 'os-admin-key'" in message.group(1)
    assert "nativeAdminKey = key" in message.group(1)
    assert "localStorage.setItem('osAdminKey'" not in message.group(1)
    assert "postMessage({type: 'os-ready'}" in app_js


def test_granting_commit_uses_the_key_this_browser_holds(app_js):
    body = re.search(r"async function grantCommit\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "closeKeyFor(id)" in body.group(0)


def test_session_header_does_not_export_the_journal(app_js):
    """Journals tab already exports; a second control on the live session is noise."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    template = html.split('id="session-panel"', 1)[1].split("</template>", 1)[0]
    assert "Export journal" not in template
    assert 'class="export"' not in template
    assert "Export journal" not in app_js


def test_session_keyboard_is_a_fixed_two_row_grid(markup, app_js):
    """Header actions are keys: always in the DOM, disabled rather than hidden."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    template = html.split('id="session-panel"', 1)[1].split("</template>", 1)[0]
    head = re.search(r'<header class="session-head">(.*?)</header>', template, re.DOTALL)
    assert head is not None
    block = head.group(1)
    identity = re.search(
        r'<div class="session-identity">(.*?)</div>\s*<div class="session-keys"',
        block,
        re.DOTALL,
    )
    assert identity is not None
    assert 'class="pending"' not in identity.group(1)
    assert "session-refresh" not in identity.group(1)
    assert 'class="badges"' in identity.group(1)
    assert identity.group(1).find("target") < identity.group(1).find("badges")
    assert 'class="meta-line"' in identity.group(1)
    assert identity.group(1).find("odoo") < identity.group(1).find("session-id")
    assert identity.group(1).find("session-id") < identity.group(1).find("session-age")
    assert 'class="session-opened"' in identity.group(1)
    assert 'class="meta-slash"' in identity.group(1)
    assert "grant-commit" not in block.split('class="session-keys"', 1)[0]
    assert 'class="session-keys"' in block
    assert 'class="actions"' not in block
    assert "Reconnect" not in template
    assert 'class="reconnect"' not in template
    assert 'class="run' not in template
    assert 'type="checkbox"' not in block
    assert "Revoke commit" not in app_js
    keys = [
        "grant-commit",
        "grant-access",
        "close",
        "kill",
        "interrupt",
        "rollback",
        "commit",
        "new",
    ]
    positions = [block.find(f"session-key {name}") for name in keys]
    assert all(pos >= 0 for pos in positions), keys
    assert positions == sorted(positions)
    assert "session-key enter" not in block
    assert "session-key handover" not in block
    assert "session-key takeback" not in block
    for name in keys:
        match = re.search(rf'<button[^>]*class="session-key {name}"[^>]*>', block)
        assert match is not None, name
        assert "hidden" not in match.group(0), name
        assert "title=" in match.group(0), name
    assert ">Grant commit<" in block
    assert ">Grant access<" in block
    assert ">Interrupt<" in block
    assert ">Kill<" in block
    assert ">New<" in block
    assert "session-keys" in markup.classes
    assert "session-key" in markup.classes
    assert "reconnectSession" not in app_js
    for selector in (
        ".interrupt').hidden",
        ".commit').hidden",
        ".rollback').hidden",
        "grant.hidden",
    ):
        assert selector not in app_js, selector
    assert "enter.disabled" not in app_js
    assert "grant.disabled" in app_js
    assert "querySelector('.handover')" not in app_js
    assert "querySelector('.takeback')" not in app_js
    assert "handOver(id)" in app_js
    assert "takeBack(id)" in app_js
    assert "interrupt.disabled" in app_js
    assert "querySelector('.new')" in app_js
    assert "duplicateSession(id)" in app_js
    assert "if (state.activeSession === info.id && state.sessions.has(id))" in app_js
    assert "record.duplicating" in app_js
    assert "aria-pressed" in app_js
    assert "runCommand(id)" in app_js
    assert "querySelector('.enter')" not in app_js
    grant = re.search(r"async function grantCommit\(.*?\n\}", app_js, re.DOTALL)
    assert grant is not None
    assert "confirmDialog(" in grant.group(0)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".grant-commit .switch" not in css
    assert ".grant-commit:has(input:checked)" not in css
    keys_rule = re.search(r"\.session-keys\s*\{([^}]*)\}", css)
    assert keys_rule is not None
    assert "display: grid" in keys_rule.group(1)
    assert "repeat(4" in keys_rule.group(1)
    assert "1.55rem" in keys_rule.group(1)
    assert "gap: 3px" in keys_rule.group(1)
    assert "width: calc(4 * 6.2rem)" in keys_rule.group(1)
    assert "height: calc(2 * 1.55rem)" in keys_rule.group(1)
    assert "margin: 0 0 0 auto" in keys_rule.group(1)
    editor = re.search(r"\.editor-pane\s*\{([^}]*)\}", css)
    assert editor is not None
    assert "16px" not in editor.group(1)
    assert "grid-column:" not in keys_rule.group(1), "no key spans a cell of the keyboard"
    head_rule = [
        match.group(1)
        for match in re.finditer(r"\.session-head\s*\{([^}]*)\}", css)
        if "padding: 0" in match.group(1)
    ]
    assert head_rule, "session-head must have no padding so the pad can tile it"
    assert "overflow: visible" in head_rule[0]
    assert "border-bottom" not in head_rule[0]
    assert "var(--session-stack)" in head_rule[0]
    assert "--session-stack: 10px" in css
    assert "var(--session-stack)" in editor.group(1)
    key_rule = re.search(r"\.session-key\s*\{([^}]*)\}", css)
    assert key_rule is not None
    assert "var(--cyan" in key_rule.group(1)
    assert "var(--panel-raised)" in key_rule.group(1)
    assert "nowrap" in key_rule.group(1)
    assert "border-radius: 4px" in key_rule.group(1)
    close_label = re.search(r"\.session-key\.close:not\(:disabled\)\s*\{([^}]*)\}", css)
    kill_label = re.search(r"\.session-key\.kill:not\(:disabled\)\s*\{([^}]*)\}", css)
    new_label = re.search(r"\.session-key\.new:not\(:disabled\)\s*\{([^}]*)\}", css)
    assert close_label is not None
    assert "var(--amber)" in close_label.group(1)
    assert kill_label is not None
    assert "var(--red)" in kill_label.group(1)
    assert new_label is not None
    assert "oklch(1 0 0)" in new_label.group(1)
    assert ".session-key.grant-commit[aria-pressed=\"true\"]" in css
    assert ".session-key.grant-access[aria-pressed=\"true\"]" in css
    latch = re.search(
        r"\.session-key\.grant-commit\[aria-pressed=\"true\"\],\s*"
        r"\.session-key\.grant-access\[aria-pressed=\"true\"\]\s*\{([^}]*)\}",
        css,
    )
    assert latch is not None
    assert "var(--amber" in latch.group(1)
    assert "translateY" in re.search(
        r"button:active:not\(:disabled\)\s*\{([^}]*)\}", css
    ).group(1)
    assert re.search(r"\.run\s*\{", css) is None


def test_a_running_test_shows_a_rose_testing_badge(app_js):
    """Pink `testing` badge on the session; the tab lamp is what blinks."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    testing = re.search(r"\.badge\.testing\s*\{([^}]*)\}", css)
    assert testing is not None
    assert "var(--red)" in testing.group(1)
    assert "animation:" not in testing.group(1)
    assert "sessionIsTesting" in app_js
    assert "label = testing ? 'testing'" in app_js or 'label = testing ? "testing"' in app_js


def test_an_empty_feed_during_a_test_run_leaves_it_to_the_run_card(app_js):
    """⌘+Enter is a lie while a test is running; the log is what to watch.

    History already has a `run_test` entry while the class is in flight. That
    must not become a 'Transaction run_test' marker and hide this copy.
    """
    restore = re.search(r"function cellsFromHistory\(.*?\n\}", app_js, re.DOTALL)
    assert restore is not None
    history = restore.group(0)
    assert "} else {" not in history
    assert "entry.kind === 'commit'" in history
    render = re.search(r"function renderFeed\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    assert "sessionIsTesting(record)" in body
    assert "execCount === 0" in body
    assert "Tests are running — open Logs to watch them live." not in body, (
        "the test-run card says it now"
    )
    assert "No commands yet — press ${RUN_KEY} to run" in body


def test_the_run_key_is_named_as_this_keyboard_has_it(app_js):
    """Ctrl+Enter always worked; off a Mac the page only ever named ⌘, a key
    that keyboard does not have."""
    assert (
        "const RUN_KEY = /^(Mac|iP)/.test(navigator.platform) ? '⌘+Enter' : 'Ctrl+Enter';"
        in app_js
    )


def test_new_key_spins_while_a_session_is_opening(app_js):
    """Registry load takes seconds; New must show it is working, not just go inert."""
    assert "classList.toggle('busy', !!record.duplicating)" in app_js
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"@keyframes\s+spin\s*\{", css)
    mark = re.search(r"\.session-key\.new\.busy::after\s*\{([^}]*)\}", css)
    assert mark is not None
    assert "animation:" in mark.group(1)
    assert "↻" in mark.group(1)
    assert "color: oklch(1 0 0)" in mark.group(1), "the glyph turns white"


def test_start_button_spins_while_a_session_is_opening(app_js):
    """Same spinning arrow as New; the card still says the registry is loading."""
    assert "Loading Odoo registry" in app_js
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    assert "busy" in render.group(0)
    assert "aria-busy" in render.group(0)
    css = (WEB / "style.css").read_text(encoding="utf-8")
    mark = re.search(r"\.card \.row button\.busy::after\s*\{([^}]*)\}", css)
    assert mark is not None
    assert "animation:" in mark.group(1)
    assert "↻" in mark.group(1)
    assert "color: oklch(1 0 0)" in mark.group(1), "the glyph turns white"


def test_connect_card_streams_stderr_while_the_registry_loads(app_js, markup):
    """POST waits for hello; the card must show Odoo's log in the meantime."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    template = html.split('id="container-card"', 1)[1].split("</template>", 1)[0]
    assert 'class="startup-log"' in template
    assert template.find('class="picker"') < template.find("startup-log")
    assert "startup-log" in markup.classes

    css = (WEB / "style.css").read_text(encoding="utf-8")
    well = re.search(r"\.startup-log\s*\{([^}]*)\}", css)
    assert well is not None
    assert "min-height" in well.group(1)
    assert "max-height" in well.group(1)
    assert "12" in well.group(1)
    assert "overflow: auto" in well.group(1)
    assert "var(--background)" in well.group(1)

    assert "startups:" in app_js
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    assert "startup-log" in render.group(0)
    assert "startups.get" in render.group(0)

    start = re.search(r"async function startSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    assert "startups.set" in start.group(0)
    assert "stopStartup" in start.group(0)
    assert "logLines" in start.group(0)

    assert "connectStartupSocket" in app_js
    assert "/logs?tail=" in app_js
    assert "mergeLogLines" in app_js

    registry = re.search(r"function connectRegistrySocket\(.*?\n\}", app_js, re.DOTALL)
    assert registry is not None
    body = registry.group(0)
    assert "session_starting" in body
    _, _, rest = body.partition("session_starting")
    starting_block = rest.split("session_opened", 1)[0]
    assert "attachSession" not in starting_block
    opened_block = rest.split("session_opened", 1)[1].split("session_closed", 1)[0]
    assert "attachSession" in opened_block
    assert "startupOwns" in opened_block


def test_a_failed_start_keeps_the_startup_log_on_the_card(app_js):
    """The well is why the start failed; clearing it with the spinner would hide that."""
    start = re.search(r"async function startSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    catch = start.group(0).split("catch", 1)[1]
    assert "failed" in catch
    assert "stopStartup" not in catch
    assert "startups.delete" not in catch


def test_the_startup_card_survives_a_refresh_mid_start(app_js):
    """loadContainers renders once with probe: null; the well must not take the list down."""
    fill = re.search(r"function fillPicker\(.*?\n\}", app_js, re.DOTALL)
    assert fill is not None
    assert "container.probe.databases" not in fill.group(0), (
        "a Refresh blanks the probe before the re-probe lands"
    )
    assert "container.probe?." in fill.group(0)
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    branch = render.group(0).split("state.startups.get(container.name)", 1)[1]
    # Filled only where the probe found an Odoo, whether or not a start is on.
    guarded = re.search(r"if \(targeted\) \{\s*\n\s*fillPicker", render.group(0))
    assert guarded is not None, "the picker needs a probe; the log well does not"
    assert "well.hidden = false" in branch, "the well still shows while the probe is away"


def test_the_startup_well_does_not_undo_a_scroll_back(app_js):
    """A render replaces the well's lines, so the scroll intent lives on the record."""
    start = re.search(r"async function startSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    assert "pinned: true" in start.group(0)
    build = re.search(r"function buildContainerCard\(.*?\n\}", app_js, re.DOTALL)
    assert build is not None
    assert "'scroll'" in build.group(0), "nothing else can notice the reader scrolled"
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    # scrollTop on a card built this render and not in the document yet is a
    # silent no-op, so the restore has to come after the list is filled.
    assert body.index("list.replaceChildren(...wanted)") < body.index("restoreStartupScroll")
    restore = re.search(r"function restoreStartupScroll\(.*?\n\}", app_js, re.DOTALL)
    assert restore is not None
    assert "startup.pinned" in restore.group(0), "an unpinned well must keep its offset"
    assert "startup.scrollTop" in restore.group(0)
    assert re.search(r"well\.scrollTop\s*=", body) is None, "the restore owns the offset"


def test_startup_log_follows_live_stderr_instead_of_dumping_the_tail(app_js):
    """The HTTP tail and live WS both feed one paced queue, not a single replaceChildren dump."""
    connect = re.search(r"function connectStartupSocket\(.*?\n\}", app_js, re.DOTALL)
    assert connect is not None
    text = connect.group(0)
    assert "enqueueStartupLine" in text
    live, _, rest = text.partition("api.get")
    assert "hydrated" in live
    assert "enqueueStartupLine" in rest, "GET /logs must seed the well through the paced queue"
    assert "paintStartupLog" not in text
    assert "function enqueueStartupLine" in app_js
    assert "requestAnimationFrame" in app_js
    drain = re.search(r"function drainStartupLog\(.*?\n\}", app_js, re.DOTALL)
    assert drain is not None
    assert "appendStartupLine" in drain.group(0)
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert "startup.view" in render.group(0)
    start = re.search(r"async function startSession\(.*?\n\}", app_js, re.DOTALL)
    assert "view: []" in start.group(0)
    assert "pending: []" in start.group(0)
    merge = re.search(r"function mergeLogLines\(.*?\n\}", app_js, re.DOTALL)
    assert merge is not None
    assert "slice" in merge.group(0)


def test_a_watcher_stops_on_session_failed(app_js):
    """Only the caller of POST sees the exception; a watcher needs the event."""
    handler = re.search(
        r"function connectRegistrySocket\(.*?\n\}\n", app_js, re.DOTALL
    )
    assert handler is not None
    assert "session_failed" in handler.group(0)
    body = re.search(r"function failStartupById\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "failed = true" in body.group(0)
    assert "socket" in body.group(0), "a dead session's stream must be let go"
    assert "renderTargets()" in body.group(0)


def test_the_startup_claims_only_its_own_session(app_js):
    """An agent opening the same container and database must not be adopted."""
    start = re.search(r"async function startSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    assert "client_token" in start.group(0), "the POST has to carry the token"
    assert "token" in start.group(0)
    watch = re.search(r"function watchStartupFromEvent\(.*?\n\}", app_js, re.DOTALL)
    assert watch is not None
    assert "client_token" in watch.group(0)
    assert "info.database" not in watch.group(0), (
        "(container, database) is not an identity"
    )
    adopt = re.search(r"async function adoptStartingSession\(.*?\n\}", app_js, re.DOTALL)
    assert adopt is not None
    assert "client_token" in adopt.group(0)


def test_startup_log_adopts_a_starting_session_from_the_listing(app_js):
    """session_starting can be missed; GET /api/sessions already lists a session in starting."""
    body = re.search(r"async function adoptStartingSession\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "api.get('/api/sessions')" in body.group(0)
    assert "state === 'starting'" in body.group(0)
    start = re.search(r"async function startSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    assert "adoptStartingSession" in start.group(0)


# --- a session may run somewhere other than a container -----------------


def test_the_target_label_is_built_in_one_place(app_js):
    """`container / database` reads wrong for an odoo.sh build: a build id is
    opaque and its database is the instance's own 60-character name. One helper
    decides, so the tab and the panel header cannot drift apart."""
    assert "function targetLabel(" in app_js
    assert "${record.info.container} / ${record.info.database}" not in app_js


def test_a_remote_target_is_labelled_by_build_and_stage(app_js):
    label = re.search(r"function targetLabel\(([^)]*)\)\s*\{(.*?)\n\}", app_js, re.DOTALL)
    assert label is not None
    body = label.group(2)
    assert "isRemote(" in body, "any kind of remote target, not only odoo.sh"
    assert "stage" in body


def test_committing_to_a_remote_instance_names_the_instance(app_js):
    """"Commit changes to ventor-dev-…-36887345?" says nothing about which
    machine is about to be written to, and that is the part worth confirming."""
    confirms = re.findall(r"confirmDialog\(\s*`?[^)]*?Commit[^)]*?\)", app_js, re.DOTALL)
    assert confirms, "the commit confirmation moved; check this test"
    assert any("targetForConfirm" in text for text in confirms)
    # A short tab label is not what a confirmation needs: it spells out the
    # stage, the build and the host, because that is the part being agreed to.
    naming = re.search(r"function targetForConfirm\(([^)]*)\)\s*\{(.*?)\n\}", app_js, re.DOTALL)
    assert naming is not None
    for field in ("stage", "container", "host"):
        assert field in naming.group(2), field


def test_a_second_session_on_a_remote_target_reopens_the_same_kind(app_js):
    """New rebuilt a session from container + database + a docker probe. On an
    odoo.sh record those fields describe a place that request cannot reach."""
    duplicate = re.search(
        r"record\.duplicating = true;(.*?)\n  \} catch", app_js, re.DOTALL
    )
    assert duplicate is not None, "the duplicate path moved; check this test"
    body = duplicate.group(1)
    assert "record.info.target_id" in body, "a remote session names the card it came from"
    # The card says where the instance is; the session only names the card.
    assert "target_id" in body
    assert "host" not in body
    assert "/api/probe" in body, "a container is still probed and rebuilt from its fields"


def test_connect_offers_a_choice_of_where_to_open(markup):
    """Local containers are discovered; odoo.sh builds are entered. Two lists,
    not one form with a kind field — the halves differ in kind, not in
    parameters, and the screen should say so."""
    assert "data-connect-mode" in markup.data_attributes
    assert "odoosh" in markup.ids or "odoosh-builds" in markup.ids
    assert "odoosh-card" in markup.ids


def test_the_odoosh_mode_asks_for_a_build_and_a_host(markup):
    for cls in ("odoosh-build", "odoosh-host"):
        assert cls in markup.classes, cls


def test_the_build_form_asks_for_a_name_first_and_does_not_insist(markup):
    form = re.search(r'<div class="odoosh-form">(.*?)</div>', _page(), re.DOTALL)
    assert form is not None
    inputs = re.findall(r'<input class="(odoosh-[a-z]+)', form.group(1))
    assert inputs == ["odoosh-name", "odoosh-build", "odoosh-host"]
    name = re.search(r'<input class="odoosh-name"[^>]*>', form.group(1)).group(0)
    assert 'maxlength="60"' in name, "the daemon's own limit"
    assert "optional" in name


def test_the_stage_is_as_wide_as_the_name_and_the_build_id_together():
    """Name and build id are one column's worth, the hostname the other's, and the
    stage under them is as wide as the first: the form reads as two blocks, and the
    hostname — the long one — has a little more than half."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    fields = re.search(r"\n\.odoosh-fields\s*\{([^}]*)\}", css)
    assert fields is not None
    assert "display: grid" in fields.group(1)
    tracks = re.search(r"grid-template-columns:([^;]*);", fields.group(1))
    assert tracks is not None
    name, build, host = (float(value) for value in re.findall(r"([\d.]+)fr", tracks.group(1)))
    assert name > build, "the name has room to be read; the build id is short"
    assert name + build < host < 2 * (name + build), "the hostname gets a little more than half"
    inputs = re.search(
        r"\n\.odoosh-name,\s*\.odoosh-build,\s*\.odoosh-host\s*\{([^}]*)\}", css
    )
    assert inputs is not None and "min-width: 0" in inputs.group(1), (
        "an input's own width would win otherwise"
    )
    stage = re.search(r"\n\.odoosh-stage\s*\{([^}]*)\}", css)
    assert stage is not None
    assert "grid-column: 1 / 3" in stage.group(1), "under the name and the build id, no wider"
    assert "max-width" not in stage.group(1)
    narrow = re.search(
        r"@media \(max-width: \d+px\)\s*\{\s*\.odoosh-fields\s*\{[^}]*grid-template-columns:\s*1fr;[^}]*\}"
        r"\s*\.odoosh-stage\s*\{[^}]*grid-column:\s*1;",
        css,
    )
    assert narrow is not None, "one to a row where there is no room for two blocks"
    assert narrow.start() > stage.start(), (
        "after the stage's own rule: a span of two columns in a one-column grid makes a second one"
    )
    form = re.search(r'<div class="odoosh-fields">(.*?)</div>', _page(), re.DOTALL).group(1)
    assert form.index('class="odoosh-host') < form.index('<select class="odoosh-stage"'), (
        "the stage is the fourth child of the grid, on the row under the three"
    )


def test_a_build_card_is_edited_like_a_server_card(app_js):
    template = re.search(r'<template id="odoosh-card">(.*?)</template>', _page(), re.DOTALL)
    assert template is not None
    assert 'class="edit"' in template.group(1)
    edit = re.search(r"function editBuild\(.*?\n\}", app_js, re.DOTALL)
    assert edit is not None
    body = edit.group(0)
    for field in ("build", "host"):
        assert f"entry.{field}" in body, field
    assert "state.buildEditing = entry.id" in body
    assert "setComposerCollapsed('odoosh', false, false)" in body
    assert "composerEditing('odoosh'" in body
    # The card's name is the build when none was given; the form shows none.
    assert "entry.name === entry.build ? ''" in body
    save = re.search(r"async function saveBuildForm\(.*?\n\}", app_js, re.DOTALL)
    assert save is not None
    assert "api.put(" in save.group(0) and "api.post(" in save.group(0)
    assert "withAdminRetry(" in save.group(0) and "adminHeaders()" in save.group(0)
    reset = re.search(r"function resetBuildForm\(.*?\n\}", app_js, re.DOTALL)
    assert reset is not None
    assert "setComposerCollapsed('odoosh', composerWasCollapsed('odoosh'), false)" in reset.group(0)
    assert "composerEditing('odoosh', null)" in reset.group(0)


def test_the_build_form_has_save_and_cancel_and_nothing_else(app_js):
    """Probe is something a card has, not something a form has: a card being
    written or changed offers Save and Cancel, on this form as on the server form."""
    form = re.search(
        r'<div class="odoosh-form">\s*<div class="odoosh-fields">(.*?)</div>.*?'
        r'<div class="odoosh-actions">(.*?)</div>',
        _page(), re.DOTALL,
    )
    assert form is not None, "the keys are a row of their own, under the fields"
    assert "<button" not in form.group(1)
    buttons = re.findall(r'<button[^>]*class="([^"]+)"[^>]*>([^<]*)</button>', form.group(2))
    assert buttons == [("odoosh-save primary", "Save"), ("odoosh-cancel", "Cancel")]
    assert "hidden" not in form.group(2), "both are there to write a new card too"
    assert "probe-result" not in _page()
    css = (WEB / "style.css").read_text(encoding="utf-8")
    actions = re.search(r"\n\.ssh-actions,\s*\.odoosh-actions\s*\{([^}]*)\}", css)
    assert actions is not None, "laid out as the server form's keys are"
    assert "justify-content: flex-end" in actions.group(1)
    edit = re.search(r"function editBuild\(.*?\n\}", app_js, re.DOTALL).group(0)
    reset = re.search(r"function resetBuildForm\(.*?\n\}", app_js, re.DOTALL).group(0)
    # One word, new card or changed: the key's label is never rewritten.
    assert "textContent" not in "".join(
        line for line in (edit + reset).splitlines() if "-save" in line
    )
    assert "Save changes" not in _page() and "Save changes" not in app_js
    for gone in ("probeBuildForm", "showBuildProbe", "buildProbeSerial", "odoosh-add", "odoosh-probe"):
        assert gone not in app_js, gone
    cancel = re.search(r"function cancelBuildForm\(.*?\n\}", app_js, re.DOTALL)
    assert cancel is not None
    assert "setComposerCollapsed('odoosh', true)" in cancel.group(0), "a new card's Cancel folds the form"
    assert ".odoosh-cancel').addEventListener('click', cancelBuildForm)" in app_js


def test_each_kind_of_card_edits_in_its_own_form(app_js):
    render = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert "kind.edit(entry)" in render.group(0)
    assert "editServer(entry)" not in render.group(0)
    assert "edit: (entry) => editBuild(entry)" in app_js
    assert "edit: (entry) => editServer(entry)" in app_js


def test_a_named_build_still_opens_its_build(app_js):
    """A card's name is free text now; the session is opened by its build."""
    assert "start: (entry) => startOdooshSession(entry.build)" in app_js
    assert "startOdooshSession(entry.name)" not in app_js


def test_a_remembered_build_is_a_card_like_a_container(app_js):
    """Typing a 40-character hostname twice is once too many, and it keeps the
    existing habit: click a card, press Start."""
    assert "function loadTargets(" in app_js
    assert "'/api/targets'" in app_js


def test_the_cards_live_on_the_daemon_not_in_the_page(app_js):
    """A desktop-app frame is a third-party origin in WKWebView and keeps no
    localStorage, so a list kept there was gone at every launch."""
    assert "localStorage.setItem('osBuilds'" not in app_js
    assert "JSON.parse(localStorage.getItem('osBuilds')" in app_js, "read, to move them across"


def test_writing_probing_and_deleting_a_card_go_through_the_admin_key(app_js):
    """Each is an instruction to this machine to open an ssh connection."""
    for name in ("saveBuildForm", "probeBuild", "forgetBuild"):
        function = re.search(rf"async function {name}\(.*?\n\}}", app_js, re.DOTALL)
        assert function is not None, name
        body = function.group(0)
        assert "withAdminRetry(" in body, name
        assert "adminHeaders()" in body, name


def test_the_old_cards_are_moved_when_the_list_is_opened_not_at_load(app_js):
    """A prompt for the admin key at page load, in front of someone who never
    opens the odoo.sh list, would be a feature charging for something unused."""
    mode = re.search(r"function setConnectMode\(.*?\n\}", app_js, re.DOTALL)
    assert mode is not None
    assert "migrateBuilds(" in mode.group(0)
    tail = app_js[app_js.index("connectRegistrySocket();\nrestoreScreen();"):]
    assert "migrateBuilds(" not in tail
    # What the daemon refuses is dropped; what it has not been given a key for waits.
    migrate = re.search(r"async function migrateBuilds\(.*?\n\}", app_js, re.DOTALL)
    assert migrate is not None
    assert "422" in migrate.group(0)
    assert "removeItem('osBuilds')" in migrate.group(0)


def test_starting_a_build_opens_a_build_not_a_container(app_js):
    starter = re.search(
        r"function startOdooshSession\(([^)]*)\)\s*\{(.*?)\n\}", app_js, re.DOTALL
    )
    assert starter is not None
    assert "`odoosh-${build}`" in starter.group(2), "a card is named by its id, not by host"
    generic = re.search(
        r"async function startRemoteSession\(([^)]*)\)\s*\{(.*?)\n\}", app_js, re.DOTALL
    )
    assert generic is not None
    body = generic.group(2)
    assert "target_id: targetId" in body
    assert "kind: 'odoosh'" not in body, "a build and a host are no longer an open body"
    assert "host" not in body


def test_production_is_red_but_tinted_like_every_other_badge(app_js):
    """It was the only badge on the page filled solid red, and it shouted over the
    card's own name. Red text on a faint red tint says the same thing quietly; the
    word and the weight are what set it apart from `staging`."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    badge = re.search(r"\.badge\.stage\.production\s*\{([^}]*)\}", css)
    assert badge is not None
    body = badge.group(1)
    assert re.search(r"background:\s*color-mix\(in oklab, var\(--red\) \d+%, var\(--panel\)\)", body)
    assert "background: var(--red)" not in body
    assert re.search(r"color:\s*color-mix\(in oklab, var\(--red\)", body), "oklab: a polar mix turns it pink"
    assert "color: var(--background)" not in body, "dark text on a solid fill is what was removed"
    assert "production" in app_js
    assert not re.search(r"background:\s*var\(--red\)\s*;", css), "no badge, or anything else, fills solid red"


def test_both_connect_lists_are_styled_as_lists_of_cards():
    """A card list that keeps its bullet is a list that was styled by accident."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    block = re.search(r"([^}]*)\{[^}]*list-style: none;[^}]*\}", css)
    assert block is not None
    rule = re.search(r"(#containers[^{]*)\{([^}]*)\}", css)
    assert rule is not None
    assert "#odoosh-builds" in rule.group(1)
    assert "#ssh-servers" in rule.group(1)
    assert "list-style: none" in rule.group(2)


def test_the_commit_keys_consult_the_kind_of_target(app_js):
    """A human owner may commit at will locally, so Grant commit is an agent
    latch there. On a remote target the flag gates the human too — leaving the
    old rule would offer Commit that 423s and a grant that cannot be pressed."""
    keys = re.search(r"const grant = panel\.querySelector.*?neu\.setAttribute", app_js, re.DOTALL)
    assert keys is not None, "the keyboard enablement moved; check this test"
    body = keys.group(0)
    assert "odoosh" in body or "remote" in body
    assert "allow_commit" in body
    assert "production" in body, "nothing grants a commit there; the latch must say so"


def test_the_grant_confirmation_says_who_is_about_to_write(app_js):
    """The latch grants two different things: an agent asks for it, and on a
    remote instance a human grants it to themselves. One wording cannot be
    right for both — "let this agent write" to your own session is a lie."""
    grant = re.search(r"const toAgent = (.*?)confirmDialog\(", app_js, re.DOTALL)
    assert grant is not None, "the grant confirmation moved; check this test"
    assert "owner" in grant.group(1)
    assert "Allow writing" in grant.group(1)


def test_refresh_sits_beside_the_title_not_across_the_header():
    """It acts on the list below it, so it belongs with the list's name — and
    a full-width button competing with the mode control read like a choice of
    equal weight, which it is not."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    heading = re.search(r'<h1 id="connect-title">.*?</h1>\s*<button id="refresh"', html, re.DOTALL)
    assert heading is not None, "refresh should follow the title directly"
    button = re.search(r'<button id="refresh"[^>]*>(.*?)</button>', html, re.DOTALL)
    assert button is not None
    assert "Refresh" in button.group(0), "the hint still has to say what it does"
    assert "↻" in button.group(1), "the same glyph the other spinners use"


def test_refresh_spins_while_it_is_refreshing(app_js):
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "spinning" in app_js
    # The glyph turns, not the button: the shared `spin` keyframes carry a
    # translate for absolutely-positioned pseudo-elements and would displace it.
    spin = re.search(r"#refresh\.spinning span\s*\{([^}]*)\}", css)
    assert spin is not None
    assert "animation: spin-icon" in spin.group(1)
    assert re.search(r"@keyframes spin-icon\s*\{", css)


def test_the_odoosh_mode_is_titled_in_sentence_case(app_js):
    assert "'Odoo.sh builds'" in app_js
    assert "'odoo.sh builds'" not in app_js


def test_a_refresh_keeps_the_cards_it_already_has(app_js):
    """Blanking the list to one placeholder line, then growing it back, is the jump."""
    load = re.search(r"async function loadContainers\(.*?\n\}", app_js, re.DOTALL)
    assert load is not None
    body = load.group(0)
    placeholder = re.search(
        r"if \(!state\.containers\.length\) \{[^}]*Looking for running containers", body
    )
    assert placeholder is not None, "the placeholder must be for an empty list only"
    # Dropping the probe results wipes every card's facts line and its note,
    # which is the text that jumps. Keep what the last probe said until the
    # new one answers.
    assert "probe: null" not in body
    assert "probe: known.get(container.name)?.probe ?? null" in body


def test_container_cards_survive_a_rerender(app_js):
    """Ten full rebuilds per refresh (two per probe) is what flickers."""
    assert "function buildContainerCard(" in app_js
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    assert "list.replaceChildren()" not in body, "must not empty the list on every render"
    assert "state.containerCards" in body
    # Listeners belong to the card, not to the render: rebinding them per
    # render stacks duplicates on a node that now outlives the render.
    assert "addEventListener" not in body
    # Re-inserting a node resets the scroll of the log well inside it, so the
    # list is only touched when membership or order actually changed.
    assert re.search(r"if \(!same\)", body)


def test_a_reprobe_dims_the_card_instead_of_rewriting_it(app_js):
    """A card that already has facts keeps them while they are being re-checked."""
    render = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    assert "classList.toggle('probing'" in body
    # A card with no facts yet still says so; one that has them keeps them.
    assert "if (!container.probe) {" in body
    css = (WEB / "style.css").read_text(encoding="utf-8")
    dim = re.search(r"\.card\.probing\s+\.card-facts\s*\{([^}]*)\}", css)
    assert dim is not None
    assert "opacity" in dim.group(1)


def _odoosh_template() -> str:
    page = (WEB / "index.html").read_text(encoding="utf-8")
    block = re.search(r'<template id="odoosh-card">.*?</template>', page, re.DOTALL)
    assert block is not None

    return block.group(0)


def test_opening_a_build_shows_what_a_container_start_shows(app_js):
    """SSH plus a registry load is the longest wait on this screen; it must show."""
    start = re.search(r"async function startRemoteSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    body = start.group(0)
    assert "newClientToken(" in body, "the stream is adopted by token, not by target"
    assert "adoptStartingSession(" in body
    assert "pinned: true" in body
    assert "stopStartup(" in body
    render = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert render is not None
    branch = render.group(0).split("state.startups.get(key)", 1)[1]
    assert "classList.toggle('busy'" in branch, "the button must say it is working"
    assert "aria-busy" in branch
    assert "well.hidden = false" in branch, "the build's own stderr is the progress"
    assert "restoreStartupScroll" in branch


def test_a_session_ending_updates_whichever_list_holds_its_target(app_js):
    """A build card's connected badge went stale: only the container list was redrawn."""
    assert "function renderTargets(" in app_js
    targets = re.search(r"function renderTargets\(.*?\n\}", app_js, re.DOTALL)
    assert targets is not None
    assert "renderContainers(" in targets.group(0)
    assert "renderBuilds(" in targets.group(0)
    assert "renderServers(" in targets.group(0)
    attach = re.search(r"function attachSession\(.*?\n\}", app_js, re.DOTALL)
    assert attach is not None
    assert "renderTargets(" in attach.group(0)
    fail = re.search(r"function failStartupById\(.*?\n\}", app_js, re.DOTALL)
    assert fail is not None
    assert "renderTargets(" in fail.group(0)


def test_the_build_card_names_its_buttons_for_what_they_do():
    template = _odoosh_template()
    start = re.search(r'<button class="start[^"]*"[^>]*>([^<]*)</button>', template)
    assert start is not None
    assert start.group(1) == "Open session", "the same words as the container card"
    forget = re.search(r'<button class="forget[^"]*"([^>]*)>(.*?)</button>', template, re.DOTALL)
    assert forget is not None
    attributes, label = forget.group(1), forget.group(2)
    assert "<svg" in label and not re.sub(r"<[^>]*>", "", label).strip(), (
        "a trash glyph, not a word, beside three real buttons"
    )
    assert 'aria-label="Forget' in attributes, "the mark needs a name for a screen reader"
    assert "Remove this build from the list" in attributes


def test_closing_from_a_card_closes_every_session_on_that_target(app_js):
    """The card is per target; a target may hold several sessions."""
    assert "function sessionsForTarget(" in app_js
    all_of_them = re.search(r"function sessionsForTarget\(.*?\n\}", app_js, re.DOTALL)
    assert all_of_them is not None
    assert "filter(" in all_of_them.group(0), "every match, not the first one"
    closer = re.search(r"async function closeSessionsForTarget\(.*?\n\}", app_js, re.DOTALL)
    assert closer is not None
    body = closer.group(0)
    assert "sessionsForTarget(" in body
    # One question for the batch, not one per session.
    assert "confirmDialog(" in body
    assert "confirmed: true" in body
    # Both lists route the card's key through it: the container card binds it
    # once where the card is built, the build card on each render.
    for where in ("buildContainerCard", "renderRemoteCards"):
        card = re.search(rf"function {where}\(.*?\n\}}", app_js, re.DOTALL)
        assert card is not None
        assert "closeSessionsForTarget(" in card.group(0), where
    close = re.search(r"async function closeSession\(.*?\n\}", app_js, re.DOTALL)
    assert close is not None
    assert "options.confirmed" in close.group(0), "the batch's answer must carry"


def test_a_card_says_how_many_sessions_it_holds(app_js):
    """`connected` for one, `connected · 2` for two; the databases in the tooltip.

    A database name in the badge pushed the card's keys onto two lines once it
    ran long, so the badge stays short and the names move to its title.
    """
    badge = re.search(r"function connectedLabel\(.*?\n\}", app_js, re.DOTALL)
    assert badge is not None
    assert "info.database" not in badge.group(0), "a database name has no fixed width"
    assert "`connected · ${records.length}`" in badge.group(0)
    assert "'connected'" in badge.group(0)
    title = re.search(r"function connectedTitle\(.*?\n\}", app_js, re.DOTALL)
    assert title is not None
    assert "info.database" in title.group(0), "the names are kept, on hover"
    key = re.search(r"function closeLabel\(.*?\n\}", app_js, re.DOTALL)
    assert key is not None
    assert "sessions`" in key.group(0)
    assert "'Close session'" in key.group(0)
    # Both lists label their card from the same two helpers.
    for render in ("renderContainers", "renderRemoteCards"):
        body = re.search(rf"function {render}\(.*?\n\}}", app_js, re.DOTALL)
        assert body is not None
        assert "connectedLabel(" in body.group(0), render
        assert "connectedTitle(" in body.group(0), render
        assert "closeLabel(" in body.group(0), render


def test_a_build_with_a_session_open_cannot_be_forgotten(app_js):
    """Forgetting the card drops the only record of the hostname on this machine."""
    body = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert body is not None
    text = body.group(0)
    forget = re.search(r"forget\.disabled = ([^;]+);", text)
    assert forget is not None
    assert "length" in forget.group(1), "disabled while any session is open"
    assert "Close" in text, "the title has to say what to do first"


def test_a_busy_key_blurs_its_label_under_the_spinner():
    """The label went invisible mid-start; the key looked empty, not working."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    for selector in (r"\.card \.row button\.busy", r"\.session-key\.new\.busy"):
        rule = re.search(selector + r"\s*\{([^}]*)\}", css)
        assert rule is not None, selector
        body = rule.group(1)
        # The glyphs' own ink moves into a blurred shadow: the word stays as a
        # shape, and a filter on the button would have blurred the spinner too.
        assert "text-shadow" in body, selector
        # Just enough to soften the glyphs: a wide radius smeared the label
        # over the key's own outline.
        radius = re.search(r"text-shadow: 0 0 ([\d.]+)px", body)
        assert radius is not None, selector
        assert float(radius.group(1)) <= 2, selector
        assert "color: transparent" in body, selector
        spinner = re.search(selector + r"::after\s*\{([^}]*)\}", css)
        assert spinner is not None, selector
        assert 'content: "↻"' in spinner.group(1), selector
    # `.primary` carries no border, so a busy Start had none either and the
    # key stopped looking like a key.
    start = re.search(r"\.card \.row button\.busy\s*\{([^}]*)\}", css)
    assert start is not None
    assert re.search(r"border-color:\s*(?!transparent)", start.group(1))


def test_neither_form_has_a_probe_key_and_the_server_form_cancels_a_new_card_too(app_js):
    """Probe asks the instance about a card that exists; a form writes one. Both
    forms end in Save and Cancel, and Cancel of a card not yet written folds the
    form back."""
    page = (WEB / "index.html").read_text(encoding="utf-8")
    ssh = re.search(r'<div class="ssh-actions">(.*?)</div>', page, re.DOTALL).group(1)
    buttons = re.findall(r'<button[^>]*class="([^"]+)"[^>]*>([^<]*)</button>', ssh)
    assert buttons == [("ssh-save primary", "Save"), ("ssh-cancel", "Cancel")]
    assert "hidden" not in ssh
    for gone in ("probeServerForm", "showServerProbe", "describeServerProbe", "ssh-probe"):
        assert gone not in app_js, gone
    cancel = re.search(r"function cancelServerForm\(.*?\n\}", app_js, re.DOTALL)
    assert cancel is not None
    assert "setComposerCollapsed('ssh', true)" in cancel.group(0)
    assert ".ssh-cancel').addEventListener('click', cancelServerForm)" in app_js


def test_the_mode_keys_read_as_names(markup):
    page = (WEB / "index.html").read_text(encoding="utf-8")
    modes = dict(re.findall(r'data-connect-mode="(\w+)"[^>]*>\s*<span>([^<]+)</span>', page))
    assert modes == {"local": "Local", "odoosh": "Odoo.sh", "ssh": "Server (SSH)"}, modes


def test_the_three_places_are_a_radio_group_and_not_three_buttons():
    """One of three, chosen by a dot: it is what a radio is, so it is one — the
    keyboard (arrows within the group, Tab out of it) and a screen reader get that
    for nothing, which buttons restyled to look like it would not."""
    page = (WEB / "index.html").read_text(encoding="utf-8")
    group = re.search(r'<div id="connect-modes"[^>]*>(.*?)</div>', page, re.DOTALL)
    assert group is not None
    assert 'role="radiogroup"' in re.search(r'<div id="connect-modes"[^>]*>', page).group(0)
    radios = re.findall(r"<input[^>]*>", group.group(1))
    assert len(radios) == 3
    for radio in radios:
        assert 'type="radio"' in radio and 'name="connect-mode"' in radio
        assert "data-connect-mode=" in radio
    assert [("checked" in radio) for radio in radios] == [True, False, False], (
        "Local until the page says otherwise"
    )
    assert "<button" not in group.group(1)
    assert "segmented" not in page


def test_a_radio_is_a_square_and_the_chosen_one_is_filled_cyan():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "segmented" not in css
    square = re.search(r"#connect-modes input\s*\{([^}]*)\}", css)
    assert square is not None
    for declaration in ("appearance: none", "border-radius: 3px"):
        assert declaration in square.group(1), declaration
    # The page gives every input a 220px minimum and padding of its own; left
    # alone they turn a 13px square into a bar across the header.
    assert "min-width: 0" in square.group(1)
    assert "padding: 0" in square.group(1)
    chosen = re.search(r"#connect-modes input:checked\s*\{([^}]*)\}", css)
    assert chosen is not None
    assert "background: var(--cyan)" in chosen.group(1), "filled, as the commit tick is"
    assert "var(--cyan)" in chosen.group(1), "the brand colour, not green"
    assert "green" not in chosen.group(1)
    assert re.search(r"#connect-modes input:focus-visible\s*\{[^}]*var\(--cyan\)", css), (
        "a control that can be reached with the keyboard shows where it is"
    )


def test_choosing_a_place_follows_the_radios_and_marks_the_one_that_is_set(app_js):
    choose = re.search(r"function setConnectMode\(.*?\n\}", app_js, re.DOTALL)
    assert choose is not None
    assert ".checked = " in choose.group(0)
    assert "classList.toggle('active'" not in choose.group(0)
    assert re.search(
        r"#connect-modes \[data-connect-mode\]'\)\.forEach\(\(radio\) => \{\s*radio\.addEventListener\('change'",
        app_js,
    ), "a radio is chosen by `change`, which the keyboard raises too"


def test_every_spinner_turns_white():
    """Amber is this UI's "busy" colour on labels and latches. On the turning
    glyph it read as another state; white reads as motion and nothing else."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    spinners = re.findall(r"\{([^}]*content: \"↻\";[^}]*)\}", css)
    assert len(spinners) == 3, f"expected the three ::after spinners, got {len(spinners)}"
    for rule in spinners:
        assert "color: oklch(1 0 0)" in rule, rule
        assert "var(--amber)" not in rule, rule
    # The refresh glyph is the element itself, not a pseudo-element.
    refresh = re.search(r"#refresh\.spinning\s*\{([^}]*)\}", css)
    assert refresh is not None
    assert "color: oklch(1 0 0)" in refresh.group(1)
    assert "var(--amber)" not in refresh.group(1)


def test_closing_a_session_the_daemon_no_longer_has_removes_the_tab(app_js):
    """A daemon restart takes every session with it. The tabs stayed, Close
    answered 404 and alerted, Kill answered 404 and alerted — a card that
    could not be dismissed by any button on it."""
    closer = re.search(r"async function closeSession\(.*?\n\}", app_js, re.DOTALL)
    assert closer is not None
    body = closer.group(0)
    assert "session_gone" in body, "the one refusal that means the goal is reached"
    # And it must take the same path as a successful close, not the alert.
    assert "forgetSession(" in body
    forget = re.search(r"function forgetSession\(.*?\n\}", app_js, re.DOTALL)
    assert forget is not None
    assert "state.sessions.delete(" in forget.group(0)
    assert "forgetKey(" in forget.group(0)


def test_a_daemon_that_lost_its_sessions_does_not_leave_ghost_tabs(app_js):
    """Reattach is what runs after a restart; it must prune as well as adopt."""
    reattach = re.search(r"async function reattachSessions\(.*?\n\}", app_js, re.DOTALL)
    assert reattach is not None
    body = reattach.group(0)
    assert "forgetSession(" in body, "sessions the daemon does not list are gone"


# --- the write key is shown once, so the dialog that shows it has no "no" ---


def test_the_write_key_dialog_offers_one_button(app_js):
    """The handover is already done by the time the key is shown: ownership
    moved on the POST above it. Cancel there did not undo anything — it threw
    away the only copy of a key that is never shown again, leaving a session
    handed to an agent it can no longer be given to."""
    handover = re.search(
        r"const payload = JSON\.stringify.*?\n\}\n", app_js, re.DOTALL
    )
    assert handover is not None
    body = handover.group(0)
    assert "copyDialog(" in body, "one button, and it copies"
    assert "promptDialog(" not in body, "the key is output, not something to type"
    assert "accepted" not in body, "there is no answer to branch on any more"
    assert "OK copies" not in body, "the old label described two buttons"


def test_copy_dialog_copies_however_it_is_dismissed(app_js):
    """Esc closes a <dialog> on the platform's own terms, and no button can
    take that away. Since there is no "no", Esc copies too — otherwise the
    trap is exactly where it was, just without a button on it."""
    copy_dialog = re.search(
        r"function copyDialog\(.*?\n\}\n", app_js, re.DOTALL
    )
    assert copy_dialog is not None
    body = copy_dialog.group(0)
    assert "copyText(" in body
    assert "withCancel: false" in body
    assert "readonly: true" in body


def test_a_readonly_dialog_field_cannot_be_typed_into_and_is_preselected(app_js):
    """It is output. Selecting it is the fallback for a blocked clipboard."""
    body = re.search(r"function ask\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "readOnly" in body
    assert "readonly = false" in body, "an input dialog stays writable"
    # select() parks the caret at the end and scrolls the front of a long
    # value out of view — and the front is the part that identifies it.
    assert "input.scrollLeft = 0" in body


def test_the_readonly_dialog_field_is_styled():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".confirm-input[readonly]" in css


def test_a_handover_does_not_ask_who_it_is_for(app_js):
    """The answer was the default every time. The label still reaches the
    badge and the journal, so it stays — as a constant, not a question."""
    body = re.search(r"async function handOver\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "promptDialog(" not in body, "one dialog, and it is the one with the key"
    assert "'claude'" not in body
    assert "AGENT_OWNER_LABEL" in body
    assert "const AGENT_OWNER_LABEL = 'agent';" in app_js


def test_a_handover_still_warns_about_work_the_agent_could_commit(app_js):
    """Ownership moves on the request below this. It is the last place to say
    no, so dropping the prompt must not drop the warning with it."""
    body = re.search(r"async function handOver\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "pending_commands" in body
    assert "uncommitted" in body
    assert "confirmDialog(" in body, "a choice, not a field to type in"
    # Only when there is something to lose: an empty session asks nothing.
    assert "if (pending" in body


# --- handing a target to an agent without retyping it ----------------------


def test_the_picker_offers_the_target_as_one_copy(markup, app_js):
    """Naming a container and a database to an agent by hand is transcription,
    and a database name like integra_db_19_presta is where it goes wrong."""
    assert "copy-meta" in markup.classes
    body = re.search(
        r"card\.querySelector\('\.copy-meta'\).*?\n  \}\);", app_js, re.DOTALL
    )
    assert body is not None
    assert "copyTarget(name" in body.group(0)


def test_the_copied_target_carries_what_an_agent_acts_on(app_js):
    body = re.search(r"function copyTarget\(.*?\n\}\n", app_js, re.DOTALL)
    assert body is not None
    text = body.group(0)
    assert "copyJson(" in text
    assert "JSON.stringify" in re.search(r"function copyJson\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    for key in ("container", "database", "odoo_version"):
        assert key in text, key
    # The same read startSession does, or the copy would name a database the
    # Start button would not have used.
    assert "select.hidden ? manual.value.trim() : select.value" in text


def test_the_copy_flashes_so_a_silent_clipboard_is_visible(app_js):
    """Copying leaves no trace on screen; without this the button looks dead."""
    body = re.search(r"function copyJson\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "copied" in body
    assert "setTimeout" in body


def test_the_copy_sits_at_the_far_edge_of_the_picker():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    block = re.search(r"\.copy-meta \{.*?\n\}", css, re.DOTALL)
    assert block is not None
    assert "margin-left: auto" in block.group(0)


def test_a_remote_card_offers_the_same_copy(app_js):
    render = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert ".copy-meta" in render
    assert "copyJson(copy" in render
    for key in ("target", "kind", "database", "odoo_version", "stage"):
        assert key in render, key
    # An Access line names a key file on this machine: it stays off the clipboard.
    assert "access" not in render
    assert "card.querySelector('.card-facts').append(copy)" in render
    css = (WEB / "style.css").read_text(encoding="utf-8")
    corner = re.search(r"\n\.card-facts \.copy-meta \{([^}]*)\}", css).group(1)
    assert "right: 0" in corner and "bottom: 0" in corner


@pytest.mark.parametrize(("save", "mode"), [("saveBuildForm", "odoosh"), ("saveServerForm", "ssh")])
def test_saving_a_new_card_folds_the_form(app_js, save, mode):
    body = re.search(rf"async function {save}\(.*?\n\}}\n", app_js, re.DOTALL).group(0)
    assert re.search(rf"if \(!editing\) \{{\s*setComposerCollapsed\('{mode}', true\);", body)


# --- one click opens a session ---------------------------------------------


def test_a_container_card_has_one_button_that_opens_the_session(markup, app_js):
    """Open session used to expand the picker and become Start: one click to see
    the databases, copy a name, then another to start. The picker stays on the
    card and Open session is the only button."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    card = re.search(r'<template id="container-card">(.*?)</template>', html, re.DOTALL)
    assert card is not None
    row = re.search(
        r'<div class="row">(.*?)<div class="card-facts">', card.group(1), re.DOTALL
    ).group(1)
    assert 'class="open"' not in row
    start = re.search(r'<button class="start primary"[^>]*>(.*?)</button>', row, re.DOTALL)
    assert start is not None, "the one button in the action column"
    assert start.group(1) == "Open session"
    assert "hidden" not in re.search(r'<button class="start primary"[^>]*>', row).group(0)
    picker = re.search(r'<div class="picker"(.*?)</div>', card.group(1), re.DOTALL).group(1)
    assert "start" not in picker
    assert "databases" in picker
    assert "copy-meta" in picker


def test_a_card_only_stacks_when_it_really_has_to():
    """760px is the phone breakpoint, and a compact desktop column is not a
    phone: at 684px the row needs 241 of 626 available. What forced the stack
    was two `width: 100%`, not a shortage of room."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    phone = re.search(r"@media \(max-width: 520px\) \{(.*?)\n\}", css, re.DOTALL)
    assert phone is not None, "the forced stacking needs a breakpoint of its own"
    assert ".identity" in phone.group(1)
    assert ".picker select" in phone.group(1)
    wide = re.search(r"@media \(max-width: 760px\) \{(.*?)\n\}", css, re.DOTALL).group(1)
    rules = {
        selector.strip(): body
        for selector, body in re.findall(r"([^{}]*)\{([^{}]*)\}", wide)
    }
    assert "width: 100%" not in rules.get(".identity", ""), "this is what stacked it"
    # Wrapping itself stays: it costs nothing until something truly overflows,
    # and then a long container name should push the buttons down.
    assert "flex-wrap: wrap" in rules.get(".row", "")


def test_the_copy_is_a_glyph_rather_than_a_word(markup):
    """A word in that corner reads as a third action beside Start and probe.
    The target row is not where the card's verbs live."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    button = re.search(r'<button[^>]*class="copy-meta".*?</button>', html, re.DOTALL)
    assert button is not None
    text = button.group(0)
    assert "<svg" in text
    assert ">copy<" not in text, "no label to read"
    # No text, so the name has to come from somewhere.
    assert "aria-label" in text
    assert "title=" in text
    # Both states ship in the markup and CSS chooses; rewriting the button's
    # content would throw the icon away on the first copy.
    assert 'class="copy-idle"' in text
    assert 'class="copy-done"' in text


def test_the_copied_state_swaps_the_glyph_without_touching_the_markup(app_js):
    body = re.search(r"function copyJson\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "dataset.flash" in body
    assert "textContent" not in body, "that would delete the icon"


def test_the_copy_glyph_is_dimmed_until_it_is_wanted():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    idle = re.search(r"\.copy-meta \{.*?\n\}", css, re.DOTALL).group(0)
    assert "opacity" in idle
    assert "border: 0" in idle, "a framed icon is a button pretending to be a glyph"
    hover = re.search(r"\.copy-meta:hover[^{]*\{.*?\n\}", css, re.DOTALL).group(0)
    assert "opacity: 1" in hover
    # One glyph at a time, chosen by the flash the copy sets.
    assert ".copy-meta .copy-done" in css
    assert ".copy-meta[data-flash='copied'] .copy-idle" in css


def test_the_copied_colour_beats_the_hover_it_happens_under():
    """The click that copies leaves the pointer on the button, so the two
    rules always meet. A plain attribute selector loses to `:hover:not()` and
    the confirmation stays hover-coloured."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hover = css.index(".copy-meta:hover:not(:disabled)")
    copied = css.index(".copy-meta[data-flash='copied']:not(:disabled)")
    assert copied > hover, "equal specificity, so the later rule has to be this one"


# --- how big was that script, and how much came back ----------------------


def test_a_cell_head_carries_the_two_line_counts(app_js, markup):
    """Cells arrive folded when an agent is writing them, so the header is
    the only place the size of a script is visible without opening it."""
    assert "cell-lines" in markup.classes or "cell-lines" in app_js
    head = re.search(r"<header class=\"cell-head\">(.*?)</header>", app_js, re.DOTALL)
    assert head is not None
    body = head.group(0)
    assert "cell-lines" in body
    # Last in the header, after the verbs: it is a measurement, not an action.
    assert body.index("cell-lines") > body.index("cell-actions")


def test_the_counts_are_code_lines_over_output_lines(app_js):
    body = re.search(r"function cellLines\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    text = body.group(0)
    # The same three pieces `copy output` puts on the clipboard, so the number
    # describes what that button would hand you.
    for part in ("stdout", "result", "traceback"):
        assert part in text, part
    assert "stdout_truncated" in text, "a clipped stdout must not read as the whole"


def test_an_empty_or_missing_text_counts_as_no_lines(app_js):
    body = re.search(r"function lineCount\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    text = body.group(0)
    assert "return 0" in text
    # A trailing newline is how most output ends; it is not another line.
    assert "replace(" in text


def test_the_counts_reach_the_right_corner_without_the_verbs():
    """An observer's header has no action row to push them there."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".cell-head:not(:has(.cell-actions)) .cell-lines" in css
    block = re.search(
        r"\.cell-head:not\(:has\(\.cell-actions\)\) \.cell-lines \{(.*?)\}", css, re.DOTALL
    )
    assert "margin-left: auto" in block.group(1)


def test_a_change_in_the_counts_redraws_the_feed(app_js):
    """The feed is redrawn only when its signature changes, so everything the
    counts read has to be in it — including the truncation flags."""
    body = re.search(r"function feedSignature\(.*?\n\}", app_js, re.DOTALL).group(0)
    for part in ("code", "stdout", "result", "stdout_truncated", "result_truncated"):
        assert part in body, part


def test_a_running_cell_does_not_claim_an_output_size(app_js):
    body = re.search(r"function cellLines\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "result" in body
    assert "–" in body or "—" in body, "no result yet is a dash, not a zero"


def test_the_owner_badge_never_prints_undefined(app_js):
    """It did, on a session an outside caller handed over as {"kind": "agent"}.
    The daemon names those now, but journals and sessions opened by an older
    one still exist, and a badge is the wrong place to learn that."""
    block = re.search(
        r"const owner = record\.info\.owner.*?ownerBadge\.textContent = .*",
        app_js,
        re.DOTALL,
    )
    assert block is not None
    assert "owner.label || owner.kind" in block.group(0)
    assert "${owner.label}" not in block.group(0), "the raw label is what printed it"


def test_the_feed_has_a_test_run_card_above_the_cells(markup):
    html = (WEB / "index.html").read_text(encoding="utf-8")
    feed = re.search(r'<section class="feed">(.*?)</section>', html, re.DOTALL)
    assert feed is not None
    body = feed.group(1)
    assert '<div class="test-run" hidden></div>' in body
    assert body.index('class="test-run"') < body.index('class="feed-cards"')


def test_test_progress_redraws_only_the_run_card(app_js):
    """One event per test; a module of hundreds must not rebuild the feed each time."""
    handler = re.search(
        r"socket\.addEventListener\('message'.*?\n  \}\);", app_js, re.DOTALL
    )
    assert handler is not None
    branch = handler.group(0).split("message.kind === 'test_progress'")[1].split("return;")[0]
    assert "current.info.test_progress = message.progress" in branch
    assert "renderTestRun(" in branch
    assert "renderSessions" not in branch
    assert "renderFeed" not in branch


def test_run_card_shows_spec_current_test_and_counts(app_js):
    render = re.search(r"function renderTestRun\(.*?\n\}", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    for field in ("spec", "current", "started", "failures", "errors", "skipped"):
        assert f"progress.{field}" in body
    assert "escapeHtml(progress.spec)" in body
    assert "escapeHtml(progress.current)" in body


def test_run_card_elapsed_ticks_without_a_redraw(app_js):
    tick = re.search(r"function tickSessionAges\(.*?\n\}", app_js, re.DOTALL)
    assert tick is not None
    assert "paintTestRunElapsed" in tick.group(0)


def test_run_card_is_drawn_with_the_session_panel(app_js):
    """A reload or tab switch must show the card from describe(), not wait for an event."""
    assert re.search(
        r"renderTestRun\(panel, record\);\n  renderFeed\(panel\.querySelector\('\.feed'\), id, record\);",
        app_js,
    )


def test_run_card_is_rose_and_failures_light_up():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    card = re.search(r"\.test-run\s*\{([^}]*)\}", css)
    assert card is not None
    assert "var(--red)" in card.group(1)
    assert re.search(r"\.test-run\[hidden\]\s*\{\s*display:\s*none;", css)
    bad = re.search(r"\.test-run-counts \.bad\s*\{([^}]*)\}", css)
    assert bad is not None
    assert "var(--red)" in bad.group(1)


# --- journal size and the copy glyph --------------------------------------


def test_journal_size_column_follows_outcome(app_js):
    columns = re.search(r"function journalColumns\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert columns.index(">outcome</span>") < columns.index(">size</span>")
    assert columns.index(">size</span>") < columns.index("journal-export-links")
    row = re.search(r"function journalRow\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "journalSize(entry.lines, entry.bytes)" in row
    assert row.index("journal-status") < row.index("journal-size")


def test_journal_size_names_what_each_number_counts(app_js):
    """`77,257 / 27,126 KB` could be 77 thousand or 77 and a quarter; the slash did
    not say which number was lines and which was size. Each number carries its
    unit, and the groups are the page's own plain digits."""
    body = re.search(r"function journalSize\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "/ 1024" in body
    assert "KB" in body
    assert "Math.max(1" in body, "a non-empty file is never 0 KB"
    assert "line" in body and "lines === 1" in body, "a unit, with its plural"
    assert "·" in body and "' / '" not in body and " / ${" not in body


def test_a_journal_past_a_megabyte_is_shown_in_megabytes_with_one_decimal(app_js):
    """`27126 KB` has to be divided in the head. From 1024 KB up the size is in MB,
    to one decimal and with a point, and below that it stays in whole KB."""
    body = re.search(r"function journalSize\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "kilobytes >= 1024" in body
    assert "(1024 * 1024)" in body and "toFixed(1)" in body and "MB" in body
    assert "KB" in body, "small ones stay in whole kilobytes"
    assert "Math.max(1" in body, "a non-empty file is never 0 KB"


def test_no_number_on_the_page_is_grouped_by_thousands(app_js):
    """A comma between digits reads as a decimal point in half the world, and in a
    tool for programmers a point is the decimal point. Whoever wants the groups
    can put them there."""
    assert "toLocaleString" not in app_js
    assert "Intl.NumberFormat" not in app_js


def test_journal_group_meta_sums_the_size(app_js):
    load = re.search(r"async function loadJournals\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "journalSize(" in load
    assert "entry.lines" in load and "entry.bytes" in load


def test_journal_grid_has_a_track_for_size():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    grid = re.search(
        r"\.journal-row,\s*\.journal-columns\s*\{[^}]*grid-template-columns:\s*([^;]+);", css
    ).group(1)
    assert len(grid.split()) == 9


def test_journal_copy_is_a_glyph_not_a_word(app_js):
    row = re.search(r"function journalRow\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "copyButton.textContent" not in row
    assert 'class="copy-idle"' in row
    assert 'class="copy-done"' in row
    assert "aria-label" in row
    body = re.search(r"async function copyJournal\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "dataset.flash" in body
    assert "textContent" not in body, "that would delete the icon"


def test_journal_copy_glyph_swaps_like_the_target_copy():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".journal-copy .copy-done" in css
    assert ".journal-copy[data-flash='copied'] .copy-idle" in css
    assert ".journal-copy[data-flash='failed']" in css


def test_an_owner_kind_from_disk_never_reaches_a_class_attribute_raw(app_js):
    """A journal written before the daemon closed the set of kinds could carry
    any string a caller sent, and `journal-owner ${owner.kind}` put it into
    markup unescaped. Only the kinds the stylesheet knows get through."""
    assert "const OWNER_KINDS = new Set(['human', 'agent'])" in app_js
    body = re.search(r"function journalOwner\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "OWNER_KINDS.has(last.kind) ? last.kind : 'unknown'" in body


# --- Odoo 13 and 14: let through, and said to be untested ---------------------


def test_an_untested_version_has_a_badge_on_both_kinds_of_card(markup):
    assert "untested" in markup.classes
    page = (WEB / "index.html").read_text(encoding="utf-8")
    for template in ("container-card", "odoosh-card"):
        block = re.search(rf'<template id="{template}">.*?</template>', page, re.DOTALL)
        assert block is not None, template
        facts = re.search(r'<div class="card-facts">(.*?)</div>', block.group(0), re.DOTALL)
        assert facts is not None, template
        assert '<p class="untested" hidden>' in facts.group(1), (
            f"{template}: a line under the facts, not a badge beside the name — a badge "
            "this wide left the others no room"
        )
        assert 'badge untested' not in block.group(0), template


def test_the_untested_badge_says_why_on_hover_and_is_not_an_error(app_js):
    container = re.search(r"function renderContainers\(.*?\n\}", app_js, re.DOTALL)
    builds = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    for render in (container, builds):
        assert render is not None
        body = render.group(0)
        assert ".untested" in body
        assert "probe?.untested" in body or "probe.untested" in body
        assert "warning" in body, "the title carries the whole sentence"
    # Not an error: the card opens, so the start button is not gated on it.
    assert "untested" not in re.search(
        r"start\.disabled = !targeted[^\n]*", app_js
    ).group(0)


def test_the_untested_line_is_amber_a_warning_not_an_error():
    """Red is what a failed probe says. In red, `Odoo 13 · not verified` read as
    a card that would not open, on a card that opens."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rule = re.search(r"\n\.card-facts \.untested \{([^}]*)\}", css)
    assert rule is not None
    assert "color: var(--amber)" in rule.group(1)
    assert "--red" not in rule.group(1)
    assert ".badge.untested" not in css, "a line under the facts, not a badge"


def test_the_untested_badge_names_the_version_that_is_not_verified(app_js):
    """"untested" read as "the probe was not run" on a card whose probe had just
    passed. The badge says what it is about — the Odoo version — and that it is
    not verified, on every kind of card."""
    label = re.search(r"function untestedLabel\(.*?\n\}\n", app_js, re.DOTALL)
    assert label is not None
    assert "`Odoo ${" in label.group(0) and "not verified" in label.group(0)
    for render in (
        re.search(r"function renderContainers\(.*?\n\}\n", app_js, re.DOTALL),
        re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL),
    ):
        assert re.search(r"untested\.textContent = untestedLabel\(", render.group(0))
    page = _page()
    assert ">untested<" not in page
    assert page.count('<p class="untested" hidden>not verified</p>') == 3


# --- servers reached by ssh ----------------------------------------------------


def _ssh_template() -> str:
    page = (WEB / "index.html").read_text(encoding="utf-8")
    block = re.search(r'<template id="ssh-card">.*?</template>', page, re.DOTALL)
    assert block is not None

    return block.group(0)


def test_connect_offers_a_third_place_and_it_is_a_form_and_a_list(markup):
    assert "ssh" in markup.ids and "ssh-servers" in markup.ids
    assert "ssh-card" in markup.ids
    for cls in (
        "ssh-name", "ssh-access", "ssh-launch", "ssh-stage",
        "ssh-save", "ssh-cancel", "ssh-breakdown", "field-error",
    ):
        assert cls in markup.classes, cls


def test_the_stage_of_a_server_defaults_to_production_and_each_choice_says_what_it_means():
    page = (WEB / "index.html").read_text(encoding="utf-8")
    select = re.search(r'<select class="ssh-stage".*?</select>', page, re.DOTALL)
    assert select is not None
    options = re.findall(r'<option value="(\w+)"( selected)?>([^<]*)</option>', select.group(0))
    assert [value for value, _, _ in options] == ["production", "staging"]
    assert options[0][1], "production is the default: nothing on a plain server says what it is"
    assert "name" in options[0][2], "production is written to by typing its name"
    assert all("commit" in text for _, _, text in options)


def test_the_server_card_has_what_the_build_card_has_and_an_edit_button():
    template = _ssh_template()
    for cls in ("name", "stage", "untested", "connected", "start", "close-connected", "reprobe", "forget"):
        assert f'class="{cls}' in template or f' {cls}"' in template or f' {cls} ' in template, cls
    assert 'class="edit"' in template
    start = re.search(r'<button class="start[^"]*"[^>]*>([^<]*)</button>', template)
    assert start is not None and start.group(1) == "Open session"


def test_the_recipe_is_decoded_as_it_is_typed_and_a_stale_answer_is_dropped(app_js):
    parse = re.search(r"async function parseServerForm\(.*?\n\}", app_js, re.DOTALL)
    assert parse is not None
    body = parse.group(0)
    assert "'/api/targets/parse'" in body
    assert "serverParseSerial" in body, "the last keystroke is the one being asked about"
    # Typing must never raise a dialog: a refusal is a line and a button.
    assert "withAdminRetry" not in body
    assert "renderBreakdownNeedsKey" in body
    schedule = re.search(r"function scheduleServerParse\(.*?\n\}", app_js, re.DOTALL)
    assert schedule is not None
    assert "setTimeout" in schedule.group(0) and "clearTimeout" in schedule.group(0)


def test_probing_saving_and_forgetting_a_server_go_through_the_admin_key(app_js):
    for name in ("saveServerForm", "forgetServer", "probeServer"):
        function = re.search(rf"async function {name}\(.*?\n\}}", app_js, re.DOTALL)
        assert function is not None, name
        assert "withAdminRetry(" in function.group(0), name
        assert "adminHeaders()" in function.group(0), name


def test_an_error_goes_under_the_field_it_is_about(app_js):
    save = re.search(r"async function saveServerForm\(.*?\n\}", app_js, re.DOTALL)
    assert save is not None
    assert "detail.field" in save.group(0)
    assert "invalid_recipe" in save.group(0)
    show = re.search(r"function showFieldErrors\(.*?\n\}", app_js, re.DOTALL)
    assert show is not None
    assert "data-field" in show.group(0) or "dataset.field" in show.group(0)
    # A field nobody has typed in is empty, not wrong.
    assert "typed" in show.group(0)


def test_pressing_enter_in_the_form_does_not_submit_the_page(app_js):
    assert "form.addEventListener('submit', (event) => event.preventDefault())" in app_js


def test_nothing_a_card_says_is_ever_set_as_markup(app_js):
    """A name, an access line and a launch come from a file that anything able
    to write it could fill: they are text, and only ever text."""
    start = app_js.index("// --- servers reached by ssh")
    end = app_js.index("// Builds used to be kept in this browser's localStorage.")
    servers = app_js[start:end]
    cards = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    for text in (servers, cards.group(0)):
        assert "innerHTML" not in text
        assert "insertAdjacentHTML" not in text
        assert "outerHTML" not in text


def test_editing_a_server_puts_the_card_back_in_the_form_and_saves_over_it(app_js):
    edit = re.search(r"function editServer\(.*?\n\}", app_js, re.DOTALL)
    assert edit is not None
    for field in ("name", "access", "launch", "stage"):
        assert f"entry.{field}" in edit.group(0), field
    assert "state.serverEditing = entry.id" in edit.group(0)
    save = re.search(r"async function saveServerForm\(.*?\n\}", app_js, re.DOTALL)
    assert "api.put(" in save.group(0) and "api.post(" in save.group(0)


def test_a_session_on_a_server_is_reopened_from_its_card(app_js):
    duplicate = re.search(r"record\.duplicating = true;(.*?)\n  \} catch", app_js, re.DOTALL)
    assert duplicate is not None
    body = duplicate.group(1)
    assert "state.servers" in body, "the card is what says where the server is"
    assert "item.id === record.info.target_id" in body, (
        "found by id: a card can be renamed under a live session"
    )


def test_the_connect_mode_remembers_ssh_too(app_js):
    assert "osConnectMode" in app_js
    assert "ssh: [" in app_js, "the mode has a title and a line of its own"


# --- a config with workers above 0 ------------------------------------------------


def test_the_launch_field_suggests_no_http_and_says_why():
    page = (WEB / "index.html").read_text(encoding="utf-8")
    field = re.search(r'<input class="ssh-launch[^>]*>', page, re.DOTALL)
    assert field is not None
    assert 'placeholder="' in field.group(0)
    assert "--no-http" in re.search(r'placeholder="([^"]*)"', field.group(0)).group(1)
    assert "Address already in use" in field.group(0), "the hover says what the flag is for"


def test_what_the_config_will_do_to_the_launch_stays_on_the_card(app_js):
    cards = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert cards is not None
    assert "probe.launch_warning" in cards.group(0)
    assert "'caution'" in cards.group(0), "amber: the probe worked, so it is not an error"
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rule = re.search(r"\.probe-note\.caution\s*\{([^}]*)\}", css)
    assert rule is not None and "--amber" in rule.group(1)


# --- a session belongs to its card by id, not by name -------------------------------


def test_a_session_and_its_card_meet_by_the_cards_id_not_by_a_name(app_js):
    """A card's name is free text: `acme` as a server and `acme` as a container
    are both possible, and one lit the other's "connected" badge and closed its
    sessions. A rename under a live session lost the link the same way."""
    key = re.search(r"function targetKey\(info\) \{(.*?)\n\}", app_js, re.DOTALL)
    assert key is not None
    assert "info.target_id" in key.group(1)
    assert "info.container" in key.group(1), "a container is still known by its name"
    sessions = re.search(r"function sessionsForTarget\(.*?\n\}", app_js, re.DOTALL)
    assert sessions is not None
    assert "targetKey(record.info) === key" in sessions.group(0)
    assert "info.container ===" not in sessions.group(0)


def test_a_remote_card_asks_for_its_sessions_and_its_startup_by_its_key(app_js):
    render = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert render is not None
    body = render.group(0)
    assert "const key = cardKey(entry.id)" in body
    assert "sessionsForTarget(key)" in body
    assert "closeSessionsForTarget(key)" in body
    assert "state.startups.get(key)" in body
    assert "entry.name)" not in body.replace("kind.start(entry)", ""), (
        "a name no longer stands for the card here"
    )


def test_a_remote_startup_is_kept_and_found_under_the_cards_key(app_js):
    start = re.search(r"async function startRemoteSession\(.*?\n\}", app_js, re.DOTALL)
    assert start is not None
    assert "const key = cardKey(targetId)" in start.group(0)
    assert "state.startups.set(key," in start.group(0)
    # The registry socket tells a page what it did not start itself, by what the
    # session says it is — the same key, or the page would look under a name.
    for name in ("watchStartupFromEvent", "startupOwns"):
        function = re.search(rf"function {name}\(info\) \{{.*?\n\}}", app_js, re.DOTALL)
        assert function is not None, name
        assert "state.startups.get(targetKey(info))" in function.group(0), name
    assert "connectStartupSocket(targetKey(info), info.id)" in app_js


# --- where a card is written and where cards are kept ---------------------------------


def _page() -> str:
    return (WEB / "index.html").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("mode", "composer", "saved", "list"),
    [
        ("odoosh", "odoosh-composer-title", "odoosh-saved-title", "odoosh-builds"),
        ("ssh", "ssh-composer-title", "ssh-saved-title", "ssh-servers"),
    ],
)
def test_the_form_and_the_saved_cards_are_two_regions_each_with_a_title(
    mode, composer, saved, list
):
    """One screen held a form and a list with only a margin between them, and a
    person could not tell where writing a card stopped and keeping them began."""
    page = _page()
    block = re.search(rf'<div id="{mode}" hidden>(.*?)\n      </div>\n', page, re.DOTALL)
    assert block is not None, mode
    body = block.group(1)
    write = re.search(
        rf'<section class="composer[^"]*"[^>]*aria-labelledby="{composer}"[^>]*>(.*?)</section>',
        body, re.DOTALL,
    )
    keep = re.search(
        rf'<section class="saved"[^>]*aria-labelledby="{saved}"[^>]*>(.*?)</section>',
        body, re.DOTALL,
    )
    assert write is not None and keep is not None, mode
    assert f'id="{composer}"' in write.group(1)
    assert f'id="{saved}"' in keep.group(1)
    assert f'<ul id="{list}">' in keep.group(1), "the cards belong to the kept region"
    assert f'<ul id="{list}">' not in write.group(1)
    assert body.index("composer") < body.index('class="saved"'), "write first, keep below"


def test_the_composer_is_a_panel_and_the_saved_region_is_headed_by_a_rule():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    composer = re.search(r"\n\.composer\s*\{([^}]*)\}", css)
    assert composer is not None
    assert "border:" in composer.group(1) and "dashed" in composer.group(1), (
        "an unfinished card is drawn as a draft, not as another card"
    )
    assert "border-radius" in composer.group(1)
    assert re.search(r"\n\.composer\.editing:not\(\.collapsed\)\s*\{[^}]*var\(--amber\)", css), (
        "editing a card has to look different from writing a new one"
    )
    assert not re.search(r"\n\.composer\.editing\s*\{", css), (
        "folded, an edited form is a title and a dashed edge like any other; the "
        "amber edge belongs to the open form only"
    )
    title = re.search(r"\n\.region-title\s*\{([^}]*)\}", css)
    assert title is not None
    assert "uppercase" in title.group(1)
    assert re.search(r"\.saved \.region-title::after\s*\{[^}]*border-top", css), (
        "a rule runs from the title to the edge, so the list reads as a region"
    )


def test_a_card_is_outlined_in_the_brand_cyan_under_the_pointer():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hover = re.search(r"(#containers[^{]*:hover[^{]*)\{([^}]*)\}", css)
    assert hover is not None
    selector, body = hover.groups()
    for list_id in ("#containers", "#odoosh-builds", "#ssh-servers"):
        assert list_id in selector, list_id
    assert "outline: 2px solid var(--cyan)" in body, "the brand colour, not a new one"
    assert "green" not in body
    assert ".not-a-target" in selector, "a card with nothing to do is not offered as one"


def test_each_saved_list_counts_its_cards_and_the_composer_says_when_it_edits(app_js):
    render = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert render is not None
    assert "kind.count" in render.group(0)
    assert "count: '#odoosh-count'" in app_js and "count: '#ssh-count'" in app_js
    edit = re.search(r"function editServer\(.*?\n\}", app_js, re.DOTALL)
    reset = re.search(r"function resetServerForm\(.*?\n\}", app_js, re.DOTALL)
    assert edit is not None and reset is not None
    assert "composerEditing(" in edit.group(0) and "composerEditing(" in reset.group(0)
    assert "'.composer'" in app_js and "classList.toggle('editing'" in app_js


# --- the forms fold away ---------------------------------------------------------------

FOLDING = [("ssh", "osComposerCollapsed"), ("odoosh", "osComposerOdooshCollapsed")]


def _composer(mode: str) -> str:
    page = _page()
    block = re.search(
        rf'<section class="composer[^"]*"[^>]*aria-labelledby="{mode}-composer-title"[^>]*>(.*?)</section>',
        page, re.DOTALL,
    )
    assert block is not None, mode

    return block.group(1)


@pytest.mark.parametrize("mode", [mode for mode, _ in FOLDING])
def test_a_form_has_a_header_that_is_a_button_with_an_arrow(mode):
    """The title is the control: a button, so the keyboard has it too, and an
    arrow that says which way it will go."""
    composer = _composer(mode)
    toggle = re.search(r'<button[^>]*class="region-toggle"[^>]*>(.*?)</button>', composer, re.DOTALL)
    assert toggle is not None
    opening = re.search(r'<button[^>]*class="region-toggle"[^>]*>', composer).group(0)
    assert 'type="button"' in opening, "it must not submit the form"
    assert 'aria-expanded="false"' in opening, "it is folded until someone opens it"
    assert f'aria-controls="{mode}-composer-body"' in opening
    assert 'title="Expand"' in opening
    assert 'class="chevron"' in toggle.group(1) and 'aria-hidden="true"' in toggle.group(1)
    assert f'id="{mode}-composer-title"' in toggle.group(1), "the title stays inside the button"
    heading = re.search(r'<h2 class="region-title"[^>]*>(.*?)</h2>', composer, re.DOTALL)
    assert heading is not None and "region-toggle" in heading.group(1)


@pytest.mark.parametrize("mode", [mode for mode, _ in FOLDING])
def test_the_form_and_its_note_are_the_part_that_folds(mode):
    composer = _composer(mode)
    body = re.search(
        rf'<div class="composer-body" id="{mode}-composer-body" hidden>(.*)</div>\s*$',
        composer, re.DOTALL,
    )
    assert body is not None, "the page is served folded, so there is no flash of an open form"
    assert 'class="composer-note"' in body.group(1)
    assert "region-title" not in body.group(1), "the header stays when the rest folds"
    page = _page()
    assert re.search(rf'<section class="composer collapsed"[^>]*{mode}-composer-title', page)


def test_each_form_keeps_its_own_choice_and_the_server_form_keeps_the_key_it_always_had(app_js):
    table = re.search(r"const COMPOSERS = \{(.*?)\n\};", app_js, re.DOTALL)
    assert table is not None
    for mode, key in FOLDING:
        entry = re.search(rf"{mode}: \{{root: '#{mode}', stored: '{key}'\}}", table.group(1))
        assert entry is not None, mode


def test_folding_a_form_is_remembered_and_editing_a_card_unfolds_the_server_form(app_js):
    fold = re.search(r"function setComposerCollapsed\(.*?\n\}", app_js, re.DOTALL)
    assert fold is not None
    body = fold.group(0)
    assert "composer-body" in body and ".hidden =" in body
    assert "aria-expanded" in body
    assert "classList.toggle('collapsed'" in body
    assert "'Expand'" in body and "'Collapse'" in body, "the tooltip says what a click does"
    assert "localStorage.setItem(COMPOSERS[mode].stored" in body
    assert "try {" in body, "a page that cannot store still folds"
    edit = re.search(r"function editServer\(.*?\n\}", app_js, re.DOTALL)
    assert edit is not None
    assert "setComposerCollapsed('ssh', false, false)" in edit.group(0), (
        "changing a card in a folded form would otherwise change nothing anyone can see — "
        "and must not overwrite what the person chose"
    )
    reset = re.search(r"function resetServerForm\(.*?\n\}", app_js, re.DOTALL)
    assert reset is not None
    assert "setComposerCollapsed('ssh', composerWasCollapsed('ssh'), false)" in reset.group(0), (
        "once the change is saved or dropped the form goes back to how it was left"
    )


def test_every_form_that_folds_is_bound_and_starts_in_its_remembered_state(app_js):
    init = re.search(r"Object\.keys\(COMPOSERS\)\.forEach\(\(mode\) => \{(.*?)\n\}\);", app_js, re.DOTALL)
    assert init is not None
    assert "'.region-toggle'" in init.group(1) and "addEventListener('click'" in init.group(1)
    assert "setComposerCollapsed(mode, composerWasCollapsed(mode), false)" in init.group(1)


def test_the_fold_arrow_turns_and_the_header_has_no_button_chrome():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    toggle = re.search(r"\nbutton\.region-toggle\s*\{([^}]*)\}", css)
    assert toggle is not None, "the element is in the selector: the generic `button` rule is more specific than a class"
    for declaration in ("border: 0", "background: none", "text-transform: inherit", "width: 100%"):
        assert declaration in toggle.group(1), declaration
    turned = re.search(r'\.region-toggle\[aria-expanded="false"\] \.chevron\s*\{([^}]*)\}', css)
    assert turned is not None and "rotate(" in turned.group(1)
    assert re.search(r"\.composer\.collapsed\s+\.region-title\s*\{[^}]*margin-bottom:\s*0", css), (
        "a folded panel is its header and nothing else"
    )
    assert re.search(r"button\.region-toggle:active:not\(:disabled\)\s*\{[^}]*transform:\s*none", css), (
        "a header that sinks like a push button when clicked reads as a button, not a title"
    )


def test_a_form_is_folded_by_default_and_open_only_when_the_person_opened_it(app_js):
    """Most visits are to open a card that is already written, not to write one.
    Only an explicit choice to leave it open (`0`) is respected; no choice, or a
    page that cannot remember one, is folded."""
    fold = re.search(r"function composerWasCollapsed\(mode\) \{.*?\n\}", app_js, re.DOTALL)
    assert fold is not None
    body = fold.group(0)
    assert "COMPOSERS[mode].stored) !== '0'" in body
    assert "return true" in body, "a page that cannot read its storage is folded too"
    assert "=== '1'" not in body


def test_an_empty_list_points_at_the_folded_form_above_it(app_js):
    assert "empty: 'No servers yet. Open New server above and write one.'" in app_js
    assert "empty: 'No builds yet. Open Add a build above and enter one.'" in app_js


def test_the_probe_key_on_every_kind_of_card_reads_probe_with_a_capital():
    """It is the same key on a container, a build and a server, and the one beside
    it already reads "Open session"."""
    page = _page()
    labels = re.findall(r'<button class="reprobe"[^>]*>([^<]*)</button>', page)
    assert len(labels) == 3, "a card for each kind"
    assert set(labels) == {"Probe"}, labels


def test_the_edit_key_on_a_server_card_reads_edit_with_a_capital():
    """Beside Open session and Probe, which are capitalised."""
    template = _ssh_template()
    label = re.search(r'<button class="edit"[^>]*>([^<]*)</button>', template)
    assert label is not None
    assert label.group(1) == "Edit"


# --- there is no Database field: -d in Launch is the one place ------------------------


def test_the_server_form_has_no_database_field_and_launch_says_how_to_name_one(markup):
    page = _page()
    assert "ssh-database" not in page and "ssh-database-field" not in page
    assert 'data-field="database"' not in page
    launch = re.search(r'<input class="ssh-launch[^>]*>', page, re.DOTALL)
    assert launch is not None
    assert "-d " in launch.group(0), "the tooltip says where a database is named"
    assert "db_name" in launch.group(0), "and what happens if none is"


def test_nothing_in_the_page_reads_or_sends_a_database_for_a_server(app_js):
    assert ".ssh-database" not in app_js
    fields = re.search(r"function serverFields\(\) \{.*?\n\}", app_js, re.DOTALL)
    assert fields is not None
    assert "database" not in fields.group(0)
    body = re.search(r"async function parseServerForm\(\) \{.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    assert "database" not in body.group(0)
    probe = re.search(r"async function probeServer\(entry\) \{.*?\n\}", app_js, re.DOTALL)
    assert probe is not None and "database" not in probe.group(0)
    assert "database_source" not in app_js, "there is one place it can come from"


def test_the_stylesheet_has_no_rule_for_a_field_that_is_gone():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "ssh-database" not in css


# --- writing to production: a human, once, by typing its name --------------------------


def _session_keys(app_js: str) -> str:
    keys = re.search(r"const grant = panel\.querySelector.*?neu\.setAttribute", app_js, re.DOTALL)
    assert keys is not None, "the keyboard enablement moved; check this test"

    return keys.group(0)


def test_the_grant_key_is_open_to_a_human_on_production_and_shut_to_an_agents_session(app_js):
    body = _session_keys(app_js)
    assert "grant.disabled = production ||" not in body, "production is no longer closed outright"
    assert "const human = owner.kind === 'human'" in body
    assert re.search(r"grant\.disabled = production\s*\?\s*!human", body), (
        "on production the key needs a human owner — an agent's session is handed back first"
    )
    assert "take the session back" in body.lower(), "the tooltip says what to do instead"
    assert "type" in body and "one commit" in body, "and, when it is open, what it will ask"


def test_commit_on_production_is_offered_once_granted_and_says_it_is_for_once(app_js):
    body = _session_keys(app_js)
    assert "Refused on production" not in body
    commit = re.search(r"commit\.title = production(.*?)panel\.querySelector\('\.close'\)", body + "panel.querySelector('.close')", re.DOTALL)
    assert commit is not None
    assert "once" in commit.group(1).lower()
    assert "commit.disabled = !accepting || (remote && !record.info.allow_commit)" in body, (
        "the same rule as any remote instance: offered only when granted"
    )


def test_granting_on_production_asks_for_the_name_and_sends_what_was_typed(app_js):
    grant = re.search(r"async function grantCommit\(.*?\n\}", app_js, re.DOTALL)
    assert grant is not None
    body = grant.group(0)
    assert "stage === 'production'" in body
    assert "promptDialog(" in body, "the name is typed, not clicked"
    assert "record.info.container" in body, "the name asked for is the one the session reports"
    assert "confirm" in body and "{allow_commit: allowed, confirm" in body.replace("\n", " ").replace("  ", " ")
    assert "typed === null" in body or "!typed" in body, "cancelling asks nothing of the daemon"


def test_the_page_learns_that_a_grant_was_spent_from_the_daemon_not_by_guessing(app_js):
    """The daemon spends a production grant when a commit is attempted and when a
    transaction ends, and says so (`policy`). Clearing it on this side whatever
    happened was wrong whenever the request never got that far — a 403, a
    network error — because the daemon still held it while the page showed
    "Not granted"."""
    tx = re.search(r"async function transaction\(.*?\n\}", app_js, re.DOTALL)
    assert tx is not None
    assert "allow_commit" not in tx.group(0), "this function does not decide whose grant it is"
    assert "finally" not in tx.group(0)
    socket = re.search(r"message\.kind === 'policy'\) \{(.*?)\}", app_js, re.DOTALL)
    assert socket is not None
    assert "current.info.allow_commit = message.allow_commit" in socket.group(1)


def test_an_armed_production_session_looks_armed(app_js):
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "classList.toggle('production-grant'" in app_js
    armed = re.search(
        r"\.session\.production-grant\s+\.session-key\.grant-commit\[aria-pressed=\"true\"\]\s*\{([^}]*)\}",
        css,
    )
    assert armed is not None
    assert "var(--red)" in armed.group(1), "amber is for a grant to write somewhere that may be written to"


def test_the_three_places_stay_on_one_row_however_narrow_the_window():
    """In the desktop app's compact width (684px) the group broke into two rows:
    it could shrink, so it wrapped, while the heading's long line of text kept all
    the room it asked for. The group does not shrink; the text beside it does, and
    when there is truly no room the whole group goes under the heading as one."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    group = re.search(r"\n#connect-modes\s*\{([^}]*)\}", css)
    assert group is not None
    assert "flex: none" in group.group(1)
    assert "flex-wrap" not in group.group(1), "wrapping inside the group is what split it"
    left = re.search(r"#screen-connect \.screen-head > div:first-child\s*\{([^}]*)\}", css)
    assert left is not None
    assert "min-width: 0" in left.group(1) and "flex: 1 1" in left.group(1)
    head = re.search(r"#screen-connect \.screen-head\s*\{([^}]*)\}", css)
    assert head is not None
    assert "flex-wrap: wrap" in head.group(1), "the group moves as a unit, never in pieces"


# --- the server form's last touches ---------------------------------------------------


def test_the_name_placeholder_is_an_example_of_a_name_not_of_somebodys_company():
    """`acme production` told nobody what to write, only that someone called Acme had
    a production. The other two placeholders are real command lines to copy from;
    this one is what a person would call the server."""
    page = _page()
    found = re.search(r'<input class="ssh-name" placeholder="([^"]*)"', page)
    assert found is not None
    assert found.group(1).strip()
    assert "acme" not in found.group(1).lower()


def test_the_buttons_under_the_forms_sit_apart_from_the_fields_in_the_right_corner():
    """Save and Cancel are acts, not another field: with the fields' own gap between
    them they read as the next one. In the middle of a wide form they hung under
    nothing; in the right corner they sit where the eye ends the row."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rule = re.search(r"\n\.ssh-actions,\s*\.odoosh-actions\s*\{([^}]*)\}", css)
    assert rule is not None
    assert "justify-content: flex-end" in rule.group(1)
    assert "justify-content: center" not in rule.group(1)
    margin = re.search(r"margin-top:\s*(\d+)px", rule.group(1))
    assert margin is not None and int(margin.group(1)) >= 12
    # The right corner is the form's only if the form is as wide as the card:
    # capped, the buttons sat under the middle of a wide one. A long Launch line is
    # the better for the room too.
    form = re.search(r"\n\.ssh-form\s*\{([^}]*)\}", css)
    assert form is not None
    assert "max-width" not in form.group(1)


def test_placeholders_are_faint_enough_not_to_pass_for_typed_text():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rule = re.search(r"(?m)^::placeholder\s*\{([^}]*)\}", css)
    assert rule is not None, "one rule for every field on every screen"
    opacity = re.search(r"opacity:\s*([0-9.]+)", rule.group(1))
    assert opacity is not None, "set outright: browsers disagree about their own default"
    assert float(opacity.group(1)) <= 0.4


def test_the_explanation_under_a_form_is_set_off_by_a_line_as_a_card_sets_off_its_picker():
    """The local card draws a line and puts what belongs to the target under it. The
    note under a form does the same, so the two kinds of card read as one: a rule,
    then the words — not a filled box of its own."""
    page = _page()
    assert "odoosh-note" not in page
    assert page.count('<p class="composer-note">') == 2
    for mode in ("odoosh", "ssh"):
        assert 'class="composer-note"' in _composer(mode), mode
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "odoosh-note" not in css
    rule = re.search(r"\n\.composer-note\s*\{([^}]*)\}", css)
    assert rule is not None
    body = rule.group(1)
    picker = re.search(r"\n\.picker\s*\{([^}]*)\}", css).group(1)
    line = "border-top: 1px solid var(--border)"
    assert line in body and line in picker, "the same line as the picker's"
    assert "padding-top: 10px" in body and "padding-top: 10px" in picker
    assert "text-align" not in body, "left, as the card's own lines are"
    assert "background" not in body and "border-radius" not in body, "a rule, not a box"
    assert "max-width" not in body, "as wide as the form: the fields above it are"
    assert re.search(r"margin:\s*\d+px 0 0", body), "no side margins, so it spans the form"


def test_an_open_form_is_amber_and_answers_the_pointer_as_a_card_does():
    """A form open — for a new card or one being changed — is where something is
    being written, and amber is the colour of writing here. One style with the
    cards: a 1px edge that stays, a 2px outline under the pointer."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rule = re.search(r"\n\.composer:not\(\.collapsed\)\s*\{([^}]*)\}", css)
    assert rule is not None
    assert "border-style: solid" in rule.group(1)
    assert "border-color: var(--amber)" in rule.group(1)
    assert "outline" not in rule.group(1), "the edge that stays is the 1px border"
    hover = re.search(r"\n\.composer:not\(\.collapsed\):hover\s*\{([^}]*)\}", css)
    assert hover is not None
    assert "outline: 2px solid var(--amber)" in hover.group(1)
    assert "outline-offset: -1px" in hover.group(1), "drawn over the edge, as a card's is"
    cards = re.search(r"\n#containers \.card:not\(\.not-a-target\):hover,[^{]*\{([^}]*)\}", css)
    assert "outline: 2px solid var(--cyan)" in cards.group(1)
    assert "outline-offset: -1px" in cards.group(1)


def test_the_title_that_opens_a_form_turns_amber_under_the_pointer():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hover = re.search(r"\nbutton\.region-toggle:hover:not\(:disabled\)\s*\{([^}]*)\}", css)
    assert hover is not None
    assert "color: var(--amber)" in hover.group(1)
    assert "cyan" not in hover.group(1)


def test_the_title_that_opens_a_form_is_cyan_folded_and_amber_open():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rest = re.search(r"\nbutton\.region-toggle\s*\{([^}]*)\}", css)
    assert rest is not None
    assert "color: var(--cyan)" in rest.group(1), "grey read as a label; cyan is what can be pressed"
    # The arrow draws itself in the text's colour, so it follows.
    assert "currentColor" in re.search(r"\.region-toggle \.chevron\s*\{([^}]*)\}", css).group(1)
    # Open is amber, the colour of writing here — the form's own edge is amber
    # too — and that covers a card being edited, which is open by definition.
    opened = re.search(r'\nbutton\.region-toggle\[aria-expanded="true"\]\s*\{([^}]*)\}', css)
    assert opened is not None and "color: var(--amber)" in opened.group(1)
    assert ".composer.editing button.region-toggle" not in css, "the open rule says it already"


def test_a_card_has_a_1px_cyan_edge_that_doubles_under_the_pointer():
    """Every card that can be opened, on every list: the brand cyan at 1px, at
    rest; the pointer doubles it. A folded-away container has nothing to offer
    and keeps the plain edge."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    lists = r"#containers \.card:not\(\.not-a-target\),\s*#odoosh-builds \.card,\s*#ssh-servers \.card"
    rest = re.search(rf"\n{lists}\s*\{{([^}}]*)\}}", css)
    assert rest is not None
    assert "border-color: var(--cyan)" in rest.group(1)
    hover = re.search(
        r"\n#containers \.card:not\(\.not-a-target\):hover,\s*#odoosh-builds \.card:hover,"
        r"\s*#ssh-servers \.card:hover\s*\{([^}]*)\}",
        css,
    )
    assert "outline: 2px solid var(--cyan)" in hover.group(1)
    assert "outline-offset: -1px" in hover.group(1)
    # A connected card no longer needs an edge of its own: all of them have it.
    assert ".card:has(.connected:not([hidden])) {" not in css


def test_a_field_in_focus_is_edged_in_cyan_at_1px_not_the_browser_ring():
    """The browser's own focus ring is a thick blue the page uses nowhere else.
    A field being typed into keeps its 1px edge and turns it cyan instead; the
    radio dots of the connect modes and the agents-may-commit checkbox keep
    their own ring."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rule = re.search(
        r'\nselect:focus,\s*input:not\(\[type="radio"\], \[type="checkbox"\]\):focus\s*\{([^}]*)\}',
        css,
    )
    assert rule is not None
    assert "outline: none" in rule.group(1)
    assert "border-color: var(--cyan)" in rule.group(1)
    assert "px" not in rule.group(1)


def test_the_build_form_declares_a_stage_as_the_server_form_does():
    """The same two choices, worded the same, production first and chosen."""
    page = _page()
    server = re.search(r'<select class="ssh-stage".*?</select>', page, re.DOTALL).group(0)
    build = re.search(r'<select class="odoosh-stage".*?</select>', page, re.DOTALL)
    assert build is not None
    options = re.findall(r"<option[^>]*>.*?</option>", build.group(0))
    assert options == re.findall(r"<option[^>]*>.*?</option>", server)
    assert 'value="production" selected' in options[0]
    # The build reports a stage of its own, and the title says which one wins.
    assert "stricter" in build.group(0)
    form = re.search(r'<div class="odoosh-form">.*?<div class="odoosh-actions">', page, re.DOTALL)
    assert 'class="odoosh-stage"' in form.group(0), "inside the form, before its keys"


def test_a_build_card_saves_its_stage_and_shows_the_stricter_one(app_js):
    save = re.search(r"async function saveBuildForm\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "form.querySelector('.odoosh-stage').value" in save
    assert "{name, build, host, stage}" in save
    assert "{kind: 'odoosh', name, build, host, stage}" in save
    reset = re.search(r"function resetBuildForm\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "form.querySelector('.odoosh-stage').value = 'production'" in reset
    edit = re.search(r"function editBuild\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert "form.querySelector('.odoosh-stage').value = buildFormStage(entry)" in edit
    # The badge on the card is the stage a session would open as.
    kinds = re.search(r"const REMOTE_KINDS = \{.*?\n\};", app_js, re.DOTALL).group(0)
    assert "stage: (entry, probe) => odooshStage(entry.stage, probe.stage)" in kinds
    stricter = re.search(r"function odooshStage\(declared, reported\) \{.*?\n\}", app_js, re.DOTALL)
    assert stricter is not None
    assert "[declared, reported].includes('production')" in stricter.group(0)
    assert "reported || declared" in stricter.group(0)


def test_a_card_written_before_stages_is_edited_as_what_its_build_said(app_js):
    """No stage on the card: the form offers production unless the build last
    reported another, so that saving a new name does not close the build
    further than it was — and staging, being the looser, never opens one."""
    form_stage = re.search(r"function buildFormStage\(entry\) \{.*?\n\}", app_js, re.DOTALL)
    assert form_stage is not None
    body = form_stage.group(0)
    assert "entry.stage" in body
    assert "reported && reported !== 'production' ? 'staging' : 'production'" in body


# --- the container switch: agents may commit on this container --------------


def _container_card() -> str:
    html = (WEB / "index.html").read_text(encoding="utf-8")

    return re.search(r'<template id="container-card">(.*?)</template>', html, re.DOTALL).group(1)


def test_the_container_card_carries_the_agent_commit_checkbox_after_the_name():
    """On the name line, right after the name: it belongs to the container,
    not to the database picked below — it covers every one of them. A plain
    checkbox in a label, so the words click it too."""
    card = _container_card()
    name_line = re.search(r'<span class="name-line">(.*?)\n\s*</span>\n\s*</div>', card, re.DOTALL)
    assert name_line is not None
    text = name_line.group(1)
    assert text.index('class="name mono"') < text.index('class="agent-commit"')
    label = re.search(r'<label[^>]*class="agent-commit".*?</label>', text, re.DOTALL).group(0)
    assert '<input type="checkbox"' in label
    assert 'role="switch"' not in label and "track" not in label
    assert "agents may commit" in label
    assert 'class="scope">global<' in label
    title = re.search(r'title="([^"]*)"', label).group(1)
    assert "Global" in title and "Grant commit" in title, (
        "off is the usual way, and the title has to say so"
    )


def test_a_neutral_pipe_parts_the_name_from_the_checkbox():
    """Name, space, pipe, space, checkbox: the pipe says the checkbox is a
    setting of the container, not more of its name. It follows the name, so
    the name reserves no column for it, and the pipe is a border colour, not
    amber — it stays put when the checkbox turns on."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert not re.search(r"\.name-line \.name \{", css)
    label = re.search(r"\.agent-commit \{.*?\}", css, re.DOTALL)
    assert label is not None
    assert "border-left: 1px solid var(--border-strong);" in label.group(0)
    gap = re.search(r"\.name-line\s*\{([^}]*)\}", css).group(1)
    space = re.search(r"gap: (\S+);", gap).group(1)
    assert f"padding-left: {space};" in label.group(0), "the same space both sides"
    on = re.search(r'\.agent-commit\[data-on="true"\] \{.*?\}', css, re.DOTALL).group(0)
    assert "border" not in on


def test_global_shows_only_while_the_container_is_on():
    """Off, the word would read as a state it is not in; the title still says
    the switch is global."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    hidden = re.search(r"\.agent-commit \.scope \{.*?\}", css, re.DOTALL)
    assert hidden is not None and "display: none;" in hidden.group(0)
    shown = re.search(r'\.agent-commit\[data-on="true"\] \.scope \{.*?\}', css, re.DOTALL)
    assert shown is not None and "display: none" not in shown.group(0)


def test_the_agent_commit_warning_is_the_switch_tooltip_while_it_is_on(app_js):
    """A paragraph under the facts made every switched-on card a row taller
    for a sentence read once. It is the switch's own tooltip instead, while
    the switch is on; off, the static title says off is the usual way."""
    card = _container_card()
    assert "agent-commit-warning" not in card
    body = re.search(r"function showAgentCommit\(.*?\n\}", app_js, re.DOTALL)
    assert body is not None
    text = body.group(0)
    assert "AGENT_COMMIT_WARNING" in text and ".title" in text
    warning = re.search(r"const AGENT_COMMIT_WARNING = ([^;]*);", app_js, re.DOTALL)
    assert warning is not None
    for says in ("ADVANCED · GLOBAL", "any database", "until you turn this off", "remote"):
        assert says in warning.group(1), says
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "agent-commit-warning" not in css
    assert "agent-commit-warning" not in app_js


def test_the_switch_is_set_with_the_admin_key(app_js):
    body = re.search(r"async function toggleAgentCommit\(.*?\n\}\n", app_js, re.DOTALL)
    assert body is not None
    text = body.group(0)
    assert "/api/agent-commit/" in text
    assert "withAdminRetry" in text and "adminHeaders()" in text
    assert "api.put" in text and "api.del" in text


def test_the_switch_click_does_not_reach_the_card(app_js):
    body = re.search(
        r"card\.querySelector\('\.agent-commit'\)\.addEventListener.*?\n  \}\);", app_js, re.DOTALL
    )
    assert body is not None
    assert "stopPropagation" in body.group(0)


def test_the_cards_show_what_the_daemon_says_about_the_switch(app_js):
    body = re.search(r"function renderContainers\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "container.agent_commit" in body
    assert "showAgentCommit(card" in body


def test_a_policy_event_keeps_where_the_right_came_from(app_js):
    for block in re.findall(r"message\.kind === 'policy'\) \{.*?\}", app_js, re.DOTALL):
        assert "commit_grant" in block


def test_the_checkbox_is_amber_when_on():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    block = re.search(r'\.agent-commit\[data-on="true"\] \{.*?\}', css, re.DOTALL)
    assert block is not None
    assert "var(--amber)" in block.group(0)
    # Drawn like the Local / Odoo.sh radios: every input on the page has a
    # 220px minimum, and a native box would not take the page's colours.
    box = re.search(r"\.agent-commit input \{.*?\}", css, re.DOTALL)
    assert box is not None
    for rule in ("appearance: none;", "min-width: 0;", "width: 13px;"):
        assert rule in box.group(0), rule
    checked = re.search(r"\.agent-commit input:checked \{.*?\}", css, re.DOTALL)
    assert checked is not None and "var(--amber)" in checked.group(0)
    assert re.search(r"\.agent-commit input:focus-visible \{[^}]*outline: 2px", css)


def test_the_cards_say_on_from_the_daemon_not_from_the_click(app_js):
    """A click ticks the box before the daemon answers; what stays is what it
    answered."""
    body = re.search(r"function showAgentCommit\(.*?\n\}", app_js, re.DOTALL).group(0)
    assert ".checked = on" in body
    assert "dataset.on = String(on)" in body
    listener = re.search(
        r"card\.querySelector\('\.agent-commit input'\)\.addEventListener\('change'", app_js
    )
    assert listener is not None


def test_a_build_nobody_states_the_stage_of_is_production_here_as_in_the_daemon(app_js):
    """`odooshStage` is the daemon's `odoosh_stage` drawn for the card. The
    daemon guards a build that declares no stage and reports none as
    production; a copy that answered nothing left that card without its badge
    while the commit prompt still asked for the name."""
    body = re.search(r"function odooshStage\(declared, reported\) \{(.*?)\n\}", app_js, re.DOTALL)
    assert body is not None
    assert re.search(r"return reported \|\| declared \|\| 'production';", body.group(1))


def test_a_remote_card_is_found_by_the_key_its_startup_log_is_kept_under(app_js):
    """The log of a session being opened is written into its card by looking the
    card up under the key the startup is kept by — `card:<id>` for an ssh or an
    odoo.sh card. A card marked with its name instead was never found, and the
    well stayed empty until something else drew the page again."""
    body = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL)
    assert body is not None
    assert "card.dataset.container = key;" in body.group(0)
    assert "dataset.container = entry.name" not in body.group(0)
    assert body.group(0).index("const key = cardKey(entry.id);") < body.group(0).index("dataset.container")


def test_a_click_on_a_card_whose_start_failed_puts_it_away(app_js):
    """A start that failed leaves its error and its log on the card. Clicking the
    card folds it back, as a click on a local card folds its picker — no button of
    its own. Not while the start is still running, and not on a button or in the
    log, which is for selecting text from."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    remote = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "card.classList.toggle('start-failed', Boolean(startup?.failed))" in remote
    click = re.search(r"card\.addEventListener\('click', \(event\) => \{(.*?)\n    \}\);", remote, re.DOTALL)
    assert click is not None
    assert "event.target.closest('button, .startup-log')" in click.group(1)
    assert "state.startups.get(key)?.failed" in click.group(1)
    assert re.search(r"stopStartup\(key\);\s*renderRemoteCards\(kind\);", click.group(1))
    built = re.search(r"function buildContainerCard\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert re.search(
        r"if \(opening\?\.failed && !event\.target\.closest\('button, \.startup-log'\)\) \{(?:\s*//[^\n]*)*\s*"
        r"stopStartup\(name\);\s*renderContainers\(\);",
        built,
    )
    assert "card.classList.toggle('start-failed', Boolean(startup?.failed))" in re.search(
        r"function renderContainers\(.*?\n\}\n", app_js, re.DOTALL
    ).group(0)
    assert re.search(r"\.card\.start-failed\s*\{[^}]*cursor:\s*pointer", css)


def test_a_card_with_something_in_flight_locks_everything_on_it(app_js):
    """One rule for every kind of card: while an action on it waits on the
    instance — opening a session, probing, closing, forgetting, the commit
    switch — nothing else on that card can be pressed. The lock is `inert` on the
    button row and the picker rather than `disabled` on each button, so it can
    never fight the render's own `disabled`, and it cannot be left behind on a
    card that is reused."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "busy: new Map()," in app_js
    busy = re.search(r"async function whileBusy\(.*?\n\}\n", app_js, re.DOTALL)
    assert busy is not None
    assert "state.busy.set(key, {work, depth: " in busy.group(0)
    assert re.search(r"finally \{.*?state\.busy\.delete\(key\);", busy.group(0), re.DOTALL), (
        "released however it ends"
    )
    assert "depth > 1" in busy.group(0), "two actions on one card hold it until the last one ends"
    assert "renderCards" not in app_js, "an action redraws its own card's list, not all three"
    card = re.search(r"function renderCard\(.*?\n\}\n", app_js, re.DOTALL)
    assert card is not None
    for render in ("renderBuilds()", "renderServers()", "renderContainers()"):
        assert render in card.group(0), render
    assert busy.group(0).count("renderCard(key)") == 2, "drawn locked, and drawn released"
    lock = re.search(r"function lockCard\(.*?\n\}\n", app_js, re.DOTALL)
    assert lock is not None
    assert "'.row button, .row .agent-commit, .picker'" in lock.group(0)
    assert ".inert = busy" in lock.group(0)
    assert "'.row, .picker'" not in lock.group(0), "the card's words stay selectable while it works"
    assert "Boolean(work)" in lock.group(0)
    remote = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "lockCard(card, " in remote and "entry.probing" in remote[remote.index("lockCard(card, "):][:200]
    local = re.search(r"function renderContainers\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "lockCard(card, " in local and "container.probing" in local[local.index("lockCard(card, "):][:200]
    for name in ("closeSessionsForTarget", "forgetBuild", "forgetServer", "toggleAgentCommit"):
        function = re.search(rf"async function {name}\(.*?\n\}}\n", app_js, re.DOTALL)
        assert function is not None, name
        assert "whileBusy(" in function.group(0), name
    # Started sessions are covered by their startup record, not by a second flag.
    assert "startup && !startup.failed" in re.search(r"function cardWork\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert re.search(r'\.card\[data-busy="true"\][^{]*\{[^}]*opacity', css), "a locked card looks locked"


def test_a_local_card_sets_its_meta_line_once_and_the_version_only_on_an_error(app_js):
    local = re.search(r"function renderContainers\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert local.count("containerFacts(container)") == 1
    assert "containerFacts(container, `Odoo ${container.probe.odoo_version}`)" in local


def test_a_build_says_when_saving_asks_it_what_it_is():
    """Saving probes a build that is new or has a new build id or hostname; a new
    name or stage says nothing new about the instance. The key and the guide say
    so, rather than promising a probe every time — and say nothing about how long
    odoo.sh keeps an address allowed, which nothing here knows."""
    save = re.search(r'<button[^>]*class="odoosh-save primary"[^>]*title="([^"]*)"', _page())
    assert save is not None
    assert "new build, or one with another build id or hostname" in save.group(1)
    guide = (WEB.parent.parent / "docs" / "ui-guide.md").read_text(encoding="utf-8")
    assert "lasts an hour" not in guide and "five minutes to apply" not in guide


def test_the_control_that_started_the_work_is_the_one_that_turns(app_js):
    """A locked card says which action locked it: the key that was pressed
    shows the turning arrow every busy key shows, whatever the kind of card.
    Open session and Start are drawn by the render that owns them; the rest are
    found by the name of the work."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    controls = re.search(r"const WORK_CONTROLS = \{(.*?)\};", app_js, re.DOTALL)
    assert controls is not None
    for work, selector in (
        ("probe", ".reprobe"),
        ("close", ".close-connected"),
        ("forget", ".forget"),
        ("commit", ".agent-commit"),
    ):
        assert re.search(rf"{work}:\s*'{re.escape(selector)}'", controls.group(1)), work
    lock = re.search(r"function lockCard\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "classList.toggle('busy', work === name)" in lock
    cards = re.search(r"function cardWork\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "return 'probe'" in cards and "? 'start' : null" in cards
    for name, work in (
        ("closeSessionsForTarget", "close"),
        ("forgetBuild", "forget"),
        ("forgetServer", "forget"),
        ("toggleAgentCommit", "commit"),
    ):
        function = re.search(rf"async function {name}\(.*?\n\}}\n", app_js, re.DOTALL).group(0)
        assert re.search(rf"whileBusy\([^,]+, '{work}'", function), name
    # The commit switch is a label, not a key: its arrow follows the words.
    assert re.search(r'\.agent-commit\.busy::after\s*\{[^}]*content: "↻"', css)
    assert re.search(r'\.card\[data-busy="true"\] \.agent-commit:not\(\.busy\)', css)


def test_the_card_being_edited_is_dimmed_and_cannot_be_pressed(app_js):
    """The form says which card it is changing; the card says it too. While it is
    being edited its buttons are out of reach — it was possible to open or forget
    a card from under the form that was rewriting it — and it is dimmed, so that
    it is plain where the work is."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    kinds = re.search(r"const REMOTE_KINDS = \{.*?\n\};", app_js, re.DOTALL).group(0)
    assert "editing: () => state.buildEditing" in kinds
    assert "editing: () => state.serverEditing" in kinds
    remote = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert re.search(r"lockCard\(card,\s*kind\.editing\(\) === entry\.id \? 'edit' : cardWork\(", remote)
    lock = re.search(r"function lockCard\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "classList.toggle('being-edited', work === 'edit')" in lock
    # Entering and leaving the mode redraws the cards, or nothing would change —
    # once each: a reset that drew too would make Edit draw the list twice.
    for name, state_key in (("editBuild", "buildEditing"), ("editServer", "serverEditing")):
        function = re.search(rf"function {name}\(.*?\n\}}\n", app_js, re.DOTALL).group(0)
        render = "renderBuilds()" if "Build" in name else "renderServers()"
        assert re.search(rf"state\.{state_key} = [^;]+;\s*{re.escape(render)};", function), name
        assert function.count(render) == 1, name
    for name in ("resetBuildForm", "resetServerForm"):
        function = re.search(rf"function {name}\(.*?\n\}}\n", app_js, re.DOTALL).group(0)
        assert "render" not in function, f"{name} leaves the drawing to its caller"
    for name, render in (("cancelBuildForm", "renderBuilds()"), ("cancelServerForm", "renderServers()")):
        function = re.search(rf"function {name}\(.*?\n\}}\n", app_js, re.DOTALL).group(0)
        assert render in function, name
    for name in ("saveBuildForm", "saveServerForm"):
        function = re.search(rf"async function {name}\(.*?\n\}}\n", app_js, re.DOTALL).group(0)
        assert "await loadTargets();" in function, f"{name} draws through the reload"
    assert re.search(r"\.card\.being-edited\s*\{[^}]*opacity", css)
    assert re.search(r"#odoosh-builds \.card\.being-edited:hover[^{]*\{[^}]*outline:\s*none", css), (
        "a card that cannot be opened does not answer the pointer as one"
    )


def test_the_odoosh_note_says_to_press_allow_my_ip_on_odoosh_itself():
    """A build only answers ssh from an address odoo.sh has been told about; the
    button for that is on odoo.sh, not here, and nothing on this page can press
    it. Said where a build is written down — and only there: a plain server has
    no such button."""
    note = re.search(r'<p class="composer-note">(.*?)</p>', _composer("odoosh"), re.DOTALL)
    assert note is not None
    assert "Allow my IP" in note.group(1)
    assert "Allow my IP" not in _composer("ssh")


def test_the_logo_s_triangle_sits_centred_in_its_ring():
    """Centred by its box, the old chevron stuck out of the inner ring on two
    corners and fell short on the third. All three are one distance out."""
    svg = (WEB / "logo.svg").read_text(encoding="utf-8")
    ring = re.search(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="([\d.]+)"', svg)
    cx, cy, radius = map(float, ring.groups())
    path = re.search(r'<path d="M([\d.]+) ([\d.]+) L([\d.]+) ([\d.]+) V([\d.]+) Z"', svg)
    x1, y1, x2, y2, y3 = map(float, path.groups())
    out = [math.hypot(x - cx, y - cy) for x, y in ((x1, y1), (x2, y2), (x2, y3))]
    assert max(out) - min(out) < 0.05
    assert max(out) < radius


def test_the_trash_that_forgets_a_card_looks_like_the_journal_one():
    """One trash in the UI: muted, red only under the pointer, on the odoo.sh
    and the server cards alike."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    rest = re.search(r"\nbutton\.icon\.forget\s*\{([^}]*)\}", css).group(1)
    hover = re.search(r"\nbutton\.icon\.forget:hover:not\(:disabled\)\s*\{([^}]*)\}", css).group(1)
    journal = re.search(r"\n\.journal-delete\s*\{([^}]*)\}", css).group(1)
    assert "color: var(--muted-low)" in rest
    assert "color: var(--muted-low)" in journal
    assert "color: var(--red)" in hover
    assert _page().count('class="forget icon"') == 2


def test_a_card_is_removed_only_after_a_yes(app_js):
    render = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert re.search(r"if \(await confirmDialog\([^)]*\)\) \{\s*kind\.forget\(entry\);", render)
    assert app_js.count("kind.forget(") == 1, "no second way past the question"


def test_a_card_nobody_has_probed_is_probed_before_a_session_opens_on_it(app_js):
    """The card says which Odoo it is — and says *not verified* for 13 and 14 —
    from its probe. Opening a session without one left a card that was running a
    session and did not know what it was running. So Open session on a card with no
    probe asks the instance first, opens only if the answer is one this tool can
    run, and otherwise leaves the probe's own words on the card."""
    opener = re.search(r"async function openRemote\(.*?\n\}\n", app_js, re.DOTALL)
    assert opener is not None
    body = opener.group(0)
    assert "if (!entry.probe)" in body
    assert body.index("kind.reprobe(entry)") < body.index("kind.start(entry)")
    assert "probed?.ok" in body and "probed.supported" in body, "a probe that failed opens nothing"
    remote = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert ".start').addEventListener('click', () => openRemote(kind, entry))" in remote
    assert "kind.start(entry))" not in remote.replace("openRemote(kind, entry))", "")


def test_a_card_cannot_be_edited_while_a_session_is_open_on_it(app_js):
    """The session was opened with what the card said then; a form rewriting the
    build or the recipe under it would leave a card that says one thing and a
    session that did another. Edit waits for the session to be closed, as Forget
    does — on the odoo.sh and the server cards alike."""
    remote = re.search(r"function renderRemoteCards\(.*?\n\}\n", app_js, re.DOTALL).group(0)
    assert "edit.disabled = open.length > 0;" in remote
    assert re.search(r"edit\.title = open\.length\s*\?", remote)


def test_the_result_of_a_cell_is_lilac_not_the_green_of_the_editor_strings():
    """Green beside the cyan frame was oil on oil. A cell's result takes a lilac
    kin to the page's violet; green stays what it is elsewhere — string literals,
    the copied tick."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"--result:\s*oklch\(0\.80 0\.09 305\);", css)
    rule = re.search(r"\n\.result\s*\{([^}]*)\}", css)
    assert rule is not None
    assert "color: var(--result)" in rule.group(1)
    assert "--green" not in rule.group(1)


def test_a_session_opens_with_the_config_the_probe_found(app_js):
    """The probe looked it up once; the launch passes that one with -c."""
    assert "config: container.probe.config" in app_js
    assert "config: probe.config" in app_js
