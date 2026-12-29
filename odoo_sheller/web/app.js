const JOURNAL_UNMASKED_WARNING =
  'Journals are unmasked and may contain credentials read from the database.';
const DATABASE_LIST_FALLBACK =
  'could not read database list — enter the name manually';
const DEAD_CAUSE_TAIL = 20;
const LOG_PIN_SLACK = 24;
// The daemon's own stderr tail is capped; this one was not. A session left
// open overnight against a container logging at DEBUG reached sixty thousand
// lines, and since `renderSessions` rebuilds the log panel from the whole
// array, every state message rebuilt sixty thousand DOM nodes. The page stops
// answering clicks long before that is noticed as a log problem.
const LOG_BUFFER = 5000;
// The editor takes both; the hints name the one this keyboard has.
const RUN_KEY = /^(Mac|iP)/.test(navigator.platform) ? '⌘+Enter' : 'Ctrl+Enter';
const state = {
  screen: 'connect',
  containers: [],
  sessions: new Map(),
  activeSession: null,
  offline: false,
  cellCounter: 0,
  activeJournalId: null,
  journalFocused: false,
  journals: [],
  expandedJournalGroups: new Set(),
  startups: new Map(),
  // Cards with an action in flight that is not a start or a probe — closing,
  // forgetting, the commit switch — what it is, and how many are holding it.
  // See whileBusy.
  busy: new Map(),
  // The control on a Connect card that had the focus when a render took it
  // away, by card key and selector. See noteCardFocus.
  cardFocus: null,
  connectMode: 'local',
  builds: [],
  buildsError: null,
  servers: [],
  serversError: null,
  serverEditing: null,
  buildEditing: null,
  containerCards: new Map(),
};

const TESTING_HOLD_MS = 1200;

function sessionIsTesting(record) {
  return record.info.activity === 'run_test'
    || Date.now() < (record.testingUntil || 0);
}

function noteTesting(record, activity) {
  if (activity !== 'run_test') {

    return;
  }
  record.testingUntil = Date.now() + TESTING_HOLD_MS;
  if (record.testingTimer) {
    clearTimeout(record.testingTimer);
  }
  record.testingTimer = setTimeout(() => {
    record.testingTimer = null;
    renderSessions();
  }, TESTING_HOLD_MS + 20);
}

function dropTestingTimer(record) {
  if (record?.testingTimer) {
    clearTimeout(record.testingTimer);
    record.testingTimer = null;
  }
}

function newSessionRecord(info) {
  return {
    info,
    socket: null,
    cells: [],
    logLines: [],
    unseenLogs: 0,
    editor: null,
    history: [],
    historyIndex: 0,
    // What was in the editor when ↑ left it for the history, given back by ↓.
    draft: '',
    reattached: false,
    socketOffline: false,
    panel: null,
    editorTall: false,
    logsFocused: false,
    nextOrdinal: 1,
    closing: false,
    closingForce: false,
    duplicating: false,
    hydrated: false,
    awaitingInFlight: false,
    openedAt: null,
    testingUntil: 0,
    testingTimer: null,
  };
}

// Write keys are what make ownership real: without one, this page physically
// cannot type into a session, whether or not a button is on screen.
function loadKeys() {
  try {

    return JSON.parse(localStorage.getItem('osKeys') || '{}');
  } catch (_error) {

    return {};
  }
}

function saveKey(id, key) {
  const keys = loadKeys();
  keys[id] = key;
  localStorage.setItem('osKeys', JSON.stringify(keys));
}

function forgetKey(id) {
  const keys = loadKeys();
  delete keys[id];
  localStorage.setItem('osKeys', JSON.stringify(keys));
}

function keyFor(id) {

  return loadKeys()[id] || '';
}

// Kept after a handover: not enough to type into the session, enough to close
// what this browser started.
function loadCloseKeys() {
  try {

    return JSON.parse(localStorage.getItem('osCloseKeys') || '{}');
  } catch (_error) {

    return {};
  }
}

function rememberCloseKey(id, key) {
  const keys = loadCloseKeys();
  keys[id] = key;
  localStorage.setItem('osCloseKeys', JSON.stringify(keys));
}

function forgetCloseKey(id) {
  const keys = loadCloseKeys();
  delete keys[id];
  localStorage.setItem('osCloseKeys', JSON.stringify(keys));
}

function closeKeyFor(id) {

  return keyFor(id) || loadCloseKeys()[id] || '';
}

// The desktop app reads `~/.odoo-sheller/admin.key` and posts it in. Memory,
// not localStorage: the frame is a third-party origin in WKWebView and does
// not keep one. A paste in a browser tab still lands in localStorage, and a
// correction there wins — that is how a refused native copy is overridden.
let nativeAdminKey = '';

function adminKey() {

  return localStorage.getItem('osAdminKey') || nativeAdminKey || '';
}

function authHeaders(id, {admin = false} = {}) {
  const headers = {};
  const key = id ? keyFor(id) : '';
  if (key) {
    headers['X-OS-Session-Key'] = key;
  }
  if (admin && adminKey()) {
    headers['X-OS-Admin-Key'] = adminKey();
  }

  return headers;
}

const api = {
  async get(path) {
    const response = await fetch(path);

    return check(response);
  },
  async post(path, body, headers = {}) {
    const response = await fetch(path, {
      method: 'POST',
      headers: {'content-type': 'application/json', ...headers},
      body: body === undefined ? null : JSON.stringify(body),
    });

    return check(response);
  },
  async put(path, body, headers = {}) {
    const response = await fetch(path, {
      method: 'PUT',
      headers: {'content-type': 'application/json', ...headers},
      body: JSON.stringify(body),
    });

    return check(response);
  },
  async del(path, headers = {}) {

    return check(await fetch(path, {method: 'DELETE', headers}));
  },
};

async function check(response) {
  if (response.ok) {

    return response.json();
  }
  const detail = (await response.json().catch(() => ({}))).detail || response.statusText;
  const message = typeof detail === 'string'
    ? detail
    : (detail.message || detail.recovery || detail.error || response.statusText);
  throw Object.assign(new Error(message), {status: response.status, detail});
}

function escapeHtml(value) {
  const element = document.createElement('div');
  element.textContent = value == null ? '' : String(value);

  return element.innerHTML;
}

// The page draws its own dialogs instead of calling `window.confirm`,
// `window.alert` and `window.prompt`. WKWebView shows no JavaScript dialog
// unless the host implements the WKUIDelegate panels, and wry implements only
// the file-upload and media-permission ones. Inside the desktop app every one
// of them was a no-op, and each failed differently:
//
//   - `confirm()` came back and the caller went ahead. Commit, and the
//     discard of uncommitted work, happened on a single click; this project
//     treats each of those as a confirmed act.
//   - `alert()` swallowed nine failure messages.
//   - `prompt()` returned nothing, so the admin key could not be pasted and a
//     handover gave the session away without ever showing the write key —
//     which is shown once and never again.
//
// Drawn here, they behave the same in a browser and in the app, and cannot be
// absent without being missed.
// Who a handed-over session belongs to. It was a prompt whose default was
// taken every time, and it is not a question this page can answer better
// than a constant: the key goes to whoever is given it. It still reaches
// the owner badge and the journal, so it is named rather than dropped.
const AGENT_OWNER_LABEL = 'agent';

let confirmParts = null;
// One dialog element, so overlapping calls queue rather than throw:
// `showModal()` on an already-open dialog is an InvalidStateError.
let dialogQueue = Promise.resolve();

function confirmElements() {
  if (confirmParts) {

    return confirmParts;
  }
  const dialog = document.createElement('dialog');
  dialog.className = 'confirm';
  const text = document.createElement('p');
  text.className = 'confirm-text';
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'confirm-input mono';
  const actions = document.createElement('div');
  actions.className = 'confirm-actions';
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.className = 'confirm-cancel';
  cancel.textContent = 'Cancel';
  const ok = document.createElement('button');
  ok.type = 'button';
  ok.className = 'confirm-ok';
  actions.append(cancel, ok);
  dialog.append(text, input, actions);
  document.body.appendChild(dialog);
  confirmParts = {dialog, text, input, cancel, ok};

  return confirmParts;
}

function ask(message, confirmLabel, {withCancel = true, value = null, readonly = false} = {}) {
  const run = () => new Promise((resolve) => {
    const {dialog, text, input, cancel, ok} = confirmElements();
    const prompting = value !== null;
    text.textContent = message;
    ok.textContent = confirmLabel;
    cancel.hidden = !withCancel;
    input.hidden = !prompting;
    input.value = prompting ? value : '';
    // Output, not a question: the field shows a value to take away rather
    // than one to fill in. It is still an <input> because selecting it is
    // what makes Cmd+C work when the clipboard API is refused.
    input.readOnly = readonly;
    // The answer is settled by whoever gets there first, once. Waiting for the
    // `close` event alone was the whole failure: a WebView that does not
    // deliver it leaves this promise pending, the queue below never advances,
    // and every later dialog — the admin key prompt, the error that would have
    // explained it — is swallowed in silence. The buttons answer directly now,
    // and `close` is only the way Esc arrives.
    let settled = false;
    const settle = (answer) => {
      if (settled) {

        return;
      }
      settled = true;
      cancel.removeEventListener('click', onCancel);
      ok.removeEventListener('click', onOk);
      input.removeEventListener('keydown', onKey);
      dialog.removeEventListener('close', onClose);
      if (dialog.open) {
        dialog.close();
      }
      resolve(answer ? (prompting ? input.value : true) : (prompting ? null : false));
    };
    const onCancel = () => settle(false);
    const onOk = () => settle(true);
    const onClose = () => settle(false);
    const onKey = (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        settle(true);
      }
    };
    cancel.addEventListener('click', onCancel);
    ok.addEventListener('click', onOk);
    input.addEventListener('keydown', onKey);
    // Esc closes a modal dialog on its own and lands here as a cancel.
    dialog.addEventListener('close', onClose);
    try {
      dialog.showModal();
    } catch (error) {
      // A dialog that cannot be shown must not hang the page, and must not be
      // read as consent: it answers the way Cancel does.
      console.error('dialog:', error);
      settle(false);

      return;
    }
    // Focus goes where the answer is least destructive: the field when there
    // is one to fill, Cancel when the question is yes/no.
    if (prompting) {
      input.focus();
      input.select();
      if (readonly) {
        // select() leaves the caret at the end, which scrolls a value longer
        // than the field out of sight from the left. What identifies this one
        // is at the front, so show the front.
        input.scrollLeft = 0;
      }
    } else if (withCancel) {
      cancel.focus();
    } else {
      ok.focus();
    }
  });
  // One dialog element, so overlapping calls queue rather than throw:
  // `showModal()` on an already-open dialog is an InvalidStateError. The queue
  // is only ever advanced by a settled promise, never by a pending one.
  const result = dialogQueue.then(run, run);
  dialogQueue = result.catch(() => {});

  return result;
}

function confirmDialog(message, confirmLabel = 'Continue') {

  return ask(message, confirmLabel);
}

function noticeDialog(message) {

  return ask(message, 'OK', {withCancel: false});
}

/// The value on OK, `null` on cancel — `window.prompt`'s contract, kept so the
/// callers read the same.
function promptDialog(message, value = '', confirmLabel = 'OK') {

  return ask(message, confirmLabel, {value});
}

/// Show a value and put it on the clipboard. One button, because there is no
/// answer to give: by the time this is called the thing it describes has
/// already happened, and the value is the only copy there will ever be.
///
/// Esc closes a <dialog> on the platform's own terms and no markup takes that
/// away, so Esc copies too. A clipboard that changes without being asked is a
/// smaller surprise than a write key that is gone for good.
async function copyDialog(message, value) {
  await ask(message, 'Copy', {value, withCancel: false, readonly: true});
  await copyText(value);
}

function confirmJournalExport(event) {
  const link = event.currentTarget;
  if (link.dataset.confirmed === '1') {
    // The click this handler dispatched after the answer. Let it through, so
    // the link is followed exactly the way the platform would have done it.
    delete link.dataset.confirmed;

    return;
  }
  event.preventDefault();
  confirmDialog(`${JOURNAL_UNMASKED_WARNING}\n\nContinue with export?`, 'Export')
    .then((yes) => {
      if (yes) {
        link.dataset.confirmed = '1';
        link.click();
      }
    });
}

function bindJournalExportLink(link, label) {
  link.title = JOURNAL_UNMASKED_WARNING;
  link.setAttribute('aria-label', `${label} — ${JOURNAL_UNMASKED_WARNING}`);
  link.addEventListener('click', confirmJournalExport);
}

function setOffline(offline) {
  state.offline = offline;
  document.querySelector('#offline').hidden = !offline;
}

async function request(operation) {
  try {
    const value = await operation();
    setOffline(false);

    return value;
  } catch (error) {
    if (!error.status) {
      setOffline(true);
    }
    throw error;
  }
}

function showScreen(screen) {
  state.screen = screen;
  // A card's control is not where the focus belongs once the screen has moved.
  state.cardFocus = null;
  localStorage.setItem('osScreen', screen);
  document.querySelectorAll('.screen').forEach((element) => {
    element.hidden = element.id !== `screen-${screen}`;
  });
  document.querySelectorAll('#top [data-screen]').forEach((button) => {
    button.classList.toggle('active', button.dataset.screen === screen);
  });
  if (screen === 'journals') {
    loadJournals();
  }
  if (screen === 'sessions') {
    renderSessions();
  }
}

// The identity slot: a container name locally, a build id on odoo.sh. The
// daemon sends both under `container`, so every lookup here keeps working —
// but a build id alone is opaque, and an odoo.sh database is the instance's
// own 60-character name, so display needs its own answer.
function targetLabel(info) {
  if (isRemote(info)) {

    return `${info.container} / ${info.stage || info.kind}`;
  }

  return `${info.container} / ${info.database}`;
}

// Anything that is not a local container: someone else's Odoo, so being the
// owner is not enough to write to it. Sessions from before the kind was sent
// have none, and are local.
function isRemote(info) {

  return Boolean(info.kind) && info.kind !== 'docker';
}

// What is about to be written to, for a confirmation that has to be read.
function targetForConfirm(info) {
  if (isRemote(info)) {
    const noun = info.kind === 'odoosh' ? 'build' : 'server';

    return `${info.database}\n\non ${info.stage} ${noun} ${info.container} (${info.host})`;
  }

  return info.database;
}

function sessionForContainer(container) {

  return [...state.sessions.values()].find((record) => record.info.container === container);
}

// What a session and the card it belongs to share. A container is known by its
// name; a remote card by its id. A card's name is free text, so it can equal a
// container's (`acme` twice), and a card can be renamed under a live session —
// matching by name lit the wrong card's "connected" and let Close sessions on
// one close the other's. An id does neither, and a `:` cannot be in a Docker
// name, so the two kinds of key never meet.
function cardKey(id) {

  return `card:${id}`;
}

function targetKey(info) {

  return info.target_id ? cardKey(info.target_id) : info.container;
}

function sessionsForTarget(key) {

  return [...state.sessions.values()].filter((record) => targetKey(record.info) === key);
}

// One rule for every card, whatever it is a card of: while an action on it
// waits on the instance — opening a session, probing, closing, forgetting, the
// commit switch — nothing else on it can be pressed. Opening a session with Probe
// and Forget still live beside it is how two requests end up racing for one card.
// The list the card is in is the only one drawn: a remote card is rebuilt on
// every render, and a log being read in another list would lose its selection.
function renderCard(key) {
  if (key.startsWith(cardKey('odoosh-'))) {
    renderBuilds();
  } else if (key.startsWith(cardKey('ssh-'))) {
    renderServers();
  } else {
    renderContainers();
  }
}

// Counted: two actions on one card hold it until the last of them ends, not
// until the first does.
async function whileBusy(key, work, action) {
  state.busy.set(key, {work, depth: (state.busy.get(key)?.depth || 0) + 1});
  renderCard(key);
  try {

    return await action();
  } finally {
    const held = state.busy.get(key);
    if (held.depth > 1) {
      state.busy.set(key, {...held, depth: held.depth - 1});
    } else {
      state.busy.delete(key);
    }
    renderCard(key);
  }
}

// The key that was pressed is the one that turns, so that a locked card says
// which action locked it. Open session and Start are drawn by the render that
// owns them; every other action finds its control here.
const WORK_CONTROLS = {
  probe: '.reprobe',
  close: '.close-connected',
  forget: '.forget',
  commit: '.agent-commit',
};

// What a card is waiting on, by name, or null. A start is work for as long as its
// record is not a failure; a probe says so on the card's own entry; everything
// else went through whileBusy.
function cardWork(key, probing) {
  const startup = state.startups.get(key);
  if (probing) {

    return 'probe';
  }
  if (state.busy.has(key)) {

    return state.busy.get(key).work;
  }

  return startup && !startup.failed ? 'start' : null;
}

// `inert`, not `disabled` on each button: the render sets `disabled` for its own
// reasons on every pass, and a card is reused, so a second writer would have to
// remember what to put back. Inert takes the row and the picker out of reach of
// the pointer and the keyboard and is undone by one assignment. The controls, not
// the whole row: the card's name and host stay selectable while it works.
function lockCard(card, work) {
  const busy = Boolean(work);
  card.querySelectorAll('.row button, .row .agent-commit, .picker').forEach((part) => {
    part.inert = busy;
  });
  Object.entries(WORK_CONTROLS).forEach(([name, selector]) => {
    const control = card.querySelector(selector);
    if (control) {
      control.classList.toggle('busy', work === name);
    }
  });
  // The card a form is rewriting: locked like any busy one, and dimmed as a
  // whole, so it is plain where the work is.
  card.classList.toggle('being-edited', work === 'edit');
  if (busy) {
    card.dataset.busy = 'true';
  } else {
    delete card.dataset.busy;
  }
}

// The controls on a card that can hold the focus, named by what they are rather
// than kept as nodes: a remote card is rebuilt on every render, and `inert` on a
// working card takes the focus of the key that was just pressed.
const CARD_CONTROLS = [
  '.start',
  '.reprobe',
  '.close-connected',
  '.forget',
  '.edit',
  '.agent-commit input',
  '.copy-meta',
  '.databases',
  '.database-manual',
];

// Before a render: which control on which card in this list has the focus.
function noteCardFocus(list) {
  const active = document.activeElement;
  const card = active?.closest?.('.card');
  if (!card || !list.contains(card)) {

    return;
  }
  const selector = CARD_CONTROLS.find((candidate) => active.matches(candidate));
  if (selector) {
    state.cardFocus = {key: card.dataset.container, selector};
  }
}

// After it: the focus goes back to that control as soon as it can take it again.
// A locked card cannot, so the render that releases the lock is the one that
// gives it back. Only from nowhere: focus the user has put elsewhere is theirs.
// A control just made inert still holds the focus until the browser's next
// update, so in the render that locks the card the focus is on the key that was
// pressed — nowhere the user put it.
function restoreCardFocus(list) {
  const wanted = state.cardFocus;
  if (!wanted) {

    return;
  }
  const active = document.activeElement;
  if (active && active !== document.body && !active.closest('[inert]')) {
    state.cardFocus = null;

    return;
  }
  const card = list.querySelector(`.card[data-container="${CSS.escape(wanted.key)}"]`);
  const control = card?.querySelector(wanted.selector);
  if (!control || control.disabled || control.closest('[inert]')) {

    return;
  }
  control.focus();
  if (document.activeElement === control) {
    state.cardFocus = null;
  }
}

// A card on Connect stands for a target, not for one session, and a target can
// hold several — another database locally, a second shell on the same build.
// Closing them one click at a time made the card lie about what it was showing.
async function closeSessionsForTarget(key) {
  const records = sessionsForTarget(key);
  if (!records.length) {

    return;
  }
  const container = records[0].info.container;
  const dirty = records.filter((record) => (record.info.pending_commands || 0) > 0);
  if (dirty.length) {
    const what = records.length > 1
      ? `Closing ${records.length} sessions on ${container}. Uncommitted work in ${dirty.length} of them will be discarded. Continue?`
      : 'Uncommitted work will be discarded. Continue?';
    if (!await confirmDialog(what, 'Close')) {

      return;
    }
  }
  // One question for the batch: the answer is carried into each close rather
  // than asked again per session.
  await whileBusy(key, 'close', () => Promise.allSettled(
    records.map((record) => closeSession(record.info.id, false, {confirmed: true})),
  ));
}

// Short on purpose: a database name has no fixed width, and a long one pushed
// the card's keys onto two lines. The names are on hover, in connectedTitle.
function connectedLabel(records) {

  return records.length > 1 ? `connected · ${records.length}` : 'connected';
}

function connectedTitle(records) {
  const names = records.map((record) => record.info.database || '?').join(', ');

  return records.length > 1 ? `${records.length} sessions: ${names}` : `Session on ${names}`;
}

function closeLabel(records) {

  return records.length > 1 ? `Close ${records.length} sessions` : 'Close session';
}

// --- odoo.sh builds -----------------------------------------------------
//
// Local containers are discovered; a build is entered. There is no `docker ps`
// for odoo.sh, so the only list that can exist is the one you built yourself —
// kept so a 40-character hostname is typed once, not once per session.
//
// The list is the daemon's (`~/.odoo-sheller/targets.json`), not this page's:
// a desktop-app frame does not keep localStorage. Writing a card down, changing
// it, deleting it and probing it need the admin key — each is an instruction to
// this machine to open an ssh connection — and it is asked for the first time
// one of them is refused. What stays here is only what the last probe said.

function adminHeaders() {

  return authHeaders(null, {admin: true});
}

function patchBuild(build, patch) {
  state.builds = state.builds.map((item) => (item.build === build ? {...item, ...patch} : item));
}

async function loadTargets() {
  try {
    const cards = await request(() => api.get('/api/targets'));
    // What a probe said is about now, not about the card: keep it across a
    // reload of the list, and never store it.
    const known = new Map([...state.builds, ...state.servers].map((item) => [item.id, item]));
    const withProbe = (card) => ({
      ...card,
      probe: known.get(card.id)?.probe,
      probing: known.get(card.id)?.probing,
    });
    state.builds = cards.filter((card) => card.kind === 'odoosh').map(withProbe);
    state.servers = cards.filter((card) => card.kind === 'ssh').map(withProbe);
    state.buildsError = null;
    state.serversError = null;
  } catch (error) {
    state.buildsError = error.message;
    state.serversError = error.message;
  }
  renderBuilds();
  renderServers();
}

// The build form writes a new card, or — after Edit — saves over one. A card
// follows its build: odoo.sh makes a new one on every push, with a new
// hostname, and the name is what stays. The id comes from the build, so a
// change of build is a card with a new id; the probe of the old one is not
// about it.
function buildFormElement() {

  return document.querySelector('#odoosh .odoosh-form');
}

function showBuildError(message) {
  const element = document.querySelector('.odoosh-error');
  element.hidden = !message;
  element.textContent = message || '';
}

async function saveBuildForm() {
  const form = buildFormElement();
  const name = form.querySelector('.odoosh-name').value.trim();
  const build = form.querySelector('.odoosh-build').value.trim();
  const host = form.querySelector('.odoosh-host').value.trim();
  const stage = form.querySelector('.odoosh-stage').value;
  if (!build || !host) {
    showBuildError('A build needs its id and its hostname.');

    return;
  }
  const editing = state.builds.find((item) => item.id === state.buildEditing);
  try {
    await withAdminRetry(() => (editing
      ? api.put(`/api/targets/${editing.id}`, {name, build, host, stage}, adminHeaders())
      : api.post('/api/targets', {kind: 'odoosh', name, build, host, stage}, adminHeaders())));
  } catch (error) {
    if (error.status === 422) {
      showBuildError(typeof error.detail === 'string' ? error.detail : error.message);
    } else {
      noticeDialog(`Could not save the build: ${error.message}`);
    }

    return;
  }
  resetBuildForm();
  // A card being written is done with its form, as on Cancel.
  if (!editing) {
    setComposerCollapsed('odoosh', true);
  }
  await loadTargets();
  // A new name says nothing new about the instance; a new build or host does.
  if (!editing || editing.build !== build || editing.host !== host) {
    await probeBuild(build, host);
  }
}

function resetBuildForm() {
  const form = buildFormElement();
  state.buildEditing = null;
  composerEditing('odoosh', null);
  setComposerCollapsed('odoosh', composerWasCollapsed('odoosh'), false);
  form.querySelector('.odoosh-name').value = '';
  form.querySelector('.odoosh-build').value = '';
  form.querySelector('.odoosh-host').value = '';
  form.querySelector('.odoosh-stage').value = 'production';
  showBuildError('');
}

// Cancel of a card being changed gives the form back as it was. Cancel of one
// not yet written has nothing to give back: the form folds, as it was opened.
function cancelBuildForm() {
  const editing = state.buildEditing;
  resetBuildForm();
  renderBuilds();
  if (!editing) {
    setComposerCollapsed('odoosh', true);
  }
}

// The stage a build is opened as: its card's or its own, the stricter — the
// daemon's `odoosh_stage`. A card can close a build further, never open one,
// and a build nobody states the stage of is production.
function odooshStage(declared, reported) {
  if ([declared, reported].includes('production')) {

    return 'production';
  }

  return reported || declared || 'production';
}

// A card written before builds had a stage declares none and goes by what the
// build says. Its form offers that, so a new name alone does not close the
// build further than it was; staging, the looser, never opens one either.
function buildFormStage(entry) {
  if (entry.stage) {

    return entry.stage;
  }
  const reported = (entry.probe || {}).stage;

  return reported && reported !== 'production' ? 'staging' : 'production';
}

function editBuild(entry) {
  const form = buildFormElement();
  resetBuildForm();
  state.buildEditing = entry.id;
  renderBuilds();
  composerEditing('odoosh', entry.name);
  // A change made in a folded form would be one nobody can see.
  setComposerCollapsed('odoosh', false, false);
  // A card without a name of its own is called by its build: that is not a
  // name to put in the field, or it would stay behind when the build changes.
  form.querySelector('.odoosh-name').value = entry.name === entry.build ? '' : entry.name;
  form.querySelector('.odoosh-build').value = entry.build;
  form.querySelector('.odoosh-host').value = entry.host;
  form.querySelector('.odoosh-stage').value = buildFormStage(entry);
  form.scrollIntoView({block: 'nearest'});
  form.querySelector('.odoosh-name').focus();
}

async function forgetBuild(entry) {
  try {
    await whileBusy(cardKey(entry.id), 'forget', () => withAdminRetry(
      () => api.del(`/api/targets/${entry.id}`, adminHeaders()),
    ));
  } catch (error) {
    noticeDialog(`Could not remove the build: ${error.message}`);

    return;
  }
  if (state.buildEditing === entry.id) {
    resetBuildForm();
  }
  await loadTargets();
}

// --- servers reached by ssh ----------------------------------------------
//
// A server is written down by whoever can log in, in two fields: Access, how to
// arrive as the right user, and Launch, what to run once there. Neither is run
// here: the daemon parses them against a whitelist, and what this form shows is
// what that parse says they mean — in sentences, before anything is saved,
// because the realistic way to get a wrong recipe is to paste one.

function serverFormElement() {

  return document.querySelector('#ssh .ssh-form');
}

function serverFields() {
  const form = serverFormElement();

  return {
    name: form.querySelector('.ssh-name').value.trim(),
    access: form.querySelector('.ssh-access').value.trim(),
    launch: form.querySelector('.ssh-launch').value.trim(),
    stage: form.querySelector('.ssh-stage').value,
  };
}

// An error belongs under the field it is about; a field nobody has typed in yet
// is not wrong, just empty.
function showFieldErrors(errors) {
  const fields = serverFields();
  serverFormElement().querySelectorAll('.field-error').forEach((element) => {
    const message = errors[element.dataset.field];
    const typed = Boolean(fields[element.dataset.field]);
    element.hidden = !message || !typed;
    element.textContent = message || '';
  });
}

function breakdownLine(...pieces) {
  const line = document.createElement('div');
  line.className = 'fact';
  pieces.forEach((piece) => {
    if (typeof piece === 'string') {
      line.append(piece);
    } else {
      const strong = document.createElement(piece.mono ? 'code' : 'b');
      strong.textContent = piece.text;
      line.append(strong);
    }
  });

  return line;
}

function renderBreakdown(breakdown) {
  const lines = [];
  const login = breakdown.login;
  lines.push(breakdownLine(
    login.user ? 'Logs in as ' : 'Logs in to ',
    ...(login.user ? [{text: login.user}, ' to '] : []),
    {text: `${login.host}${login.port ? `:${login.port}` : ''}`},
    ...(login.user ? [] : [", as ssh's default user"]),
    ...(breakdown.keys.length ? [' with key ', {text: breakdown.keys.join(', '), mono: true}] : []),
    ...(breakdown.jump ? [' through ', {text: breakdown.jump}] : []),
  ));
  lines.push(breakdown.become
    ? breakdownLine(
      'Then becomes ',
      {text: breakdown.become.user || 'root'},
      ' with sudo — no password, and its own home directory when -H is given',
    )
    : breakdownLine('Runs as the login user, ', {text: breakdown.runs_as || 'ssh\'s default'}));
  lines.push(breakdownLine(
    'Runs ',
    {text: breakdown.launch.argv.join(' '), mono: true},
    ...(breakdown.launch.config ? [' — config ', {text: breakdown.launch.config}] : []),
  ));
  lines.push(breakdown.database
    ? breakdownLine('Database ', {text: breakdown.database}, ' (-d in the launch)')
    : breakdownLine("Database: the server's own — whatever db_name its config says"));
  breakdown.warnings.forEach((warning) => {
    const line = breakdownLine(warning);
    line.classList.add('caution');
    lines.push(line);
  });
  const details = document.createElement('details');
  const summary = document.createElement('summary');
  summary.textContent = 'The command, assembled';
  const pre = document.createElement('pre');
  pre.textContent = breakdown.assembled;
  details.append(summary, pre);
  lines.push(details);
  serverFormElement().querySelector('.ssh-breakdown').replaceChildren(...lines);
}

function renderBreakdownNeedsKey() {
  const line = breakdownLine('The admin key is needed to check a recipe. ');
  line.classList.add('caution');
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = 'Enter admin key';
  button.addEventListener('click', async () => {
    if (await askForAdminKey()) {
      parseServerForm();
    }
  });
  line.append(button);
  serverFormElement().querySelector('.ssh-breakdown').replaceChildren(line);
}

let serverParseTimer = 0;
let serverParseSerial = 0;

function scheduleServerParse() {
  window.clearTimeout(serverParseTimer);
  serverParseTimer = window.setTimeout(parseServerForm, 350);
}

// The decoded form of what is typed, as it is typed. A stale answer is dropped:
// the last keystroke is the one that is being asked about.
async function parseServerForm() {
  const {access, launch} = serverFields();
  const breakdown = serverFormElement().querySelector('.ssh-breakdown');
  const serial = (serverParseSerial += 1);
  if (!access && !launch) {
    showFieldErrors({});
    breakdown.replaceChildren();

    return;
  }
  try {
    const result = await request(
      () => api.post('/api/targets/parse', {access, launch}, adminHeaders()),
    );
    if (serial !== serverParseSerial) {

      return;
    }
    showFieldErrors(result.ok ? {} : result.errors);
    if (result.ok) {
      renderBreakdown(result.breakdown);
    } else {
      breakdown.replaceChildren();
    }
  } catch (error) {
    if (serial !== serverParseSerial) {

      return;
    }
    if (error.status === 403) {
      renderBreakdownNeedsKey();
    } else {
      breakdown.replaceChildren(breakdownLine(`Could not check the recipe: ${error.message}`));
    }
  }
}

async function saveServerForm() {
  const fields = serverFields();
  if (!fields.name) {
    showFieldErrors({name: 'Give it a name.'});

    return;
  }
  const editing = state.serverEditing;
  try {
    await withAdminRetry(() => (editing
      ? api.put(`/api/targets/${editing}`, fields, adminHeaders())
      : api.post('/api/targets', {kind: 'ssh', ...fields}, adminHeaders())));
  } catch (error) {
    const detail = error.detail;
    if (error.status === 422 && detail?.error === 'invalid_recipe') {
      showFieldErrors({[detail.field || 'access']: detail.message});
    } else if (error.status === 422) {
      // The name is the field that can clash; a stage is a select.
      showFieldErrors({name: typeof detail === 'string' ? detail : error.message});
    } else {
      noticeDialog(`Could not save the server: ${error.message}`);
    }

    return;
  }
  resetServerForm();
  // A card being written is done with its form, as on Cancel.
  if (!editing) {
    setComposerCollapsed('ssh', true);
  }
  await loadTargets();
}

// The panel a card is written in says whether it is a new card or one being
// changed: both are the same form, and nothing else on the screen tells.
const COMPOSER_TITLES = {odoosh: 'Add a build', ssh: 'New server'};

function composerEditing(mode, name) {
  const composer = document.querySelector(COMPOSERS[mode].root).querySelector('.composer');
  composer.classList.toggle('editing', Boolean(name));
  setText(
    document.querySelector(`#${mode}-composer-title`),
    name ? `Editing ${name}` : COMPOSER_TITLES[mode],
  );
}

// The forms fold to their header, and are folded until someone opens them: most
// visits are to open a card that is already written, and a form above the
// cards is in the way of that. Each remembers its own choice — the server
// form under the key it has always used. Only an explicit choice to leave a
// form open is respected; a page that cannot keep a choice stays folded.
// Changing a card unfolds the server form for as long as it takes, and does
// not overwrite the choice.
const COMPOSERS = {
  odoosh: {root: '#odoosh', stored: 'osComposerOdooshCollapsed'},
  ssh: {root: '#ssh', stored: 'osComposerCollapsed'},
};

function composerWasCollapsed(mode) {
  try {

    return localStorage.getItem(COMPOSERS[mode].stored) !== '0';
  } catch (_error) {

    return true;
  }
}

function setComposerCollapsed(mode, collapsed, remember = true) {
  const composer = document.querySelector(COMPOSERS[mode].root).querySelector('.composer');
  const toggle = composer.querySelector('.region-toggle');
  composer.querySelector('.composer-body').hidden = collapsed;
  composer.classList.toggle('collapsed', collapsed);
  toggle.setAttribute('aria-expanded', String(!collapsed));
  toggle.title = collapsed ? 'Expand' : 'Collapse';
  if (remember) {
    try {
      localStorage.setItem(COMPOSERS[mode].stored, collapsed ? '1' : '0');
    } catch (_error) {
      // Nothing to keep it in; the fold itself already happened.
    }
  }
}

function resetServerForm() {
  const form = serverFormElement();
  state.serverEditing = null;
  composerEditing('ssh', null);
  setComposerCollapsed('ssh', composerWasCollapsed('ssh'), false);
  form.querySelector('.ssh-name').value = '';
  form.querySelector('.ssh-access').value = '';
  form.querySelector('.ssh-launch').value = '';
  form.querySelector('.ssh-stage').value = 'production';
  serverParseSerial += 1;
  showFieldErrors({});
  form.querySelector('.ssh-breakdown').replaceChildren();
}

function cancelServerForm() {
  const editing = state.serverEditing;
  resetServerForm();
  renderServers();
  if (!editing) {
    setComposerCollapsed('ssh', true);
  }
}

function editServer(entry) {
  const form = serverFormElement();
  resetServerForm();
  state.serverEditing = entry.id;
  renderServers();
  composerEditing('ssh', entry.name);
  // A change made in a folded form would be one nobody can see.
  setComposerCollapsed('ssh', false, false);
  form.querySelector('.ssh-name').value = entry.name;
  form.querySelector('.ssh-access').value = entry.access;
  form.querySelector('.ssh-launch').value = entry.launch;
  form.querySelector('.ssh-stage').value = entry.stage;
  form.scrollIntoView({block: 'nearest'});
  parseServerForm();
}

async function forgetServer(entry) {
  try {
    await whileBusy(cardKey(entry.id), 'forget', () => withAdminRetry(
      () => api.del(`/api/targets/${entry.id}`, adminHeaders()),
    ));
  } catch (error) {
    noticeDialog(`Could not remove the server: ${error.message}`);

    return;
  }
  if (state.serverEditing === entry.id) {
    resetServerForm();
  }
  await loadTargets();
}

// Builds used to be kept in this browser's localStorage. Moved to the daemon
// once, when the odoo.sh list is first opened — never at load, which would
// put an admin-key prompt in front of someone who never uses odoo.sh. An entry
// the daemon refuses is dropped; a key left unentered leaves them all for next
// time.
let migratingBuilds = false;

async function migrateBuilds() {
  if (migratingBuilds) {

    return;
  }
  let legacy = [];
  try {
    legacy = JSON.parse(localStorage.getItem('osBuilds') || '[]');
  } catch {
    legacy = [];
  }
  const entries = Array.isArray(legacy) ? legacy.filter((item) => item?.build && item?.host) : [];
  if (!entries.length) {
    localStorage.removeItem('osBuilds');

    return;
  }
  migratingBuilds = true;
  try {
    // Oldest first: the daemon lists the newest card first.
    for (const entry of entries.slice().reverse()) {
      try {
        await withAdminRetry(() => api.post(
          '/api/targets', {kind: 'odoosh', build: entry.build, host: entry.host}, adminHeaders(),
        ));
      } catch (error) {
        if (error.status !== 422) {

          return;
        }
      }
    }
    localStorage.removeItem('osBuilds');
  } finally {
    migratingBuilds = false;
    await loadTargets();
  }
}

function renderTargets() {
  // A session lives on one of three lists and its card is on whichever one is
  // showing. Redrawing only the containers left a build's connected badge
  // standing after the session was closed.
  renderContainers();
  renderBuilds();
  renderServers();
}

const CONNECT_COPY = {
  local: ['Containers', 'Pick one to probe it and start a session.'],
  odoosh: [
    'Odoo.sh builds',
    'Name it, then enter a build id and its hostname. The instance decides the rest.',
  ],
  ssh: [
    'Servers',
    'Write down how to arrive and what to run there. Nothing about a server can be discovered.',
  ],
};

function setConnectMode(mode) {
  if (!CONNECT_COPY[mode]) {
    mode = 'local';
  }
  state.connectMode = mode;
  localStorage.setItem('osConnectMode', mode);
  document.querySelectorAll('#connect-modes [data-connect-mode]').forEach((radio) => {
    radio.checked = radio.dataset.connectMode === mode;
  });
  document.querySelector('#containers').hidden = mode !== 'local';
  document.querySelector('#refresh').hidden = mode !== 'local';
  document.querySelector('#odoosh').hidden = mode !== 'odoosh';
  document.querySelector('#ssh').hidden = mode !== 'ssh';
  document.querySelector('#connect-title').textContent = CONNECT_COPY[mode][0];
  document.querySelector('#connect-lede').textContent = CONNECT_COPY[mode][1];
  if (mode === 'odoosh') {
    renderBuilds();
    migrateBuilds();
  }
  if (mode === 'ssh') {
    renderServers();
  }
}

async function probeBuild(build, host) {
  patchBuild(build, {probing: true});
  renderBuilds();
  try {
    const probe = await withAdminRetry(
      () => api.post('/api/targets/probe', {kind: 'odoosh', build, host}, adminHeaders()),
    );
    patchBuild(build, {probe, probing: false});
  } catch (error) {
    patchBuild(build, {probe: {ok: false, error: error.message}, probing: false});
  }
  renderBuilds();
}

async function probeServer(entry) {
  patchServer(entry.id, {probing: true});
  renderServers();
  try {
    const probe = await withAdminRetry(() => api.post('/api/targets/probe', {
      kind: 'ssh', access: entry.access, launch: entry.launch,
    }, adminHeaders()));
    patchServer(entry.id, {probe, probing: false});
  } catch (error) {
    patchServer(entry.id, {probe: {ok: false, error: error.message}, probing: false});
  }
  renderServers();
}

function patchServer(id, patch) {
  state.servers = state.servers.map((item) => (item.id === id ? {...item, ...patch} : item));
}

// Opening a remote target is the longest wait on this screen — ssh, then a
// registry load — and the instance's own stderr is the only honest progress, so
// it is the same record a container start uses, kept under the card's key.
async function startRemoteSession(targetId, render) {
  const key = cardKey(targetId);
  const previous = state.startups.get(key);
  if (previous?.socket) {
    previous.socket.close();
  }
  const token = newClientToken();
  state.startups.set(key, {
    database: null,
    token,
    sessionId: null,
    lines: [],
    view: [],
    pending: [],
    drain: 0,
    socket: null,
    failed: false,
    error: null,
    hydrated: false,
    pinned: true,
    scrollTop: 0,
  });
  render();
  adoptStartingSession(key);
  try {
    const info = await request(() => api.post('/api/sessions', {
      target_id: targetId,
      client_token: token,
    }));
    const opening = state.startups.get(key);
    const lines = opening
      ? (opening.lines.length ? opening.lines : opening.view)
      : [];
    stopStartup(key);
    if (info.write_key) {
      saveKey(info.id, info.write_key);
      delete info.write_key;
    }
    state.activeSession = info.id;
    attachSession(info);
    const record = state.sessions.get(info.id);
    if (record && lines.length) {
      record.logLines = (record.logLines.length
        ? mergeLogLines(lines, record.logLines)
        : lines).slice(-LOG_BUFFER);
    }
    state.activeSession = info.id;
    showScreen('sessions');
  } catch (error) {
    const startup = state.startups.get(key);
    if (startup) {
      startup.failed = true;
      startup.error = error.message;
      if (startup.socket) {
        startup.socket.close();
        startup.socket = null;
      }
    }
    render();
  }
}

// Open session on a card, whatever it is a card of. A card nobody has probed does
// not yet know which Odoo it is, and the session would run on without the card
// ever saying — so it is asked first, and a session opens only on an answer this
// tool can run; otherwise the probe's own words are on the card.
async function openRemote(kind, entry) {
  if (!entry.probe) {
    await kind.reprobe(entry);
    const probed = kind.entries().find((item) => item.id === entry.id)?.probe;
    if (!probed?.ok || !probed.supported) {

      return;
    }
  }
  await kind.start(entry);
}

function startOdooshSession(build) {

  return startRemoteSession(`odoosh-${build}`, renderBuilds);
}

function startServerSession(entry) {

  return startRemoteSession(entry.id, renderServers);
}

// The two kinds of remote card draw alike — a name, a stage, a note from the
// last probe, an Open session that waits on the instance — and differ in what
// they say about themselves and what their buttons do.
const REMOTE_KINDS = {
  odoosh: {
    template: '#odoosh-card',
    list: '#odoosh-builds',
    count: '#odoosh-count',
    noun: 'build',
    entries: () => state.builds,
    editing: () => state.buildEditing,
    error: () => state.buildsError,
    empty: 'No builds yet. Open Add a build above and enter one.',
    probing: 'probing build…',
    // The instance says what it is, and its card may say stricter.
    stage: (entry, probe) => odooshStage(entry.stage, probe.stage),
    // A card with a name of its own would otherwise not say which build it is.
    facts: (entry, probe) => [
      entry.name === entry.build ? null : `build ${entry.build}`,
      entry.host,
      ...(probe.ok ? [`Odoo ${probe.odoo_version}`, probe.db_name] : []),
    ],
    start: (entry) => startOdooshSession(entry.build),
    reprobe: (entry) => probeBuild(entry.build, entry.host),
    edit: (entry) => editBuild(entry),
    forget: (entry) => forgetBuild(entry),
    forgetKept: 'this card is the only record of its hostname here.',
    startHint: 'Open the session on this build. The instance chooses the database; there is nothing to pick.',
  },
  ssh: {
    template: '#ssh-card',
    list: '#ssh-servers',
    count: '#ssh-count',
    noun: 'server',
    entries: () => state.servers,
    editing: () => state.serverEditing,
    error: () => state.serversError,
    empty: 'No servers yet. Open New server above and write one.',
    probing: 'probing server…',
    // A human says what it is, on the card: nothing on a plain server does.
    stage: (entry) => entry.stage,
    facts: (entry, probe) => serverFacts(entry, probe),
    start: (entry) => startServerSession(entry),
    reprobe: (entry) => probeServer(entry),
    edit: (entry) => editServer(entry),
    forget: (entry) => forgetServer(entry),
    forgetKept: 'this card is the only record of how to reach it here.',
    startHint: 'Open the session on this server. The card says which user and which database.',
  },
};

function serverFacts(entry, probe) {
  const summary = entry.summary || {};
  const where = summary.destination
    ? `${summary.destination}${summary.port ? `:${summary.port}` : ''}`
    : null;
  const as = summary.runs_as ? `as ${summary.runs_as}` : null;
  const database = probe.ok ? (summary.database || probe.db_name) : summary.database;

  return [where, as, probe.ok ? `Odoo ${probe.odoo_version}` : null, database];
}

function renderBuilds() {
  renderRemoteCards(REMOTE_KINDS.odoosh);
}

function renderServers() {
  renderRemoteCards(REMOTE_KINDS.ssh);
}

function renderRemoteCards(kind) {
  const list = document.querySelector(kind.list);
  const entries = kind.entries();
  // How many are kept, beside the title of the region that keeps them.
  setText(document.querySelector(kind.count), entries.length ? `· ${entries.length}` : '');
  noteCardFocus(list);
  list.replaceChildren();
  if (!entries.length) {
    const empty = document.createElement('li');
    empty.className = 'empty';
    empty.textContent = kind.error()
      ? `Could not read the saved ${kind.noun}s: ${kind.error()}`
      : kind.empty;
    list.append(empty);

    return;
  }
  entries.forEach((entry) => {
    const fragment = document.querySelector(kind.template).content.cloneNode(true);
    const card = fragment.querySelector('.card');
    const probe = entry.probe || {};
    // The key the startup log is kept under, so appendStartupLine finds the card.
    const key = cardKey(entry.id);
    card.dataset.container = key;
    card.querySelector('.name').textContent = entry.name;

    const stage = card.querySelector('.stage');
    const stageName = kind.stage(entry, probe);
    if (stageName) {
      stage.hidden = false;
      stage.textContent = stageName;
      // Production is the one word on this screen worth interrupting for.
      stage.classList.toggle('production', stageName === 'production');
    }

    const untested = card.querySelector('.untested');
    untested.hidden = !probe.untested;
    untested.textContent = untestedLabel(probe);
    untested.title = probe.warning || '';

    const note = card.querySelector('.probe-note');
    card.querySelector('.meta').textContent = kind.facts(entry, probe).filter(Boolean).join(' · ');
    // The local card's glyph, cloned: one drawing of it in the page.
    const copy = document.querySelector('#container-card').content.querySelector('.copy-meta').cloneNode(true);
    copy.title = `Copy this ${kind.noun} as JSON — name, database, Odoo version and stage — to paste to an agent.`;
    copy.addEventListener('click', () => copyJson(copy, {
      target: entry.name,
      kind: entry.kind,
      database: entry.summary?.database || probe.db_name || null,
      odoo_version: probe.odoo_version || null,
      stage: stageName || null,
    }));
    card.querySelector('.card-facts').append(copy);
    // A recipe that no longer parses is the card's own fault, and said on it.
    const broken = entry.summary?.error;
    if (entry.probing) {
      note.textContent = kind.probing;
    } else if (broken) {
      note.textContent = broken;
      note.classList.add('error');
    } else if (probe.ok && probe.supported) {
      // The probe worked. When it also found something the config will do to
      // this launch, that stays on the card: it is what the first session would
      // otherwise find out the hard way.
      note.hidden = !probe.launch_warning;
      note.textContent = probe.launch_warning || '';
      note.classList.toggle('caution', Boolean(probe.launch_warning));
    } else {
      note.textContent = probe.error || 'not probed yet';
      note.classList.toggle('error', Boolean(probe.error));
    }

    // A card nobody has probed this load is not a bad card: Open session probes it
    // first (openRemote), so the card knows which Odoo its session is.
    card.querySelector('.start').disabled = Boolean(entry.probing) || Boolean(broken)
      || (Boolean(entry.probe) && !(probe.ok && probe.supported));
    card.querySelector('.start').addEventListener('click', () => openRemote(kind, entry));
    card.querySelector('.reprobe').addEventListener('click', () => kind.reprobe(entry));
    card.querySelector('.reprobe').disabled = Boolean(broken);
    card.querySelector('.forget').addEventListener('click', async () => {
      // The card is the only record of this target here, and there is no undo.
      const question = `Remove “${entry.name}”? Nothing on the instance changes, but ${kind.forgetKept}`;
      if (await confirmDialog(question, 'Remove')) {
        kind.forget(entry);
      }
    });
    const edit = card.querySelector('.edit');
    edit.addEventListener('click', () => kind.edit(entry));

    const open = sessionsForTarget(key);
    const connected = card.querySelector('.connected');
    const close = card.querySelector('.close-connected');
    if (open.length) {
      connected.hidden = false;
      connected.textContent = connectedLabel(open);
      connected.title = connectedTitle(open);
      close.hidden = false;
      close.textContent = closeLabel(open);
      close.title = open.length > 1
        ? `Close every session on this ${kind.noun}. Uncommitted work is discarded.`
        : `Close the session on this ${kind.noun}. Uncommitted work is discarded.`;
      close.addEventListener('click', () => closeSessionsForTarget(key));
    }

    // A session was opened with what the card says now; changing it under the
    // session would leave the card saying one thing and the session doing another.
    edit.disabled = open.length > 0;
    edit.title = open.length
      ? `Close ${open.length > 1 ? 'the sessions' : 'the session'} on this ${kind.noun} first — a session runs on what the card says now.`
      : edit.title;

    // Forgetting the card removes the only record of where this is on this
    // machine, and a live session would be left with nothing pointing at it.
    const forget = card.querySelector('.forget');
    forget.disabled = open.length > 0;
    forget.title = open.length
      ? `Close ${open.length > 1 ? 'the sessions' : 'the session'} on this ${kind.noun} first — ${kind.forgetKept}`
      : `Remove this ${kind.noun} from the list. Nothing on the instance changes.`;

    const startup = state.startups.get(key);
    const start = card.querySelector('.start');
    lockCard(card, kind.editing() === entry.id ? 'edit' : cardWork(key, entry.probing));
    // A start that failed is put away by a click on the card, as a local card
    // folds its picker. One still running is not: it ends by itself. A button
    // and the log are left alone — the log is for selecting text from.
    card.classList.toggle('start-failed', Boolean(startup?.failed));
    card.addEventListener('click', (event) => {
      if (!state.startups.get(key)?.failed || event.target.closest('button, .startup-log')) {

        return;
      }
      stopStartup(key);
      renderRemoteCards(kind);
    });
    if (startup) {
      const well = card.querySelector('.startup-log');
      start.disabled = !startup.failed;
      start.classList.toggle('busy', !startup.failed);
      start.setAttribute('aria-busy', startup.failed ? 'false' : 'true');
      start.title = startup.failed
        ? kind.startHint
        : 'Opening a session — over SSH, then Odoo loads its registry.';
      note.hidden = false;
      well.hidden = false;
      well.replaceChildren(...startup.view.map(logRow));
      well.addEventListener('scroll', () => {
        startup.pinned = isLogPinned(well);
        startup.scrollTop = well.scrollTop;
      });
      if (startup.failed && startup.error) {
        note.textContent = startup.error;
        note.classList.add('error');
      } else if (!startup.failed) {
        note.classList.remove('error');
        note.textContent = 'Connecting over SSH — Odoo is loading its registry.';
      }
    }
    list.append(card);
    if (startup) {
      // Only now is the well measurable: scrollTop on a card still in the
      // detached fragment is a silent no-op.
      restoreStartupScroll(card, startup);
    }
  });
  restoreCardFocus(list);
}

function setText(element, value) {
  // Assigning textContent replaces the text node even when the string is
  // identical: a childList mutation, a dropped selection, and a repaint for
  // nothing. There are two renders per probe, so this is worth checking.
  if (element.textContent !== value) {
    element.textContent = value;
  }
}

function buildContainerCard(name) {
  const fragment = document.querySelector('#container-card').content.cloneNode(true);
  const card = fragment.querySelector('.card');
  card.dataset.container = name;
  card.querySelector('.name').textContent = name;
  card.querySelector('.reprobe').addEventListener('click', () => probeContainer(name));
  card.querySelector('.start').addEventListener('click', () => startSession(name));
  card.querySelector('.copy-meta').addEventListener('click', (event) => {
    // The card's click puts a failed start away; this one is a copy, not that.
    event.stopPropagation();
    copyTarget(name);
  });
  // Typed into once, the field is the user's: fillPicker stops putting the
  // default back, even into a field they have just cleared.
  card.querySelector('.database-manual').addEventListener('input', (event) => {
    event.target.dataset.touched = 'true';
  });
  card.querySelector('.agent-commit').addEventListener('click', (event) => {
    // A checkbox, not a way into the picker: the card's own click must not
    // see it — neither the label's click nor the one it passes to the box.
    event.stopPropagation();
  });
  card.querySelector('.agent-commit input').addEventListener('change', () => toggleAgentCommit(name));
  card.querySelector('.close-connected').addEventListener(
    'click', () => closeSessionsForTarget(name),
  );
  card.addEventListener('click', (event) => {
    // Choosing a database or copying it is not dismissing anything.
    if (event.target.closest('.picker')) {

      return;
    }
    const opening = state.startups.get(name);
    if (opening?.failed && !event.target.closest('button, .startup-log')) {
      // A click on the card puts a failed start away — unless it is a button's:
      // Probe or Close session is pressed to look into it.
      stopStartup(name);
      renderContainers();
    }
  });
  // Bound here, not per render: the card outlives the render now, so binding
  // it there would stack a handler per probe.
  card.querySelector('.startup-log').addEventListener('scroll', () => {
    const startup = state.startups.get(name);
    if (startup) {
      startup.pinned = isLogPinned(card.querySelector('.startup-log'));
      startup.scrollTop = card.querySelector('.startup-log').scrollTop;
    }
  });

  return card;
}

// Nothing a rebuild of the image would not change, so nothing this screen can
// offer a button for. The daemon decides; this only reads the verdict.
const NOT_A_TARGET = ['no_python', 'no_odoo_bin'];

function notATarget(container) {

  return NOT_A_TARGET.includes(container.probe?.error_code);
}

// What the amber badge says: which Odoo is the one not verified, so that it is not
// read as a verdict on the probe, which has passed by the time it is shown.
function untestedLabel(probe) {
  const major = probe?.odoo_major ?? Number.parseInt(probe?.odoo_version, 10);

  return Number.isFinite(major) ? `Odoo ${major} · not verified` : 'not verified';
}

/// The card's meta line: image, the ports it answers on from here — what to type
/// after localhost — and, when the line under it is an error and so does not say
/// it, the Odoo version. Not how long it has been up: every container listed is
/// running, and the age is not something to act on.
function containerFacts(container, version) {
  const count = container.ports?.length || 0;
  const ports = count ? `${count > 1 ? 'ports' : 'port'} ${container.ports.join(', ')}` : '';
  const facts = [container.image || 'unknown image', ports, version];

  return facts.filter(Boolean).join(' · ');
}

function renderContainers() {
  const list = document.querySelector('#containers');
  const cards = state.containerCards;
  const rendered = [];
  const aside = [];
  const scrolls = [];
  noteCardFocus(list);
  state.containers.forEach((container) => {
    let card = cards.get(container.name);
    if (!card) {
      card = buildContainerCard(container.name);
      cards.set(container.name, card);
    }
    (notATarget(container) ? aside : rendered).push(card);
    // A reused card carries the last render's state, so everything the
    // template starts hidden or enabled has to be put back explicitly — the
    // picker included, which is shown exactly while there is an Odoo to start.
    card.classList.toggle('probing', Boolean(container.probing));
    setText(card.querySelector('.meta'), containerFacts(container));
    // A database to pick exists only where the probe found an Odoo to start.
    const targeted = Boolean(container.probe?.ok && container.probe?.supported);
    // The switch's tooltip follows it: the warning only while it is on. While a
    // change is out, the box shows what was asked, not what it is about to stop
    // being.
    showAgentCommit(card, Boolean(container.agentCommitWanted ?? container.agent_commit));
    // A version nothing has run on here is let through, so it is not an error:
    // a badge, and the whole sentence on hover.
    const untested = card.querySelector('.untested');
    untested.hidden = !container.probe?.untested;
    untested.textContent = untestedLabel(container.probe);
    untested.title = container.probe?.warning || '';

    const note = card.querySelector('.probe-note');
    note.classList.remove('error');
    card.classList.toggle('not-a-target', notATarget(container));
    if (!container.probe) {
      setText(note, 'probing container…');
    } else if (notATarget(container)) {
      // Not a failure to read twice: a database container beside the Odoo it
      // serves has no Python and never will. Say what it is, in grey.
      setText(note, `${container.probe.error} — not an Odoo container`);
    } else if (!container.probe.ok || !container.probe.supported) {
      setText(note, container.probe.error || 'Probe failed');
      note.classList.add('error');
    } else if (container.probe.error) {
      setText(note, container.probe.error || DATABASE_LIST_FALLBACK);
      note.classList.add('error');
      setText(card.querySelector('.meta'), containerFacts(container, `Odoo ${container.probe.odoo_version}`));
    } else {
      const config = container.probe.config ? ` · ${container.probe.config}` : '';
      setText(note, `Odoo ${container.probe.odoo_version} · Python ${container.probe.python}${config}`);
    }

    const badge = card.querySelector('.connected');
    const close = card.querySelector('.close-connected');
    const open = sessionsForTarget(container.name);
    badge.hidden = !open.length;
    close.hidden = !open.length;
    if (open.length) {
      setText(badge, connectedLabel(open));
      badge.title = connectedTitle(open);
      setText(close, closeLabel(open));
      close.title = open.length > 1
        ? 'Close every session on this container. Uncommitted work is discarded.'
        : 'Close the session on this container. Uncommitted work is discarded.';
    }

    const start = card.querySelector('.start');
    const well = card.querySelector('.startup-log');
    const startup = state.startups.get(container.name);
    card.classList.toggle('start-failed', Boolean(startup?.failed));
    lockCard(card, cardWork(container.name, container.probing));
    if (startup) {
      // A failed start may be tried again, but only on an Odoo the probe found:
      // a Refresh blanks the probe, and a re-probe can say there is none now.
      start.disabled = !startup.failed || !targeted;
      start.classList.toggle('busy', !startup.failed);
      start.setAttribute('aria-busy', startup.failed ? 'false' : 'true');
      start.title = startup.failed
        ? 'Open the session. Odoo loads its registry once; then commands are cheap.'
        : 'Opening a session — Odoo is loading its registry.';
      well.hidden = false;
      well.replaceChildren(...startup.view.map(logRow));
      if (startup.failed && startup.error) {
        setText(note, startup.error);
        note.classList.add('error');
      } else if (!startup.failed) {
        note.classList.remove('error');
        setText(note, 'Loading Odoo registry…');
      }
      scrolls.push([card, startup]);
    } else {
      start.disabled = !targeted;
      start.classList.remove('busy');
      start.setAttribute('aria-busy', 'false');
      start.title = 'Open the session. Odoo loads its registry once; then commands are cheap.';
      // Guarded: an unconditional clear is a childList mutation on every card
      // of every render, and there are two renders per probe.
      if (!well.hidden) {
        well.hidden = true;
        well.replaceChildren();
      }
    }
    // Always on the card while there is something to start: the database, and
    // the copy that hands it to an agent, are one look away, not one click.
    // Filled by every render — fillPicker keeps what the user chose — and
    // hidden, not filled, while a refresh has blanked the probe.
    card.querySelector('.picker').hidden = !targeted;
    if (targeted) {
      fillPicker(card, container);
    }
  });

  cards.forEach((card, name) => {
    if (!state.containers.some((container) => container.name === name)) {
      cards.delete(name);
    }
  });

  // The ones that are not targets go below the list, folded away. They are
  // still reachable — a probe can be wrong about an image nobody has seen —
  // but they no longer take the eye every time this screen is opened.
  const fold = foldedContainers(aside);
  const wanted = fold ? [...rendered, fold] : rendered;
  // Touch the list only when membership or order changed: re-inserting a node
  // resets the scroll position of the log well inside it.
  const same = wanted.length === list.children.length
    && wanted.every((card, index) => list.children[index] === card);
  if (!same) {
    list.replaceChildren(...wanted);
  }
  // Only now is a card that was built this render measurable: scrollTop on a
  // card that is not in the document yet is a silent no-op, which left every
  // first render showing the oldest lines instead of the newest.
  scrolls.forEach(([card, startup]) => restoreStartupScroll(card, startup));
  restoreCardFocus(list);
}

// One `<details>`, reused, so opening it survives the next probe's render.
let containerFold = null;

function foldedContainers(cards) {
  if (!cards.length) {

    return null;
  }
  if (!containerFold) {
    containerFold = document.createElement('li');
    containerFold.className = 'container-fold';
    const details = document.createElement('details');
    details.open = localStorage.getItem('osShowNonOdoo') === '1';
    details.addEventListener('toggle', () => {
      localStorage.setItem('osShowNonOdoo', details.open ? '1' : '0');
    });
    const summary = document.createElement('summary');
    const body = document.createElement('ul');
    body.className = 'container-fold-list';
    details.append(summary, body);
    containerFold.append(details);
  }
  const summary = containerFold.querySelector('summary');
  summary.textContent = cards.length === 1
    ? '1 container is not an Odoo image'
    : `${cards.length} containers are not Odoo images`;
  summary.title = 'No python3 or no odoo-bin inside — a session cannot be opened there.';
  const body = containerFold.querySelector('.container-fold-list');
  const same = cards.length === body.children.length
    && cards.every((card, index) => body.children[index] === card);
  if (!same) {
    body.replaceChildren(...cards);
  }

  return containerFold;
}

function restoreStartupScroll(card, startup) {
  const well = card.querySelector('.startup-log');
  if (!well) {

    return;
  }
  if (startup.pinned) {
    well.scrollTop = well.scrollHeight;

    return;
  }
  well.scrollTop = startup.scrollTop;
}

async function loadContainers() {
  const list = document.querySelector('#containers');
  const refresh = document.querySelector('#refresh');
  refresh.classList.add('spinning');
  if (!state.containers.length) {
    list.innerHTML = '<li class="empty">Looking for running containers…</li>';
  }
  try {
    const containers = await request(() => api.get('/api/containers'));
    const last = localStorage.getItem('osContainer');
    // Keep what the last probe said until the new one answers. Blanking it
    // rewrites every card's facts and note, and that is the text that jumps.
    const known = new Map(state.containers.map((container) => [container.name, container]));
    state.containers = containers
      .map((container) => ({
        ...container,
        probe: known.get(container.name)?.probe ?? null,
        probing: true,
      }))
      .sort((a, b) => (a.name === last ? -1 : b.name === last ? 1 : 0));
    renderContainers();
    await Promise.allSettled(state.containers.map((container) => probeContainer(container.name)));
  } catch (error) {
    list.innerHTML = `<li class="card"><p class="probe-note error">${escapeHtml(error.message)}</p></li>`;
  } finally {
    // The probes are what take the time, so it keeps turning until the last
    // one has answered rather than until `docker ps` came back.
    refresh.classList.remove('spinning');
  }
}

async function probeContainer(name) {
  const container = state.containers.find((item) => item.name === name);
  if (!container) {

    return;
  }
  container.probing = true;
  renderContainers();
  try {
    container.probe = await request(() => api.post('/api/probe', {container: name}));
  } catch (error) {
    container.probe = {ok: false, supported: false, error: error.message};
  }
  container.probing = false;
  renderContainers();
}

/// Filled by every render, so it starts from what is chosen now: a render that
/// put the default back would undo a choice made a second ago, and rebuilding
/// the list under an open dropdown would close it.
function fillPicker(card, container) {
  const picker = card.querySelector('.picker');
  const select = picker.querySelector('.databases');
  const manual = picker.querySelector('.database-manual');
  const startup = state.startups.get(container.name);
  // Optional throughout: a Refresh blanks every probe until the re-probe lands,
  // and a card mid-start is still rendered in that window.
  const databases = container.probe?.databases || [];
  const chosen = select.hidden ? manual.value.trim() : select.value;
  const kept = databases.length ? databases.includes(chosen) : Boolean(chosen);
  const preferred = startup?.database
    || (kept ? chosen : null)
    || container.probe?.db_name
    || localStorage.getItem('osDatabase')
    || databases[0];
  if (databases.length) {
    const sameList = !select.hidden
      && select.options.length === databases.length
      && databases.every((database, index) => select.options[index].value === database);
    if (!sameList) {
      select.replaceChildren();
      databases.forEach((database) => {
        select.add(new Option(database, database, false, database === preferred));
      });
    } else if (select.value !== preferred && databases.includes(preferred)) {
      select.value = preferred;
    }
    select.hidden = false;
    manual.hidden = true;
  } else {
    select.hidden = true;
    manual.hidden = false;
    if (!manual.dataset.touched && manual.value !== (preferred || '')) {
      manual.value = preferred || '';
    }
  }
}

// What a switched-on container allows, on the switch's tooltip while it is on.
const AGENT_COMMIT_WARNING = 'ADVANCED · GLOBAL — Every agent session in this container may commit, '
  + 'to any database, without asking you first — until you turn this off. '
  + 'Survives restarts. Never applies to remote targets.';

function showAgentCommit(card, on) {
  const label = card.querySelector('.agent-commit');
  label.querySelector('input').checked = on;
  label.dataset.on = String(on);
  // Off, the markup's own title: what the switch is and that off is usual.
  label.dataset.offTitle ??= label.title;
  label.title = on ? AGENT_COMMIT_WARNING : label.dataset.offTitle;
}

// Every agent session on this container may commit while it is on: a human's
// grant made ahead of time, so it takes the admin key like writing a card.
// The daemon answers with the state it now holds, and that is what is shown.
async function toggleAgentCommit(name) {
  const container = state.containers.find((item) => item.name === name);
  const card = state.containerCards.get(name);
  if (!container || !card) {

    return;
  }
  const path = `/api/agent-commit/${encodeURIComponent(name)}`;
  // The lock redraws the card at once; without this the redraw put the old state
  // back on the box just ticked, which read as a refused click.
  container.agentCommitWanted = !container.agent_commit;
  await whileBusy(name, 'commit', async () => {
    try {
      const answer = await withAdminRetry(() => (container.agent_commit
        ? api.del(path, adminHeaders())
        : api.put(path, {}, adminHeaders())));
      container.agent_commit = answer.on;
    } catch (error) {
      noticeDialog(`Could not change "agents may commit" on ${name}: ${error.message}`);
    } finally {
      delete container.agentCommitWanted;
    }
  });
  // The render the lock ends with has already drawn the answer; this is for a
  // card the render did not reach.
  showAgentCommit(card, Boolean(container.agent_commit));
}

/// The target as an agent needs to be told it: which container, which
/// database, and the Odoo version its idioms have to match. Typed by hand this
/// is transcription, and a name like `integra_db_19_presta` is where that goes
/// wrong. Everything else the probe found — image, status, config path — says
/// nothing about how to work in the session, so it stays on the card.
function copyTarget(name) {
  const container = state.containers.find((item) => item.name === name);
  const card = document.querySelector(`.card[data-container="${CSS.escape(name)}"]`);
  if (!container || !card) {

    return;
  }
  const select = card.querySelector('.databases');
  const manual = card.querySelector('.database-manual');
  // Read exactly the way startSession reads it, or the copy would name a
  // database the Start button beside it would not have used.
  const database = select.hidden ? manual.value.trim() : select.value;
  copyJson(card.querySelector('.copy-meta'), {
    container: name,
    database,
    odoo_version: container.probe?.odoo_version || null,
  });
}

function copyJson(button, target) {
  copyText(JSON.stringify(target));
  // A clipboard leaves no mark on the screen, so the glyph says it happened.
  // Only the flag moves: both glyphs are in the markup and the stylesheet
  // chooses, so nothing here can lose the icon.
  button.dataset.flash = 'copied';
  window.setTimeout(() => {
    if (button.dataset.flash !== 'copied') {

      return;
    }
    button.dataset.flash = '';
  }, 900);
}

// Opaque and per-attempt: the id the POST will return is unknowable until it
// returns, so the client names its own request and the daemon echoes it back.
function newClientToken() {
  if (window.crypto?.randomUUID) {

    return window.crypto.randomUUID();
  }

  return `pt-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function stopStartup(name) {
  const startup = state.startups.get(name);
  if (startup?.drain) {
    cancelAnimationFrame(startup.drain);
  }
  if (startup?.socket) {
    startup.socket.close();
  }
  state.startups.delete(name);
}

function mergeLogLines(fetched, live) {
  if (!live.length) {

    return fetched.slice();
  }
  if (!fetched.length) {

    return live.slice();
  }
  let overlap = 0;
  const max = Math.min(fetched.length, live.length);
  for (let k = max; k > 0; k -= 1) {
    if (fetched.slice(-k).every((line, i) => line === live[i])) {
      overlap = k;
      break;
    }
  }

  return fetched.concat(live.slice(overlap));
}

function enqueueStartupLine(name, line) {
  const startup = state.startups.get(name);
  if (!startup || startup.failed) {

    return;
  }
  startup.pending.push(line);
  if (!startup.drain) {
    startup.drain = requestAnimationFrame(() => drainStartupLog(name));
  }
}

function drainStartupLog(name) {
  const startup = state.startups.get(name);
  if (!startup) {

    return;
  }
  startup.drain = 0;
  const burst = startup.pending.length;
  const take = Math.max(1, Math.min(8, Math.ceil(burst / 60)));
  for (let i = 0; i < take; i += 1) {
    const line = startup.pending.shift();
    if (line === undefined) {

      break;
    }
    startup.view.push(line);
    appendStartupLine(name, line);
  }
  if (startup.pending.length) {
    startup.drain = requestAnimationFrame(() => drainStartupLog(name));
  }
}

function appendStartupLine(name, line) {
  const card = document.querySelector(`.card[data-container="${CSS.escape(name)}"]`);
  const well = card?.querySelector('.startup-log');
  if (!well) {

    return;
  }
  well.hidden = false;
  const pinned = isLogPinned(well);
  well.append(logRow(line));
  if (pinned) {
    well.scrollTop = well.scrollHeight;
  }
}

function connectStartupSocket(name, sessionId) {
  const startup = state.startups.get(name);
  if (!startup) {

    return;
  }
  if (startup.socket) {
    startup.socket.close();
  }
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const startupSocket = new WebSocket(`${protocol}//${location.host}/ws/sessions/${sessionId}`);
  startup.socket = startupSocket;
  const live = [];
  startupSocket.addEventListener('message', (event) => {
    const current = state.startups.get(name);
    if (current !== startup) {

      return;
    }
    const message = JSON.parse(event.data);
    if (message.kind !== 'stderr') {

      return;
    }
    live.push(message.line);
    if (startup.hydrated) {
      startup.lines.push(message.line);
      enqueueStartupLine(name, message.line);
    }
  });
  request(() => api.get(`/api/sessions/${sessionId}/logs?tail=2000`))
    .then((tail) => {
      if (state.startups.get(name) !== startup) {

        return;
      }
      startup.lines = mergeLogLines(tail.lines || [], live);
      startup.lines.forEach((line) => enqueueStartupLine(name, line));
      startup.hydrated = true;
    })
    .catch(() => {
      if (state.startups.get(name) !== startup) {

        return;
      }
      startup.lines = live.slice();
      startup.lines.forEach((line) => enqueueStartupLine(name, line));
      startup.hydrated = true;
    });
}

function watchStartupFromEvent(info) {
  const startup = state.startups.get(targetKey(info));
  if (!startup || startup.failed || startup.sessionId) {

    return;
  }
  // Container and database do not identify a session — a container may hold
  // several, and an agent can be opening the same target right now. Matching on
  // the target adopted the agent's stream and left our own session looking
  // reattached. The token is the only thing that says "this one is ours".
  if (!startup.token || startup.token !== info.client_token) {

    return;
  }
  startup.sessionId = info.id;
  connectStartupSocket(targetKey(info), info.id);
}

async function adoptStartingSession(name) {
  const deadline = Date.now() + 90_000;
  while (Date.now() < deadline) {
    const startup = state.startups.get(name);
    if (!startup || startup.failed || startup.sessionId) {

      return;
    }
    try {
      const sessions = await request(() => api.get('/api/sessions'));
      const match = (sessions || []).find((info) => (
        info.client_token === startup.token
        && info.state === 'starting'
        && !state.sessions.has(info.id)
      ));
      if (match) {
        watchStartupFromEvent(match);

        return;
      }
    } catch (_error) {
      // The registry socket can still attach the stream.
    }
    await new Promise((resolve) => window.setTimeout(resolve, 50));
  }
}

// Only whoever called POST /api/sessions sees the exception. A page that
// adopted the stream from `session_starting` learns the outcome here or not at
// all — the session simply stops being listed.
function failStartupById(sessionId, reason) {
  for (const [name, startup] of state.startups) {
    if (startup.sessionId !== sessionId || startup.failed) {
      continue;
    }
    startup.failed = true;
    startup.error = reason || 'the session failed to start';
    if (startup.socket) {
      startup.socket.close();
      startup.socket = null;
    }
    renderTargets();

    return name;
  }

  return null;
}

function startupOwns(info) {
  const startup = state.startups.get(targetKey(info));

  return Boolean(startup && startup.sessionId === info.id && !startup.failed);
}

async function startSession(name) {
  const container = state.containers.find((item) => item.name === name);
  const card = document.querySelector(`.card[data-container="${CSS.escape(name)}"]`);
  const note = card.querySelector('.probe-note');
  const select = card.querySelector('.databases');
  const manual = card.querySelector('.database-manual');
  // The odoo-bin to start comes from the probe, and the picker's database is
  // only true of an Odoo the probe found.
  if (!container?.probe?.ok || !container.probe.supported) {
    note.textContent = 'Probe the container first: there is no Odoo here to start yet.';
    note.classList.add('error');

    return;
  }
  const database = select.hidden ? manual.value.trim() : select.value;
  if (!database) {
    note.textContent = 'Enter a database name.';
    note.classList.add('error');

    return;
  }
  const previous = state.startups.get(name);
  if (previous?.socket) {
    previous.socket.close();
  }
  const token = newClientToken();
  state.startups.set(name, {
    database,
    token,
    sessionId: null,
    lines: [],
    view: [],
    pending: [],
    drain: 0,
    socket: null,
    failed: false,
    error: null,
    hydrated: false,
    pinned: true,
    scrollTop: 0,
  });
  renderContainers();
  adoptStartingSession(name);
  try {
    const info = await request(() => api.post('/api/sessions', {
      container: name,
      database,
      odoo_bin: container.probe.odoo_bin,
      config: container.probe.config,
      client_token: token,
    }));
    const opening = state.startups.get(name);
    const lines = opening
      ? (opening.lines.length ? opening.lines : opening.view)
      : [];
    stopStartup(name);
    if (info.write_key) {
      saveKey(info.id, info.write_key);
      delete info.write_key;
    }
    state.activeSession = info.id;
    localStorage.setItem('osContainer', name);
    localStorage.setItem('osDatabase', database);
    attachSession(info);
    const record = state.sessions.get(info.id);
    if (record && lines.length) {
      record.logLines = (record.logLines.length
        ? mergeLogLines(lines, record.logLines)
        : lines).slice(-LOG_BUFFER);
    }
    state.activeSession = info.id;
    showScreen('sessions');
  } catch (error) {
    const startup = state.startups.get(name);
    if (startup) {
      startup.failed = true;
      startup.error = error.message;
      if (startup.socket) {
        startup.socket.close();
        startup.socket = null;
      }
    }
    renderContainers();
  }
}

function attachSession(info, reattached = false) {
  // The registry broadcast for a session this page opened itself arrives before
  // the POST response does. Attaching twice would leave two sockets on one
  // session, so the second call only refreshes what it knows.
  const existing = state.sessions.get(info.id);
  if (existing) {
    existing.info = {...existing.info, ...info};
    noteTesting(existing, existing.info.activity);
    renderTargets();
    renderSessions();

    return;
  }
  const record = newSessionRecord(info);
  record.reattached = reattached;
  if (!reattached) {
    record.openedAt = Date.now();
  }
  state.sessions.set(info.id, record);
  state.activeSession ||= info.id;
  noteTesting(record, info.activity);
  connectSocket(info.id);
  renderTargets();
  renderSessions();
}

function cellsFromHistory(data, previous) {
  // Ordinal, not uid: a live cell becomes restored-<id> on hydrate, and a
  // watcher refetch must not undo a card the human already opened or shut.
  const folds = new Map();
  for (const cell of previous || []) {
    if (!cell.boundary && cell.ordinal) {
      folds.set(cell.ordinal, cell.collapsed);
    }
  }
  const cells = [];
  const entries = data.entries || [];
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const entry = entries[index];
    if (entry.kind === 'exec') {
      cells.push({
        uid: `restored-${entry.id}`,
        ordinal: entry.ordinal,
        collapsed: folds.has(entry.ordinal)
          ? folds.get(entry.ordinal)
          : Boolean(entry.actor && entry.actor.kind === 'agent'),
        code: entry.code,
        status: entry.status,
        at: Date.parse(entry.ts) || null,
        started: 0,
        elapsed: entry.result?.duration || 0,
        result: entry.result,
        abandoned: Boolean(entry.abandoned),
        actor: entry.actor,
      });
    } else if (
      entry.kind === 'commit'
      || entry.kind === 'rollback'
      || entry.kind === 'owner_changed'
      || entry.kind === 'policy_changed'
    ) {
      cells.push({
        boundary: entry.kind,
        from: entry.from,
        to: entry.to,
        allowCommit: entry.allow_commit,
      });
    }
  }

  return cells;
}

function applyHistory(record, data) {
  const opened = data.session && data.session.opened_at;
  if (opened) {
    const start = Date.parse(opened);
    if (!Number.isNaN(start)) {
      record.openedAt = start;
    }
  }
  record.history = data.history || [];
  record.historyIndex = record.history.length;
  const execs = (data.entries || []).filter((entry) => entry.kind === 'exec');
  record.nextOrdinal = execs.length + 1;
  record.cells = cellsFromHistory(data, record.cells);
  record.hydrated = true;
  record.awaitingInFlight = execs.some((entry) => entry.status === 'running');
  if (Array.isArray(data.logs) && data.logs.length) {
    record.logLines = data.logs.flatMap((row) => {
      const line = row && row.line;

      return typeof line === 'string' && line ? [line] : [];
    });
  }
}

async function loadSessionHistory(id, {withLogs = true} = {}) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  record.historyTicket = (record.historyTicket || 0) + 1;
  const ticket = record.historyTicket;
  if (record.info.state === 'busy') {
    record.awaitingInFlight = true;
  }
  try {
    const data = await request(
      () => api.get(`/api/sessions/${id}/history${withLogs ? '?logs=true' : ''}`),
    );
    if (record.historyTicket !== ticket || !state.sessions.has(id)) {

      return;
    }
    applyHistory(record, data);
  } catch (_error) {
    // Leave the feed empty; renderFeed shows the journal link until hydrate.
  }
  if (record.historyTicket !== ticket || !state.sessions.has(id)) {

    return;
  }
  if (withLogs && !record.logLines.length) {
    try {
      const tail = await request(() => api.get(`/api/sessions/${id}/logs?tail=2000`));
      if (record.historyTicket !== ticket || !state.sessions.has(id)) {

        return;
      }
      record.logLines = (tail.lines || []).slice(-LOG_BUFFER);
    } catch (_error) {
      // Live WS stderr can still fill the panel after this.
    }
  }
  record.unseenLogs = 0;
  renderSessions();
}

function connectSocket(id) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = new WebSocket(`${protocol}//${location.host}/ws/sessions/${id}`);
  record.socket = socket;
  socket.addEventListener('open', () => {
    record.socketOffline = false;
    renderSessions();
  });
  socket.addEventListener('message', (event) => {
    const message = JSON.parse(event.data);
    const current = state.sessions.get(id);
    if (!current) {

      return;
    }
    if (message.kind === 'state') {
      current.info.state = message.state;
      current.info.activity = message.activity ?? null;
      if (message.state !== 'busy') {
        current.info.test_progress = null;  // the daemon clears it here too
      }
      noteTesting(current, current.info.activity);
      if (message.state === 'dead') {
        maybeLoadDeadCause(id, current);
      }
      if (message.state === 'ready' && current.awaitingInFlight) {
        loadSessionHistory(id);
      } else if (message.state === 'ready' && !keyFor(id)) {
        // Watching someone else's session: pull the command that just finished.
        loadSessionHistory(id, {withLogs: false});
      }
    } else if (message.kind === 'owner') {
      current.info.owner = message.owner;
    } else if (message.kind === 'policy') {
      current.info.allow_commit = message.allow_commit;
      current.info.commit_grant = message.commit_grant ?? null;
    } else if (message.kind === 'test_progress') {
      // One event per test, not per log line — but a module still has
      // hundreds, so only the card is redrawn, never the feed under it.
      current.info.test_progress = message.progress;
      renderTestRun(current.panel, current);

      return;
    } else if (message.kind === 'stderr') {
      // Odoo emits a few hundred lines just starting up. Append the one line
      // instead of re-rendering tabs, panel and the whole cell feed per line.
      pushLogLine(current, message.line);
      appendLogLine(current, message.line);

      return;
    }
    renderSessions();
  });
  socket.addEventListener('close', () => {
    const current = state.sessions.get(id);
    if (!current || current.socket !== socket) {

      return;
    }
    current.socketOffline = true;
    renderSessions();
    // A socket that never comes back leaves the card telling yesterday's
    // story: the state transition that ended the last command, the stderr
    // that followed it, and the death of the process are all delivered here
    // and nowhere else. The registry socket already retries the same way.
    window.setTimeout(() => {
      if (state.sessions.get(id) !== current || current.socket !== socket) {

        return;
      }
      connectSocket(id);
      resyncSession(id);
    }, 3000);
  });
}

// What happened while the socket was down was never delivered, so the card is
// rebuilt from the daemon rather than from the last message it happened to see.
async function resyncSession(id) {
  try {
    const sessions = await request(() => api.get('/api/sessions'));
    const record = state.sessions.get(id);
    if (!record) {

      return;
    }
    const info = sessions.find((item) => item.id === id);
    if (!info) {
      // Gone while we were not listening. `forgetSession` is what every other
      // path uses for that, and it takes the tab with it.
      forgetSession(id);

      return;
    }
    record.info = {...record.info, ...info};
    noteTesting(record, record.info.activity);
    // The `ready` that fetches the feed may be among what was missed. The same
    // pages as there: an owner's own running cell is not to be rebuilt.
    if (record.awaitingInFlight || !keyFor(id)) {
      loadSessionHistory(id, {withLogs: false});
    }
    renderSessions();
  } catch (_error) {
    // The standing offline banner is the retry signal.
  }
}

function renderSessions() {
  // No exponent on zero: "Sessions" with nothing after it is the empty state,
  // and a nought hanging off the word only looks like one more thing to read.
  const count = document.querySelector('#session-count');
  count.textContent = state.sessions.size;
  count.hidden = state.sessions.size === 0;
  const tabs = document.querySelector('#session-tabs');
  const panels = document.querySelector('#session-panels');
  const list = document.createElement('div');
  list.className = 'session-tab-list';

  state.sessions.forEach((record, id) => {
    const tab = document.createElement('button');
    tab.className = `session-tab mono${id === state.activeSession ? ' active' : ''}`;
    tab.title = 'Show this session.';
    tab.append(targetLabel(record.info));
    if (sessionIsTesting(record)) {
      const lamp = document.createElement('span');
      lamp.className = 'tab-lamp';
      lamp.title = 'A test is running.';
      tab.append(lamp);
    }
    if (record.closing) {
      // Closing waits for the bootstrap to read the frame, which it only does
      // between commands — say so instead of leaving a tab that ignores clicks.
      const pending = document.createElement('span');
      pending.className = 'tab-closing';
      pending.textContent = record.closingForce ? 'killing…' : 'closing…';
      tab.append(pending);
    } else {
      const close = document.createElement('span');
      close.className = 'tab-close';
      close.textContent = '×';
      close.title = 'Close session (⌥-click to force kill)';
      close.addEventListener('click', (event) => {
        event.stopPropagation();
        closeSession(id, event.altKey);
      });
      tab.append(close);
    }
    tab.addEventListener('click', () => {
      state.activeSession = id;
      renderSessions();
    });
    list.append(tab);
  });
  tabs.replaceChildren(list);
  // An empty tab strip is still a 32px bar with its own background and
  // bottom rule — with no tabs in it, that reads as a stray line hanging
  // under the toolbar rather than as a tab strip. Hide it instead.
  tabs.hidden = state.sessions.size === 0;

  const id = state.activeSession;
  const record = id ? state.sessions.get(id) : null;
  if (!record) {
    panels.replaceChildren();
    if (state.sessions.size === 0) {
      // Same slot and treatment as the "Containers" / "Journals" heading on
      // the other two screens, not a message stranded in the middle of an
      // empty pane.
      const heading = document.createElement('h1');
      heading.textContent = 'Sessions';
      const empty = document.createElement('p');
      empty.textContent = 'No sessions yet — open one from Connect.';
      panels.append(heading, empty);
    }

    return;
  }
  if (!record.panel) {
    const fragment = document.querySelector('#session-panel').content.cloneNode(true);
    record.panel = fragment.querySelector('.session');
    bindSessionPanel(record.panel, id, record);
    createEditor(record.panel, id, record);
  } else {
    bindSessionPanel(record.panel, id, record);
  }
  // Re-inserting the panel blurs CodeMirror. Only move it when the active
  // session actually changed (or the panel is new).
  if (record.panel.parentNode !== panels) {
    panels.replaceChildren(record.panel);
    record.editor?.refresh();
  }
}

function bindSessionPanel(panel, id, record) {
  panel.dataset.session = id;
  panel.querySelector('.target').textContent = targetLabel(record.info);
  panel.querySelector('.odoo').textContent = `Odoo ${record.info.odoo || 'loading'}`;
  const sessionId = panel.querySelector('.session-id');
  sessionId.setAttribute('aria-label', `Copy session id ${id}`);
  if (sessionId.dataset.flash !== 'copied') {
    sessionId.textContent = `session ${id}`;
  }
  paintSessionAge(record);
  const testing = sessionIsTesting(record);
  const badge = panel.querySelector('.state');
  const label = testing ? 'testing' : record.info.state;
  badge.textContent = record.socketOffline ? `${label} · socket offline` : label;
  const badgeClasses = ['state', 'badge', testing ? 'testing' : record.info.state];
  if (record.socketOffline) {
    badgeClasses.push('offline');
  }
  badge.className = badgeClasses.join(' ');
  panel.querySelector('.socket-offline').hidden = !record.socketOffline;
  maybeLoadDeadCause(id, record);
  renderDeadCause(panel, record);
  // Keys stay in the grid. Disabled is the refusal, not a missing button —
  // hiding one makes the whole row jump.
  // Ownership is decided by whether this browser holds the write key, not by
  // which buttons are on screen.
  const owner = record.info.owner || {kind: 'human', label: 'browser'};
  const owned = Boolean(keyFor(id));
  const ownerBadge = panel.querySelector('.owner-badge');
  ownerBadge.hidden = owner.kind === 'human' && owned;
  // The daemon names a label-less owner after its kind now, but sessions
  // opened by an older one are still live and their journals are on disk.
  // A badge is the wrong place to find that out.
  const who = owner.label || owner.kind;
  ownerBadge.textContent = owned ? `${owner.kind} · ${who}` : `watching · ${who}`;
  ownerBadge.className = `owner-badge badge ${owner.kind}`;
  panel.classList.toggle('observer', !owned);
  const grant = panel.querySelector('.grant-commit');
  const access = panel.querySelector('.grant-access');
  const interrupt = panel.querySelector('.interrupt');
  // Locally a human owner may commit at will, so this latch is an agent gate.
  // On someone else's instance the flag gates the human too — they grant it to
  // themselves the same way they grant it to an agent. On production it is a
  // human's alone: they type the instance's name, and it is for one commit. An
  // agent's session is handed back first, and the human commits.
  const remote = isRemote(record.info);
  const production = record.info.stage === 'production';
  const human = owner.kind === 'human';
  grant.disabled = production ? !human : !(owner.kind === 'agent' || remote);
  grant.title = production
    ? (human
      ? 'Grant commit — Production. You will be asked to type its name, and the grant is for one commit.'
      : 'Grant commit — An agent never writes to production. Take the session back, then grant it yourself.')
    : 'Grant commit — Let this session write to the database.';
  grant.setAttribute('aria-pressed', record.info.allow_commit ? 'true' : 'false');
  panel.classList.toggle('production-grant', production && Boolean(record.info.allow_commit));
  access.setAttribute('aria-pressed', owner.kind === 'agent' ? 'true' : 'false');
  access.title = owner.kind === 'agent'
    ? 'Grant access — Take ownership back from the agent.'
    : 'Grant access — Hand this session to an agent. You keep watching; you stop typing.';
  interrupt.disabled = record.info.state !== 'busy';

  const accepting = record.info.state === 'ready' && owned;
  const rollback = panel.querySelector('.rollback');
  const commit = panel.querySelector('.commit');
  rollback.disabled = !accepting;
  // Offering a Commit the daemon will refuse is worse than not offering it.
  commit.disabled = !accepting || (remote && !record.info.allow_commit);
  commit.title = production
    ? (record.info.allow_commit
      ? 'Commit — Writes the open transaction to production. Once: the grant is spent.'
      : 'Commit — Not granted. Use Grant commit and type the name; it is for one commit.')
    : remote && !record.info.allow_commit
      ? 'Commit — Not granted for this instance yet. Use Grant commit first.'
      : 'Commit — Write the open transaction to the database.';
  panel.querySelector('.close').disabled = !!record.closing;
  panel.querySelector('.kill').disabled = record.closing && record.closingForce;
  const neu = panel.querySelector('.new');
  neu.disabled = !!record.duplicating;
  neu.classList.toggle('busy', !!record.duplicating);
  neu.setAttribute('aria-busy', record.duplicating ? 'true' : 'false');
  neu.title = record.duplicating
    ? 'Opening a session — Odoo is loading its registry.'
    : 'New — Open another session on the same container and database. Stay on this tab.';
  panel.querySelector('.editor-pane').classList.toggle('locked', !accepting);
  setText(panel.querySelector('.editor-label .hint'), editorHint(record, accepting));
  panel.classList.toggle('editor-tall', record.editorTall);
  const height = panel.querySelector('.editor-height');
  height.textContent = record.editorTall ? 'shorter' : 'taller';
  height.title = record.editorTall
    ? 'Return the editor to normal height.'
    : 'Double the editor height.';
  if (!panel.dataset.bound) {
    panel.dataset.bound = 'true';
    sessionId.addEventListener('click', () => {
      copyText(id);
      sessionId.dataset.flash = 'copied';
      sessionId.textContent = 'copied';
      window.setTimeout(() => {
        if (sessionId.dataset.flash !== 'copied') {

          return;
        }
        sessionId.dataset.flash = '';
        sessionId.textContent = `session ${id}`;
      }, 900);
    });
    panel.querySelector('.interrupt').addEventListener('click', () => interruptSession(id));
    panel.querySelector('.rollback').addEventListener('click', () => transaction(id, 'rollback'));
    panel.querySelector('.commit').addEventListener('click', () => transaction(id, 'commit'));
    panel.querySelector('.close').addEventListener('click', () => closeSession(id, false));
    panel.querySelector('.kill').addEventListener('click', () => closeSession(id, true));
    panel.querySelector('.new').addEventListener('click', () => duplicateSession(id));
    panel.querySelector('.grant-access').addEventListener('click', () => {
      const current = record.info.owner || {kind: 'human'};
      if (keyFor(id) && current.kind === 'human') {
        handOver(id);
      } else {
        takeBack(id);
      }
    });
    panel.querySelector('.grant-commit').addEventListener('click', () => {
      grantCommit(id, !Boolean(record.info.allow_commit));
    });
    panel.querySelector('.editor-height').addEventListener('click', () => {
      record.editorTall = !record.editorTall;
      panel.classList.toggle('editor-tall', record.editorTall);
      panel.querySelector('.editor-height').textContent =
        record.editorTall ? 'shorter' : 'taller';
      panel.querySelector('.editor-height').title = record.editorTall
        ? 'Return the editor to normal height.'
        : 'Double the editor height.';
      record.editor?.refresh();
    });
    panel.querySelector('.feed-fold').addEventListener('click', () => {
      const collapse = execCells(record).some((cell) => !cell.collapsed);
      execCells(record).forEach((cell) => {
        cell.collapsed = collapse;
      });
      renderFeed(panel.querySelector('.feed'), id, record);
      record.editor?.refresh();
    });
    bindLogs(panel, record);
  }
  renderLogs(panel, record);
  renderTestRun(panel, record);
  renderFeed(panel.querySelector('.feed'), id, record);
}

// How far the running test has got. The daemon counts Odoo's own `Starting …`,
// `FAIL:`, `ERROR:` and `skipped` lines; this only draws what it was told.
function renderTestRun(panel, record) {
  const box = panel?.querySelector('.test-run');
  if (!box) {

    return;
  }
  const progress = record.info.test_progress;
  box.hidden = !progress;
  if (!progress) {
    box.replaceChildren();

    return;
  }
  // Odoo set above INFO logs no `Starting` line at all: say so rather than
  // leave a card that looks stuck on nothing.
  const now = progress.current
    ? `now: ${escapeHtml(progress.current)}`
    : 'no test started yet — Odoo logs each one at INFO';
  box.innerHTML = `
    <div class="test-run-head">
      <span class="test-run-spec mono">${escapeHtml(progress.spec)}</span>
      <span class="test-run-elapsed mono"></span>
    </div>
    <div class="test-run-now mono">${now}</div>
    <div class="test-run-counts mono">
      <span>started ${progress.started}</span>
      <span class="${progress.failures ? 'bad' : ''}">✗ ${progress.failures} fail</span>
      <span class="${progress.errors ? 'bad' : ''}">! ${progress.errors} error</span>
      <span>⏭ ${progress.skipped} skipped</span>
    </div>`;
  paintTestRunElapsed(record);
}

function paintTestRunElapsed(record) {
  const elapsed = record.panel?.querySelector('.test-run-elapsed');
  const progress = record.info.test_progress;
  if (!elapsed || !progress) {

    return;
  }
  elapsed.textContent = `${Math.max(0, Math.floor(Date.now() / 1000 - progress.started_at))}s`;
}

function createEditor(panel, id, record) {
  const oldValue = record.editor ? record.editor.getValue() : '';
  const editor = CodeMirror(panel.querySelector('.editor'), {
    value: oldValue,
    mode: 'python',
    theme: 'pytunnel',
    lineNumbers: true,
    indentUnit: 4,
    tabSize: 4,
    indentWithTabs: false,
    lineWrapping: true,
    extraKeys: {
      'Cmd-Enter': () => runCommand(id),
      'Ctrl-Enter': () => runCommand(id),
      // Spaces, as the indent after a colon is. CodeMirror's own Tab types a real
      // tab, and Python refuses the mix of the two with a TabError.
      Tab: (instance) => (instance.somethingSelected()
        ? instance.indentSelection('add')
        : instance.execCommand('insertSoftTab')),
      'Shift-Tab': 'indentLess',
      Up: (instance) => historyMove(record, instance, -1),
      Down: (instance) => historyMove(record, instance, 1),
    },
  });
  record.editor = editor;
}

// ↑ and ↓ at the edges of the buffer walk the commands sent, the newest last.
// One past the newest is the draft: what was being written when ↑ left it, kept
// so that ↓ brings it back rather than an empty editor.
function historyMove(record, editor, direction) {
  const cursor = editor.getCursor();
  const atStart = direction < 0 && cursor.line === 0 && cursor.ch === 0;
  const lastLine = editor.lineCount() - 1;
  const atEnd = direction > 0 && cursor.line === lastLine &&
    cursor.ch === editor.getLine(lastLine).length;
  if ((!atStart && direction < 0) || (!atEnd && direction > 0) || !record.history.length) {
    editor.execCommand(direction < 0 ? 'goLineUp' : 'goLineDown');

    return;
  }
  // Below the newest there is nothing: ↓ out of habit must not clear the draft.
  if (direction > 0 && record.historyIndex === record.history.length) {

    return;
  }
  const next = Math.max(0, Math.min(
    record.history.length,
    record.historyIndex + direction,
  ));
  // Above the oldest there is nothing either; the entry, and any edit to it, stay.
  if (next === record.historyIndex) {

    return;
  }
  if (record.historyIndex === record.history.length) {
    record.draft = editor.getValue();
  }
  record.historyIndex = next;
  editor.setValue(next === record.history.length ? record.draft : record.history[next]);
  editor.setCursor(direction < 0 ? {line: 0, ch: 0} : {
    line: editor.lineCount() - 1,
    ch: editor.getLine(editor.lineCount() - 1).length,
  });
}

// Re-run sends the code as it stands; this one hands it back to the editor
// instead, which is the difference between repeating a command and working
// from it. The log is folded away if it had taken the pane, because the editor
// it is about to replace is the thing being asked for.
function editInEditor(id, code) {
  const record = state.sessions.get(id);
  if (!record?.editor) {

    return;
  }
  if (record.logsFocused) {
    record.logsFocused = false;
    renderSessions();
  }
  record.editor.setValue(code);
  record.editor.focus();
  record.editor.setCursor(record.editor.lineCount(), 0);
  record.editor.refresh();
}

// The common indentation of the lines that have something on them, taken off
// every line, as Python's textwrap.dedent does. Lines pasted out of a method body
// arrive indented, and Python reads that as an IndentationError. Not where there
// is a triple-quoted string: its lines would lose the margin too, and what runs,
// and what ↑ brings back, would differ from what was typed.
function dedentCode(code) {
  if (code.includes('"""') || code.includes("'''")) {

    return code;
  }
  const lines = code.split('\n');
  let margin = null;
  for (const line of lines) {
    if (!line.trim()) {
      continue;
    }
    const indent = line.match(/^[ \t]*/)[0];
    if (margin === null) {
      margin = indent;
    } else {
      let same = 0;
      while (same < margin.length && margin[same] === indent[same]) {
        same += 1;
      }
      margin = margin.slice(0, same);
    }
    if (!margin) {

      return code;
    }
  }
  if (!margin) {

    return code;
  }

  return lines.map((line) => (line.startsWith(margin) ? line.slice(margin.length) : '')).join('\n');
}

// What the run key does right now, said before it is pressed: ui-guide promises a
// refusal that shows before you try, never a silent no-op.
function editorHint(record, accepting) {
  if (accepting) {

    return `${RUN_KEY} to run · ↑↓ history`;
  }
  const state = record.info.state;
  if (state === 'busy' || state === 'starting') {

    return `${state} — ${RUN_KEY} waits for ready · ↑↓ history`;
  }

  return `${state} — nothing runs here · ↑↓ history`;
}

// And when it is pressed anyway, the hint is what answers.
function refuseRun(record) {
  const pane = record.panel?.querySelector('.editor-pane');
  if (!pane) {

    return;
  }
  pane.classList.remove('refused');
  // Read in between, or removing and adding in one frame restarts nothing.
  void pane.offsetWidth;
  pane.classList.add('refused');
  window.setTimeout(() => pane.classList.remove('refused'), 900);
}

async function runCommand(id, explicitCode) {
  const record = state.sessions.get(id);
  const typed = explicitCode === undefined ? record?.editor?.getValue() : explicitCode;
  if (!record || !typed?.trim()) {

    return;
  }
  if (record.info.state === 'busy' || record.info.state === 'starting') {
    refuseRun(record);

    return;
  }
  const code = dedentCode(typed);
  // Taken back at the end only if nobody has put it anywhere since: a command can
  // run for minutes, and what is typed into the log filter meanwhile is not code.
  const focused = document.activeElement;
  const cell = {
    uid: `cell-${(state.cellCounter += 1)}`,
    ordinal: record.nextOrdinal,
    collapsed: false,
    code,
    status: 'running',
    // Wall clock for the header; `started` is the monotonic one the ticking
    // duration counts from, and the two are not interchangeable.
    at: Date.now(),
    started: performance.now(),
    elapsed: 0,
    result: null,
    actor: record.info.owner,
  };
  record.nextOrdinal += 1;
  record.cells.unshift(cell);
  record.history.push(code);
  record.historyIndex = record.history.length;
  // Only the elapsed counter changes while a command runs. Re-rendering the
  // whole panel four times a second would detach the editor and drop the
  // caret and any text selection.
  const timer = setInterval(() => {
    cell.elapsed = (performance.now() - cell.started) / 1000;
    updateCellDuration(id, cell);
  }, 250);
  record.info.state = 'busy';
  renderSessions();
  try {
    cell.result = await request(
      () => api.post(`/api/sessions/${id}/exec`, {code}, authHeaders(id)),
    );
    cell.status = cell.result.error ? 'error' : 'done';
    record.info.pending_commands = (record.info.pending_commands || 0) + 1;
    // The editor stays open for typing while a command runs, so by now it may
    // hold the next one. Only the code that was sent is cleared away.
    if (explicitCode === undefined && record.editor?.getValue() === typed) {
      record.editor.setValue('');
    }
  } catch (error) {
    cell.status = 'error';
    if (error.status === 409) {
      cell.result = {error: {type: 'SessionBusy', message: 'session busy', traceback: ''}};
    } else if (error.status === 410) {
      record.info.state = 'dead';
      maybeLoadDeadCause(id, record);
      cell.result = {error: {type: 'SessionDead', message: error.message, traceback: ''}};
    } else if (error.status === 504) {
      // SIGINT is a request: the command may still finish, and the session is
      // busy until it does. The socket fetches the history on `ready` for a page
      // that waits on a result, and this page now does.
      record.awaitingInFlight = true;
      cell.result = {
        error: {
          type: 'TimeoutError',
          message: 'Command exceeded its ceiling; an interrupt was sent. '
            + 'If it still finishes, its result replaces this.',
          traceback: '',
        },
      };
    } else {
      cell.result = {error: {type: 'RequestError', message: error.message, traceback: ''}};
    }
  } finally {
    clearInterval(timer);
    cell.elapsed = (performance.now() - cell.started) / 1000;
    // Ask the daemon rather than guessing: after a timeout the command is
    // still running in the container and the session stays busy.
    await refreshSessionInfo(id);
    // The late result can beat the 504 here, and then no `ready` follows it.
    if (record.awaitingInFlight && record.info.state === 'ready') {
      loadSessionHistory(id);
    }
    renderSessions();
    if ([focused, document.body, null].includes(document.activeElement)) {
      record.editor?.focus();
    }
  }
}

async function refreshSessionInfo(id) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  try {
    record.info = {...record.info, ...(await api.get(`/api/sessions/${id}`))};
  } catch (error) {
    if (error.status === 404) {
      record.info.state = 'closed';
    }
  }
}

function updateCellDuration(id, cell) {
  const record = state.sessions.get(id);
  const element = record?.panel?.querySelector(`[data-cell="${cell.uid}"] .cell-duration`);
  if (element) {
    element.textContent = `${cell.elapsed.toFixed(2)}s`;
  }
}

function execCells(record) {
  return record.cells.filter((cell) => !cell.boundary);
}

// A handover is not a transaction boundary, and saying so out loud beats
// printing "Transaction owner_changed".
function markerText(cell) {
  if (cell.boundary === 'owner_changed') {
    const was = cell.from || {};
    const now = cell.to || {};

    return `Handed over — ${was.kind || '?'} (${was.label || '?'})`
      + ` → ${now.kind || '?'} (${now.label || '?'})`;
  }
  if (cell.boundary === 'policy_changed') {

    return cell.allowCommit ? 'Commit granted' : 'Commit revoked';
  }

  return `Transaction ${cell.boundary}`;
}

// Everything the feed draws, in one string. `renderSessions` runs on every
// state, owner and policy message and from two dozen other places, and each
// run rebuilt every cell — code, output and traceback — from scratch. A long
// session is megabytes of DOM per message, which is how the window stops
// answering its own menu.
function feedSignature(id, record) {
  const cells = record.cells.map((cell) => [
    cell.boundary || '',
    cell.status || '',
    cell.collapsed ? 1 : 0,
    cell.abandoned ? 1 : 0,
    cell.actor?.label || '',
    (cell.code || '').length,
    cell.result ? [
      (cell.result.stdout || '').length,
      (cell.result.result || '').length,
      cell.result.error ? 1 : 0,
      cell.result.stdout_truncated ? 1 : 0,
      // Read by resultHtml and by the line counts, so a change in it has to
      // redraw. It was missing here before either of them needed it.
      cell.result.result_truncated ? 1 : 0,
    ].join(',') : 'x',
  ].join(':'));

  return [
    // The action row is drawn for the owner only, so ownership is part of it.
    keyFor(id) ? 'mine' : 'watching',
    record.reattached ? 1 : 0,
    record.hydrated ? 1 : 0,
    sessionIsTesting(record) ? 1 : 0,
    cells.join('|'),
  ].join('#');
}

function renderFeed(feed, id, record) {
  const signature = feedSignature(id, record);
  if (record.feedSignature === signature && feed.querySelector('.feed-cards').children.length) {

    return;
  }
  record.feedSignature = signature;
  const cards = feed.querySelector('.feed-cards');
  const head = feed.querySelector('.feed-head');
  const fold = feed.querySelector('.feed-fold');
  const execCount = execCells(record).length;
  const allFolded = execCount > 0 && execCells(record).every((cell) => cell.collapsed);
  head.hidden = !execCount;
  fold.classList.toggle('collapse', !allFolded);
  fold.classList.toggle('expand', allFolded);
  fold.title = allFolded ? 'Expand all' : 'Collapse all';
  fold.setAttribute('aria-label', allFolded ? 'Expand all cells' : 'Collapse all cells');
  cards.replaceChildren();
  if (sessionIsTesting(record) && execCount === 0) {
    // The test-run card above says what is running; an `.empty` note here
    // would also hide the feed, card and all, once Logs are open.

    return;
  }
  if (record.reattached && !record.hydrated && !record.cells.length) {
    const note = document.createElement('p');
    note.className = 'history-note';
    note.innerHTML =
      `Live session reattached — <a href="/api/journals/${id}?fmt=markdown" target="_blank">open journal for history</a>`;
    cards.append(note);

    return;
  }
  if (!record.cells.length) {
    cards.innerHTML = `<p class="empty">No commands yet — press ${RUN_KEY} to run</p>`;

    return;
  }
  record.cells.forEach((cell) => {
    if (cell.boundary) {
      const marker = document.createElement('div');
      marker.className = `boundary ${cell.boundary}`;
      marker.textContent = markerText(cell);
      cards.append(marker);

      return;
    }
    const element = document.createElement('article');
    element.className = cell.collapsed ? 'cell folded' : 'cell';
    element.dataset.cell = cell.uid;
    const duration = cell.result?.duration ?? cell.elapsed;
    const ordinal = cell.ordinal ? `#${cell.ordinal}` : '';
    const late = cell.abandoned
      ? '<p class="late-note">late result — the command had exceeded its ceiling</p>'
      : '';
    // Only the owner gets them. Watching an agent's session, every one of these
    // is either a lie (re-run, edit) or an offer the session would refuse; take
    // the session back and they are here again, cell by cell.
    const mine = Boolean(keyFor(id));
    const body = cell.collapsed ? '' : `
      <pre class="cell-code">${escapeHtml(cell.code)}</pre>
      ${late}${resultHtml(cell.result, id)}`;
    element.innerHTML = `
      <header class="cell-head">
        <button class="cell-fold fold-mark" title="${cell.collapsed ? 'Expand' : 'Collapse'}" aria-label="${cell.collapsed ? 'Expand' : 'Collapse'}"></button>
        <span class="cell-ordinal">${ordinal}</span>
        ${cell.actor ? `<span class="cell-actor">${escapeHtml(cell.actor.label)}</span>` : ''}
        ${cell.at ? `<span class="cell-when" title="${escapeHtml(new Date(cell.at).toISOString())}">${escapeHtml(cellWhen(cell.at))}</span>
        <span class="sep" aria-hidden="true">/</span>` : ''}
        <span class="cell-duration">${Number(duration || 0).toFixed(2)}s</span>
        <span class="sep" aria-hidden="true">/</span>
        <span class="cell-status ${cell.status}">${cell.status === 'running' ? '● running' : cell.status}</span>
        ${mine ? `<span class="cell-actions">
          <button class="copy-code" title="Copy this command’s code.">copy code</button>
          <span class="action-sep" aria-hidden="true"></span>
          <button class="copy-output" title="Copy stdout, the result, and any traceback.">copy output</button>
          <span class="action-sep" aria-hidden="true"></span>
          <button class="edit" title="Put this code back in the editor to change and run again.">edit</button>
          <span class="action-sep" aria-hidden="true"></span>
          <button class="rerun" title="Run this code again as a new command.">re-run</button>
        </span>` : ''}
        <span class="cell-lines" title="Lines written / lines that came back (stdout, the returned value, any traceback). A trailing + means the daemon clipped it — the journal has the rest.">${cellLines(cell)}</span>
      </header>
      ${body}
    `;
    element.querySelector('.cell-fold').classList.add(cell.collapsed ? 'expand' : 'collapse');
    // The dot stays the affordance, but the header around it is the target — a
    // 11px circle is a small thing to hit. It bubbles here, so one listener does
    // both; copy and re-run sit in .cell-actions and must not fold the card.
    element.querySelector('.cell-head').addEventListener('click', (event) => {
      if (event.target.closest('.cell-actions')) {

        return;
      }
      cell.collapsed = !cell.collapsed;
      renderFeed(feed, id, record);
    });
    if (mine) {
      element.querySelector('.copy-code').addEventListener('click', () => copyText(cell.code));
      element.querySelector('.copy-output').addEventListener('click', () => {
        copyText([cell.result?.stdout, cell.result?.result, cell.result?.error?.traceback]
          .filter(Boolean).join('\n'));
      });
      element.querySelector('.edit').addEventListener('click', () => editInEditor(id, cell.code));
      element.querySelector('.rerun').addEventListener('click', () => runCommand(id, cell.code));
    }
    cards.append(element);
  });
}

/// Lines of text, with the trailing newline most output ends on not counted
/// as another line. Nothing there is nothing, not one empty line.
function lineCount(text) {
  if (!text) {

    return 0;
  }
  const body = String(text).replace(/\n+$/, '');

  return body ? body.split('\n').length : 0;
}

/// `written / came back`, for the header of a folded cell.
///
/// The output side counts the same three pieces `copy output` puts on the
/// clipboard — stdout, the returned value, a traceback — so the number
/// describes exactly what that button would hand you. A stdout the daemon
/// clipped gets a `+`: the journal has the rest, and a clipped count must not
/// read as the whole of it.
function cellLines(cell) {
  const code = lineCount(cell.code);
  if (!cell.result) {

    return `${code}/–`;
  }
  const out = lineCount(cell.result.stdout)
    + lineCount(cell.result.result)
    + lineCount(cell.result.error?.traceback);
  const clipped = cell.result.stdout_truncated || cell.result.result_truncated;

  return `${code}/${out}${clipped ? '+' : ''}`;
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
               'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

// `17 Sep 16:12` — the same shape whatever the machine's locale is, since the
// rest of this header is fixed-width too and a locale that flips day and month
// would make a column of these unreadable. The full instant is in the tooltip.
function cellWhen(at) {
  const when = new Date(at);
  const pad = (value) => String(value).padStart(2, '0');

  return `${pad(when.getDate())} ${MONTHS[when.getMonth()]} `
    + `${pad(when.getHours())}:${pad(when.getMinutes())}`;
}

function resultHtml(result, id) {
  if (!result) {

    return '';
  }
  let html = '';
  if (result.stdout) {
    html += `<pre class="cell-output stdout">${escapeHtml(result.stdout)}</pre>`;
  }
  if (result.result) {
    html += `<pre class="cell-output result">${escapeHtml(result.result)}</pre>`;
  }
  if (result.error) {
    const error = typeof result.error === 'string' ? {message: result.error} : result.error;
    html += `
      <section class="cell-output error-block">
        <div class="error-type">${escapeHtml(error.type || 'Error')}: ${escapeHtml(error.message || '')}</div>
        ${error.traceback ? `<pre class="traceback">${escapeHtml(error.traceback)}</pre>` : ''}
      </section>`;
  }
  if (result.stdout_truncated || result.result_truncated) {
    html += `<p class="truncated">truncated — <a href="/api/journals/${id}?fmt=markdown" target="_blank">full text in the journal</a></p>`;
  }

  return html;
}

async function copyText(text) {
  const value = text || '';
  try {
    await navigator.clipboard.writeText(value);
  } catch (error) {
    const field = document.createElement('textarea');
    field.value = value;
    field.setAttribute('readonly', '');
    field.style.cssText = 'position:fixed;left:-9999px';
    document.body.append(field);
    field.select();
    try {
      document.execCommand('copy');
    } catch (fallback) {
      console.warn('clipboard unavailable', error);
    }
    field.remove();
  }
}

async function transaction(id, kind) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  const production = record.info.stage === 'production';
  if (kind === 'commit'
    && !await confirmDialog(
      `${production ? 'WRITE TO PRODUCTION — commit' : 'Commit'} changes to ${targetForConfirm(record.info)}?`,
      'Commit',
    )) {

    return;
  }
  try {
    const result = await request(
      () => api.post(`/api/sessions/${id}/${kind}`, undefined, authHeaders(id)),
    );
    if (result.error) {
      throw new Error(result.error.message || result.error);
    }
    record.info.pending_commands = 0;
    record.cells.unshift({boundary: kind});
    renderSessions();
  } catch (error) {
    noticeDialog(`${kind} failed: ${error.message}`);
  }
}

async function interruptSession(id) {
  try {
    await request(
      () => api.post(`/api/sessions/${id}/interrupt`, undefined, authHeaders(id, {admin: true})),
    );
  } catch (error) {
    noticeDialog(`Interrupt failed: ${error.message}`);
  }
}

// Only asked for when the daemon actually refuses: acting on your own session
// never needs it.
async function withAdminRetry(operation) {
  try {

    return await request(operation);
  } catch (error) {
    // A 403 with a key already stored means that key is wrong, so this asks
    // again instead of resending it. `replace` is unconditional for the same
    // reason it is here at all: the daemon has just refused whatever we had.
    if (error.status !== 403 || !(await askForAdminKey())) {
      throw error;
    }
    try {

      return await request(operation);
    } catch (retried) {
      if (retried.status === 403) {
        // Refused twice. Keeping it would make every future attempt fail the
        // same way, with no way back.
        localStorage.removeItem('osAdminKey');
      }
      throw retried;
    }
  }
}

// Only ever called after the daemon has refused, so whatever is stored is the
// wrong key: it comes back in the field to be corrected rather than being sent
// again. Without that a mistyped key was permanent — every later Close, Kill
// and handover resent it and failed, and nothing in the UI asked for another.
async function askForAdminKey() {
  const stored = adminKey();
  const entered = await promptDialog(
    'Admin key — needed to act on a session you do not own, or to write, probe or remove an odoo.sh build or a server.\n\n'
    + (stored ? 'The daemon refused the key below. Correct it and try again.\n\n' : '')
    + 'The daemon printed it at startup, and keeps it here:\n'
    + '  ~/.odoo-sheller/admin.key\n\n'
    + 'Read it with:  cat ~/.odoo-sheller/admin.key\n'
    + 'No endpoint serves it, so it has to be pasted once.',
    stored,
  );
  if (!entered || !entered.trim()) {

    return false;
  }
  localStorage.setItem('osAdminKey', entered.trim());

  return true;
}

async function handOver(id) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  // Ownership moves on the request below, so this is the last place to say
  // no — but only when there is something to lose. An empty session asks
  // nothing and goes straight to the key.
  const pending = record.info.pending_commands || 0;
  if (pending) {
    const go = await confirmDialog(
      `${pending} command(s) are uncommitted. They stay in the session and become `
        + 'part of what the agent could commit. Roll back first if that is not what '
        + 'you want.',
      'Hand over',
    );
    if (!go) {

      return;
    }
  }
  try {
    const result = await withAdminRetry(() => api.post(
      `/api/sessions/${id}/owner`,
      {owner: {kind: 'agent', label: AGENT_OWNER_LABEL}},
      authHeaders(id, {admin: true}),
    ));
    // The key can no longer type, but it still closes: giving work away is not
    // giving up the ability to stop it.
    rememberCloseKey(id, keyFor(id));
    forgetKey(id);
    record.info.owner = result.owner;
    record.info.allow_commit = result.allow_commit;
    renderSessions();
    const payload = JSON.stringify({session_id: id, write_key: result.write_key});
    await copyDialog(
      'Give this to the agent — shown once, never again.',
      payload,
    );
  } catch (error) {
    noticeDialog(`Hand over failed: ${error.message}`);
  }
}

async function takeBack(id) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  try {
    const result = await withAdminRetry(() => api.post(
      `/api/sessions/${id}/owner`,
      {owner: {kind: 'human', label: 'browser'}},
      {...authHeaders(id, {admin: true}), 'X-OS-Session-Key': closeKeyFor(id)},
    ));
    saveKey(id, result.write_key);
    forgetCloseKey(id);
    record.info.owner = result.owner;
    record.info.allow_commit = result.allow_commit;
    renderSessions();
  } catch (error) {
    noticeDialog(`Take back failed: ${error.message}`);
  }
}

async function grantCommit(id, allowed) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  // The latch grants two different things now. An agent asks for it; on a
  // remote instance a human grants it to themselves, and telling them an
  // agent is about to write would be plainly wrong.
  const toAgent = (record.info.owner || {}).kind === 'agent';
  const who = toAgent ? 'Let this agent write' : 'Allow writing';
  const caveat = toAgent
    ? 'Everything uncommitted in the session, including anything you did before '
      + 'handing it over, would be written.'
    : 'This instance is not your machine. Everything uncommitted in the session '
      + 'would be written to it.';
  let confirm;
  if (allowed && record.info.stage === 'production') {
    // Not a click that can be meant for something else: the name is typed, and
    // the daemon checks it. The grant is for one commit, then it is gone.
    const typed = await promptDialog(
      `PRODUCTION — ${record.info.container} (${record.info.host})\n\n`
        + 'This allows ONE commit. Everything uncommitted in the session would be '
        + `written to a live instance.\n\nType its name to confirm: ${record.info.container}`,
      '',
      'Allow one commit',
    );
    if (typed === null || !typed.trim()) {
      renderSessions();

      return;
    }
    confirm = typed.trim();
  } else if (allowed && !await confirmDialog(`${who} to ${targetForConfirm(record.info)}?\n\n${caveat}`,
                                             'Allow')) {
    renderSessions();

    return;
  }
  try {
    const result = await withAdminRetry(() => api.post(
      `/api/sessions/${id}/policy`,
      {allow_commit: allowed, confirm},
      {...authHeaders(id, {admin: true}), 'X-OS-Session-Key': closeKeyFor(id)},
    ));
    record.info.allow_commit = result.allow_commit;
    renderSessions();
  } catch (error) {
    noticeDialog(`Policy change failed: ${error.message}`);
    renderSessions();
  }
}

async function closeSession(id, force, options = {}) {
  const record = state.sessions.get(id);
  if (!record) {

    return;
  }
  // A close already under way may still be escalated to a kill — that is the
  // way out when the bootstrap is stuck in a long command and never reads the
  // close frame. Anything else is a repeat click.
  const escalating = record.closing && force && !record.closingForce;
  if (record.closing && !escalating) {

    return;
  }
  if (!escalating && !options.confirmed && (record.info.pending_commands || 0) > 0 &&
      !await confirmDialog('Uncommitted work will be discarded. Continue?', 'Close')) {

    return;
  }
  record.closing = true;
  record.closingForce = force;
  renderSessions();
  const send = () => api.del(
    `/api/sessions/${id}${force ? '?force=true' : ''}`,
    {
      ...authHeaders(id, {admin: true}),
      'X-OS-Session-Key': closeKeyFor(id),
    },
  );
  try {
    // Closing someone else's live session is an admin act, and it goes through
    // the same retry as every other one: its own copy asked for the key only
    // when none was stored, and never dropped one the daemon refused — so a
    // mistyped key left a card that no button on it could dismiss.
    await withAdminRetry(send);
    forgetSession(id);
  } catch (error) {
    // A session the daemon no longer has is the state Close was asking for.
    // It used to alert instead, which left a card that no button on it could
    // dismiss — Close said 404, Kill said 404, and the tab stayed until the
    // page was reloaded. A daemon restart puts every tab in that state at
    // once, so this is the ordinary case, not the exotic one.
    if (error.detail?.error === 'session_gone') {
      forgetSession(id);

      return;
    }
    record.closing = false;
    record.closingForce = false;
    renderSessions();
    noticeDialog(`${force ? 'Force kill' : 'Close'} failed: ${error.message}`);
  }
}

function forgetSession(id) {
  const record = state.sessions.get(id);
  record?.socket?.close();
  if (record) {
    dropTestingTimer(record);
  }
  state.sessions.delete(id);
  forgetKey(id);
  forgetCloseKey(id);
  if (state.activeSession === id) {
    state.activeSession = state.sessions.keys().next().value || null;
  }
  renderTargets();
  renderSessions();
  if (!state.sessions.size) {
    showScreen('connect');
  }
}

async function duplicateSession(id) {
  const record = state.sessions.get(id);
  if (!record || record.duplicating) {

    return;
  }
  record.duplicating = true;
  renderSessions();
  try {
    let opening;
    if (record.info.target_id) {
      // A build needs no probe of ours to reopen: the daemon probes it on the
      // way in, and the instance dictates the database either way. A server's
      // card says where it is and what to run there. Either way it is the
      // card that opens it, found by id — a rename does not lose it.
      const card = [...state.builds, ...state.servers]
        .find((item) => item.id === record.info.target_id);
      if (!card) {
        throw new Error(`The card for ${record.info.container} is gone — write it down again.`);
      }
      opening = {target_id: card.id};
    } else {
      const container = state.containers.find((item) => item.name === record.info.container);
      const probe = container?.probe?.odoo_bin
        ? container.probe
        : await request(() => api.post('/api/probe', {container: record.info.container}));
      opening = {
        container: record.info.container,
        database: record.info.database,
        odoo_bin: probe.odoo_bin,
        config: probe.config,
      };
    }
    const info = await request(() => api.post('/api/sessions', opening));
    if (info.write_key) {
      saveKey(info.id, info.write_key);
      delete info.write_key;
    }
    attachSession(info);
    if (state.activeSession === info.id && state.sessions.has(id)) {
      state.activeSession = id;
    }
  } catch (error) {
    noticeDialog(`New session failed: ${error.message}`);
  } finally {
    record.duplicating = false;
    renderSessions();
  }
}

function bindLogs(panel, record) {
  const head = panel.querySelector('.logs-head');
  const lines = panel.querySelector('.log-lines');
  const filter = panel.querySelector('.log-filter');
  const count = panel.querySelector('.log-count');
  const focus = panel.querySelector('.logs-focus');
  head.addEventListener('click', (event) => {
    if (event.target.closest('.log-filter, .logs-focus')) {

      return;
    }
    lines.hidden = !lines.hidden;
    filter.hidden = lines.hidden;
    count.hidden = !lines.hidden;
    if (!lines.hidden) {
      record.unseenLogs = 0;
    } else {
      record.logsFocused = false;
    }
    renderLogs(panel, record);
    record.editor?.refresh();
  });
  focus.addEventListener('click', () => {
    record.logsFocused = !record.logsFocused;
    renderLogs(panel, record);
    record.editor?.refresh();
  });
  filter.addEventListener('change', () => renderLogs(panel, record));
}

async function loadDeadCause(id, record) {
  if (record.deadCauseLoading || record.deadCauseLoaded) {

    return;
  }
  record.deadCauseLoading = true;
  if (!record.logLines.length) {
    try {
      const data = await request(() => api.get(`/api/sessions/${id}/logs`));
      (data.lines || []).forEach((line) => pushLogLine(record, line));
    } catch (_error) {
      // keep whatever stderr we already buffered
    }
  }
  record.deadCauseLoaded = true;
  record.deadCauseLoading = false;
  renderSessions();
}

function maybeLoadDeadCause(id, record) {
  if (record.info.state !== 'dead') {

    return;
  }
  loadDeadCause(id, record);
}

function renderDeadCause(panel, record) {
  const banner = panel.querySelector('.dead-cause');
  const isDead = record.info.state === 'dead';
  banner.hidden = !isDead;
  if (!isDead) {

    return;
  }
  const lines = record.logLines.slice(-DEAD_CAUSE_TAIL);
  panel.querySelector('.dead-cause-lines').textContent =
    lines.length ? lines.join('\n') : 'No stderr captured.';
}

function logRow(line) {
  const row = document.createElement('div');
  row.textContent = line;
  row.className = line.includes('ERROR') ? 'log-error' :
    line.includes('WARNING') ? 'log-warning' : '';

  return row;
}

// Follow the tail only when the reader is already at the bottom. Scrolling up
// to read a traceback must not be undone by the next line — which is what the
// old "freeze scroll" checkbox was for.
function isLogPinned(lines) {

  return lines.scrollHeight - lines.scrollTop - lines.clientHeight < LOG_PIN_SLACK;
}

function updateLogCount(panel, record) {
  const count = panel.querySelector('.log-count');
  // slice(-0) returns the whole array, so an empty tail has to be explicit.
  const unseen = record.unseenLogs ? record.logLines.slice(-record.unseenLogs) : [];
  count.textContent = `${record.unseenLogs} new`;
  count.classList.toggle(
    'alert',
    unseen.some((line) => line.includes('WARNING') || line.includes('ERROR')),
  );
}

// Every path that grows the buffer goes through here, so the ceiling holds
// wherever the line came from.
function logSignature(record, filter) {

  return `${filter}|${record.logLines.length}`;
}

function pushLogLine(record, line) {
  record.logLines.push(line);
  if (record.logLines.length > LOG_BUFFER) {
    record.logLines.splice(0, record.logLines.length - LOG_BUFFER);
    record.unseenLogs = Math.min(record.unseenLogs, record.logLines.length);
  }
}

function appendLogLine(record, line) {
  const panel = record.panel;
  const lines = panel?.querySelector('.log-lines');
  const open = Boolean(lines) && !lines.hidden;
  if (!open) {
    record.unseenLogs += 1;
  }
  if (!panel) {

    return;
  }
  updateLogCount(panel, record);
  if (!open) {

    return;
  }
  const filter = panel.querySelector('.log-filter');
  if (filter.value && !line.includes(filter.value)) {

    return;
  }
  const pinned = isLogPinned(lines);
  lines.append(logRow(line));
  while (lines.childElementCount > LOG_BUFFER) {
    lines.firstElementChild.remove();
  }
  // The panel now shows this line, and `renderLogs` must not take that as a
  // reason to rebuild the other five thousand.
  record.logSignature = logSignature(record, panel.querySelector('.log-filter').value);
  if (pinned) {
    lines.scrollTop = lines.scrollHeight;
  }
}

function renderLogs(panel, record) {
  const lines = panel.querySelector('.log-lines');
  const filter = panel.querySelector('.log-filter');
  const focus = panel.querySelector('.logs-focus');
  const close = panel.querySelector('.logs-close');
  const open = !lines.hidden;
  panel.classList.toggle('logs-open', open);
  panel.classList.toggle('logs-focused', open && record.logsFocused);
  focus.hidden = !open;
  close.hidden = !open;
  focus.classList.toggle('expand', !record.logsFocused);
  focus.classList.toggle('collapse', record.logsFocused);
  focus.title = record.logsFocused
    ? 'Bring the editor and cell feed back.'
    : 'Hide the editor and cell feed so the log fills the pane.';
  focus.setAttribute(
    'aria-label',
    record.logsFocused ? 'Collapse logs' : 'Expand logs',
  );
  updateLogCount(panel, record);
  if (!open) {
    // Nothing to draw into a collapsed panel, and `renderSessions` comes
    // through here on every state message: building the rows anyway is what
    // turned a long-running session into a page that ignores its buttons.
    lines.replaceChildren();
    record.logSignature = null;

    return;
  }
  // Open, the rows are already right unless the filter moved or lines arrived
  // while it was shut: `appendLogLine` keeps the panel current one row at a
  // time, and rebuilding five thousand of them per render is the same wedge in
  // a different place.
  const signature = logSignature(record, filter.value);
  if (record.logSignature === signature && lines.childElementCount) {

    return;
  }
  record.logSignature = signature;
  const pinned = isLogPinned(lines);
  lines.replaceChildren();
  record.logLines
    .filter((line) => !filter.value || line.includes(filter.value))
    .forEach((line) => lines.append(logRow(line)));
  if (pinned) {
    lines.scrollTop = lines.scrollHeight;
  }
}

async function loadJournals() {
  const groupsElement = document.querySelector('#journal-groups');
  groupsElement.innerHTML = '<p>Loading journals…</p>';
  applyJournalLayout(0);
  try {
    const journals = await request(() => api.get('/api/journals'));
    state.journals = journals;
    const groups = new Map();
    journals.forEach((entry) => {
      const key = `${entry.container}\u0000${entry.database}`;
      if (!groups.has(key)) {
        groups.set(key, []);
      }
      groups.get(key).push(entry);
    });
    groupsElement.replaceChildren();
    if (!groups.size) {
      groupsElement.innerHTML = '<p>No journals yet.</p>';
      applyJournalLayout(0);

      return;
    }
    groupsElement.append(journalColumns());
    groups.forEach((entries) => {
      const group = document.createElement('section');
      group.className = 'journal-group';
      const key = `${entries[0].container}\u0000${entries[0].database}`;
      const live = [...state.sessions.values()].some((record) =>
        record.info.container === entries[0].container &&
        record.info.database === entries[0].database);
      const size = journalSize(
        entries.reduce((sum, entry) => sum + (entry.lines || 0), 0),
        entries.reduce((sum, entry) => sum + (entry.bytes || 0), 0),
      );
      group.innerHTML = `
        <header>
          <h2 class="mono">${escapeHtml(entries[0].container)} / ${escapeHtml(entries[0].database)}</h2>
          <span class="journal-meta">${entries.length} session${entries.length === 1 ? '' : 's'} · ${size} · last ${escapeHtml(formatStamp(entries[0].opened_at))}</span>
          ${live ? '<span class="journal-live">live</span>' : ''}
        </header>`;
      const header = group.querySelector('header');
      header.title = 'Hide or show journals for this container and database.';
      header.tabIndex = 0;
      header.setAttribute('role', 'button');
      header.setAttribute('aria-expanded', String(state.expandedJournalGroups.has(key)));
      if (!state.expandedJournalGroups.has(key)) {
        group.classList.add('collapsed');
      }
      header.addEventListener('click', () => {
        toggleJournalGroup(group, key);
      });
      header.addEventListener('keydown', (event) => {
        if (event.target.closest('.journal-delete')) {

          return;
        }
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          toggleJournalGroup(group, key);
        }
      });
      const finished = entries.filter((entry) => !state.sessions.has(entry.session_id));
      if (finished.length) {
        header.append(journalTrashButton(
          'journal-delete journal-group-delete',
          'Delete finished journals in this group.',
          () => deleteJournalGroup(
            entries, entries[0].container, entries[0].database,
          ),
        ));
      }
      entries.forEach((entry) => group.append(journalRow(entry)));
      groupsElement.append(group);
    });
    applyJournalLayout(journals.length);
    highlightJournalRow(state.activeJournalId);
  } catch (error) {
    groupsElement.innerHTML = `<p class="probe-note error">${escapeHtml(error.message)}</p>`;
    applyJournalLayout(0);
  }
}

function toggleJournalGroup(group, key) {
  const expanded = state.expandedJournalGroups.has(key);
  if (expanded) {
    state.expandedJournalGroups.delete(key);
  } else {
    state.expandedJournalGroups.add(key);
  }
  group.classList.toggle('collapsed', expanded);
  group.querySelector('header').setAttribute('aria-expanded', String(!expanded));
}

function applyJournalLayout(rowCount) {
  const screen = document.querySelector('#screen-journals');
  const count = screen.querySelector('.journal-index-count');
  const preview = screen.querySelector('#journal-preview');
  const rows = rowCount == null
    ? screen.querySelectorAll('.journal-row').length
    : rowCount;
  const previewOpen = Boolean(state.activeJournalId) && !preview.hidden;
  screen.classList.toggle('preview-open', previewOpen);
  // The heading already says Journals; the badge counts what is under it.
  count.textContent = `/ ${rows} row${rows === 1 ? '' : 's'}`;
  count.hidden = !rows;
}

function highlightJournalRow(id) {
  document.querySelectorAll('.journal-row').forEach((row) => {
    row.classList.toggle('active', Boolean(id) && row.dataset.journal === id);
  });
  if (id) {
    document.querySelector(`.journal-row[data-journal="${CSS.escape(id)}"]`)
      ?.scrollIntoView({block: 'nearest'});
  }
}

// The kinds the stylesheet knows. A journal is read back from disk, and one
// written before the daemon closed the set could carry any string a caller
// sent — which then went into a class attribute unescaped.
const OWNER_KINDS = new Set(['human', 'agent']);

function journalOwner(entry) {
  const seen = entry.owners_seen || [];
  const last = entry.owner || seen[seen.length - 1];
  if (!last) {
    // Journals written before sessions had owners.
    return {kind: 'unknown', text: '—'};
  }
  const kinds = [...new Set(seen.map((one) => one.kind))];
  if (kinds.length > 1) {
    // A handover: say so, the transcript is not one actor's work.
    return {kind: 'shared', text: kinds.join('→')};
  }

  return {kind: OWNER_KINDS.has(last.kind) ? last.kind : 'unknown', text: String(last.kind)};
}

async function copyJournal(id, button) {
  button.disabled = true;
  try {
    const response = await fetch(`/api/journals/${id}?fmt=markdown`);
    if (!response.ok) {
      throw new Error(response.statusText);
    }
    await copyText(await response.text());
    button.dataset.flash = 'copied';
  } catch (error) {
    button.dataset.flash = 'failed';
    console.warn('could not copy journal', error);
  } finally {
    button.disabled = false;
    window.setTimeout(() => {
      button.dataset.flash = '';
    }, 1200);
  }
}

// `12840 lines · 1532 KB`. Lines in the file, then its size on disk, each with its unit and in plain
// digits: a slash between two bare numbers did not say which was which, and a
// comma inside one reads as a decimal point to half the people looking at it.
function journalSize(lines, bytes) {
  const kilobytes = bytes ? Math.max(1, Math.round(bytes / 1024)) : 0;
  // `27126 KB` is a sum to do in the head: from 1024 KB up it is megabytes, to
  // one decimal and with a point. Below that, whole kilobytes.
  const size = kilobytes >= 1024
    ? `${(bytes / (1024 * 1024)).toFixed(1)} MB`
    : `${kilobytes} KB`;

  return `${lines} line${lines === 1 ? '' : 's'} · ${size}`;
}

// Six mono columns and a pile of export links say nothing about themselves.
// Sticky, so it is still there once you have scrolled into a long container.
function journalColumns() {
  const header = document.createElement('div');
  header.className = 'journal-columns';
  header.innerHTML = `
    <span>opened</span>
    <span>owner</span>
    <span class="journal-wide">session</span>
    <span class="journal-wide">duration</span>
    <span>commands</span>
    <span>outcome</span>
    <span class="journal-wide">size</span>
    <span class="journal-export-links">export</span>
    <span class="journal-delete-col"></span>`;

  return header;
}

function journalRow(entry) {
  const row = document.createElement('div');
  row.className = 'journal-row';
  row.tabIndex = 0;
  row.dataset.journal = entry.session_id;
  row.title = 'Preview this session’s transcript.';
  const disposition = entry.committed ? 'committed' : 'discarded';
  const commands = `${entry.commands} command${entry.commands === 1 ? '' : 's'}`;
  const owner = journalOwner(entry);
  row.innerHTML = `
    <span class="journal-stamp">${escapeHtml(formatStamp(entry.opened_at))}</span>
    <span class="journal-owner ${owner.kind}">${escapeHtml(owner.text)}</span>
    <span class="journal-id journal-wide">${escapeHtml(entry.session_id)}</span>
    <span class="journal-wide">${escapeHtml(formatDuration(entry.duration))}</span>
    <span>${commands}</span>
    <span class="journal-status ${disposition}">${disposition}</span>
    <span class="journal-size journal-wide">${journalSize(entry.lines, entry.bytes)}</span>
    <span class="journal-export-links"></span>`;
  const exportLinks = row.querySelector('.journal-export-links');
  const jsonlLink = document.createElement('a');
  jsonlLink.href = `/api/journals/${entry.session_id}?fmt=jsonl`;
  jsonlLink.target = '_blank';
  jsonlLink.textContent = '.jsonl';
  jsonlLink.title = 'Export this session as JSONL. Journals are unmasked.';
  bindJournalExportLink(jsonlLink, '.jsonl');
  const mdLink = document.createElement('a');
  mdLink.href = `/api/journals/${entry.session_id}?fmt=markdown`;
  mdLink.target = '_blank';
  mdLink.textContent = '.md';
  mdLink.title = 'Export this session as Markdown. Journals are unmasked.';
  bindJournalExportLink(mdLink, '.md');
  const copyButton = document.createElement('button');
  copyButton.type = 'button';
  copyButton.className = 'journal-copy';
  // Both glyphs ship and the stylesheet picks one by `data-flash`, the same
  // as the target copy on the Connect screen.
  copyButton.innerHTML = '<svg class="copy-idle" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"><path d="M11 6V3a1.5 1.5 0 0 0-1.5-1.5H3A1.5 1.5 0 0 0 1.5 3v6.5A1.5 1.5 0 0 0 3 11h3"/><rect x="6" y="6" width="8" height="8" rx="1.5"/></svg><svg class="copy-done" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 8.5 6.3 12 13 4.5"/></svg>';
  copyButton.title = `Copy the transcript to the clipboard. ${JOURNAL_UNMASKED_WARNING}`;
  copyButton.setAttribute('aria-label', 'Copy the transcript to the clipboard');
  copyButton.addEventListener('click', (event) => {
    event.stopPropagation();  // the row itself opens the preview
    copyJournal(entry.session_id, copyButton);
  });
  exportLinks.append(
    jsonlLink, document.createTextNode(' · '), mdLink, document.createTextNode(' · '), copyButton,
  );
  if (state.sessions.has(entry.session_id)) {
    const slot = document.createElement('span');
    slot.className = 'journal-delete-col';
    row.append(slot);
  } else {
    row.append(journalTrashButton(
      'journal-delete',
      'Delete this journal from disk.',
      () => deleteJournal(entry.session_id),
    ));
  }
  const open = () => previewJournal(entry.session_id);
  row.addEventListener('click', (event) => {
    if (event.target.closest('a, button')) {

      return;
    }
    open();
  });
  row.addEventListener('keydown', (event) => {
    if (event.target.closest('a, button')) {

      return;
    }
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      open();
    }
  });

  return row;
}

function journalTitle(id) {
  const entry = (state.journals || []).find((one) => one.session_id === id);
  if (!entry) {

    return id;
  }

  return `${entry.session_id} · ${entry.container} / ${entry.database}`
    + ` · ${formatStamp(entry.opened_at)}`;
}

function setJournalFocus(focused) {
  state.journalFocused = focused;
  const screen = document.querySelector('#screen-journals');
  screen.classList.toggle('journal-focused', focused);
  const button = screen.querySelector('.journal-focus');
  button.classList.toggle('expand', !focused);
  button.classList.toggle('collapse', focused);
  button.title = focused
    ? 'Bring the journal list back.'
    : 'Hide the list and give the transcript the whole pane.';
  button.setAttribute(
    'aria-label',
    focused ? 'Collapse journal' : 'Expand journal',
  );
}

function journalTrashButton(className, title, onClick) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = className;
  button.title = title;
  button.setAttribute('aria-label', title);
  button.innerHTML = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path fill="currentColor" d="M6 1h4l1 2h3v1H2V3h3l1-2zm-2 4h8l-.6 9H4.6L4 5zm2 1v7h1V6H6zm3 0v7h1V6H9z"/></svg>';
  button.addEventListener('click', (event) => {
    event.stopPropagation();
    onClick();
  });

  return button;
}

// Returns null on success, the reason otherwise. The trash button drops the
// promise, so a refusal has to be reported here or it is lost: a live session
// answers 409 and the row simply stayed put.
async function deleteJournal(id, {reload = true, report = true} = {}) {
  try {
    await withAdminRetry(
      () => api.del(`/api/journals/${id}`, authHeaders(null, {admin: true})),
    );
  } catch (error) {
    if (report) {
      noticeDialog(`Delete failed: ${error.message}`);
    }

    return error.message;
  }
  if (state.activeJournalId === id) closeJournalPreview();
  if (reload) await loadJournals();

  return null;
}

async function deleteJournalGroup(entries, container, database) {
  const ids = entries
    .filter((entry) => !state.sessions.has(entry.session_id))
    .map((entry) => entry.session_id);
  if (!ids.length) return;
  const n = ids.length;
  const noun = n === 1 ? 'journal' : 'journals';
  if (!await confirmDialog(
    `Delete ${n} ${noun} for ${container} / ${database}? Live sessions are kept.`,
    'Delete',
  )) return;
  // Keep going past a refusal — deleting what can be deleted is the point —
  // then report the batch once instead of one dialog per id.
  const failures = [];
  try {
    for (const id of ids) {
      const failed = await deleteJournal(id, {reload: false, report: false});
      if (failed) failures.push(`${id} — ${failed}`);
    }
  } finally {
    await loadJournals();
  }
  if (failures.length) {
    noticeDialog(`${failures.length} of ${n} could not be deleted:\n${failures.join('\n')}`);
  }
}

function closeJournalPreview() {
  state.activeJournalId = null;
  setJournalFocus(false);
  document.querySelector('#journal-view').hidden = true;
  const preview = document.querySelector('#journal-preview');
  preview.hidden = true;
  preview.textContent = '';
  document.querySelector('.journal-view-title').textContent = '';
  highlightJournalRow(null);
  applyJournalLayout();
}

async function previewJournal(id) {
  const preview = document.querySelector('#journal-preview');
  document.querySelector('#journal-view').hidden = false;
  document.querySelector('.journal-view-title').textContent = journalTitle(id);
  state.activeJournalId = id;
  preview.hidden = false;
  highlightJournalRow(id);
  applyJournalLayout();
  preview.textContent = 'Loading transcript…';
  try {
    const response = await fetch(`/api/journals/${id}?fmt=markdown`);
    if (!response.ok) {
      const detail = (await response.json().catch(() => ({}))).detail || response.statusText;
      preview.textContent = `Could not load journal: ${detail}`;

      return;
    }
    preview.textContent = await response.text();
  } catch (error) {
    setOffline(true);
    preview.textContent = `Could not load journal: ${error.message}`;
  }
}

function formatDuration(seconds) {
  if (seconds == null) {

    return '—';
  }

  return `${Number(seconds).toFixed(1)}s`;
}

function formatStamp(value) {
  if (!value) {

    return 'unknown';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {

    return 'unknown';
  }
  const pad = (part) => String(part).padStart(2, '0');

  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function formatClock(date) {
  const pad = (part) => String(part).padStart(2, '0');

  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function paintSessionAge(record) {
  const wrap = record.panel?.querySelector('.session-opened');
  const age = record.panel?.querySelector('.session-age');
  if (!wrap || !age) {

    return;
  }
  if (!record.openedAt) {
    wrap.hidden = true;

    return;
  }
  wrap.hidden = false;
  const date = new Date(record.openedAt);
  const seconds = Math.max(0, Math.floor((Date.now() - record.openedAt) / 1000));
  age.textContent = `${formatClock(date)} (${seconds}s)`;
  age.title = formatStamp(date.toISOString());
}

function tickSessionAges() {
  for (const record of state.sessions.values()) {
    paintSessionAge(record);
    paintTestRunElapsed(record);
  }
}

// The registry socket is how a session opened by someone else — an agent, or
// another tab — shows up here without a reload.
function connectRegistrySocket() {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = new WebSocket(`${protocol}//${location.host}/ws/sessions`);
  socket.addEventListener('message', async (event) => {
    const message = JSON.parse(event.data);
    if (message.kind === 'session_starting') {
      watchStartupFromEvent(message.session);

      return;
    }
    if (message.kind === 'session_failed') {
      failStartupById(message.session, message.reason);

      return;
    }
    if (message.kind === 'session_opened') {
      const info = message.session;
      if (startupOwns(info)) {

        return;
      }
      if (!state.sessions.has(info.id)) {
        attachSession(info, true);
        loadSessionHistory(info.id);
      }

      return;
    }
    if (message.kind === 'session_closed' && state.sessions.has(message.session)) {
      const record = state.sessions.get(message.session);
      record.socket?.close();
      dropTestingTimer(record);
      state.sessions.delete(message.session);
      forgetKey(message.session);
      if (state.activeSession === message.session) {
        state.activeSession = state.sessions.keys().next().value || null;
      }
      renderTargets();
      renderSessions();

      return;
    }
    const record = state.sessions.get(message.session);
    if (!record) {

      return;
    }
    if (message.kind === 'owner') {
      record.info.owner = message.owner;
    } else if (message.kind === 'policy') {
      record.info.allow_commit = message.allow_commit;
      record.info.commit_grant = message.commit_grant ?? null;
    } else if (message.kind === 'state') {
      record.info.state = message.state;
      record.info.activity = message.activity ?? null;
      noteTesting(record, record.info.activity);
    }
    renderSessions();
  });
  socket.addEventListener('close', () => {
    // The daemon went away or restarted; try again while the page is open.
    window.setTimeout(connectRegistrySocket, 3000);
  });
}

async function reattachSessions() {
  try {
    const sessions = await request(() => api.get('/api/sessions'));
    // What the daemon does not list, it does not have: a restart takes every
    // session with it, and a tab for one of those can neither be typed into
    // nor closed. Drop them rather than leave them to be clicked at.
    const live = new Set(sessions.map((info) => info.id));
    [...state.sessions.keys()].filter((id) => !live.has(id)).forEach((id) => forgetSession(id));
    sessions.forEach((info) => attachSession(info, true));
    await Promise.all(sessions.map((info) => loadSessionHistory(info.id)));
  } catch (_error) {
    // The standing offline banner is the retry signal.
  }
}

document.querySelectorAll('#top [data-screen]').forEach((button) => {
  button.addEventListener('click', () => showScreen(button.dataset.screen));
});
document.querySelector('#refresh').addEventListener('click', loadContainers);
document.querySelector('.journal-focus').addEventListener('click', () => {
  setJournalFocus(!state.journalFocused);
});
document.querySelector('.journal-close').addEventListener('click', () => {
  closeJournalPreview();
});

const TOP_SCREENS = ['connect', 'sessions', 'journals'];

// ⌘W, on the session in view. The desktop app's shell page binds the same key
// for its terminal tabs, and that is not a clash: the two are different
// documents, so whichever holds focus answers — typing in the terminal closes a
// terminal tab, working in the UI closes the session. In a browser tab the
// browser takes the key first and this never runs.
document.addEventListener('keydown', (event) => {
  if (!event.metaKey || event.altKey || event.shiftKey || event.ctrlKey) {

    return;
  }
  if (event.key !== 'w' && event.key !== 'W') {

    return;
  }
  const id = state.activeSession;
  if (state.screen !== 'sessions' || !id || !state.sessions.has(id)) {

    return;
  }
  event.preventDefault();
  // The same path the button takes, confirmation and all: uncommitted work is
  // discarded either way, and a keystroke is the easier one to hit by accident.
  closeSession(id, false);
});

function stepScreen(step) {
  const index = TOP_SCREENS.indexOf(state.screen);
  showScreen(TOP_SCREENS[(index + step + TOP_SCREENS.length) % TOP_SCREENS.length]);
}

// The session tabs, as a ring. Moving to one is also asking to look at it, so
// this brings the sessions screen with it — the tabs are on no other screen.
function stepSession(step) {
  const ids = [...state.sessions.keys()];
  if (ids.length < 2) {

    return;
  }
  const index = ids.indexOf(state.activeSession);
  state.activeSession = ids[(index + step + ids.length) % ids.length];
  if (state.screen !== 'sessions') {
    showScreen('sessions');
  }
  renderSessions();
}

// ⌥⌘+←/→ cycles Connect / Sessions / Journals, wrapping around — the keys a
// browser moves between tabs with, and ⌃⇧+←/→ moves between the session tabs
// on the sessions screen. In a browser tab ⌥⌘ is exactly the problem: the
// browser takes it first, so this fires where those keys are free. Inside the
// desktop app the page is framed and never sees either pair: macOS hands a key
// equivalent to the menu before any web view, and the app forwards the step
// below, which is why this one is skipped when framed rather than racing it.
document.addEventListener('keydown', (event) => {
  if (window.parent !== window) {

    return;
  }
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') {

    return;
  }
  const step = event.key === 'ArrowRight' ? 1 : -1;
  // ⌥⌘ moves between the screens, ⌃⇧ between the session tabs on one of them.
  if (event.altKey && event.metaKey && !event.shiftKey && !event.ctrlKey) {
    event.preventDefault();
    stepScreen(step);
  } else if (event.ctrlKey && event.shiftKey && !event.metaKey && !event.altKey) {
    event.preventDefault();
    stepSession(step);
  }
});

// The desktop app's menu, reaching the page the only way it can: a message
// across the origin boundary. It arrives whatever holds focus — a field here,
// or the terminal in the window below — which is the whole point of putting
// those keys in the menu. Only the frame's own parent is listened to. The
// payload is a screen or session step, or the admin key the window read from
// disk — never an HTTP response, which would hand that key to any client.
window.addEventListener('message', (event) => {
  if (event.source !== window.parent || window.parent === window) {

    return;
  }
  const data = event.data;
  const step = data?.step === -1 ? -1 : 1;
  if (data?.type === 'os-screen') {
    stepScreen(step);
  } else if (data?.type === 'os-session') {
    stepSession(step);
  } else if (data?.type === 'os-admin-key' && typeof data.key === 'string') {
    const key = data.key.trim();
    if (key) {
      nativeAdminKey = key;
    }
  }
});

function restoreScreen() {
  const saved = localStorage.getItem('osScreen');
  if (saved === 'connect' || saved === 'sessions' || saved === 'journals') {
    showScreen(saved);
  }
}

document.querySelectorAll('#connect-modes [data-connect-mode]').forEach((radio) => {
  radio.addEventListener('change', () => setConnectMode(radio.dataset.connectMode));
});
{
  const form = serverFormElement();
  // Enter in a field must not submit the page; Save is the button.
  form.addEventListener('submit', (event) => event.preventDefault());
  ['.ssh-access', '.ssh-launch'].forEach((selector) => {
    form.querySelector(selector).addEventListener('input', scheduleServerParse);
  });
  form.querySelector('.ssh-name').addEventListener('input', () => showFieldErrors({}));
  form.querySelector('.ssh-save').addEventListener('click', saveServerForm);
  form.querySelector('.ssh-cancel').addEventListener('click', cancelServerForm);
}
Object.keys(COMPOSERS).forEach((mode) => {
  const root = document.querySelector(COMPOSERS[mode].root);
  root.querySelector('.region-toggle').addEventListener('click', () => {
    setComposerCollapsed(mode, !root.querySelector('.composer').classList.contains('collapsed'));
  });
  setComposerCollapsed(mode, composerWasCollapsed(mode), false);
});
{
  const form = buildFormElement();
  form.querySelector('.odoosh-save').addEventListener('click', saveBuildForm);
  form.querySelector('.odoosh-cancel').addEventListener('click', cancelBuildForm);
  form.querySelectorAll('input').forEach((input) => {
    input.addEventListener('input', () => showBuildError(''));
  });
}

// Framed by the desktop app, which says so in the URL. `/docs` is a link out
// of this page with no way back — the app's window has no address bar and no
// Back — and it is the one page here that needs the network. In a browser tab
// it stays, because there a link out is just a link out.
if (new URLSearchParams(location.search).has('app')) {
  document.getElementById('api-docs').hidden = true;
  // The parent injects the admin key; this is how it knows the listener is
  // up. No secret in the ping. `*` because the shell origin is Tauri's, not
  // ours, and we do not guess it.
  if (window.parent !== window) {
    window.parent.postMessage({type: 'os-ready'}, '*');
  }
}

connectRegistrySocket();
restoreScreen();
setConnectMode(localStorage.getItem('osConnectMode'));
setInterval(tickSessionAges, 1000);
Promise.allSettled([loadContainers(), reattachSessions(), loadTargets()]);
