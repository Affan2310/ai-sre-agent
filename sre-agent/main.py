"""AI SRE Agent: dashboard and investigation API."""
import asyncio
import hmac
import json
import os
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from google.cloud import firestore
from pydantic import BaseModel, Field

import agent
from tools import PROJECT, TARGET

PASSCODE = os.environ.get("DEMO_PASSCODE", "")
RUN_LIMIT = int(os.environ.get("RUN_LIMIT", "20"))  # lifetime cap per model, protects the budget
INVESTIGATION_TIMEOUT = 180

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_attempts: dict[str, deque] = defaultdict(deque)
_busy = asyncio.Lock()
_db = None
_history = {"at": 0.0, "items": []}  # short cache, so page loads cannot run up Firestore reads
HISTORY_FIELDS = ["id", "created", "title", "verdict", "severity", "confidence", "meta.duration_s"]


def db():
    global _db
    _db = _db or firestore.AsyncClient(project=PROJECT)
    return _db


def client_ip(request: Request) -> str:
    # Cloud Run's front end appends the real client address last.
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[-1].strip() or (request.client.host if request.client else "unknown")


def check_passcode(request: Request, supplied: str):
    now, tries = time.time(), _attempts[client_ip(request)]
    while tries and tries[0] < now - 300:
        tries.popleft()
    if len(tries) >= 8:
        raise HTTPException(429, "Too many attempts. Please wait five minutes.")
    if not PASSCODE or not hmac.compare_digest(supplied.encode(), PASSCODE.encode()):
        tries.append(now)
        raise HTTPException(401, "That passcode is not correct.")


async def reserve_run():
    ref = db().collection("usage").document(agent.MODEL)

    @firestore.async_transactional
    async def txn(tx):
        used = ((await ref.get(transaction=tx)).to_dict() or {}).get("runs", 0)
        if used >= RUN_LIMIT:
            return False
        tx.set(ref, {"runs": used + 1})
        return True
    return await txn(db().transaction())


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST":
        size = request.headers.get("content-length", "")
        if not size.isdigit() or int(size) > 2048:
            return JSONResponse({"detail": "Request is too large."}, 413)
    response = await call_next(request)
    response.headers.update({
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
    })
    return response


class InvestigateBody(BaseModel):
    passcode: str = Field(min_length=1, max_length=64)


@app.get("/", response_class=HTMLResponse)
def home():
    return (Path(__file__).parent / "static" / "index.html").read_text()


@app.get("/api/incidents")
async def incidents():
    if time.monotonic() - _history["at"] > 15 or not _history["at"]:
        query = db().collection("incidents").order_by("created", direction=firestore.Query.DESCENDING).limit(20).select(HISTORY_FIELDS)
        try:
            async with asyncio.timeout(10):
                _history["items"] = [d.to_dict() async for d in query.stream()]
            _history["at"] = time.monotonic()
        except Exception as exc:
            print(json.dumps({"severity": "ERROR", "message": f"history read failed: {type(exc).__name__}: {str(exc)[:300]}"}), flush=True)
            raise HTTPException(503, "Incident history is unavailable right now.")
    return _history["items"]


@app.get("/api/incidents/{incident_id}")
async def incident(incident_id: str):
    if not re.fullmatch(r"INC-[0-9A-F]{8}", incident_id):
        raise HTTPException(404, "Incident not found.")
    try:
        snap = await asyncio.wait_for(db().collection("incidents").document(incident_id).get(), 10)
    except Exception:
        raise HTTPException(503, "That incident could not be loaded. Please try again.")
    if not snap.exists:
        raise HTTPException(404, "Incident not found.")
    return {**snap.to_dict(), "saved": True}


@app.post("/api/investigate")
async def investigate(body: InvestigateBody, request: Request):
    check_passcode(request, body.passcode)
    if _busy.locked():
        raise HTTPException(409, "An investigation is already running. Please wait for it to finish.")
    try:
        allowed = await asyncio.wait_for(reserve_run(), 15)
    except Exception as exc:
        print(json.dumps({"severity": "ERROR", "message": f"usage counter failed: {type(exc).__name__}: {str(exc)[:300]}"}), flush=True)
        raise HTTPException(503, "The incident database is unavailable. Please try again shortly.")
    if not allowed:
        raise HTTPException(429, "The demo's investigation budget is used up.")

    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: str, data: dict):
        await queue.put(f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n")

    async def work():
        incident_id = "INC-" + uuid.uuid4().hex[:8].upper()
        try:
            async with _busy, asyncio.timeout(INVESTIGATION_TIMEOUT):
                result = await agent.investigate(emit)
            result.update(id=incident_id, service=TARGET, created=datetime.now(timezone.utc).isoformat())
            try:
                await asyncio.wait_for(db().collection("incidents").document(incident_id).set(result), 15)
                result["saved"], _history["at"] = True, 0.0
            except Exception as exc:
                print(json.dumps({"severity": "ERROR", "message": f"incident save failed: {type(exc).__name__}: {str(exc)[:300]}"}), flush=True)
                result["saved"] = False
            await emit("result", result)
        except TimeoutError:
            await emit("error", {"message": "The investigation took too long and was stopped. Please try again."})
        except Exception as exc:
            print(json.dumps({"severity": "ERROR", "message": f"investigation failed: {type(exc).__name__}: {str(exc)[:500]}"}), flush=True)
            await emit("error", {"message": "The investigation could not be completed. Please try again in a minute."})
        finally:
            await queue.put(None)

    async def stream():
        task = asyncio.create_task(work())
        try:
            while (item := await queue.get()) is not None:
                yield item
        finally:
            task.cancel()

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
