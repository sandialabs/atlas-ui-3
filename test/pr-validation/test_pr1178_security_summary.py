#!/usr/bin/env python3
"""Exercise the actual Security Summary workflow script with local reports."""
import copy
import json
from pathlib import Path
import re
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[2]
workflow = yaml.safe_load((ROOT / ".github/workflows/security.yml").read_text())
script = next(step["run"] for step in workflow["jobs"]["security-summary"]["steps"]
              if step["name"] == "Generate Security Summary")
script = re.sub(r"\$\{\{ needs\.[\w-]+\.result \}\}", "success", script)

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

def run(name, reports, expected, errors=0, fragments=()):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for rel, report in zip(paths, reports):
            if report is None:
                continue
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(report), encoding="utf-8")
        proc = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                              cwd=root, text=True, capture_output=True)
        summary = (root / "security-summary.md").read_text()
        assert proc.returncode == expected, (name, proc.returncode, proc.stderr, summary)
        assert summary.count("**ERROR:**") == errors, (name, summary)
        for heading in ("Scan Status", "Python Dependencies", "Node.js Dependencies", "Python SAST"):
            assert "### " + heading in summary, (name, heading, summary)
        for fragment in fragments:
            assert fragment in summary, (name, fragment, summary)
        if errors:
            assert f"::error::{errors} required security report(s)" in proc.stdout, proc.stdout
        print(f"PASS {name}: exit={proc.returncode}, errors={errors}")
        return summary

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
print("8/8 passed")
