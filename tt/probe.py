"""Measure load time vs video age to test the cold-storage theory.

Usage: python3 tt/probe.py [sample_size]
"""
import json
import statistics
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8000"


def get(path, timeout=180):
    started = time.time()
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        data = r.read()
    return data, (time.time() - started) * 1000.0


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    playlist = json.loads(get("/playlist.json")[0])
    items = [i for i in playlist["items"] if i.get("created")]
    if not items:
        print("no createTime in playlist; re-sync first")
        return
    items.sort(key=lambda i: i["created"])
    # spread the sample across the whole age range
    step = max(1, len(items) // n)
    sample = items[::step][:n]
    now = time.time()
    rows = []
    for it in sample:
        age_days = (now - it["created"]) / 86400.0
        try:
            body, ms = get("/v/" + it["id"])
        except Exception as exc:
            print("fail", it["id"], exc)
            continue
        mb = len(body) / 1e6
        rows.append({"id": it["id"], "age_days": round(age_days, 1), "mb": round(mb, 2),
                     "ms": int(ms), "mbps": round(mb / max(ms, 1) * 1000, 2)})
        print(f"age {age_days:7.1f}d  {mb:5.2f}MB  {ms:7.0f}ms  {rows[-1]['mbps']:6.2f} MB/s")
        time.sleep(0.4)

    if len(rows) > 2:
        ages = [r["age_days"] for r in rows]
        speeds = [r["mbps"] for r in rows]
        ma, ms_ = statistics.mean(ages), statistics.mean(speeds)
        num = sum((a - ma) * (b - ms_) for a, b in zip(ages, speeds))
        den = (sum((a - ma) ** 2 for a in ages) * sum((b - ms_) ** 2 for b in speeds)) ** 0.5
        r = num / den if den else 0
        print(f"\ncorrelation(age, MB/s) = {r:+.2f}  (negative would support cold storage)")
        young = [x["mbps"] for x in rows if x["age_days"] < statistics.median(ages)]
        old = [x["mbps"] for x in rows if x["age_days"] >= statistics.median(ages)]
        print(f"median MB/s  young {statistics.median(young):.2f}  old {statistics.median(old):.2f}")


if __name__ == "__main__":
    main()
