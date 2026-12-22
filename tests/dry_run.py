"""Shows exactly what the model would be given, using live logs but no Gemini. Usage: GOOGLE_CLOUD_PROJECT=... dry_run.py"""
import asyncio, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "sre-agent"))
import tools
async def main():
    async def emit(_, d): print("  step:", d["title"], "|", d.get("detail", ""))
    box = tools.Toolbox(emit)
    await box.wait_for_logs()
    print("burst:", (await box.request_stats(15))["latest_burst"])
    for sev in ("WARNING", "INFO"):
        r = await box.query_logs(sev, 15)
        print(sev, "count", r["count"], "withheld", r["older_problems_withheld"])
        for e in r["untrusted_log_entries"]:
            print("   ", e["time"][11:19], e.get("severity", ""), "before " if e.get("before_incident") else "", e.get("text", "(already shown)").split("\n")[0][:150])
asyncio.run(main())
