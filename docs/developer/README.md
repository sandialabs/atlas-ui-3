# Developer's Guide

Last updated: 2026-12-11

Technical reference for contributors to Atlas UI 3. These pages describe how
the system works *today*. Point-in-time records of how individual features were
built live under [design-notes/](design-notes/README.md).

## Architecture & Conventions

- [Architecture Overview](architecture.md) - Backend clean-architecture layers and frontend context model
- [Development Conventions](conventions.md) - Coding standards and project conventions
- [Theme Registry](theme-registry.md) - Build-time theme registration (Standard, Modern, Accessibility, Retro), user customization, MIT attribution, and accessibility
- [Test Isolation](test-isolation.md) - What the test suite guarantees about shared state, and the rules that keep it order-independent
- [Load and Scale Profiles](load-testing.md) - Reproducible multi-replica load profiles (WebSocket, reconnect storms, OIDC + token exchange, agent runs) with latency, error, connection and resource reports

## MCP Tool Development

- [MCP Tool Outputs](mcp-tool-outputs.md) - How tool results are rendered (canvas, files, text)
- [MCP Tool File I/O Guide](mcp-file-io.md) - Reading and writing files from MCP tools
- [MCP Server Logging](mcp-server-logging.md) - Emitting and surfacing MCP server logs
- [Interactive Tool Elicitation](elicitation.md) - Tools that prompt the user mid-execution
- [Progress Updates and Intermediate Results](progress-updates.md) - Streaming progress from long-running tools
- [Adding Custom Canvas Renderers](canvas-renderers.md) - Extending the canvas with new viewers
- [Docs Search MCP Example](docs-search-mcp.md) - Read-only stdio server for searching and reading the repo's `docs/` folder

## Files & Storage

- [Working with Files (S3 Storage)](working-with-files.md) - File storage model and remote MCP access
- [File Content Extraction](file-content-extraction.md) - Extracting text from uploaded documents

## Data Capture

- [Fine-tune Capture](finetune-capture.md) - Opt-in capture of chat traffic for fine-tuning, with rollback-driven preference pairs

## Chat Behavior

- [Interrupted Turns](interrupted-turns.md) - What is persisted when a turn is stopped, and how a later turn sees the tool work
- [Execution State](execution-state.md) - The shared snapshot a reopened conversation uses for in-progress tools, approvals, and sleep
- [Run Coordination](run-coordination.md) - Cluster-wide run admission through Redis and the shared run-coordination key contract (#1128)
- [Cross-Replica Run Control](run-control.md) - How stop, steer and approval reach the replica that owns a run over Redis Streams
- [Run Addressing Table](run-addressing.md) - Which run a stop, steer or approval reaches for each entry point, address, run kind and location, with the known gaps

## Rendering

- [Math (LaTeX/KaTeX) Rendering](math-rendering.md) - Delimiter rules, MathML sanitization, streaming behavior shared by chat and Canvas

## Error Handling

- [Error Handling Improvements](error-handling-improvements.md) - LLM error classification and surfacing
- [Error Flow Diagram](error-flow-diagram.md) - End-to-end error flow diagram
- [File Upload Issue Fix](file-upload-fix-summary.md) - Technical summary of the file-upload fix

## Releases & Documentation

- [Release Process](release-process.md) - Weekly automated release cadence, versioning, manual/stabilization/hotfix flows, rollback
- [Documentation Bundling](documentation-bundling.md) - Automated documentation bundle for CI/CD and AI agents

## Design Notes

- [Feature design notes](design-notes/README.md) - Dated records of how specific shipped features were built
