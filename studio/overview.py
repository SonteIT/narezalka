"""Home dashboard data: per-creator clip counts and the last 14 days of clips."""
import time

from . import alerts, creators, jobs, live


def _day(t) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t))


def overview() -> dict:
    today = _day(time.time())
    rows = []
    all_cs, all_js = creators.all_creators(), jobs.list_jobs()
    for c in all_cs:
        js = [j for j in all_js if j["creator"] == c["id"]]
        clips = [k for j in js for k in j["clips"] if k.get("status") == "done"]
        rows.append({
            "id": c["id"], "name": c["name"],
            "state": "recording" if live.active_for(c["id"]) else "waiting" if c["auto_watch"] and c["channel"] else "idle",
            "clips_today": sum(1 for k in clips if _day(k.get("made_at", 0)) == today),
            "clips_total": len(clips)})
    days = [_day(time.time() - 86400 * i) for i in range(13, -1, -1)]
    made = {d: 0 for d in days}
    for j in all_js:
        for k in j["clips"]:
            d = _day(k.get("made_at") or j["created"])
            if k.get("status") == "done" and d in made:
                made[d] += 1
    daily = [{"day": d, "clips": made[d]} for d in days]
    return {"creators": rows, "daily": daily, "alerts": alerts.configured(),
            "recording": len(live.active_mine())}


def digest_text() -> str:
    o = overview()
    lines = ["narezalka daily summary"]
    for r in o["creators"]:
        lines.append(f"- {r['name']}: {r['state']}, {r['clips_today']} clips today, {r['clips_total']} total")
    if not o["creators"]:
        lines.append("No creators set up yet.")
    return "\n".join(lines)
