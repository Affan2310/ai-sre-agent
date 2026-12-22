import importlib.util, json, os, pathlib, sys
import pytest
os.environ["DEMO_PASSCODE"] = "unit-test-value"
spec = importlib.util.spec_from_file_location("shop_main", pathlib.Path(__file__).parents[1] / "demo-shop/main.py")
shop = importlib.util.module_from_spec(spec); sys.modules["shop_main"] = shop; spec.loader.exec_module(shop)
from fastapi.testclient import TestClient
c = TestClient(shop.app)
ORDER = {"sku": "kb-01", "quantity": 1, "region": "IN-KA"}

def test_healthy_checkout():
    assert c.post("/api/checkout", json=ORDER).status_code == 200

BANNED = ("simulat", "button", "inject", "demo", "fake", "passcode", "session", "option", "scenario", "variant", "profile")

@pytest.mark.parametrize("option,status,severity,clue", [
    (1, 500, "ERROR", "TypeError"), (2, 200, "WARNING", "cache_ttl_s=0"), (3, 503, "ERROR", "orders-db")])
def test_failure_logs_do_not_reveal_trigger(capsys, monkeypatch, option, status, severity, clue):
    monkeypatch.setattr(shop.random, "uniform", lambda a, b: 0.01)
    monkeypatch.setattr(shop, "SLOW_MS", 50)
    monkeypatch.setattr(shop, "DB_CONNECT_TIMEOUT", 0.2)
    s = c.post("/api/session", json={"passcode": "unit-test-value", "option": option}).json()["session"]
    assert c.post("/api/checkout", json=ORDER, headers={"X-Shop-Session": s}).status_code == status
    out = capsys.readouterr().out.replace(str(pathlib.Path(shop.__file__).parent), "/app")
    entries = [json.loads(l) for l in out.splitlines()]
    assert any(e["severity"] == severity for e in entries) and clue in out
    for word in BANNED:
        assert word not in out.lower(), word

def test_session_responses_are_indistinguishable():
    sizes = {len(c.post("/api/session", json={"passcode": "unit-test-value", "option": o}).content) for o in (1, 2, 3)}
    assert len(sizes) == 1

def test_forged_session_and_wrong_passcode():
    assert c.post("/api/checkout", json=ORDER, headers={"X-Shop-Session": "Yi45OTk5OTk5OTk5LmFi"}).status_code == 200
    assert c.post("/api/session", json={"passcode": "nope", "option": 1}).status_code == 401

def test_limits():
    assert c.post("/api/checkout", content=b"x" * 5000).status_code == 413
    for _ in range(10): r = c.post("/api/session", json={"passcode": "nope", "option": 1})
    assert r.status_code == 429
