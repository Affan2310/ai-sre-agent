"""Read-only tools the agent can call. Every tool is scoped to one service."""
import asyncio
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from google.cloud import logging as cloud_logging
from google.cloud import run_v2
from google.genai import types

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
REGION = os.environ.get("SERVICE_REGION", "asia-south1")
TARGET = os.environ.get("TARGET_SERVICE", "demo-shop")
LOG_VIEW = f"projects/{PROJECT}/locations/global/buckets/_Default/views/demo-shop-view"
SERVICE = f"projects/{PROJECT}/locations/{REGION}/services/{TARGET}"
DOCS_URL = "https://developerknowledge.googleapis.com/v1/documents:searchDocumentChunks"
DOC_HOSTS = ("docs.cloud.google.com/", "cloud.google.com/")
SEVERITIES = ["DEFAULT", "INFO", "WARNING"]  # no ERROR-only view: it would hide slow requests and show old crashes
SLOW_SECONDS = 2.0
BURST_GAP_SECONDS = 30
MAX_ENTRY_CHARS = 1500
MAX_LOG_WAIT = 40

DECLARATIONS = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name="query_logs",
        description="Read recent log entries of the monitored service, newest first. Request logs and application logs are both included.",
        parameters_json_schema={"type": "object", "properties": {
            "min_severity": {"type": "string", "enum": SEVERITIES, "description": "WARNING also includes errors"},
            "minutes": {"type": "integer", "minimum": 1, "maximum": 60, "description": "How far back to look"},
            "contains": {"type": "string", "description": "Optional plain text the entry must contain"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
            "required": ["min_severity", "minutes"]}),
    types.FunctionDeclaration(
        name="get_service_details",
        description="Read the monitored Cloud Run service's configuration, networking, health conditions and recent revisions.",
        parameters_json_schema={"type": "object", "properties": {}}),
    types.FunctionDeclaration(
        name="search_docs",
        description="Search official Google Cloud documentation. Returns documents with IDs that can be cited.",
        parameters_json_schema={"type": "object", "properties": {
            "query": {"type": "string", "description": "2 to 6 keywords"}}, "required": ["query"]}),
])


def build_filter(min_severity: str, minutes: int, contains: str, now: datetime, not_before: datetime | None = None) -> str:
    severity = min_severity if min_severity in SEVERITIES else "DEFAULT"
    since = now - timedelta(minutes=max(1, min(int(minutes), 60)))
    since = (max(since, not_before) if not_before else since).strftime("%Y-%m-%dT%H:%M:%SZ")
    parts = [f'timestamp>="{since}"', f"severity>={severity}"]
    text = re.sub(r"[^A-Za-z0-9 _.:/\-]", "", contains or "")[:80].strip()
    if text:
        parts.append(f'SEARCH("{text}")' if " " not in text else f'SEARCH("`{text}`")')
    return " AND ".join(parts)


def flatten(entry) -> dict:
    payload, http = entry.payload, entry.http_request or {}
    out = {"time": entry.timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "severity": entry.severity or "DEFAULT"}
    if isinstance(payload, dict):
        out["text"] = str(payload.get("message", ""))
        out["fields"] = {k: v for k, v in payload.items() if k not in ("message", "component", "revision")}
    elif payload:
        out["text"] = str(payload)
    if http:
        path = re.sub(r"^https?://[^/]+", "", http.get("requestUrl", ""))
        out["text"] = f"{http.get('requestMethod', '')} {path} status={http.get('status', '')} latency={http.get('latency', '')}"
        out["kind"] = "request"
    out["revision"] = (entry.resource.labels or {}).get("revision_name", "") if entry.resource else ""
    out["text"] = out.get("text", "")[:MAX_ENTRY_CHARS]
    return out


def ratio(part: int, total: int) -> str:
    return f"{part} of {total} ({round(100 * part / total)}%)" if total else "0 of 0"


def summarise(path: str, group: list[dict]) -> dict:
    times = sorted(r["latency"] for r in group)
    errors, slow = sum(r["status"] >= 500 for r in group), sum(r["latency"] > SLOW_SECONDS for r in group)
    return {"path": path, "total": len(group), "server_errors": errors, "slow": slow,
            "server_errors_text": ratio(errors, len(group)), "slow_text": ratio(slow, len(group)),
            "median_latency_s": round(times[len(times) // 2], 2), "max_latency_s": round(times[-1], 2)}


def latest_burst(rows: list[dict]) -> dict | None:
    """Counts for the most recent run of failed or slow requests on one path."""
    bad = sorted((r for r in rows if r["status"] >= 500 or r["latency"] > SLOW_SECONDS), key=lambda r: r["time"], reverse=True)
    if not bad:
        return None
    path, start, end = bad[0]["path"], bad[0]["time"], bad[0]["time"]
    for r in bad:
        if (start - r["time"]).total_seconds() > BURST_GAP_SECONDS:
            break
        start = r["time"] if r["path"] == path else start
    group = [r for r in rows if r["path"] == path and start - timedelta(seconds=5) <= r["time"] <= end + timedelta(seconds=5)]
    return {**summarise(path, group), "from": start.isoformat(), "to": end.isoformat()}


class Toolbox:
    """Holds everything fetched in one investigation, so claims can be checked against it."""

    def __init__(self, emit):
        self.emit = emit
        self.logs: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}
        self._ids: dict[str, str] = {}
        self.marker = ""
        self.stats: list[dict] = []
        self.incident_from: datetime | None = None  # start of the latest failure

    async def call(self, name: str, args: dict) -> dict:
        try:
            if name == "query_logs":
                return await self.query_logs(**{k: args[k] for k in ("min_severity", "minutes", "contains", "limit") if k in args})
            if name == "get_service_details":
                return await self.service_details()
            if name == "search_docs":
                return await self.search_docs(str(args.get("query", "")))
            return {"error": "Unknown tool."}
        except Exception as exc:  # the model gets a short reason, details go to our own logs
            print(json.dumps({"severity": "WARNING", "message": f"tool {name} failed: {type(exc).__name__}: {str(exc)[:300]}"}), flush=True)
            await self.emit("step", {"kind": "warn", "title": f"{name} failed", "detail": "Continuing with the other sources."})
            return {"error": f"{name} is temporarily unavailable."}

    async def query_logs(self, min_severity="DEFAULT", minutes=15, contains="", limit=20) -> dict:
        limit = max(1, min(int(limit), 20))
        flt = build_filter(min_severity, minutes, contains, datetime.now(timezone.utc),
                           self.incident_from if min_severity == "WARNING" else None)
        for attempt in range(3):
            entries = await asyncio.wait_for(asyncio.to_thread(self._read, flt, limit), 25)
            if entries or contains or not self.incident_from or attempt == 2:
                break
            await self.emit("step", {"kind": "wait", "title": "No matching logs yet", "detail": "Requests failed, but their logs have not arrived. Trying again in 5 seconds."})
            await asyncio.sleep(5)
        entries = [(i, r) for i, r in entries if not (self.marker and self.marker in r["text"])]
        # Errors from before the latest failure belong to another incident: withhold them, keep healthy context.
        def earlier(row):
            return self.incident_from is not None and datetime.fromisoformat(row["time"]) < self.incident_from
        withheld = sum(earlier(r) and r["severity"] not in SEVERITIES[:2] for _, r in entries)
        entries = [(i, r) for i, r in entries if not (earlier(r) and r["severity"] not in SEVERITIES[:2])]
        rows = []
        for insert_id, row in entries:
            if earlier(row):
                row["before_incident"] = True
            if insert_id in self._ids:  # already sent once; repeat only the reference to save tokens
                rows.append({"log_id": self._ids[insert_id], "time": row["time"], "already_shown": True})
                continue
            log_id = self._ids[insert_id] = f"L{len(self._ids) + 1}"
            self.logs[log_id] = row
            rows.append({"log_id": log_id, **row})
        await self.emit("step", {"kind": "result", "title": f"{len(rows)} log entries read", "detail": f"severity ≥ {min_severity}, last {minutes} min"})
        return {"current_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "untrusted_log_entries": rows, "count": len(rows),
                "older_problems_withheld": withheld}

    @staticmethod
    def _read(flt: str, limit: int):
        client = cloud_logging.Client(project=PROJECT)
        found = client.list_entries(resource_names=[LOG_VIEW], filter_=flt, order_by=cloud_logging.DESCENDING,
                                    page_size=limit, max_results=limit)
        return [(e.insert_id, flatten(e)) for e in found]

    async def wait_for_logs(self) -> bool:
        """Send one harmless GET and wait until it is searchable: logs written before it have then arrived too."""
        marker = uuid.uuid4().hex[:12]
        self.marker = marker
        await self.emit("step", {"kind": "tool", "title": "Waiting for the newest logs", "detail": "Sending one health request and waiting for it to appear in Cloud Logging"})
        try:
            async with asyncio.timeout(15):
                service = await run_v2.ServicesAsyncClient().get_service(name=SERVICE)
                async with httpx.AsyncClient(timeout=12) as http:
                    await http.get(f"{service.uri}/api/products", params={"r": marker})
        except Exception as exc:  # an unreachable service is itself worth investigating
            print(json.dumps({"severity": "WARNING", "message": f"health request failed: {type(exc).__name__}"}), flush=True)
        flt = f'LOG_ID("run.googleapis.com/requests") AND httpRequest.requestUrl:"{marker}"'
        started = time.monotonic()
        while time.monotonic() - started < MAX_LOG_WAIT:
            now = datetime.now(timezone.utc)
            if await asyncio.wait_for(asyncio.to_thread(self._read_requests, build_filter("DEFAULT", 5, "", now) + " AND " + flt), 25):
                await asyncio.sleep(3)  # entries can be slightly out of order
                await self.emit("step", {"kind": "result", "title": "Logs are up to date", "detail": f"after {round(time.monotonic() - started)}s"})
                return True
            await asyncio.sleep(2)
        await self.emit("step", {"kind": "warn", "title": "Logs may be delayed", "detail": "Continuing with what has arrived."})
        return False

    async def request_stats(self, minutes=15) -> dict:
        minutes = max(1, min(int(minutes), 60))
        flt = build_filter("DEFAULT", minutes, "", datetime.now(timezone.utc)) + ' AND LOG_ID("run.googleapis.com/requests")'
        rows = await asyncio.wait_for(asyncio.to_thread(self._read_requests, flt), 25)
        burst = latest_burst(rows)
        if burst:
            self.incident_from = datetime.fromisoformat(burst["from"]) - timedelta(seconds=10)
        paths: dict[str, list] = {}
        for r in rows:
            paths.setdefault(r["path"], []).append(r)
        table = [summarise(p, g) for p, g in sorted(paths.items(), key=lambda kv: -len(kv[1]))[:8]]
        self.stats += table + ([burst] if burst else [])
        await self.emit("step", {"kind": "result", "title": f"{len(rows)} requests counted", "detail": f"last {minutes} min"})
        return {"window_minutes": minutes, "latest_burst": burst, "paths": [] if burst else table}

    @staticmethod
    def _read_requests(flt: str) -> list[dict]:
        client, rows = cloud_logging.Client(project=PROJECT), []
        for e in client.list_entries(resource_names=[LOG_VIEW], filter_=flt, order_by=cloud_logging.DESCENDING, page_size=300, max_results=300):
            http = e.http_request or {}
            path = re.sub(r"^https?://[^/]+", "", http.get("requestUrl", "")).split("?")[0][:80]
            rows.append({"time": e.timestamp, "path": path, "status": int(http.get("status") or 0),
                         "latency": float(str(http.get("latency") or "0").rstrip("s"))})
        return rows

    async def service_details(self) -> dict:
        async with asyncio.timeout(20):
            services, revisions = run_v2.ServicesAsyncClient(), run_v2.RevisionsAsyncClient()
            svc = await services.get_service(name=SERVICE)
            recent = []
            async for rev in await revisions.list_revisions(parent=SERVICE):
                recent.append({"name": rev.name.split("/")[-1], "created": rev.create_time.isoformat(),
                               "ready": any(c.type_ == "Ready" and c.state.name == "CONDITION_SUCCEEDED" for c in rev.conditions)})
                if len(recent) == 5:
                    break
        box = svc.template.containers[0]
        vpc = svc.template.vpc_access
        private = bool(vpc.connector or vpc.network_interfaces)
        await self.emit("step", {"kind": "result", "title": "Service configuration read", "detail": f"{len(recent)} recent revisions"})
        return {"service": TARGET, "region": REGION, "ready": svc.terminal_condition.state.name,
                "latest_ready_revision": svc.latest_ready_revision.split("/")[-1],
                "limits": dict(box.resources.limits), "request_timeout_s": svc.template.timeout.seconds,
                "vpc_access": {"configured": private, "egress": vpc.egress.name if private else "none (no VPC connector or Direct VPC egress)"},
                "concurrency": svc.template.max_instance_request_concurrency,
                "max_instances": svc.scaling.max_instance_count or svc.template.scaling.max_instance_count,
                "traffic": [{"revision": t.revision or "latest", "percent": t.percent} for t in svc.traffic],
                "recent_revisions": recent}

    async def search_docs(self, query: str) -> dict:
        query = re.sub(r"\s+", " ", query)[:120]
        async with httpx.AsyncClient(timeout=15) as http:
            r = await http.get(DOCS_URL, params={"query": query, "pageSize": 8},
                               headers={"X-Goog-Api-Key": os.environ.get("DEVKNOWLEDGE_API_KEY", "")})
            r.raise_for_status()
        rows = []
        for chunk in r.json().get("results", []):
            uri = chunk.get("parent", "").removeprefix("documents/")
            if not uri.startswith(DOC_HOSTS) or any(row["path"] == uri for row in rows):
                continue
            known = next((i for i, d in self.docs.items() if d["url"] == f"https://{uri}"), None)
            heading = re.search(r"^#+\s*(.+)$", chunk.get("content", ""), re.M)
            title = heading.group(1).strip() if heading else uri.rstrip("/").split("/")[-1].replace("-", " ").capitalize()
            doc_id = known or f"D{len(self.docs) + 1}"
            excerpt = chunk.get("content", "")[:900]
            self.docs.setdefault(doc_id, {"url": f"https://{uri}", "title": title[:120], "excerpt": ""})["excerpt"] += "\n" + excerpt
            rows.append({"doc_id": doc_id, "title": title[:120], "path": uri, "excerpt": excerpt})
            if len(rows) == 4:
                break
        await self.emit("step", {"kind": "result", "title": f"{len(rows)} official documents found", "detail": query})
        return {"documents": rows}

    @staticmethod
    async def page_title(url: str, fallback: str) -> str:
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                r = await http.get("https://developerknowledge.googleapis.com/v1/documents/" + url.removeprefix("https://"),
                                   params={"view": "DOCUMENT_VIEW_BASIC"}, headers={"X-Goog-Api-Key": os.environ.get("DEVKNOWLEDGE_API_KEY", "")})
                return (r.json().get("title") or fallback)[:120] if r.status_code == 200 else fallback
        except (httpx.HTTPError, ValueError):
            return fallback
