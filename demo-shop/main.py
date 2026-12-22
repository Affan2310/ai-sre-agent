"""Small shop. Requests are logged as structured JSON for Cloud Logging."""
import base64
import hashlib
import hmac
import json
import os
import random
import socket
import time
import traceback
import uuid
from collections import defaultdict, deque
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

PASSCODE = os.environ.get("DEMO_PASSCODE", "")
PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
REVISION = os.environ.get("K_REVISION", "local")
SESSION_SECONDS = 120
MAX_BODY = 4096

CATALOG = {
    "kb-01": ("Mechanical keyboard", Decimal("4999.00")),
    "ms-02": ("Wireless mouse", Decimal("1499.00")),
    "hd-03": ("Noise-cancelling headphones", Decimal("8999.00")),
    "st-04": ("Laptop stand", Decimal("1999.00")),
}
RULES = {
    "a": {"version": "tax-rules-118", "rates": {"IN-KA": Decimal("0.18"), "IN-MH": Decimal("0.18"), "IN-DL": Decimal("0.18")}},
    "b": {"version": "tax-rules-119", "rates": {"IN-KA": None, "IN-MH": Decimal("0.18"), "IN-DL": Decimal("0.18")}},
}

CACHE_TTL = {"a": 300, "b": 300, "c": 0, "d": 300}
WAREHOUSES = ("blr-1", "bom-1", "del-1", "maa-1")
SLOW_MS = 2000
ORDERS_DB = ("10.20.0.5", 5432)  # private address
DB_CONNECT_TIMEOUT = 3.0
DB_ATTEMPTS = 2

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_attempts: dict[str, deque] = defaultdict(deque)


def log(severity: str, message: str, request: Request | None = None, **fields):
    entry = {"severity": severity, "message": message, "component": "shop-api", "revision": REVISION, **fields}
    if request is not None:
        entry["request_id"] = request.state.request_id
        trace = request.headers.get("x-cloud-trace-context", "").split("/")[0]
        if trace and PROJECT:
            entry["logging.googleapis.com/trace"] = f"projects/{PROJECT}/traces/{trace}"
    print(json.dumps(entry, default=str), flush=True)


# ---- signed, short-lived session (stateless, so it works across instances) ----
def _sign(payload: str) -> str:
    return hmac.new(PASSCODE.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_session(variant: str) -> str:
    payload = f"{variant}.{int(time.time()) + SESSION_SECONDS}"
    return base64.urlsafe_b64encode(f"{payload}.{_sign(payload)}".encode()).decode()


def read_session(token: str | None) -> str:
    try:
        variant, exp, sig = base64.urlsafe_b64decode((token or "").encode()).decode().split(".")
        if PASSCODE and hmac.compare_digest(sig, _sign(f"{variant}.{exp}")) and int(exp) > time.time():
            return variant
    except ValueError:
        pass
    return "a"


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


@app.middleware("http")
async def request_context(request: Request, call_next):
    request.state.request_id = uuid.uuid4().hex[:12]
    if request.method == "POST":
        size = request.headers.get("content-length", "")
        if not size.isdigit() or int(size) > MAX_BODY:
            return JSONResponse({"detail": "Request is too large."}, 413)
    response = await call_next(request)
    response.headers.update({
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
    })
    return response


class SessionBody(BaseModel):
    passcode: str = Field(min_length=1, max_length=64)
    option: int = Field(ge=1, le=3)


class CheckoutBody(BaseModel):
    sku: str = Field(max_length=16)
    quantity: int = Field(ge=1, le=10)
    region: str = Field(pattern=r"^IN-(KA|MH|DL)$")


@app.get("/", response_class=HTMLResponse)
def home():
    return (Path(__file__).parent / "static" / "index.html").read_text()


@app.get("/api/products")
def products():
    return [{"sku": s, "name": n, "price": str(p)} for s, (n, p) in CATALOG.items()]


@app.post("/api/session")
def session(body: SessionBody, request: Request):
    check_passcode(request, body.passcode)
    return {"session": make_session({1: "b", 2: "c", 3: "d"}[body.option])}


def order_total(sku: str, quantity: int, region: str, rules: dict) -> Decimal:
    subtotal = CATALOG[sku][1] * quantity
    tax = subtotal * rules["rates"][region]
    return (subtotal + tax).quantize(Decimal("0.01"))


def fetch_stock(warehouse: str, sku: str) -> int:
    time.sleep(random.uniform(0.4, 0.65))
    return 40


def check_inventory(sku: str, cache_ttl: int) -> dict:
    """Stock and reservation lookups per warehouse; served from cache while the TTL is valid."""
    started, calls, slowest = time.perf_counter(), 0, 0.0
    if cache_ttl <= 0:
        for warehouse in WAREHOUSES:
            for _ in ("stock", "reserved"):
                t = time.perf_counter()
                fetch_stock(warehouse, sku)
                calls, slowest = calls + 1, max(slowest, time.perf_counter() - t)
    return {"inventory_ms": round((time.perf_counter() - started) * 1000), "backend_calls": calls,
            "cache_hits": 0 if calls else len(WAREHOUSES) * 2, "cache_ttl_s": cache_ttl, "slowest_call_ms": round(slowest * 1000)}


def connect_orders_db(request: Request, ctx: dict):
    host, port = ORDERS_DB
    for attempt in range(1, DB_ATTEMPTS + 1):
        started = time.perf_counter()
        try:
            return socket.create_connection((host, port), timeout=DB_CONNECT_TIMEOUT)
        except OSError as exc:
            ms = round((time.perf_counter() - started) * 1000)
            log("WARNING", f"orders-db connect attempt {attempt}/{DB_ATTEMPTS} to {host}:{port} failed after {ms}ms: {type(exc).__name__}: {exc}", request, **ctx)
            if attempt == DB_ATTEMPTS:
                raise


@app.post("/api/checkout")
def checkout(body: CheckoutBody, request: Request, x_shop_session: str | None = Header(default=None, max_length=256)):
    started = time.perf_counter()
    if body.sku not in CATALOG:
        raise HTTPException(404, "Product not found.")
    profile = read_session(x_shop_session)
    rules = RULES.get(profile, RULES["a"])
    order_id = "ord_" + uuid.uuid4().hex[:10]
    ctx = {"order_id": order_id, "region": body.region, "rules_version": rules["version"]}
    log("INFO", f"checkout started order={order_id} sku={body.sku} qty={body.quantity} region={body.region}", request, **ctx)
    stock = check_inventory(body.sku, CACHE_TTL[profile])
    log("INFO", "inventory check sku={} duration_ms={inventory_ms} backend_calls={backend_calls} cache_hits={cache_hits} "
        "cache_ttl_s={cache_ttl_s} slowest_call_ms={slowest_call_ms}".format(body.sku, **stock), request, **ctx)
    if profile == "d":
        try:
            connect_orders_db(request, ctx).close()
        except OSError as exc:
            ms = round((time.perf_counter() - started) * 1000)
            log("ERROR", f"checkout failed order={order_id}: could not save order, no connection to orders-db: {type(exc).__name__}: {exc}\n{traceback.format_exc()}",
                request, http_status=503, latency_ms=ms, **ctx)
            return JSONResponse({"detail": "Service Unavailable", "request_id": request.state.request_id}, 503)
    try:
        total = order_total(body.sku, body.quantity, body.region, rules)
    except Exception as exc:
        ms = round((time.perf_counter() - started) * 1000)
        log("ERROR", f"Unhandled exception in POST /api/checkout: {type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            request, http_status=500, latency_ms=ms, **ctx)
        return JSONResponse({"detail": "Internal Server Error", "request_id": request.state.request_id}, 500)
    ms = round((time.perf_counter() - started) * 1000)
    if ms > SLOW_MS:
        log("WARNING", f"slow request POST /api/checkout order={order_id} duration_ms={ms} threshold_ms={SLOW_MS} inventory_ms={stock['inventory_ms']}", request, **ctx)
    log("INFO", f"checkout completed order={order_id} total={total}", request, http_status=200, latency_ms=ms, **ctx)
    return {"order_id": order_id, "total": str(total)}
