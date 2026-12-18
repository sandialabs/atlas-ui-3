"""The consolidated ``atlas`` built-in tool server (issue #855).

ATLAS grew three built-in, non-MCP "pseudo-servers" one at a time: ``canvas``
(render final content in the side panel), ``atlas_agent`` (wait between agent
steps) and ``atlas_rag`` (query retrieval sources). Each showed up in the tools
panel as its own server with one or two tools, which made a short list of
built-ins look like a crowd of servers.

They are now a single server, ``atlas``, exposing ``atlas_canvas``,
``atlas_sleep``, ``atlas_search``, ``atlas_discover_sources``,
and the subagent tools ``atlas_discover_subagent_options``,
``atlas_launch_subagent``, ``atlas_get_subagent_runs``,
``atlas_get_subagent_result`` and ``atlas_follow_up_subagent``. The old
fully-qualified names are still accepted -- persisted tool selections, saved
conversations and non-UI clients all carry them -- and are normalized to the
new names at the edges via ``normalize_tool_name``.

The subagent tools were first called ``atlas_launch``, ``atlas_get_runs``,
``atlas_result``, ``atlas_follow_up`` and ``atlas_discover_launch_options``
(issue #925). "Launch" on its own read as starting an ATLAS instance rather
than delegating a task, so issue #1141 renamed them. The old names are
deprecated aliases (``DEPRECATED_TOOL_ALIASES``): they still execute, still
resolve in a tool selection and still satisfy a hook matcher, but they are no
longer advertised to the model or listed in the tools panel.

``atlas_search`` requires exactly one argument, ``query``. The data sources it
reads are the ones selected in the UI (falling back to everything the user is
authorized for when nothing is selected), so the model never picks its own
sources. Two *optional* knobs tune retrieval rather than reach:
``max_results`` and ``depth``. Both only affect how much is retrieved and how
hard the backend works for it -- neither can widen the set of sources, so they
stay outside the authorization boundary. They are honoured by v2 RAG sources
(mapped onto the ``search_kwargs`` block of the ATLAS RAG v2 contract) and
ignored by v1 sources, whose request body has no equivalent fields.

``atlas_launch_subagent`` (issue #925) starts a sub-conversation -- ATLAS's own
subagents -- and returns a handle to it rather than waiting for its answer. Its
three inputs are a ``workspace`` (which carries the child's tools *and* data
sources, so the capability surface is something the user configured), a
``model`` and a ``prompt``. The work of admitting, bounding and running one
lives in ``atlas.application.chat.runs.launcher``; only the schema is here.

``atlas_discover_sources`` lists the sources the user can actually reach, so a
model can say which corpus an answer came from -- or tell the user that the
thing they asked about is not in any source they have access to.
"""

from typing import Any, Dict, List, Optional

from atlas.modules.mcp_tools.memory_tool_schemas import (
    MEMORY_READ_TOOL_NAMES,
    MEMORY_TOOL_NAMES,
    MEMORY_TOOL_SCHEMAS,
)

ATLAS_SERVER_NAME = "atlas"

CANVAS_TOOL_NAME = "atlas_canvas"
SLEEP_TOOL_NAME = "atlas_sleep"
SEARCH_TOOL_NAME = "atlas_search"
DISCOVER_TOOL_NAME = "atlas_discover_sources"
DISCOVER_LAUNCH_OPTIONS_TOOL_NAME = "atlas_discover_subagent_options"
LAUNCH_TOOL_NAME = "atlas_launch_subagent"
GET_RUNS_TOOL_NAME = "atlas_get_subagent_runs"
RESULT_TOOL_NAME = "atlas_get_subagent_result"
FOLLOW_UP_TOOL_NAME = "atlas_follow_up_subagent"

ATLAS_TOOL_NAMES = (
    CANVAS_TOOL_NAME,
    SLEEP_TOOL_NAME,
    SEARCH_TOOL_NAME,
    DISCOVER_TOOL_NAME,
    DISCOVER_LAUNCH_OPTIONS_TOOL_NAME,
    LAUNCH_TOOL_NAME,
    GET_RUNS_TOOL_NAME,
    RESULT_TOOL_NAME,
    FOLLOW_UP_TOOL_NAME,
)

# The built-ins that only exist when sub-conversations are enabled. One tuple so
# the schema builder, tool authorization, execution and the config payload all
# gate the same set -- adding a launch-family tool means adding it here once.
LAUNCH_GATED_TOOL_NAMES = (
    DISCOVER_LAUNCH_OPTIONS_TOOL_NAME,
    LAUNCH_TOOL_NAME,
    GET_RUNS_TOOL_NAME,
    RESULT_TOOL_NAME,
    FOLLOW_UP_TOOL_NAME,
)

# The subagent tools' original names (#925) -> the names that say what they do
# (#1141). Deprecated, not removed: agents, saved prompts, stored selections,
# hook matchers and API clients written against the old names keep working
# through the documented transition (docs/admin/parallel-conversation-runs.md).
DEPRECATED_TOOL_ALIASES = {
    "atlas_discover_launch_options": DISCOVER_LAUNCH_OPTIONS_TOOL_NAME,
    "atlas_launch": LAUNCH_TOOL_NAME,
    "atlas_get_runs": GET_RUNS_TOOL_NAME,
    "atlas_result": RESULT_TOOL_NAME,
    "atlas_follow_up": FOLLOW_UP_TOOL_NAME,
}

# Every retired spelling -> its current name: the pre-#855 fully-qualified
# names, plus the deprecated subagent names above.
LEGACY_TOOL_ALIASES = {
    "canvas_canvas": CANVAS_TOOL_NAME,
    "atlas_agent_sleep": SLEEP_TOOL_NAME,
    "atlas_rag_query": SEARCH_TOOL_NAME,
    "atlas_rag_discover_data_sources": DISCOVER_TOOL_NAME,
    **DEPRECATED_TOOL_ALIASES,
}

# Current name -> the retired name(s) that resolve to it. Used where a *value*
# has to be recognized under its old spelling too -- most importantly hook
# matchers, which are operator-written regexes over the tool name.
LEGACY_NAMES_BY_TOOL: Dict[str, tuple] = {}
for _legacy, _current in LEGACY_TOOL_ALIASES.items():
    LEGACY_NAMES_BY_TOOL[_current] = LEGACY_NAMES_BY_TOOL.get(_current, ()) + (_legacy,)

# Pseudo-servers that the consolidated server replaces. Selections that name
# one of these still resolve, so a stale localStorage entry does not silently
# drop a built-in.
LEGACY_SERVER_NAMES = ("canvas", "atlas_agent", "atlas_rag")

CANVAS_TOOL_DESCRIPTION = (
    "Display final rendered content in a visual canvas panel. Use this for: "
    "1) Complete code (not code discussions), 2) Final reports/documents (not "
    "report discussions), 3) Data visualizations, 4) Any polished content that "
    "should be viewed separately from the conversation. Put the actual content "
    "in the canvas, keep discussions in chat."
)

SLEEP_TOOL_DESCRIPTION = (
    "Pause for a number of seconds before continuing. Use this to wait for "
    "long-running external work (a simulation, a submitted job, a remote "
    "process) before checking on it again. Waits longer than the configured "
    "maximum are shortened to that maximum, so call this repeatedly to wait "
    "longer. The wait is aborted if the run is stopped."
)

SEARCH_TOOL_DESCRIPTION = (
    "Search the data sources selected for this conversation and return the "
    "retrieved passages. ATLAS chooses which sources to read from the user's "
    "current selection, falling back to every source the user can access when "
    "nothing is selected -- so pass the query, and optionally tune how much is "
    "retrieved with 'max_results' and how hard to look with 'depth'. "
    # The instruction lives on the tool, not in the system prompt, because that
    # is what survives agent mode: it travels with the schema whenever the tool
    # is offered, and costs nothing on a turn that is not offered it (#874).
    # Since #1102 the tool is offered whenever the user has selected data
    # sources, so the model is the one who decides whether a search is worth
    # it -- which only works if it is told that the sources are there and that
    # searching them is the expected way to read them. The wording holds
    # whether or not sources are actually selected: the tool can also be
    # ticked on its own, with nothing selected.
    "Data sources may be selected for this conversation: when they are, "
    "search them whenever the question could be answered from them, and say "
    "plainly that you did not search when it could not. "
    "Each result is numbered. Cite them inline as [1], [2] immediately after "
    "the claim each supports, and never cite a number you were not given -- "
    "the numbers are stable for the whole conversation, so a source keeps its "
    "number across repeated searches and later turns."
)

DISCOVER_TOOL_DESCRIPTION = (
    "List the data sources this user can search, as server-qualified IDs "
    "(server:source_id). Use it to report which corpus an answer came from, or "
    "to tell the user that what they are asking about is not in any source "
    "they can reach. Takes no arguments; searching does not require calling "
    "this first."
)

DISCOVER_LAUNCH_OPTIONS_TOOL_DESCRIPTION = (
    "Before using atlas_launch_subagent, list the saved workspaces and LLM model names "
    "available to the current user. Use the returned model 'name' "
    "exactly as the atlas_launch_subagent model argument; if discovery fails or returns "
    "no choices, launch must not be attempted. Takes no arguments."
)

LAUNCH_TOOL_DESCRIPTION = (
    "Launch an independent AI subagent to execute a delegated task, and return "
    "a handle to it immediately -- this tool does not wait for the result. The "
    "subagent runs as a sub-conversation of this one. Give "
    "it a 'workspace' (one of the caller's saved workspaces, which decides "
    "which tools and data sources the subagent may use), a 'model' to "
    "run it on, and the 'prompt' describing the task. Use it to parallelize or "
    "delegate work: several independent investigations at once, or a long job "
    "on a cheaper model while this conversation continues. The returned run id "
    "tracks execution and retrieves the result. The sub-conversation appears in "
    "the user's history under its own conversation id, which is returned along "
    "with a run id; tell the user where to find it. It runs as the same user, "
    "so every tool, model and data source it touches is checked against that "
    "user's own access. Stopping this conversation stops the ones it launched."
)

# Retrieval effort. These are deliberately words, not numbers: the model is
# asked how hard to look, and ATLAS decides what that costs on the backend.
SEARCH_DEPTHS = ("quick", "standard", "deep")
DEFAULT_SEARCH_DEPTH = "standard"

# Upper bound on ``max_results``. A model asking for 500 passages would blow
# past the context window long before the backend refused, so the request is
# clamped rather than rejected.
MAX_SEARCH_RESULTS = 50

# ``depth`` -> extra v2 ``search_kwargs``. ``standard`` adds nothing, leaving
# every knob at the backend's own default.
_DEPTH_SEARCH_KWARGS = {
    "quick": {
        "rerank": False,
        "top_k_vector": 3,
        "top_k_full_text": 3,
    },
    "standard": {},
    "deep": {
        "rerank": True,
        "top_k_vector": 20,
        "top_k_full_text": 20,
        "expanded_window": [500, 500],
    },
}

CANVAS_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": CANVAS_TOOL_NAME,
        "description": CANVAS_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": (
                        "The content to display in the canvas. Can be markdown, "
                        "code, or plain text."
                    ),
                },
            },
            "required": ["content"],
        },
    },
}

SLEEP_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": SLEEP_TOOL_NAME,
        "description": SLEEP_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "seconds": {
                    "type": "number",
                    "description": "How long to wait, in seconds. Must be greater than 0.",
                },
                "reason": {
                    "type": "string",
                    "description": "Optional short note about what is being waited on.",
                },
            },
            "required": ["seconds"],
        },
    },
}

# One *required* argument by design (#855): identity, authorization and source
# selection are all server-side, so the only thing the model must decide is
# what to look for. ``max_results`` and ``depth`` are optional retrieval knobs
# -- they change how much comes back, never which sources are reachable.
SEARCH_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": SEARCH_TOOL_NAME,
        "description": SEARCH_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What to search the selected data sources for.",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_SEARCH_RESULTS,
                    "description": (
                        "Optional. How many passages to return per source. "
                        f"Clamped to {MAX_SEARCH_RESULTS}. Omit to use the "
                        "source's configured default."
                    ),
                },
                "depth": {
                    "type": "string",
                    "enum": list(SEARCH_DEPTHS),
                    "description": (
                        "Optional search effort. 'quick' skips reranking for a "
                        "fast look-up, 'standard' (default) uses the source's "
                        "configured behaviour, and 'deep' widens the candidate "
                        "pool and returns more surrounding context for hard or "
                        "open-ended questions."
                    ),
                },
            },
            "required": ["query"],
        },
    },
}

DISCOVER_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": DISCOVER_TOOL_NAME,
        "description": DISCOVER_TOOL_DESCRIPTION,
        # No arguments: the authenticated user is supplied by ATLAS and is the
        # only input that decides what comes back. Nothing here is model input,
        # so nothing here can widen the result.
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
}

DISCOVER_LAUNCH_OPTIONS_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": DISCOVER_LAUNCH_OPTIONS_TOOL_NAME,
        "description": DISCOVER_LAUNCH_OPTIONS_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
}

LAUNCH_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": LAUNCH_TOOL_NAME,
        "description": LAUNCH_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": (
                        "Name (or id) of one of the caller's saved workspaces. "
                        "The workspace carries the tools and data sources the "
                        "sub-conversation is allowed to use; it cannot widen "
                        "what the user can already reach."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Which configured model the sub-conversation runs on, "
                        "spelled exactly as it appears in the model list."
                    ),
                },
                "prompt": {
                    "type": "string",
                    "description": (
                        "The task for the sub-conversation. It starts with no "
                        "memory of this conversation, so state the task in "
                        "full, including any context it needs."
                    ),
                },
            },
            "required": ["workspace", "model", "prompt"],
        },
    },
}

GET_RUNS_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": GET_RUNS_TOOL_NAME,
        "description": (
            "List the subagents (direct sub-conversations) launched by this conversation. Returns "
            "run_id, conversation_id, status, timestamps, waiting_on and errors. "
            "Statuses are queued, running, waiting_for_input, completed, failed "
            "or cancelled; this call does not wait."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}

RESULT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": RESULT_TOOL_NAME,
            "description": (
            "Return the current status and final assistant result of a subagent "
            "(a direct sub-conversation) launched by this conversation. Pass the run_id from atlas_launch_subagent, "
            "atlas_get_subagent_runs or atlas_follow_up_subagent. This never waits; poll with "
            "atlas_sleep between checks. "
            "Results are scoped to this conversation and user. result_status is "
            "pending, available, available_truncated, empty, unreadable or "
            "unavailable; only pending is normally worth polling again."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "The run_id returned by atlas_launch_subagent."}
            },
            "required": ["run_id"],
        },
    },
}

FOLLOW_UP_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": FOLLOW_UP_TOOL_NAME,
        "description": (
            "Send a follow-up message to a subagent (a sub-conversation) this conversation "
            "launched, and return a handle to the new turn immediately -- this "
            "does not wait for the reply. The sub-conversation keeps its own "
            "history, so the message can build on its earlier answer (ask a "
            "clarifying question, request a correction, hand it the next step). "
            "It continues on the same model, tools and data sources it was "
            "launched with, re-checked against the user's current access. Pass "
            "any run_id belonging to that sub-conversation (from atlas_launch_subagent, "
            "atlas_get_subagent_runs or an earlier atlas_follow_up_subagent). The sub-conversation "
            "must have finished its current turn; if it is still running, wait "
            "with atlas_sleep and check atlas_get_subagent_result first. Read the reply with "
            "atlas_get_subagent_result using the new run_id this call returns."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "A run_id of the sub-conversation to continue.",
                },
                "message": {
                    "type": "string",
                    "description": (
                        "The follow-up message, delivered to the sub-conversation "
                        "as its next user turn."
                    ),
                },
            },
            "required": ["run_id", "message"],
        },
    },
}

ATLAS_TOOL_SCHEMAS = {
    CANVAS_TOOL_NAME: CANVAS_TOOL_SCHEMA,
    SLEEP_TOOL_NAME: SLEEP_TOOL_SCHEMA,
    SEARCH_TOOL_NAME: SEARCH_TOOL_SCHEMA,
    DISCOVER_TOOL_NAME: DISCOVER_TOOL_SCHEMA,
    DISCOVER_LAUNCH_OPTIONS_TOOL_NAME: DISCOVER_LAUNCH_OPTIONS_TOOL_SCHEMA,
    LAUNCH_TOOL_NAME: LAUNCH_TOOL_SCHEMA,
    GET_RUNS_TOOL_NAME: GET_RUNS_TOOL_SCHEMA,
    RESULT_TOOL_NAME: RESULT_TOOL_SCHEMA,
    FOLLOW_UP_TOOL_NAME: FOLLOW_UP_TOOL_SCHEMA,
    # Built-in memory: never listed in the tools panel or picked one by one.
    # The "Use memory" switch adds them to a turn server-side (see
    # application/chat/utilities/memory_turn.py).
    **MEMORY_TOOL_SCHEMAS,
}

ATLAS_SERVER_DESCRIPTION = (
    "Built-in ATLAS tools: render final content in the canvas panel, wait "
    "between agent steps, search the selected data sources, list which "
    "sources and subagent options are available, and launch and follow up on "
    "subagents (sub-conversations). These run inside ATLAS rather than on an MCP server."
)


def search_tools_enabled(app_settings: Any) -> bool:
    """Whether the built-in search tool is usable in this deployment.

    Two flags, read in one place so the schema builder, the tool
    authorization, the execution gate, the config payload and the turn's
    effective tool list cannot disagree about whether the search tool
    exists (issue #1102).

    Lives beside the tool definition, like ``launch_tool_enabled`` does for
    the launch family, so every gate can read it without importing the chat
    layer (which would be a cycle).
    """
    if app_settings is None:
        return False
    return bool(
        getattr(app_settings, "feature_rag_enabled", False)
        and getattr(app_settings, "feature_atlas_rag_tools_enabled", False)
    )


def launch_tool_enabled(app_settings: Any) -> bool:
    """Whether ``atlas_launch_subagent`` is usable in this deployment.

    Lives beside the tool definition, like ``sleep_tool_enabled`` does for the
    wait, so the schema builder, tool authorization and the config payload can
    all read the same gate without importing the chat layer (which would be a
    cycle, and was previously dodged with function-local imports).

    Three flags, not one: a launched run *is* a background run, so it needs the
    same ground as one. Without chat history there is no conversation for the
    child's transcript to live in, and without agent mode the child would be a
    single completion that could not use the workspace's tools at all.
    """
    if app_settings is None:
        return False
    return bool(
        getattr(app_settings, "feature_atlas_launch_enabled", False)
        and getattr(app_settings, "feature_chat_history_enabled", False)
        and getattr(app_settings, "feature_agent_mode_available", False)
    )


def memory_tools_enabled(app_settings: Any) -> bool:
    """Whether built-in memory exists in this deployment (flag AND chat history).

    Deployment-level only. Whether a given *turn* may use memory also depends
    on the user's "Use memory" switch, incognito and the compliance level; see
    ``atlas.modules.memory.memory_partition.turn_memory_refusal``.
    """
    if app_settings is None:
        return False
    return bool(
        getattr(app_settings, "feature_memory_enabled", False)
        and getattr(app_settings, "feature_chat_history_enabled", False)
    )


def memory_read_only(app_settings: Any) -> bool:
    return bool(getattr(app_settings, "memory_read_only", False))


def is_memory_tool(tool_name: Any) -> bool:
    """True for one of the built-in memory tools (exact current name)."""
    return isinstance(tool_name, str) and tool_name in MEMORY_TOOL_NAMES


def normalize_tool_name(tool_name: Any) -> Any:
    """Map a retired built-in tool name onto its current name.

    Covers the pre-#855 fully-qualified names and the deprecated subagent
    names (#1141).

    Anything else (including non-strings, which reach this from model-supplied
    tool calls) is returned untouched so callers can keep their own handling.
    """
    if isinstance(tool_name, str):
        return LEGACY_TOOL_ALIASES.get(tool_name, tool_name)
    return tool_name


def normalize_tool_names(tool_names: Optional[List[Any]]) -> List[Any]:
    """``normalize_tool_name`` over a list, preserving order and dropping dupes."""
    if not tool_names:
        return []
    seen = set()
    out: List[Any] = []
    for name in tool_names:
        normalized = normalize_tool_name(name)
        key = normalized if isinstance(normalized, str) else id(normalized)
        if key in seen:
            continue
        seen.add(key)
        out.append(normalized)
    return out


def is_atlas_tool(tool_name: Any) -> bool:
    """True for a consolidated built-in tool name (or a legacy alias of one)."""
    return normalize_tool_name(tool_name) in ATLAS_TOOL_SCHEMAS


def is_builtin_tool(tool_name: Any) -> bool:
    """True for one of the built-in tools, by name.

    Not by prefix: an operator may configure an MCP server whose name starts
    with ``atlas_``, and that server's tools are not built-ins.
    """
    normalized = normalize_tool_name(tool_name)
    return normalized in ATLAS_TOOL_NAMES or normalized in MEMORY_TOOL_NAMES


def atlas_tool_schemas(
    tool_names: List[str],
    *,
    sleep_enabled: bool = True,
    search_enabled: bool = True,
    launch_enabled: bool = False,
    memory_enabled: bool = False,
    memory_writes_enabled: bool = True,
) -> List[Dict[str, Any]]:
    """Schemas for the requested built-ins, minus any that are switched off.

    A disabled tool is omitted rather than advertised-and-refused: agent mode
    reaches the loop without ACL filtering, so a tool in the schema costs a
    step before execution can reject it.
    """
    schemas: List[Dict[str, Any]] = []
    for requested in normalize_tool_names(tool_names):
        if requested == SLEEP_TOOL_NAME and not sleep_enabled:
            continue
        if requested in (SEARCH_TOOL_NAME, DISCOVER_TOOL_NAME) and not search_enabled:
            continue
        if requested in LAUNCH_GATED_TOOL_NAMES and not launch_enabled:
            continue
        if requested in MEMORY_TOOL_NAMES:
            if not memory_enabled:
                continue
            if requested not in MEMORY_READ_TOOL_NAMES and not memory_writes_enabled:
                continue
        schema = ATLAS_TOOL_SCHEMAS.get(requested)
        if schema is not None:
            schemas.append(schema)
    return schemas


def is_deprecated_tool_alias(tool_name: Any) -> bool:
    """True for a subagent tool's deprecated name (#1141)."""
    return isinstance(tool_name, str) and tool_name in DEPRECATED_TOOL_ALIASES


def legacy_names_for(tool_name: Any) -> tuple:
    """The retired name(s) a built-in used to be called.

    Hook matchers are operator-written regexes over the tool name, so renaming
    the tool would silently stop a hook targeting ``canvas_canvas`` from
    firing -- and that hook may be a deny or approval policy. Callers match
    against these as well as the current name, which over-fires in the safe
    direction rather than quietly disabling a policy.
    """
    if not isinstance(tool_name, str):
        return ()
    return LEGACY_NAMES_BY_TOOL.get(normalize_tool_name(tool_name), ())


def matcher_candidates(tool_name: Any) -> tuple:
    """Every spelling a matcher may reasonably use for ``tool_name``.

    That is the name as called, the current name it resolves to, and every
    retired name of that tool. The current name matters when the call itself
    used a retired one: a deprecated alias still executes, so a deny hook
    written against ``atlas_launch_subagent`` has to fire for a model that
    calls ``atlas_launch`` -- otherwise the alias would be a way around it.
    """
    if not isinstance(tool_name, str):
        return ()
    candidates = (tool_name, normalize_tool_name(tool_name)) + legacy_names_for(tool_name)
    return tuple(dict.fromkeys(candidates))


def search_kwargs_for(
    depth: Any = None,
    max_results: Any = None,
) -> Optional[Dict[str, Any]]:
    """Translate the model-facing search knobs into v2 ``search_kwargs``.

    Returns ``None`` when neither knob was usably supplied, which leaves the
    source's own configuration in charge. Both arguments are model-supplied, so
    anything unrecognized is dropped rather than forwarded: a bad ``depth``
    falls back to the default, and ``max_results`` is coerced and clamped. Note
    that only v2 sources have a ``search_kwargs`` block -- v1 ignores both.
    """
    kwargs: Dict[str, Any] = {}

    depth_key = depth if depth in SEARCH_DEPTHS else DEFAULT_SEARCH_DEPTH
    kwargs.update(_DEPTH_SEARCH_KWARGS.get(depth_key, {}))

    top_k = None
    if isinstance(max_results, bool):
        # ``bool`` is an ``int`` subclass; ``max_results=True`` is a mistake,
        # not a request for one passage.
        top_k = None
    elif isinstance(max_results, int):
        top_k = max_results
    elif isinstance(max_results, str):
        try:
            top_k = int(max_results.strip())
        except (TypeError, ValueError):
            top_k = None
    if top_k is not None:
        kwargs["top_k_final"] = max(1, min(MAX_SEARCH_RESULTS, top_k))

    return kwargs or None


# Server names the built-in server owns. A configured MCP server using one of
# these would be shadowed by the built-ins at every lookup, so it is rejected at
# config load rather than half-working.
RESERVED_SERVER_NAMES = (ATLAS_SERVER_NAME,) + LEGACY_SERVER_NAMES
