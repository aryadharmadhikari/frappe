"""Find what test modules leave on a site.

snapshot OUT: write row counts of every table, all Singles and DefaultValue rows, the site's files
and the app's untracked or changed files to OUT.
wait: wait until the background job queues are empty.
diff BEFORE AFTER: print what changed, apart from what every run-tests process changes.
"""

import json
import os
import subprocess
import sys
import time

BENCH = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
SITE = f"{BENCH}/sites/test_site"
APP = f"{BENCH}/apps/frappe"
# every run-tests process re-creates these global test records (also on develop)
RUNNER = {"__Auth": 1, "tabConnected App": 1, "tabOAuth Scope": 1, "tabToDo": 1}
# before_tests empties these, so anything left in them is from this run
EMPTIED = ("tabCustom Field", "tabEvent")
TOUCHED = (("Website Settings", "modified"),)


def snapshot(out):
	import pymysql

	conf = json.load(open(f"{SITE}/site_config.json"))
	db = pymysql.connect(
		host=conf.get("db_host", "127.0.0.1"),
		port=int(conf.get("db_port", 3306)),
		user=conf["db_user"],
		password=conf["db_password"],
		database=conf["db_name"],
	)
	cur = db.cursor()
	cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
	tables = sorted(r[0] for r in cur.fetchall())
	counts = {}
	for i in range(0, len(tables), 200):
		cur.execute(" UNION ALL ".join(f"SELECT '{t}', COUNT(*) FROM `{t}`" for t in tables[i : i + 200]))
		counts.update(dict(cur.fetchall()))
	cur.execute("SELECT doctype, field, value FROM tabSingles ORDER BY doctype, field")
	singles = [list(r) for r in cur.fetchall()]
	cur.execute("SELECT parent, defkey, defvalue FROM tabDefaultValue ORDER BY parent, defkey, defvalue")
	defaults = [list(r) for r in cur.fetchall()]
	cur.execute("SHOW FULL TABLES WHERE Table_type = 'SEQUENCE'")
	sequences = sorted(r[0] for r in cur.fetchall())
	files = sorted(
		os.path.relpath(os.path.join(d, f), SITE)
		for sub in ("public/files", "private/files")
		for d, _, fs in os.walk(f"{SITE}/{sub}")
		for f in fs
	)
	app = subprocess.run(
		["git", "-C", APP, "status", "--porcelain", "--untracked-files=all"],
		capture_output=True,
		text=True,
	).stdout.splitlines()
	state = {"counts": counts, "singles": singles, "defaults": defaults, "sequences": sequences}
	state.update(files=files, app=app)
	json.dump(state, open(out, "w"))


def wait():
	import redis

	conf = json.load(open(f"{BENCH}/sites/common_site_config.json"))
	r = redis.Redis.from_url(conf["redis_queue"])
	for _ in range(120):
		busy = any(r.llen(k) for k in r.scan_iter("rq:queue:*") if r.type(k) == b"list")
		busy = busy or any(r.zcard(k) for k in r.scan_iter("rq:wip:*"))
		if not busy:
			return
		time.sleep(1)
	print("  background jobs still running after 2 minutes")


def diff(before, after):
	a, b = (json.load(open(p)) for p in (before, after))
	for t in sorted(set(a["counts"]) | set(b["counts"])):
		x, y = a["counts"].get(t), b["counts"].get(t)
		if t in EMPTIED:
			if y:
				print(f"  table {t}: {y} left after the run")
		elif x is None or y is None or (y - x) != RUNNER.get(t, 0):
			print(f"  table {t}: {x} -> {y}")
	for key in ("singles", "defaults"):
		sa, sb = ({tuple(r) for r in s[key] if tuple(r[:2]) not in TOUCHED} for s in (a, b))
		for r in sorted(sa - sb, key=str):
			print(f"  {key} - {r}")
		for r in sorted(sb - sa, key=str):
			print(f"  {key} + {r}")
	for key in ("sequences", "files", "app"):
		for r in sorted(set(a[key]) ^ set(b[key])):
			print(f"  {key} {'+' if r in b[key] else '-'} {r}")


if __name__ == "__main__":
	{"snapshot": snapshot, "wait": wait, "diff": diff}[sys.argv[1]](*sys.argv[2:])
