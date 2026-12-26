# Design Notes

Last updated: 2026-11-09

Point-in-time records of how and why specific features were built. Each is
dated and reflects the system as of that date — useful background for
understanding current behavior, but not maintained as living reference. For
docs that describe how the system works today, see the
[Developer's Guide](../README.md).

## Notes

- [Agentic Loop](agentic-loop-2026-02-23.md) - The single native agent loop (PR #664)
- [Multi-Tool Calling](multi-tool-calling-2026-02-22.md) - Parallel execution of tool calls
- [Built-in Agent Sleep Tool](agent-sleep-tool-2026-08-18.md) - In-process wait for long-running external work (issue #779)
- [Built-in ATLAS Tool Consolidation](atlas-tool-consolidation-2026-08-27.md) - canvas, sleep and search merged into one `atlas` server (issue #855)
- [Search Is an Explicit Tool Call](search-as-an-explicit-tool-2026-08-28.md) - RAG stops injecting itself; the model calls `atlas_search`
- [Search Only When Selected](search-only-when-selected-2026-09-13.md) - data sources no longer imply the search tool; the tools panel decides (issue #921)
- [Selected Data Sources Imply the Search Tool](selected-sources-imply-search-2026-10-20.md) - a source selection turns `atlas_search` on again, visibly and without an opt-out (issue #1102)
- [Citations for Tool-Based Search](citations-for-tool-based-search-2026-08-31.md) - citations become data on the message instead of markdown scraped out of the answer
- [LLM Token Streaming](llm-token-streaming-2026-02-22.md) - Token streaming architecture
- [Follow-up Question Suggestions](follow-up-suggestions-2026-03-18.md) - Suggested follow-up prompts
- [Config Loading Strategy](config-loading-strategy-2026-03-12.md) - localStorage cache + split config endpoint
- [3-State Chat Save Mode](chat-save-modes-2026-02-25.md) - Incognito / local / server save modes
- [MCP Session Isolation](mcp-session-isolation-2026-03-15.md) - Per-user MCP session isolation
- [_mcp_data Injection for MCP Tools](mcp-data-injection-2026-02-03.md) - Injecting request context into tools
- [Vision Image Support](vision-image-support-2026-03-23.md) - Image input handling and limits
- [Native PDF Document Support](pdf-document-support-2026-06-12.md) - Native PDF content blocks
- [PPTX Generation MCP Server](pptx-generation-2026-02-09.md) - PowerPoint generation tool
- [Code Executor v2](code-executor-v2-2026-04-30.md) - Stateful sandboxed Python execution MCP
- [Atlas CLI and Python API](cli-usage-2026-01-27.md) - CLI/Python client design and usage
- [Metrics Logging](metrics-logging.md) - Metrics logging feature
- [Animated Logo](animated-logo-2026-02-27.md) - Animated logo feature flag and effects
- [Header Container-Width Breakpoint](header-container-width-breakpoint-2026-08-26.md) - Desktop button cluster gated on measured header width, not viewport
- [Header Responsive Tiers](header-responsive-tiers-2026-10-20.md) - The bar measures what it holds, collapses in three steps, and keeps the security level visible (issue #1071)
- [Theme Default and Warning Contrast](theme-default-and-warning-contrast-2026-06-14.md) - Dark default + light-mode warning contrast (PR #654)
- [Compact Tool / System / Approval Messages](compact-tool-system-messages-2026-06-23.md) - Approval prompts as compact rows with persisted collapse
- [Opt-in Fine-tune Capture](finetune-capture-2026-06-25.md) - Consent-gated chat capture and rollback preference pairs (issue #622)
- [Agent Busy Indicator](agent-busy-indicator-2026-08-08.md) - Spinner shown between agent loop steps (issue #748)
- [Agent Steering](agent-steering-2026-08-27.md) - Mid-run user messages injected as normal user turns without stopping the loop (issue #824)
- [Atlas Launch: Sub-Conversations](atlas-launch-sub-conversations-2026-09-13.md) - `atlas_launch` starts a bounded, workspace-scoped sub-conversation and returns a handle (issue #925)
- [Mobile and In-Car Composer Friendliness](mobile-composer-friendliness-2026-09-16.md) - Feedback button anchored to the live composer height, New Chat confirm replaced with an Undo toast, bigger touch targets
- [Responsive Composer and Response Actions](mobile-composer-response-actions-2026-12-05.md) - Full-width message box above one toolbar, container queries for narrow composers, Copy / Read aloud under the reply (issue #1268)
- [RAG Sources Drawer as an Overlay](rag-drawer-overlay-2026-10-08.md) - The Data Sources drawer overlays the chat at every width instead of reflowing it (issue #1037)
- [Parent-Child Conversations in the Sidebar](conversation-tree-sidebar-2026-10-17.md) - Launched sub-conversations nest under their parent, durably and with owner-scoped links (issue #1081)
- [Empty Checkpoint Recovery](empty-checkpoint-recovery-2026-11-01.md) - Diagnostics, reasoning-aware output budget and one bounded retry for blank summarizer replies (issue #1138)
- [Server-side Auto-approve for Background Runs](server-side-auto-approve-2026-11-07.md) - The auto-approve switch is captured on the run and answered by the tool gate, so opted-in runs keep executing after the browser closes (PR #1171)
- [Per-tool Always Allow](per-tool-auto-approve-2026-12-14.md) - Users can auto-approve individual tools; the server keeps each approval per user, bound to the tool definition they approved (issue #1310)
- [FastMCP 4 and MCP 2026-07-28](fastmcp-4-mcp-2026-07-28-2026-11-25.md) - Multi round-trip elicitation routing, the tasks extension, and what changed for bundled MCP servers (issue #905)
- [Team Prompt Library](team-prompt-library-2026-11-09.md) - Versioned, group-shared system prompts resolved and authorized server-side on every turn (issue #1169)
