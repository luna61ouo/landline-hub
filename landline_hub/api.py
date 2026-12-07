"""Client API (phones and programs use the same one).

  POST /v1/pair                      {code} -> {client_id, token}       (no auth: one-time code)
  GET  /v1/events                    SSE: incoming / answered / ended / ...
  POST /v1/outbound                  {number, answer_detection?} -> {call_id}
  POST /v1/calls/{id}/answer
  POST /v1/calls/{id}/hangup
  WS   /v1/calls/{id}/media          binary: 20 ms 8 kHz PCM16 both ways
                                     text in:  {"type":"hangup"} | {"type":"clear"} | {"type":"dtmf","digits":"1"}
                                     text out: the same events as /v1/events for this call
  GET  /v1/status
  GET  /v1/history                  last 50 calls (a program only sees its own)

The credential goes in the Authorization header only (never in the URL,
where proxies log it).  Open streams re-check it every 15 s, so revoking a
client also cuts its event stream and any call it is on.
"""
from __future__ import annotations

import asyncio
import json

from aiohttp import WSMsgType, web

from .clients import ClientStore
from .domain.permissions import ClientRole
from .service import Hub

LIVE_MAX_FRAMES = 10          # line -> phone: at most 10 frames (200 ms) waiting for a person's phone


def build_app(hub: Hub, store: ClientStore) -> web.Application:
    app = web.Application()

    def token_of(request) -> str:
        h = request.headers.get("Authorization", "")
        return h[7:] if h.startswith("Bearer ") else ""

    def auth(request):
        return store.authenticate(token_of(request))

    def still_valid(request, c) -> bool:
        now = store.authenticate(token_of(request))
        return now is not None and now.client_id == c.client_id

    def need(request):
        c = auth(request)
        if c is None:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "unauthorized"}), content_type="application/json")
        return c

    async def pair(request):
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be JSON"}, status=400)
        r = store.pair(str(body.get("code", "")))
        if r is None:
            return web.json_response({"error": "invalid_or_expired_code"}, status=403)
        client, token = r
        return web.json_response({"client_id": client.client_id, "role": client.role.value, "token": token})

    async def events(request):
        c = need(request)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        key, q = hub.bus.subscribe(c)
        try:
            await resp.write(b": hello\n\n")
            for ev in hub.ringing_for(c):
                await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                except asyncio.TimeoutError:
                    if not still_valid(request, c):
                        break                        # revoked
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            hub.bus.unsubscribe(key)
        return resp

    async def outbound(request):
        c = need(request)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "bad_request"}, status=400)
        r = await hub.outbound(c, str(body.get("number", "")), bool(body.get("answer_detection", False)))
        status = 200 if r["ok"] else {"busy": 409, "not_permitted": 403, "rate_limited": 429}.get(r["error"], 400)
        return web.json_response(r, status=status)

    async def answer(request):
        c = need(request)
        r = await hub.answer(c, request.match_info["cid"])
        return web.json_response(r, status=200 if r["ok"] else 409)

    async def hangup(request):
        c = need(request)
        r = await hub.hangup(c, request.match_info["cid"])
        return web.json_response(r, status=200 if r["ok"] else 404)

    async def media(request):
        c = need(request)
        s = hub.sessions.get(request.match_info["cid"])
        if not s or s.owner != c.client_id:
            raise web.HTTPNotFound()
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=1 << 20)
        await ws.prepare(request)
        loop = asyncio.get_running_loop()
        live = c.role is ClientRole.HANDSET
        out: asyncio.Queue = asyncio.Queue(maxsize=LIVE_MAX_FRAMES if live else 250)

        def sink(pcm: bytes) -> None:
            if out.full() and live:          # a phone that fell behind: drop old audio, stay current
                out.get_nowait()
            try:
                out.put_nowait(pcm)
            except asyncio.QueueFull:
                pass

        s.sink = sink
        key, evq = hub.bus.subscribe(c)

        async def down():
            while True:
                pcm = await out.get()
                await ws.send_bytes(pcm)

        async def evs():
            while True:
                ev = await evq.get()
                if ev.get("call_id") == s.call_id:
                    await ws.send_str(json.dumps(ev, ensure_ascii=False))
                    if ev.get("type") == "ended":
                        await ws.close()
                        return

        program = c.role is ClientRole.AGENT

        async def up():
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    if program and not hub.callee_answered(s):
                        continue                     # nothing reaches the line during call set-up
                    hub.play(s, msg.data, live)
                elif msg.type == WSMsgType.TEXT:
                    try:
                        cmd = json.loads(msg.data)
                    except ValueError:
                        continue
                    t = cmd.get("type")
                    if t == "hangup":
                        await s.line.hangup()
                    elif t == "clear":
                        s.line.clear()
                    elif t == "dtmf":
                        if program and not hub.callee_answered(s):
                            continue
                        hub.press(s, str(cmd.get("digits", "")))

        async def recheck():
            while still_valid(request, c):
                await asyncio.sleep(15)

        tasks = [loop.create_task(x) for x in (down(), evs(), up(), s.line.ended.wait(), recheck())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            hub.bus.unsubscribe(key)
            if s.sink is sink:
                s.sink = None
            if not ws.closed:
                await ws.send_str(json.dumps({"type": "ended", "call_id": s.call_id,
                                              "reason": hub.end_reason_of(s), "by": s.line.ended_by}))
                await ws.close()
        return ws

    async def history(request):
        return web.json_response(hub.history_for(need(request)))

    async def status(request):
        c = need(request)
        ls = hub.line_state
        mine = lambda s: c.role is ClientRole.HANDSET or s.owner == c.client_id  # noqa: E731
        return web.json_response({"mode": hub.cfg.mode, "line": "free" if ls.__class__.__name__ == "Free" else "busy",
                                  "calls": [{"call_id": s.call_id, "direction": s.direction, "state": s.state}
                                            for s in hub.sessions.values() if mine(s)]})

    app.router.add_post("/v1/pair", pair)
    app.router.add_get("/v1/events", events)
    app.router.add_post("/v1/outbound", outbound)
    app.router.add_post("/v1/calls/{cid}/answer", answer)
    app.router.add_post("/v1/calls/{cid}/hangup", hangup)
    app.router.add_get("/v1/calls/{cid}/media", media)
    app.router.add_get("/v1/status", status)
    app.router.add_get("/v1/history", history)
    return app
