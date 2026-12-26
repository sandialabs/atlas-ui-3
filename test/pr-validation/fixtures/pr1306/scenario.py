"""Real HTTP scenario for PR #1306 (workspaces + user settings without chat history).

Usage: scenario.py <phase> <base_url> <state_file>
  write   - CRUD, settings PATCH/409, isolation, conversations stay disabled
  verify  - after a server restart, the data written by ``write`` is still there
"""

import json
import sys

import httpx

phase, base, state_file = sys.argv[1], sys.argv[2], sys.argv[3]
ALICE = {"X-User-Email": "Alice@Example.com"}
BOB = {"X-User-Email": "bob@example.com"}
THEME = {"theme": "warm-paper", "theme_accent": "rose", "theme_density": "compact",
         "theme_width": "narrow", "theme_font": "serif"}
failures = []


def check(ok, label, detail=""):
    print(("PASSED" if ok else "FAILED") + f": {label}" + ("" if ok else f" -- {detail}"))
    if not ok:
        failures.append(label)


def call(method, path, headers=ALICE, **kw):
    return httpx.request(method, base + path, headers=headers, timeout=20, **kw)


def write_phase():
    health = call("GET", "/api/health", headers={}).json()
    check(health["checks"]["chat_history"] == "disabled" and health["checks"]["user_data"] == "ok",
          "health reports chat_history disabled and user_data ok", health)
    check(health["status"] == "healthy" and health["checks"].get("chat_history_db") == "ok",
          "health is healthy and the database probe runs for user data", health)

    cfg = call("GET", "/api/config").json()
    check(cfg["features"]["workspaces"] is True and cfg["features"]["user_settings_sync"] is True,
          "config advertises workspaces and user_settings_sync", cfg.get("features"))
    check(cfg["features"].get("chat_history") is False, "config reports chat history off", cfg.get("features"))

    conv = call("GET", "/api/conversations")
    check(conv.status_code == 200 and conv.json().get("conversations") == []
          and conv.json().get("error") == "Chat history is not enabled",
          "/api/conversations still reports history disabled", conv.text)

    created = call("POST", "/api/workspaces", json={"name": "Work", "config": {
        "selected_tools": ["a_b", "a_b"], "selected_data_sources": ["corpus"], "rag_enabled": True}})
    ws = created.json().get("workspace", {})
    check(created.status_code == 200 and ws.get("config", {}).get("selected_tools") == ["a_b"],
          "workspace created (config normalized)", created.text)
    renamed = call("PUT", f"/api/workspaces/{ws['id']}", json={"name": "Work renamed"})
    check(renamed.status_code == 200 and renamed.json()["workspace"]["name"] == "Work renamed", "workspace updated")
    doomed = call("POST", "/api/workspaces", json={"name": "Temp"}).json()["workspace"]
    check(call("DELETE", f"/api/workspaces/{doomed['id']}").status_code == 200, "workspace deleted")

    check(call("GET", "/api/workspaces", headers=BOB).json()["workspaces"] == [], "other user sees no workspaces")
    check(call("PUT", f"/api/workspaces/{ws['id']}", headers=BOB, json={"name": "x"}).status_code == 404,
          "other user PUT -> 404")
    check(call("DELETE", f"/api/workspaces/{ws['id']}", headers=BOB).status_code == 404, "other user DELETE -> 404")

    empty = call("GET", "/api/user-settings").json()
    check(empty == {"settings": {}, "version": 0, "updated_at": None}, "settings start empty at version 0", empty)
    first = call("PATCH", "/api/user-settings", json={"expected_version": 0, "changes": {
        "active_workspace_id": ws["id"], "selected_tools": ["a_b"], "rag_enabled": True,
        "selected_model": "gpt-test", "agent_mode_enabled": True, **THEME}})
    check(first.status_code == 200 and first.json()["version"] == 1, "first settings PATCH -> version 1", first.text)
    stale = call("PATCH", "/api/user-settings", json={"expected_version": 0, "changes": {"rag_enabled": False}})
    detail = stale.json().get("detail", {}) if stale.status_code == 409 else {}
    check(stale.status_code == 409 and detail.get("current", {}).get("version") == 1
          and detail["current"]["settings"]["rag_enabled"] is True,
          "stale PATCH -> 409 carrying the current state", stale.text)
    check(call("PATCH", "/api/user-settings", json={"expected_version": 1, "changes": {"nope": 1}}).status_code == 422,
          "unknown settings key -> 422")
    blank = call("PATCH", "/api/user-settings", json={"expected_version": 1, "changes": {"selected_model": "   "}})
    check(blank.status_code == 200 and blank.json()["version"] == 1
          and blank.json()["settings"]["selected_model"] == "gpt-test",
          "a blank model value is ignored, never stored as a clear", blank.text)
    too_long = call("PATCH", "/api/user-settings", json={"expected_version": 1, "changes": {"selected_model": "m" * 301}})
    check(too_long.status_code == 422, "a model value over the length limit -> 422", too_long.text)
    too_many = call("PATCH", "/api/user-settings",
                    json={"expected_version": 1, "changes": {"selected_tools": [f"t{i}" for i in range(501)]}})
    check(too_many.status_code == 422, "a selection over the entry limit -> 422", too_many.text)
    after = call("GET", "/api/user-settings").json()
    check(after["version"] == 1 and after["settings"]["selected_model"] == "gpt-test",
          "refused changes store nothing", json.dumps(after))
    check(call("GET", "/api/user-settings", headers=BOB).json()["version"] == 0, "settings are per user")
    themes = call("GET", "/api/user-settings", headers={"X-User-Email": "alice@example.com"}).json()
    check(all(themes["settings"].get(k) == v for k, v in THEME.items()),
          "a second client gets the account's theme and customization", themes)
    bad_theme = call("PATCH", "/api/user-settings", json={"expected_version": 1, "changes": {
        "theme": "not-a-theme", "theme_width": "100vw", "theme_accent": ["violet"]}})
    check(bad_theme.status_code == 200 and bad_theme.json() == themes,
          "invalid theme settings are ignored", bad_theme.text)

    with open(state_file, "w") as fh:
        json.dump({"workspace_id": ws["id"]}, fh)


def verify_phase():
    with open(state_file) as fh:
        state = json.load(fh)
    listed = call("GET", "/api/workspaces", headers={"X-User-Email": "alice@example.com"}).json()["workspaces"]
    check([w["id"] for w in listed] == [state["workspace_id"]] and listed[0]["name"] == "Work renamed",
          "workspace survived the restart (and mixed-case email maps to the same user)", listed)
    settings = call("GET", "/api/user-settings").json()
    check(settings["version"] == 1 and settings["settings"]["active_workspace_id"] == state["workspace_id"]
          and settings["settings"]["selected_model"] == "gpt-test"
          and all(settings["settings"].get(k) == v for k, v in THEME.items()),
          "user settings including theme survived the restart", settings)
    check(call("PATCH", "/api/user-settings", json={"expected_version": 1, "changes": {"rag_enabled": False}}
               ).json()["version"] == 2, "settings keep versioning after restart")


{"write": write_phase, "verify": verify_phase}[phase]()
sys.exit(1 if failures else 0)
