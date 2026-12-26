"""Offline import and source scan exercise. Run from repository root with no secrets."""

import os, sys, resource, time, json, statistics
from unittest.mock import patch

if any(os.getenv(x) for x in ("BOT_TOKEN", "MONGODB_URI", "MT_SESSION")):
    raise RuntimeError("Run only in a clean offline environment.")
sys.path.insert(0, os.getcwd())
start = time.perf_counter()
import bot  # noqa: F401 - includes command and WSGI startup
from features import auto
from core.mongo_storage import _MemoryCollection


def rss():
    return int(open("/proc/self/statm").read().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 1024


stats = {
    "python": sys.version.split()[0],
    "import_ms": round((time.perf_counter() - start) * 1000, 2),
    "rss_kib": rss(),
}


def inspect(tg, uid, src, mid):
    return (
        mid,
        {
            "video": {"file_id": "sample"},
            "caption": f"Sample\nSeason: 01\nEpisode {(mid + 2) // 3}\nQuality: {('480', '720', '1080')[(mid - 1) % 3]}p",
        },
        None,
    )


times = []


def panel(*args):
    return {"ok": True}


with patch.object(auto, "_inspect_one", inspect), patch.object(auto, "_panel", panel):
    for r in range(4):
        auto._JOBS, auto._ITEMS = _MemoryCollection(), _MemoryCollection()
        job = dict(
            job_id="test",
            uid=1,
            step="first",
            status="active",
            first_id=1,
            last_id=192,
            source_chat_id=-1,
            anime_name="Sample",
            parsed_details={"season": "01"},
        )
        if hasattr(auto, "policy"):
            job["auto_settings"] = auto.policy.defaults()
        assert auto._save_job(job)
        start = time.perf_counter()
        assert auto._scan_range(None, job)
        times.append(1000 * (time.perf_counter() - start))
stats["scan_ms"] = round(statistics.median(times), 3)
start = time.process_time()
t = []
for i in range(5000):
    msg = inspect(None, 0, 0, i + 1)[1]
    st = time.perf_counter_ns()
    assert (
        auto._analyse_message(msg, i, job["auto_settings"])
        if "auto_settings" in job
        else auto._analyse_message(msg, i)
    )["quality"]
    t.append((time.perf_counter_ns() - st) / 1000)
stats["cpu_ms"] = round((time.process_time() - start) * 1000, 2)
stats["metadata_us"] = [round(sorted(t)[i], 2) for i in (2500, 4750, 4950)]
stats["peak_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(json.dumps(stats))
