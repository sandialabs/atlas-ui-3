#!/usr/bin/env python3
"""Exercise the Security Summary and the pip and npm audit validators."""
import copy
import json
import os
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

def run_validator(label, validator, filename, name, report, expected, fragment, present=True):
    global passed
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        if present:
            write_report(root / filename, report)
        proc = subprocess.run([sys.executable, "-c", validator],
                              cwd=root, text=True, capture_output=True)
        combined = proc.stdout + proc.stderr
        assert proc.returncode == expected, (name, proc.returncode, combined)
        assert fragment in combined, (name, combined)
        passed += 1
        print(f"PASS {label} {name}: exit={proc.returncode}")

def run_scan(name, report, expected, fragment, present=True):
    run_validator("scan", scan_validator, "npm-audit-report.json",
                  name, report, expected, fragment, present=present)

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
empty_deps = {"dependencies": []}
run("pip empty dependencies", (empty_deps, npm, bandit), 1, 1,
    (pip_error,),
    absent=("No known vulnerabilities found.", "**1 vulnerabilities found**"))
run_pip_scan("empty dependencies", empty_deps, 1, "no dependencies array")
run_pip_scan("dependencies not a list", {"dependencies": {}}, 1, "no dependencies array")
skipped_dep = copy.deepcopy(pip)
skipped_dep["dependencies"][0]["skip_reason"] = "dependency not found on PyPI"
run("pip skipped package", (skipped_dep, npm, bandit), 1, 1,
    (pip_error,),
    absent=("**1 vulnerabilities found**", "No known vulnerabilities found."))
run_pip_scan("skipped package", skipped_dep, 1, "skipped packages")
null_skip = copy.deepcopy(pip)
null_skip["dependencies"][0]["skip_reason"] = None
run_pip_scan("null skip_reason is audited", null_skip, 0, "locked packages audited")
run_scan("report file missing", None, 1, "::error::npm audit report was not written", present=False)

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
  const scannedForBound = 'a'.repeat(40);
  const withSha = boundSecurityComment('hello summary\n', scannedForBound);
  assert.ok(withSha.includes('Scanned commit: `' + scannedForBound + '`'));
  assert.ok(withSha.includes('hello summary'));
  const truncatedSha = boundSecurityComment(huge, scannedForBound);
  assert.ok(truncatedSha.length <= 65000, truncatedSha.length);
  assert.ok(truncatedSha.includes('Scanned commit: `' + scannedForBound + '`'));
  assert.ok(truncatedSha.startsWith('<!-- security-scan-summary -->'));

  const marker = '<!-- security-scan-summary -->';
  const actionsPoster = { login: 'github-actions[bot]', id: 41898282, type: 'Bot' };
  function owned(id, login, type, text) {
    return { id, body: marker + '\n' + text, user: { login, id: id + 100, type } };
  }
  function asActions(issues) {
    return {
      users: { getAuthenticated: async () => ({ data: actionsPoster }) },
      issues,
    };
  }
  function userComment(id, login, text) {
    return owned(id, login, 'User', text);
  }
  const context = { issue: { number: 1 }, repo: { owner: 'o', repo: 'r' } };
  const scannedSha = 'a'.repeat(40);

  async function runComment(name, github, body, options) {
    const opts = options || {};
    const scanned = Object.prototype.hasOwnProperty.call(opts, 'scannedSha')
      ? opts.scannedSha
      : scannedSha;
    const head = Object.prototype.hasOwnProperty.call(opts, 'headSha') ? opts.headSha : scanned;
    if (!github.rest) github.rest = {};
    if (!github.rest.pulls) {
      github.rest.pulls = {
        get: async () => ({ data: { head: { sha: head } } }),
      };
    }
    let failed = '';
    const warnings = [];
    const core = {
      warning(message) { warnings.push(String(message)); },
      setFailed(message) { failed = message; },
    };
    let caught = null;
    try {
      await publishSecurityComment({ github, context, core, body, scannedSha: scanned });
    } catch (err) {
      caught = err;
    }
    console.log('PASS ' + name);
    return { failed, warnings, caught };
  }

  const calls = [];
  const replaced = await runComment('comment body bound and owned comment replaced', {
    paginate: async () => [
      userComment(4, 'alice', 'user copy of the marker'),
      owned(9, 'github-actions[bot]', 'Bot', 'old result'),
    ],
    rest: asActions({
      updateComment: async (args) => {
        if (args.body.includes('TOO-BIG')) throw new Error('body is too long');
        calls.push(args);
      },
      createComment: async () => { throw new Error('should update the existing comment'); },
    }),
  }, 'TOO-BIG');
  assert.ok(replaced.caught);
  assert.match(String(replaced.caught), /replaced with a short notice/);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].comment_id, 9);
  assert.ok(calls[0].body.includes('could not be posted'));
  assert.ok(calls[0].body.includes('previous result was replaced'));
  assert.ok(!calls[0].body.includes('old result'));
  assert.ok(!calls[0].body.includes('user copy'));
  assert.ok(replaced.failed.includes('replaced with a short notice'));
  assert.ok(calls[0].body.includes('Scanned commit: `' + scannedSha + '`'));

  const skipped = [];
  const created = [];
  const onlyUser = await runComment('user marker comment is not updated', {
    paginate: async () => [userComment(4, 'alice', 'user copy of the marker')],
    rest: asActions({
      updateComment: async (args) => { skipped.push(args.comment_id); },
      createComment: async (args) => { created.push(args); },
    }),
  }, 'fresh summary');
  assert.equal(onlyUser.caught, null);
  assert.deepEqual(skipped, []);
  assert.equal(created.length, 1);
  assert.ok(created[0].body.includes('fresh summary'));

  const foreignIds = [];
  const foreignCreated = [];
  const foreignBot = await runComment('foreign bot marker comment is ignored', {
    paginate: async () => [
      userComment(4, 'alice', 'user copy of the marker'),
      owned(3, 'other[bot]', 'Bot', 'foreign result'),
    ],
    rest: asActions({
      updateComment: async (args) => { foreignIds.push(args.comment_id); },
      createComment: async (args) => { foreignCreated.push(args); },
    }),
  }, 'our summary');
  assert.equal(foreignBot.caught, null);
  assert.deepEqual(foreignIds, []);
  assert.equal(foreignCreated.length, 1);
  assert.ok(foreignCreated[0].body.includes('our summary'));
  assert.ok(!foreignCreated[0].body.includes('foreign result'));

  const fallbackTargets = [];
  const foreignFallback = await runComment('foreign bot is not the fallback target', {
    paginate: async () => [
      owned(3, 'other[bot]', 'Bot', 'foreign result'),
    ],
    rest: asActions({
      updateComment: async () => { throw new Error('should not update a foreign comment'); },
      createComment: async (args) => {
        fallbackTargets.push(args.body);
        if (!args.body.includes('could not be posted')) throw new Error('primary create failed');
      },
    }),
  }, 'real summary');
  assert.ok(foreignFallback.caught);
  assert.match(String(foreignFallback.caught), /replaced with a short notice/);
  assert.equal(fallbackTargets.length, 2);
  assert.ok(fallbackTargets[0].includes('real summary'));
  assert.ok(fallbackTargets[1].includes('could not be posted'));
  assert.ok(!fallbackTargets[1].includes('foreign result'));
  assert.ok(foreignFallback.failed.includes('replaced with a short notice'));

  const posterIds = [];
  const poster = await runComment('posting identity preferred over another bot', {
    paginate: async () => [
      userComment(4, 'alice', 'user copy of the marker'),
      owned(3, 'other[bot]', 'Bot', 'other bot'),
      owned(8, 'ci-user', 'User', 'previous summary'),
    ],
    rest: {
      users: { getAuthenticated: async () => ({ data: { login: 'ci-user', id: 108, type: 'User' } }) },
      issues: {
        updateComment: async (args) => { posterIds.push(args.comment_id); },
        createComment: async () => { throw new Error('should update the poster comment'); },
      },
    },
  }, 'poster summary');
  assert.equal(poster.caught, null);
  assert.deepEqual(posterIds, [8]);

  const actionsIds = [];
  const actionsBot = await runComment('owned actions comment updated, foreign bot ignored', {
    paginate: async () => [
      owned(3, 'other[bot]', 'Bot', 'other bot'),
      userComment(4, 'alice', 'user copy of the marker'),
      owned(9, 'github-actions[bot]', 'Bot', 'old result'),
    ],
    rest: asActions({
      updateComment: async (args) => { actionsIds.push(args.comment_id); },
      createComment: async () => { throw new Error('should update the actions bot comment'); },
    }),
  }, 'actions summary');
  assert.equal(actionsBot.caught, null);
  assert.deepEqual(actionsIds, [9]);

  const lookupUpdates = [];
  const lookupFailed = await runComment('workflow token falls back to the actions bot', {
    paginate: async () => [
      userComment(4, 'alice', 'user copy of the marker'),
      owned(3, 'other[bot]', 'Bot', 'foreign result'),
      owned(9, 'github-actions[bot]', 'Bot', 'old result'),
    ],
    rest: {
      users: { getAuthenticated: async () => { throw new Error('Resource not accessible by integration'); } },
      issues: {
        updateComment: async (args) => { lookupUpdates.push(args.comment_id); },
        createComment: async () => { throw new Error('should update the actions bot comment'); },
      },
    },
  }, 'after lookup failure');
  assert.equal(lookupFailed.caught, null);
  assert.deepEqual(lookupUpdates, [9]);
  assert.ok(lookupFailed.warnings.some(message => message.includes('github-actions[bot]')));
  assert.equal(lookupFailed.failed, '');

  const foreignOnlyUpdates = [];
  const foreignOnlyCreates = [];
  const foreignOnly = await runComment('fallback does not update another bot', {
    paginate: async () => [
      owned(3, 'other[bot]', 'Bot', 'foreign result'),
    ],
    rest: {
      users: { getAuthenticated: async () => { throw new Error('Resource not accessible by integration'); } },
      issues: {
        updateComment: async () => { foreignOnlyUpdates.push('update'); },
        createComment: async (args) => { foreignOnlyCreates.push(args); },
      },
    },
  }, 'new summary');
  assert.equal(foreignOnly.caught, null);
  assert.deepEqual(foreignOnlyUpdates, []);
  assert.equal(foreignOnlyCreates.length, 1);
  assert.ok(foreignOnlyCreates[0].body.includes('new summary'));
  assert.ok(!foreignOnlyCreates[0].body.includes('foreign result'));

  const staleCalls = [];
  const stale = await runComment('stale run does not publish', {
    paginate: async () => [owned(9, 'github-actions[bot]', 'Bot', 'old result')],
    rest: asActions({
      updateComment: async () => { staleCalls.push('update'); },
      createComment: async () => { staleCalls.push('create'); },
    }),
  }, 'stale summary', { headSha: 'b'.repeat(40) });
  assert.equal(stale.caught, null);
  assert.equal(stale.failed, '');
  assert.deepEqual(staleCalls, []);
  assert.ok(stale.warnings.some(message => message.includes('not published')));
  assert.ok(stale.warnings.some(message => message.includes(scannedSha)));

  const headCalls = [];
  const headDown = await runComment('unreadable pull request head fails closed', {
    paginate: async () => { throw new Error('should not list comments'); },
    rest: {
      users: { getAuthenticated: async () => ({ data: actionsPoster }) },
      pulls: { get: async () => { throw new Error('api down'); } },
      issues: {
        updateComment: async () => { headCalls.push('update'); },
        createComment: async () => { headCalls.push('create'); },
      },
    },
  }, 'will not post');
  assert.ok(headDown.caught);
  assert.match(String(headDown.caught), /pull request head/);
  assert.ok(headDown.failed.includes('pull request head'));
  assert.deepEqual(headCalls, []);

  const missingSha = await runComment('missing scanned sha fails closed', {
    paginate: async () => { throw new Error('should not list comments'); },
    rest: asActions({
      updateComment: async () => { throw new Error('should not update'); },
      createComment: async () => { throw new Error('should not create'); },
    }),
  }, 'no sha', { scannedSha: '' });
  assert.ok(missingSha.caught);
  assert.match(String(missingSha.caught), /scanned commit SHA is missing/);
  assert.ok(missingSha.failed.includes('scanned commit SHA is missing'));

  const replacedIds = [];
  const cannotReplace = await runComment('unreplaceable owned comment fails closed', {
    paginate: async () => [
      userComment(4, 'alice', 'user copy of the marker'),
      owned(9, 'github-actions[bot]', 'Bot', 'old result'),
    ],
    rest: asActions({
      updateComment: async (args) => {
        replacedIds.push(args.comment_id);
        throw new Error('api down');
      },
      createComment: async () => { throw new Error('should not create when an owned comment exists'); },
    }),
  }, 'will fail');
  assert.ok(cannotReplace.caught);
  assert.match(String(cannotReplace.caught), /could not be replaced/);
  assert.deepEqual(replacedIds, [9, 9]);
  assert.ok(cannotReplace.failed.includes('could not be replaced'));
  console.log('comment-bound length', bounded.length);
})();
"""
with tempfile.TemporaryDirectory() as directory:
    program = Path(directory) / "comment-bound.js"
    program.write_text(node_check, encoding="utf-8")
    proc = subprocess.run(["node", str(program)], text=True, capture_output=True)
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
comment_passes = [line for line in proc.stdout.splitlines() if line.startswith("PASS ")]
assert comment_passes, proc.stdout
for line in comment_passes:
    passed += 1
    print(line)

call_site = comment_script[lib_end:]
assert "${{" not in comment_script
assert "process.env.SCANNED_SHA" in call_site
assert "boundSecurityComment(summary, scannedSha)" in call_site
assert "scannedSha," in call_site
assert comment_step["env"]["SCANNED_SHA"] == "${{ github.event.pull_request.head.sha }}"
generate_summary = next(step for step in workflow["jobs"]["security-summary"]["steps"]
                        if step["name"] == "Generate Security Summary")
assert generate_summary.get("if") == "always()"
passed += 1
print("PASS summary step runs when earlier steps fail")

def run_npm_audit(name, npm_body, npm_exit, timeout_body=None):
    global passed
    script = next(step["run"] for step in workflow["jobs"]["dependency-scan"]["steps"]
                  if step["name"] == "Node.js Audit")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bindir = root / "bin"
        bindir.mkdir()
        (root / "frontend").mkdir()
        npm_bin = bindir / "npm"
        npm_bin.write_text(npm_body, encoding="utf-8")
        npm_bin.chmod(0o755)
        if timeout_body is not None:
            timeout_bin = bindir / "timeout"
            timeout_bin.write_text(timeout_body, encoding="utf-8")
            timeout_bin.chmod(0o755)
        python_bin = bindir / "python"
        python_bin.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
        python_bin.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
        proc = subprocess.run(["bash", "-c", script], cwd=root, text=True,
                              capture_output=True, env=env)
        assert proc.returncode == npm_exit, (name, proc.returncode, proc.stdout, proc.stderr)
        passed += 1
        print(f"PASS npm audit {name}: exit={proc.returncode}")
        return proc

assert "timeout 300 npm audit --audit-level moderate --json" in node_step
assert "|| true" not in node_step
assert '"$audit_status" -gt 1' in node_step
passthrough_timeout = "#!/bin/sh\nshift\nexec \"$@\"\n"
valid_npm = json.dumps(npm)
timeout_result = run_npm_audit(
    "timeout is a scanner failure",
    "#!/bin/sh\nexit 0\n",
    1,
    "#!/bin/sh\nexit 124\n",
)
assert "::error::npm audit failed (exit 124)" in timeout_result.stdout
run_npm_audit(
    "scanner error exit",
    "#!/bin/sh\nexit 2\n",
    1,
    passthrough_timeout,
)
run_npm_audit(
    "missing report",
    "#!/bin/sh\nexit 0\n",
    1,
    passthrough_timeout,
)
run_npm_audit(
    "advisories still validate",
    "#!/bin/sh\ncat <<'EOF'\n" + valid_npm + "\nEOF\nexit 1\n",
    0,
    passthrough_timeout,
)

def run_pip_audit(name, audit_body, audit_exit, timeout_body=None):
    global passed
    script = next(step["run"] for step in workflow["jobs"]["dependency-scan"]["steps"]
                  if step["name"] == "Python Dependency Audit")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bindir = root / "bin"
        bindir.mkdir()
        audit_bin = bindir / "pip-audit"
        audit_bin.write_text(audit_body, encoding="utf-8")
        audit_bin.chmod(0o755)
        if timeout_body is not None:
            timeout_bin = bindir / "timeout"
            timeout_bin.write_text(timeout_body, encoding="utf-8")
            timeout_bin.chmod(0o755)
        python_bin = bindir / "python"
        python_bin.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
        python_bin.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
        proc = subprocess.run(["bash", "-c", script], cwd=root, text=True,
                              capture_output=True, env=env)
        assert proc.returncode == audit_exit, (name, proc.returncode, proc.stdout, proc.stderr)
        passed += 1
        print(f"PASS pip-audit {name}: exit={proc.returncode}")
        return proc

assert "timeout 300 pip-audit" in pip_step
assert "uvx" not in pip_step
assert "PIP_AUDIT_VERSION" not in pip_step
assert "|| true" not in pip_step
valid_pip = json.dumps(pip)
pip_timeout = run_pip_audit(
    "timeout is a scanner failure",
    "#!/bin/sh\nexit 0\n",
    1,
    "#!/bin/sh\nexit 124\n",
)
assert "::error::pip-audit failed (exit 124)" in pip_timeout.stdout
run_pip_audit(
    "scanner error exit",
    "#!/bin/sh\nexit 2\n",
    1,
    passthrough_timeout,
)
run_pip_audit(
    "missing report",
    "#!/bin/sh\nexit 0\n",
    1,
    passthrough_timeout,
)
pip_advisories = run_pip_audit(
    "advisories still validate",
    "#!/bin/sh\ncat > pip-audit-report.json <<'EOF'\n" + valid_pip + "\nEOF\nexit 1\n",
    0,
    passthrough_timeout,
)
assert "locked packages audited" in pip_advisories.stdout

raw_workflow = (ROOT / ".github/workflows/security.yml").read_text()
sha = re.compile(r"^[0-9a-f]{40}$")
expected_pins = {
    "actions/github-script": ("3a2844b7e9c422d3c10d287c895573f7108da1b3", "v9.0.0"),
    "trufflesecurity/trufflehog": ("3dc82c45120c916f3c5bbc5d56f4a75bbb70cb47", "v3.101.0"),
    "aquasecurity/trivy-action": ("ed142fd0673e97e23eac54620cfb913e5ce36c25", "v0.36.0"),
    "docker/scout-action": ("b265cd48f8a1451d2680815b3e8dc4ed65ee16e7", "v1.30.0"),
    "anchore/sbom-action": ("dfcb83b97731532d72be422cbc51ee64adb6fd56", "v0.24.4"),
    "anchore/scan-action": ("11983a512817154c80a9db660c1a184be7513ed6", "v7.4.3"),
}
for action, (pin, version) in expected_pins.items():
    assert f"{action}@{pin} # {version}" in raw_workflow, action
    assert sha.fullmatch(pin)

def checkouts(job_name):
    return [step for step in workflow["jobs"][job_name]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")]

assert workflow["permissions"] == {"contents": "read"}
for job_name in ("dependency-scan", "sast-scan", "secrets-scan", "container-scan"):
    steps = checkouts(job_name)
    assert steps, job_name
    assert all(step.get("with", {}).get("persist-credentials") is False for step in steps), job_name
assert checkouts("secrets-scan")[0]["with"]["fetch-depth"] == 0
trufflehog = next(step for step in workflow["jobs"]["secrets-scan"]["steps"]
                  if str(step.get("uses", "")).startswith("trufflesecurity/trufflehog@"))
assert trufflehog["with"]["version"] == (
    "3.101.0@sha256:690ced359cf0dbb746e191ec3e418e0624aeb7af919944128137ce5220e0bdbf"
)
# The action ref and the scanner image are pinned separately. Both must name the
# same release, or an action bump leaves the scan running the previous image.
trufflehog_release = expected_pins["trufflesecurity/trufflehog"][1].removeprefix("v")
assert re.fullmatch(re.escape(trufflehog_release) + r"@sha256:[0-9a-f]{64}",
                    trufflehog["with"]["version"]), "TruffleHog action ref and image version differ"
trivy = next(step for step in workflow["jobs"]["container-scan"]["steps"]
             if str(step.get("uses", "")).startswith("aquasecurity/trivy-action@"))
assert trivy["with"]["version"] == "v0.70.0"
scout = next(step for step in workflow["jobs"]["container-scan"]["steps"]
             if str(step.get("uses", "")).startswith("docker/scout-action@"))
assert scout["with"]["write-comment"] is False
for job_name in ("sast-scan", "container-scan"):
    perms = workflow["jobs"][job_name]["permissions"]
    assert perms["security-events"] == "write"
    assert perms["contents"] == "read"
    assert "pull-requests" not in perms
for job_name in ("dependency-scan", "secrets-scan", "summary-fixtures"):
    perms = workflow["jobs"][job_name]["permissions"]
    assert perms == {"contents": "read"}, (job_name, perms)
summary_perms = workflow["jobs"]["security-summary"]["permissions"]
assert summary_perms["pull-requests"] == "write"
assert summary_perms["contents"] == "read"
assert "security-events" not in summary_perms
def hash_locked_packages(path):
    locked = []
    current = None
    hashes = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("--hash="):
            hashes.append(stripped.rstrip("\\").strip())
            continue
        if current is not None:
            locked.append((current, hashes))
        current = stripped.rstrip("\\").strip()
        hashes = []
    if current is not None:
        locked.append((current, hashes))
    return locked

def assert_hash_locked(path, required):
    locked = hash_locked_packages(path)
    names = [name for name, _hashes in locked]
    for required_name in required:
        assert any(name == required_name or name.startswith(required_name) for name in names), (
            path.name, required_name, names)
    assert len(locked) > 1, path.name
    for name, pkg_hashes in locked:
        assert "==" in name, name
        assert pkg_hashes, name
        assert all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", item) for item in pkg_hashes), name
    assert "WARNING" not in path.read_text(encoding="utf-8")
    return names

bandit_install = next(step for step in workflow["jobs"]["sast-scan"]["steps"]
                      if step.get("name") == "Install Bandit")
assert "env" not in bandit_install
assert bandit_install["run"].strip() == (
    "pip install --require-hashes -r .github/security/bandit-requirements.txt"
)
assert_hash_locked(
    ROOT / ".github/security/bandit-requirements.txt",
    ("bandit[toml]==1.9.4", "pyyaml==", "stevedore==", "rich=="),
)
pip_audit_install = next(step for step in workflow["jobs"]["dependency-scan"]["steps"]
                         if step.get("name") == "Install pip-audit")
assert "env" not in pip_audit_install
assert pip_audit_install["run"].strip() == (
    "pip install --require-hashes -r .github/security/pip-audit-requirements.txt"
)
assert_hash_locked(
    ROOT / ".github/security/pip-audit-requirements.txt",
    ("pip-audit==2.10.1", "pip-api==", "requests==", "cyclonedx-python-lib==", "pip=="),
)
assert (ROOT / ".github/security/pip-audit.in").read_text(encoding="utf-8").rstrip().endswith(
    "pip-audit==2.10.1"
)
for step in workflow["jobs"].values():
    for action_step in step["steps"]:
        uses = str(action_step.get("uses", ""))
        action = uses.split("@", 1)[0]
        if action in expected_pins:
            assert uses == f"{action}@{expected_pins[action][0]}", uses
passed += 1
print("PASS workflow pins and permissions")
print(f"{passed}/{passed} passed")
