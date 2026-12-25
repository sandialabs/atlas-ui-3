# Built-in Memory

Date: 2026-12-07

Durable per-user memory as a native ATLAS feature: a repository on the chat-history database, built-in `atlas_memory_*` tools, a REST API and a Memory tab. The policy and data model are adapted from the author's earlier standalone memory server (strict-memory-mcp, MIT, commit e9efc13); ATLAS owns this copy and does not track that project.

## Why native rather than an MCP server

An external stdio MCP server only receives `_atlas_user`, never the conversation's compliance level, so it cannot keep levels apart; and a per-process SQLite file splits memories across replicas. A native repository on PostgreSQL meets the multi-replica rules and puts the level check next to the trusted session state.

## Partition model

`MemoryPartition(user_email, classification)` (`atlas/modules/memory/memory_partition.py`). Every table carries both keys, denormalized onto child rows (topic memberships, revisions), and every query filters on both. Ids are UUIDs; an id from another partition reads exactly like a missing one. Search ranking is computed per partition (`memory_search.py`) with no corpus-wide statistics, so one partition cannot influence another's ranking. Phase 1 has no typed links between memories; `superseded_by` must resolve inside the partition.

## Turn wiring

- `ChatService.handle_chat_message` sets `session.context["memory_enabled"]` from `use_memory is True`, the deployment flag, incognito and the active level (`utilities/memory_turn.py`), every turn.
- `ChatOrchestrator.execute` calls `apply_memory_tools` right after `resolve_effective_tools` (the same place data sources imply `atlas_search`): all memory tools are added when enabled, and any memory tool name is stripped otherwise. This runs before the `UserPromptSubmit` hook, so hooks can narrow but not add.
- `MessageBuilder` appends the fixed memory nudge to the system prompt when enabled (stable text, so prefix caching is unaffected unless the user flips the switch).
- `ToolManager.execute_tool` routes memory names to `memory_tool_executor.execute_memory_tool`, which re-checks every gate from the trusted tool context (`memory_enabled`, `incognito`, `compliance_level`) before resolving the partition. This is the hard boundary for replayed history, hooks, the agent loop and hallucinated calls.
- Memory tools are built-ins (`is_atlas_tool`), so the classification policy exempts them like `atlas_search`: they enforce the partition themselves. They are not in `ATLAS_TOOL_NAMES`, so the tools panel never lists them.

## Concurrency

Updates apply only if the row is still at the revision that was read (`UPDATE ... WHERE revision = :expected RETURNING id`; DuckDB reports no rowcount for UPDATE). Exact duplicate topics are caught by `UNIQUE(user_email, classification, name)`. Two replicas creating near-duplicate topics at the same moment can both pass the similarity guard; the result is two similar topics, not a correctness problem.

## Not in phase 1

Typed links and a graph view, topic merge, as-of reads, embeddings, an import path from the standalone server, memory for sub-conversations and Agent Runs API runs, and a PostgreSQL full-text index (search scores the partition's rows in Python, bounded by `MEMORY_MAX_PER_PARTITION`).
