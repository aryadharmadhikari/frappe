"""Measurement helper: check a site against the code it runs, or fingerprint it.

check <site>        print DocTypes whose JSON `modified` differs from the database,
                    and patches in patches.txt missing from the Patch Log.
fingerprint <site>  print row counts of every table, one per line.
"""

import glob
import json
import os
import sys

import frappe
from frappe.utils import get_datetime


def check(site):
	stale = []
	for path in glob.glob("apps/frappe/frappe/**/doctype/*/*.json", recursive=True):
		name = os.path.basename(os.path.dirname(path))
		if os.path.basename(path) != f"{name}.json":
			continue
		with open(path) as f:
			doc = json.load(f)
		if doc.get("doctype") != "DocType" or not doc.get("modified"):
			continue
		in_db = frappe.db.get_value("DocType", doc["name"], "modified")
		if in_db is None or get_datetime(in_db) != get_datetime(doc["modified"]):
			stale.append(doc["name"])

	missing = []
	with open("apps/frappe/frappe/patches.txt") as f:
		for line in f:
			line = line.split("#", 1)[0].strip()
			if not line or line.startswith("["):
				continue
			if not frappe.db.exists("Patch Log", {"patch": line}):
				missing.append(line)

	print(f"stale_doctypes={len(stale)} missing_patches={len(missing)}")
	for name in stale[:20]:
		print(f"  stale: {name}")
	for patch in missing[:20]:
		print(f"  missing patch: {patch}")


def fingerprint(site):
	for (table,) in frappe.db.sql("show tables"):
		count = frappe.db.sql(f"select count(*) from `{table}`")[0][0]
		print(f"{table}\t{count}")


if __name__ == "__main__":
	action, site = sys.argv[1], sys.argv[2]
	frappe.init(site, sites_path="sites")
	frappe.connect()
	{"check": check, "fingerprint": fingerprint}[action](site)
	frappe.destroy()
