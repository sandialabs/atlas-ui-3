# Test Isolation

Last updated: 2026-11-30

The Python suite runs in a single process, in one pass, with no per-test
forking, and is also supported under `pytest-xdist` for parallel execution
(see [Running in parallel](#running-in-parallel-pytest-xdist)).
Collection order is not a contract pytest makes -- today it happens to
be alphabetical, which is exactly why a leak can hide behind it. Everything a
test leaves behind -- an env var, a module global, a row in a database -- is
visible to every test that runs after it, and to the next run on the same
machine. This page states what `atlas/tests/conftest.py` guarantees, and what a
test author still has to do.

## What conftest guarantees

`atlas/tests/conftest.py` runs before any test module is imported, so its
guards are in place even for state that app code establishes at *import* time.

| Guard | What it prevents |
| --- | --- |
| `PYTHON_DOTENV_DISABLED=1`, set before any import | Every `.env` read -- `atlas/main.py`'s import-time `load_dotenv("../.env")`, `litellm`'s bare `load_dotenv()`, and `AppSettings`' dotenv source -- refilling the environment after the scrub, in the pytest process and in every subprocess a test spawns (issue #1149) |
| `DEBUG_MODE` defaults to `true` when the harness does not provide it | Debug vs. production mode being decided by a checkout-local `.env` |
| `AppSettings.model_config["env_file"] = None` | The developer's `.env` changing results from machine to machine (defense in depth alongside the switch above) |
| Settings-derived env vars scrubbed (`_scrub_session_environment`) | Deployment-style variables exported in the invoking shell (`AUTH_STATIC_GROUPS`, `ADMIN_USERS`, `ADMIN_GROUP`, `APP_CONFIG_DIR`, `OIDC_*`, `FEATURE_*`, ...) changing test results (issue #1070) |
| `APP_LOG_DIR` -> temp dir | Test spans and security-risk records landing in the repository's `logs/` |
| `CHAT_HISTORY_DB_URL`, `RUNTIME_FEEDBACK_DIR`, `RUNTIME_CAPTURE_DIR`, `MCP_TOKEN_STORAGE_DIR` -> temp dirs | Tests reading and writing the developer's real `data/`, `runtime/` and `config/secure/` state |
| `AUTH_GROUP_CHECK_URL` / `AUTH_GROUP_CHECK_API_KEY` cleared | Authorization tests calling a live external authorizer |
| `FEATURE_PROXY_SECRET_ENABLED=false` | An exported/`.env` proxy secret turning every `TestClient(app)` request into a 401/503 |
| `_isolate_config_cache` (autouse) | A test's env changes surviving in the `ConfigManager` singleton's lazily-built config cache |
| `_isolate_module_singletons` (autouse) | A pinned or lazily-created app singleton (hook manager, chat-history engine, ...) surviving into later tests |

The store redirects are deliberately unconditional assignments rather than
`setdefault`: an exported shell value must not be able to point the suite at a
real database.

**The redirects are per session, not per test.** One temp directory backs the
whole run, so a test that asserts "no conversations exist" or counts rows still
sees whatever earlier tests in the same session wrote. The redirects stop the
suite from touching real developer state and from carrying data across *runs*;
they do not make each test's store empty. A test that needs a store of its own
should build one against `tmp_path` and pin it for the duration, or reset the
relevant singleton (see `reset_engine` in
`atlas/modules/chat_history/database.py`).

### Shell-environment scrub

The `.env` guard only stops the *file*; pydantic-settings also reads the
process environment, so a terminal that inherited a deployment's environment
(a tmux server launched from a deployment context, a sourced env file) would
otherwise change results with the code under test untouched. At import time
conftest pops every variable that maps to an `AppSettings` field, derived from
the model itself so newly added settings cannot silently reopen the channel
(issue #1070). The pop matches `os.environ` keys case-insensitively, because
pydantic-settings matches them case-insensitively too: an exported
`auth_static_groups` reaches `AppSettings` exactly as `AUTH_STATIC_GROUPS`
would. Three variables are keep-listed because the test harness
provides them deliberately: `DEBUG_MODE` (CI's per-leg `docker run -e
DEBUG_MODE=...`), `ENVIRONMENT`, and `MCP_CONFIG_FILE` (`run_tests.sh` points
it at an absent `mcp-test.json` so the shared app lifespan does not start
every bundled MCP server). The keep-list is exact-case — the harness provides
those spellings, so any other case variant of those names is a foreign export
and is dropped, as is an exported-but-empty value (`DEBUG_MODE=` fails
pydantic's bool parsing outright). `ATLAS_ENV_FILE` is popped as well, and
`PYTHONPATH` is filtered to entries inside the checkout so test-spawned
subprocesses cannot resolve `import atlas` to another checkout. Tests opt
back in per test via `monkeypatch.setenv`, as with every other session-level
pin.

**The `PYTHONPATH` filter protects subprocesses, not the pytest process
itself.** A Python interpreter builds `sys.path` from `PYTHONPATH` at
startup, before conftest runs, so an entry exported in the invoking shell is
already importable inside the pytest process no matter what conftest pops
later (conftest does put this checkout first on `sys.path`, which keeps
`import atlas` resolving here). `test/atlas_tests.sh` closes that window for
the wrapper path by applying the same checkout-local filter before Python
starts. A bare `python -m pytest` keeps only conftest's subprocess
protection — prefer the wrapper, or clear `PYTHONPATH` yourself, when a
foreign entry is exported.

**The scrub is per session, not per test.** Like the `.env` guard, it runs
once when conftest is imported; it cannot undo variables a test sets, and
nothing a test does re-triggers it.

### No `.env` is read during tests

Scrubbing the environment is not enough on its own: application imports used
to load a `.env` straight back in afterwards (issue #1149). `atlas/main.py`
calls `load_dotenv("../.env")` at import, which refills any variable the scrub
removed; `litellm` calls a bare `load_dotenv()` whose `find_dotenv` walk
starts at litellm's own file, so a venv shared with another checkout loads
*that* checkout's `.env`; and a subprocess test that imports the real app
reads `AppSettings`' `env_file="../.env"`. Results then depended on each
machine's `.env` and on import order.

conftest therefore sets `PYTHON_DOTENV_DISABLED=1` as its first action,
before any app or third-party import. This is python-dotenv's own opt-out:
`load_dotenv` returns `False` without touching `os.environ`. Atlas's own
`.env` reads that do not go through `load_dotenv` (the pre-import
`FEATURE_SUPPRESS_LITELLM_LOGGING` peek in `atlas/main.py`, and the
`AppSettings` dotenv source) honor the same switch through
`atlas/core/dotenv_policy.py`. Subprocesses spawned by tests inherit it.
Nothing in Atlas sets the variable, so a deployment's `.env` handling is
unchanged unless it exports `PYTHON_DOTENV_DISABLED` itself; such a process
already skipped `main.py`'s `load_dotenv`, and now also skips the
`AppSettings` `.env` source, logging a one-time warning when a file is
present. `atlas/init_cli.py`'s `dotenv_values` read is out of scope on
purpose: it only preserves a signing key while writing a new env file.

Test configuration comes only from the process environment: the
harness-provided `DEBUG_MODE` / `ENVIRONMENT` / `MCP_CONFIG_FILE`, conftest's
session pins, and per-test `monkeypatch`. When nothing provides `DEBUG_MODE`,
conftest pins it to `true` -- the value `Dockerfile-test` bakes and the
debug-only test gates assume -- so CI's per-leg `docker run -e
DEBUG_MODE=true|false` matrix works exactly as before, and a bare local run is
deterministic.

A test that exercises dotenv loading itself requests the
`dotenv_loading_enabled` fixture (it removes the switch for that one test via
`monkeypatch`); wrap the load in `mock.patch.dict(os.environ)` so loaded values
cannot outlive the test. A test that spawns a subprocess which must read an
env file (a CLI `--env-file` check, say) removes `PYTHON_DOTENV_DISABLED`
from that subprocess's `env`. `atlas/tests/test_dotenv_isolation.py` covers
the guarantees, including fresh child sessions run with and without a
conflicting `.env` and in different import orders.

## Rules for test authors

- **Mutate the environment only through `monkeypatch`.** `os.environ[...] = ...`
  at module scope runs during collection and is never undone; a manual
  `del os.environ[...]` at the end of a test body does not run when an
  assertion above it fails.
- **Never replace an entry in `sys.modules`.** Import-time module swapping binds
  the fake into every module imported afterwards, for the rest of the session,
  and no fixture can reliably undo it. Patch the attribute instead
  (`monkeypatch.setattr(some_module, "SomeClass", FakeClass)`).
- **Reset a singleton by its real name.** If you pin a module global, assign the
  attribute that actually exists -- a typo'd name silently creates a new
  attribute and isolates nothing. `_isolate_module_singletons` restores the
  globals it knows about; add new ones to `_SINGLETON_GLOBALS` when app code
  grows another one.
- **Write only under `tmp_path`.** If the code under test resolves a path
  relative to the project root, give it an override (env var or injected
  config) rather than letting the test write into the checkout.
- **Start mocks in a fixture or a `with` block**, not with a bare
  `patcher.start()` before a `try`. A failure between `start()` and the
  caller's `finally` leaves a global patch active for the whole session.
- **Parametrize from ordered collections.** A `set`/`frozenset` parametrization
  iterates differently in every process, which breaks deterministic collection
  under `pytest-xdist`. Sort it first -- see
  [Running in parallel](#running-in-parallel-pytest-xdist).
- **Prefer a dedicated app over mutating the shared one.** Edits to
  `app.user_middleware`/`app.middleware_stack` leak process-wide; build a small
  `FastAPI()` for the test instead (as `test_middleware_auth.py` does).
- **Never wait without a deadline.** A test that blocks on something the code
  under test may never do turns a failure into a stalled run. See
  [Bounded waits](#bounded-waits).

## Bounded waits

Two layers keep a stuck test from stalling the suite (issue #1203).

**Every backend test has a timeout.** `pytest-timeout` is in the `dev` extra,
and `atlas/tests/conftest.py` gives each test `BACKEND_TEST_TIMEOUT_SECONDS`
(90) for setup, call and teardown together. A test that exceeds it fails with
`Failed: Timeout`, the stack of every thread is printed, and the run carries
on with the next test. The limit is a backstop, not a budget: it must stay well
under the 600-second limit `test/atlas_tests.sh` puts on the whole suite
(`ATLAS_TEST_TIMEOUT_SECONDS`; raised from 300 in #1190, when the serial suite
outgrew it).
`--timeout=0` on the command line (or `PYTEST_TIMEOUT=0` in the environment)
turns it off for a debugging session, and `@pytest.mark.timeout(N)` overrides
it for one test. It lives in `conftest.py` rather than in `pyproject.toml`, and
is applied only to tests under `atlas/tests/`, so that it covers this suite
and no other.

**WebSocket tests that wait for the app to fail use `AsgiWebSocketSession`.**
Starlette's `TestClient` runs the app on a second thread, and its
`receive_json()` blocks the test thread until the app sends a frame or raises.
It blocks forever in two ordinary situations:

- the handler answered the frame and went back to listening (every refused
  turn on `/ws` does this: an error frame, then `continue`), so each side is
  now waiting for the other;
- the handler returned without sending a close frame.

A bounded `for` loop around `receive_json()` does not help, and neither does a
`time.monotonic()` check between calls: the call that blocks is never
interrupted. `atlas/tests/asgi_websocket_session.py` runs the app as a task on
the test's own event loop instead, so every wait is raced against a deadline:

```python
from atlas.tests.asgi_websocket_session import AsgiWebSocketSession

async def test_handler_failure_releases_the_claim(monkeypatch):
    injected = RuntimeError("socket gone")
    ...                                   # make the handler raise `injected`
    async with AsgiWebSocketSession(main.app, "/ws", headers=HEADERS) as ws:
        await ws.send_json(frame)
        failure = await ws.run_until_app_exits()
    assert failure is injected            # the same object, not just the type
```

The three ways such a test can end stay distinct:

| What the app did | What the test sees |
|------------------|--------------------|
| Raised | `run_until_app_exits()` returns the exception object |
| Returned, or closed the socket | It returns `None`; `closed_by_app` holds the close code |
| Neither, before the deadline | `WebSocketDeadlineError` (an `AssertionError`) listing the frames received and the line the handler is suspended on |

Compare the returned exception by identity. `pytest.raises(RuntimeError)`
around a socket also passes for any other `RuntimeError` the app or the client
raises. An app error the test did not ask about is re-raised when the session
closes, so it cannot go unnoticed. `receive_json()` and `receive_until()` have
the same deadline and raise `WebSocketClosedError` when the app closes or
exits instead of sending the frame.

`TestClient` remains fine for request/response tests and for WebSocket tests
that receive exactly the frames the handler is certain to send.

## Checking for order dependence

`scripts/pytest_test_order.py` reorders collected tests so a leak that the
alphabetical order hides becomes a failure. It is inert unless
`ATLAS_TEST_ORDER` is set, so passing `-p` to a normal run changes nothing.

```bash
cd atlas
ROOT=$(git rev-parse --show-toplevel)
export PYTHONPATH="$ROOT:$ROOT/scripts"

python -m pytest tests -q                                            # normal order
ATLAS_TEST_ORDER=reverse python -m pytest tests -q -p pytest_test_order
ATLAS_TEST_ORDER=1 python -m pytest tests -q -p pytest_test_order    # shuffle files
ATLAS_TEST_ORDER=1 ATLAS_TEST_ORDER_SCOPE=test \
    python -m pytest tests -q -p pytest_test_order                   # shuffle tests
python -m pytest tests/<one_file>.py -q                              # file in isolation
```

A failure that appears only under reordering is a leak, not a flake: find the
state the earlier test left behind rather than adding a retry.

Reordering *collected items* does not reorder *module imports* -- those follow
collection order. Import-time side effects therefore need a pairwise run
instead: the suspect file first, then the file you think it affects.

```bash
python -m pytest tests/<suspect>.py tests/<victim>.py -q
```

## Running in parallel (pytest-xdist)

`pytest-xdist` is in the `dev` extra, so `uv pip install -e ".[dev]"` (or
`".[dev,mcp-demos]"`) provides it. Run the backend suite with two or more
workers for a much faster wall-clock time. Set the same environment the CI run
uses so a local command behaves like CI:

```bash
# one-time, from the repo root
uv venv && source .venv/bin/activate && uv pip install -e ".[dev,mcp-demos]"

cd atlas
export MCP_CONFIG_FILE=mcp-test.json      # intentionally absent: no bundled MCP servers
export PYTHONPATH="$PWD/..:$PWD/../scripts"
python -m pytest tests -q -n 2           # representative run (CI uses this)
python -m pytest tests -q -n auto        # one worker per CPU
```

CI runs the backend suite at `-n 2` with `DEBUG_MODE=false`. Running the
parallel command in debug mode (`DEBUG_MODE=true`) is fine, but debug mode
skips `AuthMiddleware`'s proxy-secret check, so it is a weaker guard against a
shared-app middleware regression. To run through the same wrapper CI uses,
return to the repo root (the block above ends in `atlas/`) and pass the pytest
options via `PYTEST_ARGS`, which `test/atlas_tests.sh` forwards to pytest:

```bash
cd ..                                    # back to the repo root
PYTEST_ARGS="-n 2 -p no:cacheprovider" bash test/run_tests.sh atlas
```

The wrapper sets `MCP_CONFIG_FILE`, `PROJECT_ROOT`, and its own timeout, so the
invocation matches CI's production-mode pass.

### Why collection must be deterministic

xdist requires every worker to collect the *same* sequence of test IDs. Every
worker is a separate process with its own hash randomization, so a
parametrization sourced from an unordered container changes order from worker
to worker and xdist aborts with "Different tests were collected between gw0
and gw1". Parametrize from an explicitly ordered list/tuple, and sort anything
that arrives as a `set`/`frozenset` at the point of parametrization:

```python
# Non-deterministic across worker processes
@pytest.mark.parametrize("secret", UNSAFE_SECRETS)          # a set

# Deterministic
@pytest.mark.parametrize("secret", sorted(UNSAFE_SECRETS))
```

Do **not** mask this by pinning `PYTHONHASHSEED`: the suite must collect
identically regardless of seed. To re-check, compare collection output under
different seeds -- the node-ID list must be byte-identical:

```bash
for seed in 0 1 42; do
    PYTHONHASHSEED=$seed python -m pytest tests --collect-only -q | grep '::' | md5sum
done
```

### Parallel-execution rules

- **Never mutate the shared `app`'s middleware declaratively.** Starlette
  caches `app.middleware_stack` on the first request. Changing
  `app.user_middleware[i].kwargs` bakes the change into the process-wide app for
  every later test (and, under xdist, every other test on that worker) -- and
  because the stack is captured on first use, a "build it first" workaround only
  hides the edit until something rebuilds the stack. Build a dedicated app for
  the test instead; `test_middleware_auth.py` is the model. The suite no longer
  mutates the shared app (issue #1057), and the autouse
  `_guard_shared_app_middleware` fixture in `conftest.py` fails any test that
  reintroduces it.
- **Give each test its own resources.** Ports, temp files, and databases must
  be per-test (`tmp_path`) or worker-unique. The session-scoped temp redirects
  in `conftest.py` are *worker-local*, not shared across workers: every worker
  imports `conftest.py` and runs `tempfile.mkdtemp()` itself, so each worker
  gets its own directories. They are shared only among the tests that run
  inside a single worker, which is where cross-test leakage can hide.
- **Run resource-heavy or subprocess-heavy tests serialized if they need it.**
  Preference order: (1) fix the isolation so the test is parallel-safe;
  (2) group the tests that share a resource with
  `@pytest.mark.xdist_group("name")` so xdist keeps them on one worker -- the
  marker is only honored by the `loadgroup` scheduler, so run the grouped set
  with `--dist loadgroup` (`python -m pytest tests --dist loadgroup -n auto`);
  the default `load` scheduler ignores the marker and may still run the group
  concurrently; (3) keep a whole file on one worker with `--dist loadfile`.
  Never disable xdist globally (`-p no:xdist`) to work around one test.

### Files that need special care

There is currently no test that must be forced serial; the full suite passes
at `-n 2` and `-n auto`. What makes that safe is the session-level isolation in
`conftest.py` (env pins, config/singleton snapshots) plus the rule that tests
build their own app rather than editing the shared one. The files most likely
to regress are those that touch the shared `app` middleware, module singletons,
or the worker-local temp stores. CI runs the backend suite at `-n 2` on every
PR so such a regression fails there rather than only on a developer's machine.

