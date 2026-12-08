"""DIAGNOSTIC: summarise one server test shard's resource use.

Reads the files the workflow writes to the diagnostics folder, prints a
Markdown summary and saves the same numbers to summary.json.
"""

import json
import statistics
import sys
from pathlib import Path


class ShardDiagnostics:
	def __init__(self, folder: Path):
		self.folder = folder

	def summary(self) -> dict:
		return {
			"runner": self.read("runner.txt"),
			"cpu": self.cpu(),
			"memory": self.memory(),
			"containers": self.containers(),
			"workers": self.workers(),
			"crash": self.crash(),
		}

	def cpu(self) -> dict:
		rows = self.vmstat_rows()
		if not rows:
			return {}
		return {
			"samples": len(rows),
			"run_queue_mean": mean(r["r"] for r in rows),
			"run_queue_p95": p95([r["r"] for r in rows]),
			"idle_pct_mean": mean(r["id"] for r in rows),
			# The mean hides saturation: idle rises once workers finish. Report the median too.
			"idle_pct_median": statistics.median(r["id"] for r in rows),
			"saturated_pct": round(100 * sum(r["id"] <= 5 for r in rows) / len(rows), 1),
			"io_wait_pct_mean": mean(r["wa"] for r in rows),
			"io_wait_pct_max": max(r["wa"] for r in rows),
		}

	def memory(self) -> dict:
		# Each line is "<epoch seconds> <kB>".
		available = [
			int(x.split()[-1]) // 1024
			for x in self.lines("mem_available_kb.log")
			if x.split()[-1:] and x.split()[-1].isdigit()
		]
		return {"min_available_mb": min(available, default=None)}

	def containers(self) -> dict:
		"""CPU of each service container; 100% is one full core."""
		cpu = {}
		for line in self.lines("docker_stats.log"):
			# Lines start with an epoch timestamp; the last three fields are name, CPU and memory.
			parts = line.split("\t")[-3:]
			if len(parts) == 3 and parts[1].endswith("%"):
				cpu.setdefault(parts[0], []).append(float(parts[1].rstrip("%")))
		return {
			name: {"cpu_pct_mean": mean(values), "cpu_pct_p95": p95(values)} for name, values in cpu.items()
		}

	def crash(self) -> dict:
		"""If the bench's cache server went down: when, what honcho saw, and what each test
		worker printed just before."""
		failed = [int(line.split()[0]) for line in self.lines("redis_ping.log") if "PONG" not in line]
		honcho = [line for line in self.lines("bench_start.log") if "system" in line and "stopped" in line]
		kernel = [
			line
			for line in self.lines("dmesg.txt")
			if any(k in line for k in ("Killed process", "oom", "segfault"))
		]
		if not failed and not honcho:
			return {}
		at = failed[0] if failed else None
		before = {}
		for path in sorted(self.folder.glob("worker-*.log")):
			lines = [line for line in path.read_text(errors="replace").splitlines() if line[:1].isdigit()]
			if at:
				lines = [line for line in lines if float(line.split(" ", 1)[0]) <= at]
			before[path.stem] = [line.split(" ", 1)[-1][:160] for line in lines[-6:]]
		return {"cache_down_at": at, "honcho": honcho, "kernel": kernel, "last_output": before}

	def workers(self) -> list[dict]:
		rows = [line.split("\t")[:2] for line in self.lines("workers.tsv")]
		return sorted(
			({"worker": int(w), "minutes": round(int(s) / 60, 1)} for w, s in rows), key=lambda r: r["worker"]
		)

	def vmstat_rows(self) -> list[dict]:
		lines = self.lines("vmstat.log")
		header = next((line.split() for line in lines if line.split()[:1] == ["r"]), None)
		if not header:
			return []
		# Skip the first sample: vmstat reports averages since boot there.
		samples = [line.split() for line in lines if line.split()[:1] != ["r"] and line[:1] != "p"][1:]
		# With -t the last two tokens are the date and time; keep only the numeric columns.
		return [
			{key: int(value) for key, value in zip(header, s, strict=False) if value.isdigit()}
			for s in samples
		]

	def lines(self, name: str) -> list[str]:
		return self.read(name).splitlines()

	def read(self, name: str) -> str:
		path = self.folder / name
		return path.read_text() if path.exists() else ""


def to_markdown(summary: dict) -> str:
	out = ["## Shard diagnostics", "", "```", summary["runner"].strip(), "```", ""]
	out += ["| CPU, disk and memory | value |", "|---|---|"]
	out += [f"| {k} | {v} |" for k, v in {**summary["cpu"], **summary["memory"]}.items()]
	out += ["", "| container | CPU % mean | CPU % p95 |", "|---|---|---|"]
	out += [f"| {n} | {c['cpu_pct_mean']} | {c['cpu_pct_p95']} |" for n, c in summary["containers"].items()]
	if crash := summary["crash"]:
		out += [
			"",
			"### Cache server went down",
			"",
			f"First failed ping (epoch): {crash['cache_down_at']}",
			"",
		]
		out += ["```", *crash["honcho"], *crash["kernel"], "```"]
		for worker, lines in crash["last_output"].items():
			out += ["", f"Last output of {worker} before the outage:", "```", *lines, "```"]
	out += ["", "| worker | minutes |", "|---|---|"]
	out += [f"| {w['worker']} | {w['minutes']} |" for w in summary["workers"]]
	return "\n".join(out)


def mean(values) -> float:
	return round(statistics.fmean(values), 1)


def p95(values: list) -> float:
	return sorted(values)[int(len(values) * 0.95)]


if __name__ == "__main__":
	folder = Path(sys.argv[1])
	data = ShardDiagnostics(folder).summary()
	folder.joinpath("summary.json").write_text(json.dumps(data, indent=1))
	print(to_markdown(data))
