"""The aiohttp server: static files, one WebSocket, and the token.

One process, one event loop, one WebSocket per tab. The protocol is JSON in
both directions and deliberately small:

    client → server
        {"op": "prompt",   "text": "…", "session": 1}
        {"op": "command",  "text": "/mode danger", "session": 1}
        {"op": "cancel",   "session": 1}
        {"op": "permission", "id": "…", "decision": "yes"}
        {"op": "theme",    "name": "amber"}
        {"op": "mode",     "mode": "danger", "session": 1}
        {"op": "model",    "model": "…", "session": 1}
        {"op": "source",   "source": "nvidia", "session": 1}
        {"op": "source_models", "source": "nvidia", "session": 1}
        {"op": "source_models_live", "source": "nvidia"}
        {"op": "source_key", "source": "nvidia", "key": "nvapi-…"}
        {"op": "hunt",     "session": 1}
        {"op": "hunt_start", "target": "example.com", "fresh": false,
         "loop": false, "wave": null, "session": 1}
        {"op": "hunt_stop", "session": 1}
        {"op": "hunt_campaign", "scope": "example.com", "session": 1}
        {"op": "hunt_summary", "session": 1}
        {"op": "pentest",  "session": 1}
        {"op": "pentest_act", "action": "click", "x": 120, "y": 340}
        {"op": "pentest_close", "session": 1}
        {"op": "rce",      "session": 1}
        {"op": "rce_exec", "command": "id", "session": 1}
        {"op": "rce_select", "session_id": "rce-1"}
        {"op": "rce_close", "session_id": "rce-1"}
        {"op": "effort",   "level": "high", "session": 1}
        {"op": "think",    "on": true, "session": 1}
        {"op": "compact",  "session": 1}
        {"op": "new_session", "name": "…"}
        {"op": "switch_session", "uid": 2}
        {"op": "close_session", "uid": 2}
        {"op": "rename_session", "uid": 2, "name": "…"}
        {"op": "state"}

    server → client
        {"type": "state", …}          the cold-start snapshot
        {"type": "text_delta", …}     coalesced at 30 fps by the bus
        {"type": "tool_call", …}
        {"type": "permission", …}
        {"type": "sessions", …}
        {"type": "theme", …}
        …everything else the engine yields, verbatim

Auth
----
A random token is generated at launch and printed in the URL. Every request
must carry it — as ``?token=`` on the WebSocket, or as the ``zim_token``
cookie the index route sets. Local-only by default; ``--host 0.0.0.0`` is
allowed but the token is still required, and the launch banner says so.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import secrets
import socket
import sys
import time
from pathlib import Path

from aiohttp import WSMsgType, web

from .. import agent as agent_mod
from ..config import Config
from .bus import EventBus
from .harness import WebHarness

STATIC = Path(__file__).parent / "static"

#: How long a WebSocket send may take before the client is considered dead.
#: A tab that has been suspended by the browser stops reading; without this
#: the send coroutine would sit on the socket buffer forever.
SEND_TIMEOUT = 10.0


def _json_default(value):
    """Serialise the engine's dataclasses.

    The engine's events are plain dicts, but the *values* inside them are not
    always JSON-native: a ``tool_call`` carries a ``tools.Preview`` dataclass,
    and a ``tool_result``'s meta can carry a ``Path``. ``json.dumps`` raises on
    those, and a raise inside the send pump kills the pump — which looks to the
    operator exactly like "the browser stopped receiving events mid-turn".

    So the encoder is total: a dataclass becomes its fields, a Path becomes a
    string, a set becomes a list, and anything else becomes its repr rather
    than taking the connection down.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return list(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return repr(value)


def dumps(payload: dict) -> str:
    return json.dumps(payload, default=_json_default)


def free_port(host: str = "127.0.0.1", start: int = 8765) -> int:
    """The first free port at or above *start*."""
    for port in range(start, start + 200):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    return start


class WebServer:
    """Owns the aiohttp app, the harness and the bus."""

    def __init__(self, cfg: Config, *, host: str = "127.0.0.1",
                 port: int = 8765, token: str | None = None) -> None:
        self.cfg = cfg
        self.host = host
        self.port = port
        self.token = token or secrets.token_urlsafe(18)
        self.bus = EventBus()
        self.harness = WebHarness(cfg, self.bus)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._started = 0.0

    # ---- auth -------------------------------------------------------------
    def _authorised(self, request: web.Request) -> bool:
        if request.query.get("token") == self.token:
            return True
        if request.cookies.get("zim_token") == self.token:
            return True
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer ") and header[7:] == self.token:
            return True
        return False

    # ---- routes -----------------------------------------------------------
    def build(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._ws)
        app.router.add_get("/api/state", self._api_state)
        app.router.add_get("/api/stats", self._api_stats)
        app.router.add_get("/api/shot", self._api_shot)
        app.router.add_get("/healthz", self._healthz)
        app.router.add_static("/static/", STATIC, show_index=False)
        app.on_shutdown.append(self._on_shutdown)
        return app

    async def _index(self, request: web.Request) -> web.StreamResponse:
        if not self._authorised(request):
            return web.Response(status=403, text="forbidden — token required")
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        resp = web.Response(text=html, content_type="text/html")
        # The cookie is what lets the page's own subresource requests (the
        # vendored anime.js, the CSS) load without threading the token through
        # every URL. HttpOnly so a script cannot read it back out.
        resp.set_cookie("zim_token", self.token, httponly=True,
                        samesite="Strict", path="/")
        return resp

    async def _healthz(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "uptime": time.time() - self._started})

    async def _api_state(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return web.json_response({"error": "forbidden"}, status=403)
        return web.json_response(self.harness.state_payload())

    async def _api_stats(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return web.json_response({"error": "forbidden"}, status=403)
        return web.json_response({
            "bus": self.bus.stats(),
            "sessions": len(self.harness.book),
            "uptime": time.time() - self._started,
        })

    async def _api_shot(self, request: web.Request) -> web.StreamResponse:
        """Serve one pentest-browser screenshot.

        The picture is the pane's input device — the marks are drawn on it, so
        what the operator sees is what the model sees. It lives on disk under
        the state dir, and the browser cannot read that path, so the server
        hands it over.

        The path is *not* taken from the query string: a route that serves any
        file a caller names is a file-read hole with a token in front of it.
        The only file this serves is the one the session itself recorded as its
        newest screenshot, which is why the answer is "the current shot" and
        not "this path".
        """
        if not self._authorised(request):
            return web.Response(status=403, text="forbidden — token required")
        session = self.harness.session(request.query.get("session") or None)
        pb = self.harness._pentest(session)  # noqa: SLF001 - same package
        path = getattr(pb, "_last_shot", "") if pb is not None else ""
        if not path:
            return web.Response(status=404, text="no screenshot yet")
        try:
            data = Path(path).read_bytes()
        except OSError:
            return web.Response(status=404, text="screenshot is gone")
        return web.Response(body=data, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    # ---- the WebSocket ----------------------------------------------------
    async def _ws(self, request: web.Request) -> web.StreamResponse:
        if not self._authorised(request):
            return web.Response(status=403, text="forbidden — token required")
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)

        # Which session this tab is watching. A tab can switch, and the
        # subscription follows it — one socket, one session at a time, which
        # is what keeps a background tab from receiving another session's
        # stream and painting it into the wrong transcript.
        uid = self.harness.book.shown().uid
        sub = self.bus.subscribe(uid)
        # One lock per connection. The pump task and the request handler both
        # write to this socket — the pump with engine events, the handler with
        # the reply to a client op — and aiohttp's send_str is not safe for two
        # concurrent writers. Without the lock the frames interleave and the
        # client's JSON.parse starts failing, which looks exactly like "the
        # browser stopped receiving events mid-turn".
        lock = asyncio.Lock()
        sender = asyncio.create_task(self._pump(ws, sub, lock),
                                     name=f"zim-ws-send-{uid}")
        try:
            await self._send(ws, lock=lock,
                             payload={"type": "state",
                                      "state": self.harness.state_payload()})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    new_uid = await self._handle(ws, data, uid, lock)
                    if new_uid is not None and new_uid != uid:
                        # Re-subscribe: the tab is now watching another session.
                        self.bus.unsubscribe(sub)
                        uid = new_uid
                        sub = self.bus.subscribe(uid)
                        sender.cancel()
                        sender = asyncio.create_task(
                            self._pump(ws, sub, lock),
                            name=f"zim-ws-send-{uid}")
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            sender.cancel()
            self.bus.unsubscribe(sub)
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        return ws

    async def _pump(self, ws: web.WebSocketResponse, sub, lock) -> None:
        """Drain one subscriber's queue onto the socket.

        A failure to *serialise* one event must not end the pump — the next
        event is still worth delivering, and a dead pump is indistinguishable
        from a dead server to the operator. Only a dead socket ends the loop.
        """
        try:
            while True:
                _kind, payload = await sub.get()
                try:
                    await self._send(ws, payload, lock)
                except Exception as e:  # noqa: BLE001
                    print(f"zimzilla web: dropped one event: "
                          f"{type(e).__name__}: {e}", file=sys.stderr)
                if ws.closed:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a dead socket ends the pump
            print(f"zimzilla web: send pump ended: {type(e).__name__}: {e}",
                  file=sys.stderr)
            return

    async def _send(self, ws: web.WebSocketResponse, payload: dict,
                    lock: asyncio.Lock | None = None) -> None:
        if ws.closed:
            return
        text = dumps(payload)
        try:
            if lock is not None:
                async with lock:
                    await asyncio.wait_for(ws.send_str(text),
                                           timeout=SEND_TIMEOUT)
            else:
                await asyncio.wait_for(ws.send_str(text), timeout=SEND_TIMEOUT)
        except (asyncio.TimeoutError, ConnectionResetError, RuntimeError):
            return

    # ---- client ops -------------------------------------------------------
    async def _handle(self, ws, data: dict, uid: int, lock=None) -> int | None:
        """Handle one client message. Returns a new session uid to follow."""
        op = str(data.get("op") or "")
        session = self.harness.session(data.get("session") or uid)

        if op == "prompt":
            text = str(data.get("text") or "").strip()
            if not text:
                return None
            if text.startswith("/"):
                result = self.harness.command(session, text)
                await self._send(ws, lock=lock, payload={"type": "command_result",
                                      "command": text, "result": result})
                if result.get("kind") == "compact_pending":
                    asyncio.create_task(self._compact(session))
                return None
            self.harness.start_turn(session, text)
            return None

        if op == "command":
            text = str(data.get("text") or "").strip()
            result = self.harness.command(session, text)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": text, "result": result})
            if result.get("kind") == "compact_pending":
                asyncio.create_task(self._compact(session))
            if result.get("kind") == "models_pending":
                asyncio.create_task(self._models(ws, lock, result.get("key") or ""))
            return None

        if op == "cancel":
            self.harness.cancel_turn(session)
            return None

        if op == "permission":
            self.harness.resolve_permission(str(data.get("id") or ""),
                                            str(data.get("decision") or "no"))
            return None

        if op == "theme":
            result = self.harness.set_theme(str(data.get("name") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/theme", "result": result})
            return None

        if op == "mode":
            result = self.harness.set_mode(session, str(data.get("mode") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/mode", "result": result})
            return None

        if op == "model":
            result = self.harness.set_model(session, str(data.get("model") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/model", "result": result})
            return None

        if op == "source":
            result = self.harness.set_source(session,
                                             str(data.get("source") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/source", "result": result})
            return None

        if op == "source_models":
            # The cached list, so the panel paints on the click. The live one
            # is a separate op because it is a network round-trip.
            result = self.harness.source_models(session,
                                                str(data.get("source") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/source models", "result": result})
            return None

        if op == "source_models_live":
            # Blocking fetch, off the loop: a slow gateway must not stall the
            # socket for every other session in the process.
            key = str(data.get("source") or "")
            result = await asyncio.to_thread(self.harness.warm_source_models,
                                             key)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/source models live",
                                  "result": result})
            return None

        if op == "source_key":
            key = str(data.get("source") or "")
            result = self.harness.save_source_key(key,
                                                  str(data.get("key") or ""))
            if result.get("ok"):
                # The catalog changed: the row that said "no key" now has one,
                # and the picker has to repaint from the engine's answer rather
                # than from a guess about what saving a key did.
                result = {**self.harness.source_key_saved(key),
                          "path": result.get("path"),
                          "tail": result.get("tail")}
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/source key", "result": result})
            return None

        if op == "pentest":
            self.harness.attach_panes(session)
            result = self.harness.pentest_snapshot(session)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/pentest-browser", "result": result})
            return None

        if op == "pentest_act":
            # Blocking: a browser round-trip. Off the loop, so a slow page
            # cannot stall every other session's socket.
            self.harness.attach_panes(session)
            result = await asyncio.to_thread(
                self.harness.pentest_act, session,
                str(data.get("action") or ""),
                url=str(data.get("url") or ""),
                x=data.get("x"), y=data.get("y"), mark=data.get("mark"),
                text=str(data.get("text") or ""),
                key=str(data.get("key") or ""), dy=data.get("dy") or 0)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/pentest-browser act",
                                  "result": result})
            return None

        if op == "pentest_close":
            result = await asyncio.to_thread(self.harness.pentest_close,
                                             session)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/pentest-browser close",
                                  "result": result})
            return None

        if op == "rce":
            self.harness.attach_panes(session)
            result = self.harness.rce_snapshot(session)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/rce", "result": result})
            return None

        if op == "rce_exec":
            # Blocking: a webshell round-trip or a reverse-shell read.
            self.harness.attach_panes(session)
            try:
                timeout = max(1, min(int(data.get("timeout") or 30), 600))
            except (TypeError, ValueError):
                timeout = 30
            result = await asyncio.to_thread(
                self.harness.rce_exec, session,
                str(data.get("command") or ""),
                str(data.get("session_id") or ""), timeout)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/rce exec", "result": result})
            return None

        if op == "rce_select":
            result = self.harness.rce_select(session,
                                             str(data.get("session_id") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/rce select", "result": result})
            return None

        if op == "rce_close":
            result = await asyncio.to_thread(
                self.harness.rce_close, session,
                str(data.get("session_id") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/rce close", "result": result})
            return None

        if op == "hunt":
            result = self.harness.hunt_snapshot(session)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/bug-hunt", "result": result})
            return None

        if op == "hunt_start":
            result = self.harness.hunt_start(
                session, str(data.get("target") or ""),
                fresh=bool(data.get("fresh")),
                loop=bool(data.get("loop")),
                wave=(int(data["wave"]) if str(data.get("wave") or "").isdigit()
                      else None))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/bug-hunt", "result": result})
            return None

        if op == "hunt_stop":
            result = self.harness.hunt_stop(session)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/stop-hunt", "result": result})
            return None

        if op == "hunt_campaign":
            # Reading a campaign off disk is a directory walk over every wave
            # and every finding, so it runs off the loop: a 278-wave campaign
            # must not stall the socket for every other session.
            result = await asyncio.to_thread(
                self.harness.hunt_campaign, session,
                str(data.get("scope") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/findings", "result": result})
            return None

        if op == "hunt_summary":
            result = self.harness.hunt_summary(session)
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/summary-hunt", "result": result})
            return None

        if op == "effort":
            result = self.harness.set_effort(session, str(data.get("level") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/effort", "result": result})
            return None

        if op == "think":
            result = self.harness.set_think(session, bool(data.get("on")))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/think", "result": result})
            return None

        if op == "compact":
            asyncio.create_task(self._compact(session))
            return None

        if op == "new_session":
            result = self.harness.new_session(str(data.get("name") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/new-session", "result": result})
            if result.get("ok"):
                return int(result["session"]["uid"])
            return None

        if op == "switch_session":
            result = self.harness.switch_session(int(data.get("uid") or 0))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/session", "result": result})
            if result.get("ok"):
                return int(result["session"]["uid"])
            return None

        if op == "close_session":
            result = self.harness.close_session(int(data.get("uid") or 0))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/close-session", "result": result})
            if result.get("ok"):
                return int(result["active"])
            return None

        if op == "rename_session":
            result = self.harness.rename_session(int(data.get("uid") or 0),
                                                 str(data.get("name") or ""))
            await self._send(ws, lock=lock, payload={"type": "command_result",
                                  "command": "/rename-session", "result": result})
            return None

        if op == "state":
            await self._send(ws, lock=lock, payload={"type": "state",
                                  "state": self.harness.state_payload()})
            return None

        await self._send(ws, lock=lock, payload={"type": "error",
                              "message": f"unknown op: {op}"})
        return None

    async def _models(self, ws, lock, key: str) -> None:
        """`/models <key>` — the free catalog, fetched off the event loop.

        The command answers `models_pending` because the fetch is a network
        round-trip; this is the answer that follows. It is sent as a
        `command_result` with `kind: "models"`, which is the shape the client
        already renders for `/model` — so the transcript line and the panel both
        work without a new renderer.
        """
        try:
            result = await asyncio.to_thread(self.harness.free_models_for, key)
        except Exception as e:  # noqa: BLE001 - a failed fetch is a message
            result = {"ok": False, "kind": "models", "key": key,
                      "error": f"{type(e).__name__}: {e}"}
        await self._send(ws, lock=lock, payload={
            "type": "command_result", "command": f"/models {key}",
            "result": result})

    async def _compact(self, session) -> None:
        self.harness.publish(session, {"type": "compacting",
                                       "used": session.last_call_input,
                                       "window": session.agent.context_window(),
                                       "threshold": session.agent.compact_threshold(),
                                       "trigger": "manual"})
        try:
            result = await self.harness.compact(session)
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "note": f"{type(e).__name__}: {e}"}
        self.harness.publish(session, {"type": "compacted",
                                       "ok": bool(result.get("ok")),
                                       "note": str(result.get("note") or "")})

    # ---- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        self._started = time.time()
        self.bus.start()
        app = self.build()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()

    async def stop(self) -> None:
        await self.harness.shutdown()
        await self.bus.stop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}/?token={self.token}"

    async def _on_shutdown(self, app: web.Application) -> None:
        await self.harness.shutdown()


def run(cfg: Config, *, host: str = "127.0.0.1", port: int | None = None,
        open_browser: bool = True, token: str | None = None) -> int:
    """Start the server and block until interrupted."""
    if port is None:
        port = free_port(host)
    server = WebServer(cfg, host=host, port=port, token=token)

    # Already started at the top of `main`, before the update check. Called
    # again here because it is idempotent and this is the one place that is
    # certain to run for a web launch — a session started by a test that calls
    # `web.server.run` directly never went through `main` at all.
    agent_mod.start_warm_imports()

    async def main() -> None:
        await server.start()
        print(f"\n  ◈ ZimZilla web — {server.url}\n", file=sys.stderr)
        if host in ("0.0.0.0", "::"):
            print("  ⚠ bound to all interfaces — the token is the only gate\n",
                  file=sys.stderr)
        if open_browser:
            try:
                import webbrowser
                webbrowser.open(server.url)
            except Exception:  # noqa: BLE001
                pass
        try:
            while True:
                await asyncio.sleep(3600)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
        finally:
            await server.stop()

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    return 0
