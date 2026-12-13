#!/usr/bin/env python3
"""Exercise the Security Summary and the pip and npm audit validators."""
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

pip_step = next(step["run"] for step in workflow["jobs"]["dependency-scan"]["steps"]
                if step["name"] == "Python Dependency Audit")
pip_match = re.search(r"python - <<'PY'\n(.*)\nPY\s*\Z", pip_step, re.S)
if pip_match is None:
    raise SystemExit("pip-audit validator not found in the Python Dependency Audit step")
pip_scan_validator = pip_match.group(1)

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

def run_validator(label, validator, filename, name, report, expected, fragment):
    global passed
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        write_report(root / filename, report)
        proc = subprocess.run([sys.executable, "-c", validator],
                              cwd=root, text=True, capture_output=True)
        combined = proc.stdout + proc.stderr
        assert proc.returncode == expected, (name, proc.returncode, combined)
        assert fragment in combined, (name, combined)
        passed += 1
        print(f"PASS {label} {name}: exit={proc.returncode}")

def run_scan(name, report, expected, fragment):
    run_validator("scan", scan_validator, "npm-audit-report.json",
                  name, report, expected, fragment)

def run_pip_scan(name, report, expected, fragment):
    run_validator("pip scan", pip_scan_validator, "pip-audit-report.json",
                  name, report, expected, fragment)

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
pip_error = "Python dependency audit report is not valid pip-audit JSON"
bandit_error = "Bandit SAST report is not valid Bandit JSON"
run("pip malformed document then valid",
    (json.dumps({"not": "pip"}) + json.dumps(pip), npm, bandit), 1, 1,
    ("**1 vulnerabilities:**", "**1 issues:**", pip_error),
    absent=("**1 vulnerabilities found**", "No known vulnerabilities found."))
run("pip two documents", (json.dumps(pip) + json.dumps(pip), npm, bandit), 1, 1,
    (pip_error,), absent=("**1 vulnerabilities found**", "No known vulnerabilities found."))
run("bandit malformed document then valid",
    (pip, npm, json.dumps({"errors": [1], "results": []}) + json.dumps(bandit)), 1, 1,
    ("**1 vulnerabilities found**", "**1 vulnerabilities:**", bandit_error),
    absent=("**1 issues:**", "No security issues found."))
run("bandit two documents", (pip, npm, json.dumps(bandit) + json.dumps(bandit)), 1, 1,
    (bandit_error,), absent=("**1 issues:**", "No security issues found."))
run("pip and bandit leading whitespace and bom",
    (" \n\t" + json.dumps(pip), npm, "\ufeff" + json.dumps(bandit)), 0,
    fragments=("**1 vulnerabilities found**", "**1 issues:**"))
no_fix = copy.deepcopy(npm)
del no_fix["vulnerabilities"]["demo-pkg"]["fixAvailable"]
run("npm row missing fixAvailable", (pip, no_fix, bandit), 1, 1,
    ("**1 vulnerabilities found**", "**1 issues:**", npm_error),
    absent=("**1 vulnerabilities:**", "No vulnerabilities found."))

def pip_with_advisories(count):
    return {"dependencies": [{"name": "demo", "version": "1", "vulns": [
        {"id": f"VULN{i:02d}", "fix_versions": ["2"]} for i in range(1, count + 1)]}]}

run("pip advisory table capped", (pip_with_advisories(21), npm, bandit), 0,
    fragments=("**21 vulnerabilities found**", "VULN01", "VULN20",
               "Showing 20 of 21 advisories."),
    absent=("VULN21",))
run("pip advisory table not truncated at cap", (pip_with_advisories(20), npm, bandit), 0,
    fragments=("**20 vulnerabilities found**", "VULN20"),
    absent=("Showing 20 of",))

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
incomplete = copy.deepcopy(npm)
incomplete["vulnerabilities"]["demo-pkg"]["via"] = [42]
run_scan("incomplete finding", incomplete, 1, "invalid vulnerability row")
run_scan("row missing fixAvailable", no_fix, 1, "invalid vulnerability row")
run_pip_scan("valid findings", pip, 0, "locked packages audited")
run_pip_scan("two documents", json.dumps(pip) + json.dumps(pip), 1,
             "not a single JSON document")
run_pip_scan("malformed document then valid", json.dumps({"not": "pip"}) + json.dumps(pip), 1,
             "not a single JSON document")
run_pip_scan("leading whitespace", " \n\t" + json.dumps(pip), 0, "locked packages audited")
run_pip_scan("leading bom", "\ufeff" + json.dumps(pip), 0, "locked packages audited")
missing_id = copy.deepcopy(pip)
del missing_id["dependencies"][0]["vulns"][0]["id"]
run("pip advisory missing id", (missing_id, npm, bandit), 1, 1,
    ("not valid pip-audit JSON",),
    absent=("**1 vulnerabilities found**", "No known vulnerabilities found."))
run_pip_scan("advisory missing id", missing_id, 1, "invalid advisory row")
missing_fix = copy.deepcopy(pip)
del missing_fix["dependencies"][0]["vulns"][0]["fix_versions"]
run_pip_scan("advisory missing fix_versions", missing_fix, 1, "invalid advisory row")
empty_fix = copy.deepcopy(pip)
empty_fix["dependencies"][0]["vulns"][0]["fix_versions"] = []
run("pip advisory empty fix_versions", (empty_fix, npm, bandit), 0,
    fragments=("**1 vulnerabilities found**",))
run_pip_scan("advisory empty fix_versions", empty_fix, 0, "locked packages audited")

comment_step = next(step for step in workflow["jobs"]["security-summary"]["steps"]
                    if step["name"] == "Comment PR with Security Summary")
comment_script = comment_step["with"]["script"]
lib_start = comment_script.index("// security-comment-lib:start")
lib_end = comment_script.index("// security-comment-lib:end")
comment_lib = comment_script[lib_start:lib_end]
node_check = r"""
const assert = require('assert');
""" + comment_lib + r"""
(async () => {
  const huge = ('row of advisory text\n').repeat(8000);
  const bounded = boundSecurityComment(huge);
  assert.ok(bounded.length <= 65000, bounded.length);
  assert.ok(bounded.includes('truncated to fit GitHub'));
  assert.ok(bounded.includes('security-summary workflow artifact'));
  assert.ok(bounded.startsWith('<!-- security-scan-summary -->'));
  const short = boundSecurityComment('hello summary\n');
  assert.ok(short.includes('hello summary'));
  assert.ok(!short.includes('truncated to fit'));

  const calls = [];
  const github = {
    paginate: async () => [{ id: 9, body: '<!-- security-scan-summary -->\nold result' }],
    rest: { issues: {
      updateComment: async (args) => {
        if (args.body.includes('TOO-BIG')) throw new Error('body is too long');
        calls.push(args.body);
      },
      createComment: async () => { throw new Error('should update the existing comment'); },
    } },
  };
  const context = { issue: { number: 1 }, repo: { owner: 'o', repo: 'r' } };
  let failed = '';
  const core = { warning() {}, setFailed(message) { failed = message; } };
  await assert.rejects(
    () => publishSecurityComment({ github, context, core, body: 'TOO-BIG' }),
    /replaced with a short notice/,
  );
  assert.equal(calls.length, 1);
  assert.ok(calls[0].includes('could not be posted'));
  assert.ok(calls[0].includes('previous result was replaced'));
  assert.ok(!calls[0].includes('old result'));
  assert.ok(failed.includes('replaced with a short notice'));
  console.log('comment-bound ok', bounded.length);
})();
"""
with tempfile.TemporaryDirectory() as directory:
    program = Path(directory) / "comment-bound.js"
    program.write_text(node_check, encoding="utf-8")
    proc = subprocess.run(["node", str(program)], text=True, capture_output=True)
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
passed += 1
print(f"PASS comment body bound: {proc.stdout.strip()}")
print(f"{passed}/{passed} passed")
