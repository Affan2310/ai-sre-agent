"""Cause one failure on the live shop, no Gemini. Usage: GOOGLE_CLOUD_PROJECT=... trigger.py SHOP_URL 1|2|3. Never prints the passcode."""
import os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
import httpx

JOBS = [("kb-01", "IN-KA"), ("ms-02", "IN-MH"), ("hd-03", "IN-KA"), ("st-04", "IN-DL"), ("ms-02", "IN-KA"), ("kb-01", "IN-KA")]

def passcode() -> str:
    return subprocess.run(["gcloud", "secrets", "versions", "access", "latest", "--secret=demo-passcode", "--project=" + os.environ["GOOGLE_CLOUD_PROJECT"]],
                          capture_output=True, text=True, check=True).stdout

def trigger(shop: str, option: int, code: str) -> list:
    http = httpx.Client(timeout=60, transport=httpx.HTTPTransport(retries=4))
    token = http.post(shop + "/api/session", json={"passcode": code, "option": option}).raise_for_status().json()["session"]
    def one(job):
        t = time.time()
        r = http.post(shop + "/api/checkout", json={"sku": job[0], "quantity": 1, "region": job[1]}, headers={"X-Shop-Session": token})
        return r.status_code, round(time.time() - t, 1)
    with ThreadPoolExecutor(6) as pool:
        return list(pool.map(one, JOBS))

if __name__ == "__main__":
    print("shop:", trigger(sys.argv[1], int(sys.argv[2]), passcode()))
