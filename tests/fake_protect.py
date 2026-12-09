"""Minimal fake of the UniFi Protect Integration API for integration tests.

  POST /proxy/protect/integration/v1/cameras/{id}/talkback-session
  GET  /proxy/protect/integration/v1/cameras/{id}/rtsps-stream
  WS   /proxy/protect/integration/v1/subscribe/events   (sends one ring after RING_DELAY s)
Run: uvicorn fake_protect:app --port 18443   (env TALKBACK_PORT = UDP port of the 'speaker')
"""
import asyncio
import contextlib
import json
import os

from fastapi import FastAPI, Header, HTTPException, WebSocket

app = FastAPI()
P = "/proxy/protect/integration/v1"
CAM = os.getenv("FAKE_CAMERA_ID", "aaaaaaaaaaaa")
KEY = os.getenv("FAKE_API_KEY", "testkey12345")
LOG = []


def check(key):
    if key != KEY:
        raise HTTPException(status_code=401)


@app.post(P + "/cameras/{cid}/talkback-session")
async def talkback(cid: str, x_api_key: str = Header(None)):
    check(x_api_key)
    LOG.append(("talkback", cid))
    print("FAKE talkback-session", cid, flush=True)
    return {"url": f"rtp://127.0.0.1:{os.environ['TALKBACK_PORT']}", "codec": "opus",
            "samplingRate": 24000, "bitsPerSample": 16}


@app.get(P + "/cameras/{cid}/rtsps-stream")
async def rtsps(cid: str, x_api_key: str = Header(None)):
    check(x_api_key)
    return {"high": None, "medium": None, "low": "rtsps://127.0.0.1:7441/fake?enableSrtp"}


@app.websocket(P + "/subscribe/events")
async def events(ws: WebSocket):
    if ws.headers.get("x-api-key") != KEY:
        await ws.close(code=4401)
        return
    await ws.accept()
    print("FAKE events client connected", flush=True)
    await asyncio.sleep(float(os.getenv("RING_DELAY", "2")))
    await ws.send_text(json.dumps({"type": "add", "item": {
        "id": "ring-1", "modelKey": "event", "type": "ring", "start": 1, "end": None, "device": CAM}}))
    print("FAKE ring sent", flush=True)
    with contextlib.suppress(Exception):    # the bridge closed the stream
        while True:
            await ws.receive_text()
