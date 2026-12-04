/**
 * websocket.js — the one WebSocket connection of the browser tab (WS /api/websocket).
 *
 * Layout opens it after the login (connect) and closes it at the logout or unmount (disconnect). It reconnects
 * with exponential backoff (1 s, doubled up to 30 s). Components do not open their own connection, they subscribe:
 *
 *   useEffect(() => subscribe(msg => { ... }), []);       // every message (build, mirror, buildlog, ...)
 *   useEffect(() => subscribeStatus(setConnected), []);  // true / false, called at once with the current state
 *
 * Build log stream: the server sends the log of one build per connection (startBuildLog, stopBuildLog). The
 * buildlog messages carry the build_id, a message of a previous stream is to be ignored by the page. The stream is
 * started again after a reconnect (the server ends it with the connection); the page gets the log again from the
 * start and clears its view on onRestart.
 */
import { wsUrl } from './base';

const SUBJECT_BUILDLOG = 8;
const ACTION_START = 4;
const ACTION_STOP = 5;

const listeners = new Set();
const statusListeners = new Set();

let ws = null;
let connected = false;
let wanted = false;       // connect() called and not disconnected
let retryTimer = null;
let delay = 1000;
let buildLog = null;      // { buildId, onRestart } of the current build log stream

function setConnected(value) {
  if (connected === value) return;
  connected = value;
  statusListeners.forEach(fn => fn(value));
}

function send(msg) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(msg));
    return true;
  }
  return false;
}

function open() {
  const socket = new WebSocket(wsUrl('/api/websocket'));
  ws = socket;

  socket.onopen = () => {
    if (ws !== socket) return;
    delay = 1000;
    setConnected(true);
    if (buildLog) {
      buildLog.onRestart?.();
      send({ subject: SUBJECT_BUILDLOG, action: ACTION_START, data: { build_id: buildLog.buildId } });
    }
  };

  socket.onclose = (evt) => {
    if (ws !== socket) return;
    ws = null;
    setConnected(false);
    if (evt.code === 4401) wanted = false;  // login ended ({"status": 401} before): no reconnect, Layout logs out
    if (wanted) {
      retryTimer = setTimeout(open, delay);
      delay = Math.min(delay * 2, 30000);
    }
  };

  socket.onerror = () => socket.close();  // onclose handles the retry

  socket.onmessage = (evt) => {
    let msg;
    try { msg = JSON.parse(evt.data); } catch { return; }
    listeners.forEach(fn => {
      try { fn(msg); } catch (e) { console.error('websocket listener failed', e); }
    });
  };
}

/** Opens the connection of the tab (once, more calls do nothing). */
export function connect() {
  if (wanted) return;
  wanted = true;
  delay = 1000;
  open();
}

/** Closes the connection, no reconnect. */
export function disconnect() {
  wanted = false;
  clearTimeout(retryTimer);
  retryTimer = null;
  const socket = ws;
  ws = null;
  socket?.close();
  setConnected(false);
}

/** Calls fn with every message; returns the unsubscribe function (the cleanup of useEffect). */
export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

/** Calls fn with the connection state, at once and on every change; returns the unsubscribe function. */
export function subscribeStatus(fn) {
  statusListeners.add(fn);
  fn(connected);
  return () => statusListeners.delete(fn);
}

/**
 * Starts the log stream of a build (it replaces the stream before). onRestart is called before the stream starts
 * again after a reconnect.
 */
export function startBuildLog(buildId, onRestart) {
  buildLog = { buildId, onRestart };
  send({ subject: SUBJECT_BUILDLOG, action: ACTION_START, data: { build_id: buildId } });
  // not connected: onopen starts it
}

/** Stops the log stream of the build (only if it is still the current one). */
export function stopBuildLog(buildId) {
  if (!buildLog || buildLog.buildId !== buildId) return;
  buildLog = null;
  send({ subject: SUBJECT_BUILDLOG, action: ACTION_STOP });
}
