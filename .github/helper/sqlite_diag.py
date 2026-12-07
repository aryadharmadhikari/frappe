"""DIAGNOSTIC: summarise one SQLite shard's resource use.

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
			"runner": self.folder.joinpath("runner.txt").read_text(),
			"cpu": self.cpu(),
			"memory": self.memory(),
			"workers": self.workers(),
			"slowest_modules": self.slowest_modules(10),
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
		rss = [m["peak_rss_mb"] for m in self.modules()]
		return {
			"min_available_mb": min(available, default=None),
			"peak_module_rss_mb": max(rss, default=None),
		}

	def workers(self) -> list[dict]:
		result = {}
		for m in self.modules():
			w = result.setdefault(
				m["worker"], {"worker": m["worker"], "modules": 0, "test_s": 0, "restore_s": 0}
			)
			w["modules"] += 1
			w["test_s"] += m["test_s"]
			w["restore_s"] += m["restore_s"]
		return [round_values(w) for w in sorted(result.values(), key=lambda w: w["worker"])]

	def slowest_modules(self, count: int) -> list[dict]:
		return sorted(self.modules(), key=lambda m: -m["test_s"])[:count]

	def modules(self) -> list[dict]:
		rows = []
		for line in self.lines("modules.tsv"):
			worker, module, restore_ms, test_ms, rss_kb = line.split("\t")[:5]
			rows.append(
				{
					"worker": int(worker),
					"module": module,
					"restore_s": int(restore_ms) / 1000,
					"test_s": int(test_ms) / 1000,
					"peak_rss_mb": int(rss_kb) // 1024 if rss_kb.isdigit() else 0,
				}
			)
		return rows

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
		path = self.folder / name
		return path.read_text().splitlines() if path.exists() else []


def to_markdown(summary: dict) -> str:
	out = ["## SQLite shard diagnostics", "", "```", summary["runner"].strip(), "```", ""]
	out += ["| CPU and disk | value |", "|---|---|"]
	out += [f"| {k} | {v} |" for k, v in summary["cpu"].items()]
	out += [f"| {k} | {v} |" for k, v in summary["memory"].items()]
	out += ["", "| worker | modules | test s | restore s |", "|---|---|---|---|"]
	out += [
		f"| {w['worker']} | {w['modules']} | {w['test_s']} | {w['restore_s']} |" for w in summary["workers"]
	]
	out += ["", "| slowest module | worker | test s | peak RSS MB |", "|---|---|---|---|"]
	out += [
		f"| {m['module']} | {m['worker']} | {m['test_s']} | {m['peak_rss_mb']} |"
		for m in summary["slowest_modules"]
	]
	return "\n".join(out)


def mean(values) -> float:
	return round(statistics.fmean(values), 1)


def p95(values: list) -> float:
	return sorted(values)[int(len(values) * 0.95)]


def round_values(row: dict) -> dict:
	return {k: round(v, 1) if isinstance(v, float) else v for k, v in row.items()}


if __name__ == "__main__":
	folder = Path(sys.argv[1])
	data = ShardDiagnostics(folder).summary()
	folder.joinpath("summary.json").write_text(json.dumps(data, indent=1))
	print(to_markdown(data))
