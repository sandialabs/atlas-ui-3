#!/usr/bin/env python3
"""Exercise the actual Security Summary and npm audit validators."""
import copy
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[2]
workflow = yaml.safe_load((ROOT / ".github/workflows/security.yml").read_text())
script = next(step["run"] for step in workflow["jobs"]["security-summary"]["steps"]
              if step["name"] == "Generate Security Summary")
script = re.sub(r"\$\{\{ needs\.[\w-]+\.result \}\}", "success", script)

node_step = next(step["run"] for step in workflow["jobs"]["dependency-scan"]["steps"]
                 if step["name"] == "Node.js Audit")
scan_match = re.search(r"python - <<'PY'\n(.*)\nPY\s*\Z", node_step, re.S)
if scan_match is None:
    raise SystemExit("npm audit validator not found in the Node.js Audit step")
scan_validator = scan_match.group(1)

pip = {"dependencies": [{"name": "demo-pkg", "version": "1.0",
                         "vulns": [{"id": "TEST-001", "fix_versions": ["2.0"]}]}]}
npm = {"metadata": {"vulnerabilities": {"info": 0, "low": 0, "moderate": 1,
                                         "high": 0, "critical": 0, "total": 1}},
       "vulnerabilities": {"demo-pkg": {"severity": "moderate",
                                        "via": ["demo dependency"], "fixAvailable": True}}}
bandit = {"errors": [], "results": [{"issue_severity": "HIGH",
           "issue_confidence": "HIGH", "filename": "src/demo.py",
           "line_number": 7, "issue_text": "Fixture issue"}]}
paths = ("dependency-scan-reports/pip-audit-report.json",
         "dependency-scan-reports/frontend/npm-audit-report.json",
         "sast-reports/bandit-report.json")
passed = 0

def write_report(target, report):
    if isinstance(report, str):
        target.write_text(report, encoding="utf-8")
    else:
        target.write_text(json.dumps(report), encoding="utf-8")

def run(name, reports, expected, errors=0, fragments=(), absent=()):
    global passed
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for rel, report in zip(paths, reports):
            if report is None:
                continue
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            write_report(target, report)
        proc = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                              cwd=root, text=True, capture_output=True)
        summary = (root / "security-summary.md").read_text()
        assert proc.returncode == expected, (name, proc.returncode, proc.stderr, summary)
        assert summary.count("**ERROR:**") == errors, (name, summary)
        for heading in ("Scan Status", "Python Dependencies", "Node.js Dependencies", "Python SAST"):
            assert "### " + heading in summary, (name, heading, summary)
        for fragment in fragments:
            assert fragment in summary, (name, fragment, summary)
        for fragment in absent:
            assert fragment not in summary, (name, fragment, summary)
        if errors:
            assert f"::error::{errors} required security report(s)" in proc.stdout, proc.stdout
        passed += 1
        print(f"PASS {name}: exit={proc.returncode}, errors={errors}")
        return summary

def run_scan(name, report, expected, fragment):
    global passed
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        write_report(root / "npm-audit-report.json", report)
        proc = subprocess.run([sys.executable, "-c", scan_validator],
                              cwd=root, text=True, capture_output=True)
        combined = proc.stdout + proc.stderr
        assert proc.returncode == expected, (name, proc.returncode, combined)
        assert fragment in combined, (name, combined)
        passed += 1
        print(f"PASS scan {name}: exit={proc.returncode}")

run("valid findings", (pip, npm, bandit), 0, fragments=("**1 vulnerabilities found**", "**1 vulnerabilities:**", "**1 issues:**"))
clean = copy.deepcopy(npm)
clean["vulnerabilities"] = {}
clean["metadata"]["vulnerabilities"].update(moderate=0, total=0)
run("clean", ({"dependencies": [{"name": "demo", "version": "1", "vulns": []}]}, clean,
              {"errors": [], "results": []}), 0, fragments=("No known vulnerabilities found.", "No vulnerabilities found.", "No security issues found."))
bad = copy.deepcopy(pip)
del bad["dependencies"][0]["vulns"][0]["fix_versions"]
run("missing advisory field", (bad, npm, bandit), 1, 1, ("**1 vulnerabilities:**", "**1 issues:**"))
bad = copy.deepcopy(bandit)
bad["errors"] = [{"reason": "fixture scan error"}]
bad["results"] = []
summary = run("bandit scan error", (pip, npm, bad), 1, 1)
assert "No security issues found." not in summary
bad = copy.deepcopy(bandit)
del bad["results"][0]["filename"]
run("bandit incomplete finding", (pip, npm, bad), 1, 1)
bad = copy.deepcopy(npm)
bad["vulnerabilities"]["demo-pkg"]["via"] = [42]
run("npm incomplete finding", (pip, bad, bandit), 1, 1)
run("all reports missing", (None, None, None), 1, 3)
a, b, c = copy.deepcopy((pip, npm, bandit))
a["dependencies"][0]["name"] = "demo|pkg"
b["vulnerabilities"]["demo-pkg"]["via"] = ["demo *text*"]
c["results"][0]["issue_text"] = "fixture | text\nsecond line"
summary = run("scanner text escaped", (a, b, c), 0,
              fragments=("demo&#124;pkg", "demo &#42;text&#42;", "fixture &#124; text second line"))
assert "demo|pkg" not in summary
assert "demo *text*" not in summary

npm_error = "Node.js dependency audit report is not valid npm audit JSON"
kept = ("**1 vulnerabilities found**", "**1 issues:**", npm_error)
run("npm whitespace-only report", (pip, "   \n\t\n", bandit), 1, 1, kept,
    absent=("No vulnerabilities found.",))
zero_map = copy.deepcopy(npm)
zero_map["metadata"]["vulnerabilities"] = {
    "info": 0, "low": 0, "moderate": 0, "high": 0, "critical": 0, "total": 0}
run("npm zero counts with vulnerabilities", (pip, zero_map, bandit), 1, 1, kept,
    absent=("No vulnerabilities found.",))
pos_empty = copy.deepcopy(npm)
pos_empty["vulnerabilities"] = {}
run("npm positive counts with empty map", (pip, pos_empty, bandit), 1, 1, kept,
    absent=("**1 vulnerabilities:**", "No vulnerabilities found.", "| Package | Severity |"))
run("npm two documents", (pip, json.dumps(npm) + json.dumps(clean), bandit), 1, 1, kept,
    absent=("**1 vulnerabilities:**", "No vulnerabilities found."))
unequal = copy.deepcopy(npm)
unequal["metadata"]["vulnerabilities"].update(moderate=2, total=2)
run("npm bucket count differs from package rows", (pip, unequal, bandit), 1, 1, kept,
    absent=("**2 vulnerabilities:**", "No vulnerabilities found."))
under = copy.deepcopy(npm)
under["vulnerabilities"]["demo-pkg"]["severity"] = "critical"
run("npm headline understates package severity", (pip, under, bandit), 1, 1, kept,
    absent=("**1 vulnerabilities:**", "No vulnerabilities found."))
multi = copy.deepcopy(npm)
multi["vulnerabilities"]["demo-pkg"]["severity"] = "high"
multi["vulnerabilities"]["demo-pkg"]["via"] = [
    {"name": "demo-pkg", "severity": "moderate"},
    {"name": "demo-pkg", "severity": "high"},
    {"name": "demo-pkg", "severity": "high"},
]
multi["metadata"]["vulnerabilities"] = {
    "info": 0, "low": 0, "moderate": 0, "high": 1, "critical": 0, "total": 1}
run("npm several via advisories one package row", (pip, multi, bandit), 0,
    fragments=("**1 vulnerabilities:** 0 critical, 1 high, 0 moderate, 0 low, 0 info",))
prefixed = json.dumps(npm)
run("npm leading whitespace", (pip, " \n\t" + prefixed, bandit), 0,
    fragments=("**1 vulnerabilities:**",))
run("npm leading bom", (pip, "\ufeff" + prefixed, bandit), 0,
    fragments=("**1 vulnerabilities:**",))

run_scan("valid findings", npm, 0, "npm audit report validated")
run_scan("clean", clean, 0, "npm audit report validated")
run_scan("whitespace-only report", "   \n\t\n", 1, "not a single JSON document")
run_scan("zero counts with vulnerabilities", zero_map, 1,
         "severity counts do not match the vulnerabilities map")
run_scan("positive counts with empty map", pos_empty, 1,
         "severity counts do not match the vulnerabilities map")
run_scan("two documents", json.dumps(npm) + json.dumps(clean), 1,
         "not a single JSON document")
run_scan("bucket count differs from package rows", unequal, 1,
         "severity counts do not match the vulnerabilities map")
run_scan("headline understates package severity", under, 1,
         "severity counts do not match the vulnerabilities map")
run_scan("several via advisories one package row", multi, 0, "npm audit report validated")
run_scan("leading whitespace", " \n\t" + prefixed, 0, "npm audit report validated")
run_scan("leading bom", "\ufeff" + prefixed, 0, "npm audit report validated")
run_scan("bom then whitespace", "\ufeff\n " + prefixed, 0, "npm audit report validated")
bool_count = copy.deepcopy(npm)
bool_count["metadata"]["vulnerabilities"]["moderate"] = True
run_scan("boolean count", bool_count, 1, "missing vulnerability metadata")
print(f"{passed}/{passed} passed")
