/* ws.js — the WebSocket client.
 *
 * One socket per tab. It reconnects with a backoff, and it never throws at the
 * caller: a dropped socket is a state the UI shows, not an exception the rest
 * of the app has to handle. Every message is JSON in both directions.
 */

export class Connection {
  constructor({ onMessage, onOpen, onClose }) {
    this.onMessage = onMessage || (() => {});
    this.onOpen = onOpen || (() => {});
    this.onClose = onClose || (() => {});
    this.ws = null;
    this.retry = 0;
    this.closed = false;
    this._timer = null;
  }

  connect() {
    if (this.closed) return;
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${location.host}/ws${location.search}`;
    let ws;
    try {
      ws = new WebSocket(url);
    } catch (e) {
      this._schedule();
      return;
    }
    this.ws = ws;

    ws.onopen = () => {
      this.retry = 0;
      this.onOpen();
    };
    ws.onmessage = (ev) => {
      let data;
      try {
        data = JSON.parse(ev.data);
      } catch (e) {
        // A frame that will not parse is a protocol bug, not a reason to
        // silently drop the rest of the stream. Log it so it is visible.
        console.error('bad frame', ev.data && ev.data.slice(0, 200));
        return;
      }
      try {
        this.onMessage(data);
      } catch (e) {
        console.error('handler failed for', data && data.type, e);
      }
    };
    ws.onclose = () => {
      this.ws = null;
      this.onClose();
      this._schedule();
    };
    ws.onerror = () => {
      try { ws.close(); } catch (e) { /* already gone */ }
    };
  }

  _schedule() {
    if (this.closed) return;
    // 400ms, 800ms, 1.6s … capped at 8s. A server restart is a couple of
    // seconds; a longer outage should not spin the CPU.
    const delay = Math.min(8000, 400 * Math.pow(2, this.retry));
    this.retry += 1;
    clearTimeout(this._timer);
    this._timer = setTimeout(() => this.connect(), delay);
  }

  send(payload) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    try {
      this.ws.send(JSON.stringify(payload));
      return true;
    } catch (e) {
      return false;
    }
  }

  close() {
    this.closed = true;
    clearTimeout(this._timer);
    if (this.ws) {
      try { this.ws.close(); } catch (e) { /* already gone */ }
    }
  }
}
