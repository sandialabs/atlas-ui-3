"""Workspaces and user settings are shared across replicas (issue #1306).

Both live in the shared PostgreSQL, so a write through replica A is readable
through replica B, and the settings version check -- a conditional UPDATE in
the database, not a per-process lock -- rejects a stale write sent to the
other replica.
"""


def _patch(cluster, replica, user, changes, expected_version):
    return cluster.call(
        replica, "PATCH", "/api/user-settings", user=user,
        json_body={"changes": changes, "expected_version": expected_version},
    )


def test_workspace_crud_is_visible_across_replicas(cluster):
    user = cluster.new_user()
    status, created = cluster.call(cluster.a, "POST", "/api/workspaces", user=user, json_body={
        "name": "Shared", "config": {"selected_tools": ["t1"], "rag_enabled": True},
    })
    assert status == 200, created
    ws_id = created["workspace"]["id"]

    status, listed = cluster.call(cluster.b, "GET", "/api/workspaces", user=user)
    assert status == 200 and [w["id"] for w in listed["workspaces"]] == [ws_id], listed

    status, updated = cluster.call(cluster.b, "PUT", f"/api/workspaces/{ws_id}", user=user,
                                   json_body={"name": "Renamed"})
    assert status == 200 and updated["workspace"]["name"] == "Renamed", updated
    status, listed = cluster.call(cluster.a, "GET", "/api/workspaces", user=user)
    assert [w["name"] for w in listed["workspaces"]] == ["Renamed"], listed

    # Another user sees nothing and cannot touch it, on either replica.
    other = cluster.new_user()
    for replica in (cluster.a, cluster.b):
        status, listed = cluster.call(replica, "GET", "/api/workspaces", user=other)
        assert listed["workspaces"] == []
        status, _ = cluster.call(replica, "DELETE", f"/api/workspaces/{ws_id}", user=other)
        assert status == 404

    status, _ = cluster.call(cluster.a, "DELETE", f"/api/workspaces/{ws_id}", user=user)
    assert status == 200
    status, listed = cluster.call(cluster.b, "GET", "/api/workspaces", user=user)
    assert listed["workspaces"] == []


def test_user_settings_written_on_a_are_read_on_b(cluster):
    user = cluster.new_user()
    status, state = cluster.call(cluster.b, "GET", "/api/user-settings", user=user)
    assert status == 200 and state["version"] == 0 and state["settings"] == {}, state

    status, saved = _patch(cluster, cluster.a, user,
                           {"selected_tools": ["t1", "t1"], "rag_enabled": True, "selected_model": "m1"}, 0)
    assert status == 200, saved
    assert saved["version"] == 1

    status, state = cluster.call(cluster.b, "GET", "/api/user-settings", user=user)
    assert status == 200, state
    assert state["version"] == 1
    assert state["settings"] == {"selected_tools": ["t1"], "rag_enabled": True, "selected_model": "m1"}


def test_stale_patch_via_other_replica_gets_409(cluster):
    user = cluster.new_user()
    status, first = _patch(cluster, cluster.a, user, {"rag_enabled": True}, 0)
    assert status == 200, first
    status, second = _patch(cluster, cluster.b, user, {"selected_model": "m2"}, 1)
    assert status == 200 and second["version"] == 2, second

    # A still holds version 1: its write must be rejected, not merged blindly.
    status, rejected = _patch(cluster, cluster.a, user, {"selected_model": "stale"}, 1)
    assert status == 409, rejected
    assert rejected["detail"]["current"]["version"] == 2
    assert rejected["detail"]["current"]["settings"] == {"rag_enabled": True, "selected_model": "m2"}

    status, state = cluster.call(cluster.a, "GET", "/api/user-settings", user=user)
    assert state["settings"]["selected_model"] == "m2"


def test_concurrent_first_writes_on_both_replicas_one_wins(cluster):
    from concurrent.futures import ThreadPoolExecutor

    user = cluster.new_user()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_patch, cluster, replica, user, {"selected_model": name}, 0)
            for replica, name in ((cluster.a, "from-a"), (cluster.b, "from-b"))
        ]
        statuses = sorted(f.result()[0] for f in futures)
    assert statuses == [200, 409], statuses
    status, state = cluster.call(cluster.a, "GET", "/api/user-settings", user=user)
    assert state["version"] == 1
