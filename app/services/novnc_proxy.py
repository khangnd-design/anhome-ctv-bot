"""Loopback-only noVNC transport. AdminAuthMiddleware protects both protocols."""

from __future__ import annotations

import asyncio
from contextlib import suppress

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse, Response
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.config import settings

router = APIRouter()
VNC_URL = "/vnc/vnc.html?autoconnect=true&resize=scale&path=vnc/websockify"


@router.get("/vnc/")
async def vnc_index():
    if not settings.novnc_enabled:
        raise HTTPException(404, "noVNC is disabled")
    return RedirectResponse(VNC_URL, 303)


@router.api_route("/vnc/{path:path}", methods=["GET", "HEAD"])
async def vnc_http(path: str, request: Request):
    if not settings.novnc_enabled:
        raise HTTPException(404, "noVNC is disabled")
    if path.startswith("/") or ".." in path.split("/") or any(c in path for c in ("\\", ":", "\0")):
        raise HTTPException(400, "Invalid noVNC path")
    headers = {key: value for key, value in request.headers.items() if key.lower() in {
        "accept", "accept-encoding", "if-none-match", "if-modified-since", "range",
    }}
    # Drop Accept-Encoding because httpx decodes content before forwarding it.
    headers.pop("accept-encoding", None)
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=15) as client:
            upstream = await client.request(request.method, f"http://127.0.0.1:6080/{path}",
                                            params=request.query_params, headers=headers)
    except httpx.HTTPError:
        raise HTTPException(502, "noVNC is unavailable") from None
    response_headers = {key: value for key, value in upstream.headers.items() if key in {
        "content-type", "etag", "last-modified", "accept-ranges", "content-range",
    }}
    if upstream.is_redirect:
        raise HTTPException(502, "Unexpected noVNC redirect")
    return Response(upstream.content, status_code=upstream.status_code, headers=response_headers)


@router.websocket("/vnc/websockify")
async def vnc_websocket(websocket: WebSocket):
    if not settings.novnc_enabled:
        await websocket.close(code=1008)
        return
    protocols = [p for p in websocket.scope.get("subprotocols", []) if p == "binary"]
    try:
        async with connect("ws://127.0.0.1:6080/websockify", subprotocols=protocols or None,
                           open_timeout=10, max_size=2 * 1024 * 1024, max_queue=16) as upstream:
            await websocket.accept(subprotocol=upstream.subprotocol)

            async def to_vnc():
                while True:
                    event = await websocket.receive()
                    if event["type"] == "websocket.disconnect":
                        return
                    message = event.get("bytes") if event.get("bytes") is not None else event.get("text")
                    if isinstance(message, (str, bytes)):
                        await upstream.send(message)

            async def to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [asyncio.create_task(to_vnc()), asyncio.create_task(to_browser())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await websocket.close(code=1000)
    except (OSError, WebSocketException, WebSocketDisconnect):
        # Browser disconnects and upstream connection failures are expected boundaries.
        with suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=1011)
