# Administrator's Guide

Last updated: 2026-12-16

For administrators responsible for deploying, configuring, and managing Atlas UI 3.

## Configuration

- [Configuration Architecture](configuration.md) - Understanding the layered configuration system
- [MCP Server Configuration](mcp-servers.md) - Setting up and configuring MCP tool servers
- [LLM Configuration](llm-config.md) - Configuring Large Language Models
- [Enterprise LiteLLM Team Gateways](litellm-team-gateways.md) - Team-then-model selection for an enterprise LiteLLM proxy, with the team sent in `x-litellm-team-id`
- [RAG Configuration](external-rag-api.md) - Configuring RAG providers (mock, ATLAS API, MCP)
- [Lifecycle Hooks](hooks.md) - Config-driven bash/python hooks at chat lifecycle events (audit, redaction, approval gates)
- [Hook Examples](hook-examples/README.md) - One runnable example hook per lifecycle event, plus a combined `hooks.json`
- [Model Capabilities Enforcement](model-capabilities-2026-04-02.md) - Declaring and enforcing per-model tool/vision support

## Security & Access Control

- [Authentication & Authorization](authentication.md) - User authentication and group-based access control
- [OIDC Login & Delegated Credentials](oidc-authentication.md) - Atlas as an OIDC relying party and confidential OAuth client, with RFC 8693 / Entra OBO delegation
- [MCP API Key Authentication](mcp-server-authentication.md) - Authenticating to protected MCP servers
- [MCP Wormhole Authentication](mcp-wormhole-authentication.md) - Forwarding per-session Wormhole subtokens to MCP servers
- [WebSocket Auth Testing](websocket-auth-testing.md) - Testing WebSocket authentication with wscat
- [Compliance & Data Security](compliance.md) - Compliance levels and data segregation
- [Tool Approval System](tool-approval.md) - Managing tool execution permissions
- [Globus OAuth Integration](globus-auth-integration-2026-02-24.md) - OAuth for ALCF endpoints

## Storage & Infrastructure

- [File Storage (S3)](file-storage.md) - Configuring S3-compatible object storage
- [Session Store](session-store.md) - Process-local or shared Redis session repository, reconnect to any replica, outage behavior
- [Deploying with Helm](helm-chart.md) - The `deploy/helm` chart: values, secrets, config files, bundled or external PostgreSQL/Redis, ingress/OpenShift, scaling guards
- [Multi-Replica Staging on Kubernetes/OpenShift](kubernetes-staging.md) - Three API replicas on shared Redis/PostgreSQL/S3: overlay, lock-serialized migrations, probes, validation and failover drills
- [Hardened Container Image](hardened-image.md) - Distroless nonroot image (`Dockerfile.hardened`) with no shell or package manager and opt-in stdio MCP servers
- [Multi-Replica Observability and Failure Exercises](multi-replica-observability.md) - Per-replica run/dependency metrics, `[COORD]` logs, and pod-deletion, Redis/PostgreSQL outage and rollout exercises with expected behavior
- [Troubleshooting File Access](troubleshooting-file-access.md) - Common file-access issues for MCP servers

## Operations

- [Logging & Monitoring](logging-monitoring.md) - Application logs and health monitoring
- [Admin Panel](admin-panel.md) - Using the administrative interface
- [User Feedback](feedback.md) - Collecting and reviewing user feedback
- [Chat History Persistence](chat-history.md) - Conversation storage and retention
- [Built-in Memory](memory.md) - Per-user durable memories partitioned by compliance level, the "Use memory" switch, settings and data management
- [Workspaces and Roaming User Settings](user-workspaces-and-settings.md) - Per-user workspaces and working context in the persistent database, independent of chat history; flags, multi-replica behavior, failures
- [Context Tracking and Compaction](context-compaction.md) - Context meter, manual/automatic compaction, model context windows and settings
- [Parallel Conversation Runs](parallel-conversation-runs.md) - Concurrent agent runs, per-user caps, and background execution
- [Agent Runs REST API](agent-runs-api.md) - Master-key service API to launch, poll, follow up and cancel agent runs on behalf of users
- [PyPI Release Guide](pypi-releases.md) - Publishing the `atlas-chat` package

## UI Customization

- [Help Page](help-config.md) - Customizing the Help/About content
- [Splash Screen](splash-config.md) - Configuring the startup splash screen
- [Personas](personas.md) - Preconfigured system prompts loaded from markdown files
- [Dictation and Read-Aloud](audio-stt-tts.md) - Optional speech-to-text and text-to-speech over OpenAI-compatible audio endpoints (Speaches, a gateway): settings, button defaults, limits, retention
