"""DIAGNOSTIC: sample CPU and memory while the UI tests run, then summarise.

Usage: resource_diag.py sample <file> | resource_diag.py summary <file>
"""

import json
import os
import statistics
import sys
import time

GROUPS = {
	"mariadb": ("mariadbd",),
	"web server": ("frappe serve", "frappe --site test_site serve"),
	"browsers": ("chrome", "headless_shell"),
	"background worker": ("frappe worker",),
	"node": ("node", "playwright"),
}
TICKS = os.sysconf("SC_CLK_TCK")


def group_of(cmdline):
	return next((g for g, keys in GROUPS.items() if any(k in cmdline for k in keys)), "other")


def snapshot():
	with open("/proc/stat") as f:
		lines = f.read().splitlines()
	cpu = [int(x) for x in lines[0].split()[1:9]]
	running = next(int(x.split()[1]) for x in lines if x.startswith("procs_running"))
	with open("/proc/meminfo") as f:
		mem = next(int(x.split()[1]) // 1024 for x in f if x.startswith("MemAvailable"))
	processes = {}
	for pid in filter(str.isdigit, os.listdir("/proc")):
		try:
			with open(f"/proc/{pid}/cmdline") as f:
				cmdline = f.read().replace("\0", " ")
			with open(f"/proc/{pid}/stat") as f:
				stat = f.read().rsplit(")", 1)[1].split()
		except OSError:
			continue
		if cmdline:
			processes[f"{pid}-{stat[19]}"] = (group_of(cmdline), int(stat[11]) + int(stat[12]))
	return {"t": time.time(), "cpu": cpu, "running": running, "mem": mem, "processes": processes}


def sample(path):
	previous = snapshot()
	while True:
		time.sleep(2)
		now = snapshot()
		delta = [b - a for a, b in zip(previous["cpu"], now["cpu"], strict=True)]
		seconds = now["t"] - previous["t"]
		cores = {}
		for key, (group, ticks) in now["processes"].items():
			used = ticks - previous["processes"].get(key, (group, 0))[1]
			cores[group] = cores.get(group, 0) + used / TICKS / seconds
		row = {
			"t": now["t"],
			"busy": 100 * (1 - (delta[3] + delta[4]) / max(sum(delta), 1)),
			"running": now["running"],
			"mem": now["mem"],
			"cores": cores,
		}
		with open(path, "a") as f:
			f.write(json.dumps(row) + "\n")
		previous = now


def p95(values):
	return sorted(values)[int(len(values) * 0.95)]


def summary(path):
	with open(path) as f:
		rows = [json.loads(line) for line in f]
	busy = [r["busy"] for r in rows]
	out = {
		"layout": os.environ.get("LAYOUT"),
		"shard": os.environ.get("SHARD"),
		"rep": os.environ.get("REP"),
		"nproc": os.cpu_count(),
		"seconds": round(rows[-1]["t"] - rows[0]["t"]),
		"busy_mean": round(statistics.fmean(busy), 1),
		"busy_median": round(statistics.median(busy), 1),
		"saturated_pct": round(100 * sum(b >= 95 for b in busy) / len(busy), 1),
		"running_mean": round(statistics.fmean(r["running"] for r in rows), 1),
		"running_p95": p95([r["running"] for r in rows]),
		"mem_min_mb": min(r["mem"] for r in rows),
	}
	for group in [*GROUPS, "other"]:
		values = [r["cores"].get(group, 0) for r in rows]
		out[f"cores {group}"] = [round(statistics.fmean(values), 2), round(p95(values), 2)]
	print("DIAG " + json.dumps(out))


if __name__ == "__main__":
	{"sample": sample, "summary": summary}[sys.argv[1]](sys.argv[2])
