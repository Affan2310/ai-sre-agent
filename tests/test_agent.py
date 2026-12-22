import pathlib, sys
from datetime import datetime, timezone
sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "sre-agent"))
import agent
import asyncio
import tools
from tools import build_filter

LOGS = {"L1": {"text": "Unhandled exception: TypeError: bad\n  File x", "time": "2026-01-01T00:00:02Z", "severity": "ERROR"},
        "L2": {"text": "POST /api/checkout status=500", "time": "2026-01-01T00:00:01Z", "severity": "ERROR"},
        "L3": {"text": "checkout completed fine", "time": "2026-01-01T00:00:00Z", "severity": "INFO"}}

DOC = "Requests to private addresses need VPC access to be configured for the service."
DOCS = {"D1": {"url": "https://docs.cloud.google.com/a", "title": "A", "excerpt": "x " + DOC}, "D2": {"url": "https://docs.cloud.google.com/b", "title": "B", "excerpt": "other"}}

def report(**kw):
    base = dict(verdict="root_cause_found", severity="high", title="t", root_cause="r", confidence=90,
        evidence=[dict(log_id="L1", quote="TypeError: bad File x", why="w"), dict(log_id="L2", quote="status=500 ", why="w")],
        timeline=[dict(log_id="L1", event="b"), dict(log_id="L2", event="a"), dict(log_id="L99", event="x")],
        fix_steps=[], commands=[dict(command="gcloud run services list", purpose="p"), dict(command="gcloud x; rm -rf /", purpose="p"), dict(command="curl x", purpose="p"),
                  dict(command="gcloud run services update s --update-env-vars A=b", purpose="p")],
        docs=[dict(doc_id="D1", passage=DOC[:60]), dict(doc_id="D7", passage=DOC), dict(doc_id="D2", passage="a passage that is not in the excerpt at all")], postmortem=dict(summary="", impact="", root_cause="", resolution="", prevention=[]))
    return agent.Report(**{**base, **kw})

def test_good_report_is_kept_and_cleaned():
    r = agent.verify(report(), LOGS, DOCS)
    assert r["verdict"] == "root_cause_found" and len(r["evidence"]) == 2
    assert [e["event"] for e in r["timeline"]] == ["a", "b"]
    assert len(r["commands"]) == 1 and len(r["docs"]) == 1

def test_invented_quote_becomes_inconclusive():
    r = agent.verify(report(evidence=[dict(log_id="L1", quote="disk is full on node", why="w"), dict(log_id="L2", quote="status=500", why="w")]), LOGS, {})
    assert r["verdict"] == "inconclusive" and r["dropped_quotes"] == 1 and r["commands"] == [] and r["confidence"] < 50

def test_info_only_and_low_confidence_are_inconclusive():
    e = dict(log_id="L3", quote="checkout completed", why="w")
    assert agent.verify(report(evidence=[e, e]), LOGS, {})["verdict"] == "inconclusive"
    assert agent.verify(report(confidence=30), LOGS, {})["verdict"] == "inconclusive"

def test_filter_cannot_be_escaped():
    f = build_filter('X" OR 1', 9999, 'a") OR resource.type="gce', datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert 'severity>=DEFAULT' in f and f.count('"') == 4 and "2025-12-31T23:00:00Z" in f


def _toolbox(monkeypatch, batches):
    now = datetime.now(timezone.utc).timestamp()
    rows = [[(f"i{age}", {"time": datetime.fromtimestamp(now - age, timezone.utc).isoformat(), "severity": "ERROR", "text": "x"}) for age in b] for b in batches]
    steps, slept = [], []
    async def emit(_, d): steps.append(d["kind"])
    async def nap(s): slept.append(s)
    monkeypatch.setattr(tools.asyncio, "sleep", nap)
    monkeypatch.setattr(tools.Toolbox, "_read", staticmethod(lambda f, l: rows.pop(0) if len(rows) > 1 else rows[0]))
    return tools.Toolbox(emit), slept

def test_old_evidence_is_flagged():
    assert "minutes old" in agent.verify(report(), LOGS, {})["stale_note"]

def test_budget_leaves_room_for_the_report():
    # replay of a real run that overshot 60k: prompts grow, and we must stop in time
    used = last = 0
    for prompt in (900, 7000, 7600, 11000, 12000, 15000, 16000):
        if agent.over_budget(used, 0, last): break
        used, last = used + prompt, prompt
    assert used + last * 1.3 <= agent.MAX_INPUT_TOKENS

def test_repeated_entries_are_sent_once(monkeypatch):
    box, _ = _toolbox(monkeypatch, [[5]])
    asyncio.run(box.query_logs("ERROR", 30))
    again = asyncio.run(box.query_logs("INFO", 30))["untrusted_log_entries"][0]
    assert again["already_shown"] and "text" not in again and box.logs["L1"]["text"] == "x"

from datetime import timedelta
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
def req(s, status=200, latency=0.1, path="/api/checkout"): return {"time": T0 + timedelta(seconds=s), "path": path, "status": status, "latency": latency}

def test_burst_counts_only_the_latest_incident():
    old = [req(i, 500) for i in range(5)]
    new = [req(300, 200, 4.2), req(301, 200, 4.0), req(302, 200, 0.2)]
    b = tools.latest_burst(old + new + [req(301, path="/")])
    assert (b["total"], b["slow"], b["server_errors"], b["slow_text"]) == (3, 2, 0, "2 of 3 (67%)")
    assert tools.latest_burst([req(1)]) is None

def test_percentages_need_measured_counts():
    stats = [dict(total=6, server_errors=4, slow=0)]
    f = lambda t: agent.counted_percentages(t, stats)
    assert f("4 of 6 (67%) requests failed.") == "4 of 6 (67%) requests failed."
    assert f("Checkout broke. 100% of users were hit.") == "Checkout broke."
    assert f("5 of 6 (83%) failed. It broke.") == "It broke."
    assert "%" not in f("100% of checkouts failing") and f("2 of 6 (33%) worked.") == "2 of 6 (33%) worked."

def test_incident_id_is_validated():
    import main
    from fastapi.testclient import TestClient
    assert TestClient(main.app).get("/api/incidents/..%2Fusage").status_code == 404

def test_unsupported_percentage_beside_a_supported_one():
    stats = [dict(total=9, server_errors=3, slow=0)]
    assert agent.counted_percentages("3 of 9 (33%) failed and 100% of users waited", stats) == "3 of 9 (33%) failed and some users waited"

def test_earlier_incident_is_kept_out():
    impact = {"from": "2026-01-01T01:00:00+00:00"}
    r = agent.verify(report(), LOGS, DOCS, [], impact)
    assert r["title"] == "No confirmed root cause" and r["fix_steps"] == [] and r["unconfirmed_theory"] == "r"
    assert r["timeline"] == [] and r["verdict"] == "inconclusive" and "earlier failure" in r["inconclusive_reason"]

def test_waits_until_its_own_request_is_visible(monkeypatch):
    box, slept = _toolbox(monkeypatch, [[1]])
    reads, filters = [[], [], [{"x": 1}]], []
    monkeypatch.setattr(tools.Toolbox, "_read_requests", staticmethod(lambda f: (filters.append(f), reads.pop(0))[1]))
    class Down:
        async def get_service(self, name): raise RuntimeError("unreachable")
    monkeypatch.setattr(tools.run_v2, "ServicesAsyncClient", Down)
    assert asyncio.run(box.wait_for_logs()) and slept == [2, 2, 3] and box.marker in filters[0]

def test_retries_when_requests_failed_but_app_logs_are_late(monkeypatch):
    box, slept = _toolbox(monkeypatch, [[], [1]])
    box.incident_from = datetime.now(timezone.utc) - timedelta(seconds=60)
    assert asyncio.run(box.query_logs("WARNING", 15))["count"] == 1 and slept == [5]

def test_older_errors_are_withheld_from_the_model(monkeypatch):
    box, _ = _toolbox(monkeypatch, [[5, 200]])
    box.incident_from = datetime.now(timezone.utc) - timedelta(seconds=60)
    r = asyncio.run(box.query_logs("INFO", 30))
    assert r["count"] == 1 and r["older_problems_withheld"] == 1 and len(box.logs) == 1
    since = build_filter("WARNING", 30, "", T0, T0 - timedelta(minutes=2))
    assert "2025-12-31T23:58:00Z" in since

import pytest

@pytest.mark.parametrize("url,title,passage,rejected", [
    ("https://docs.cloud.google.com/run/docs/configuring/vpc-connectors", "Connect to a VPC network", "Go to Cloud Run and select a connector", False),
    ("https://docs.cloud.google.com/python/docs/reference/redis", "Python client", "Set the cache expiry", False),
    ("https://docs.cloud.google.com/java/docs/reference/x", "Client", "Set the cache expiry", True),
    ("https://docs.cloud.google.com/run/docs/tips/go", "Tips", "Set the cache expiry", True),
    ("https://docs.cloud.google.com/run/docs/tips", "Optimize Java applications", "Use a cache", True),
    ("https://docs.cloud.google.com/run/docs/tips", "Tips", "In Node.js, keep a cached value in memory", True),
])
def test_docs_about_other_languages_are_rejected(url, title, passage, rejected):
    assert agent.other_language(dict(url=url, title=title, passage=passage)) is rejected

class FakeGemini:
    """Replays a finished investigation: no tool calls, then a report, then the documentation verdict."""
    location, tokens_in, tokens_out, last_prompt = "test", 0, 0, 0
    def __init__(self, emit): pass
    async def generate(self, contents, **cfg):
        from types import SimpleNamespace as N
        schema = cfg.get("response_schema")
        if schema is agent.Report: return N(parsed=report())
        if schema is agent.DocVerdict: return N(parsed=agent.DocVerdict(directly_supports=[]))
        return N(function_calls=[], candidates=[])

def test_full_run_says_when_no_document_fits(monkeypatch):
    calls = []
    async def ready(self): return True
    async def stats(self, m=15):
        self.logs, self.docs = dict(LOGS), {k: dict(v) for k, v in DOCS.items()}
        return {"latest_burst": None}
    async def call(self, name, args): calls.append(name); return {}
    monkeypatch.setattr(agent, "Gemini", FakeGemini)
    monkeypatch.setattr(tools.Toolbox, "wait_for_logs", ready)
    monkeypatch.setattr(tools.Toolbox, "request_stats", stats)
    monkeypatch.setattr(tools.Toolbox, "call", call)
    async def emit(*_): pass
    r = asyncio.run(agent.investigate(emit))
    assert r["verdict"] == "root_cause_found" and r["docs"] == [] and r["docs_note"] == "No directly relevant documentation found"
    assert calls == []  # no fallback search
