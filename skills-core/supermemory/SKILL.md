---
name: supermemory
description: Query, list, and persist cross-session facts in local Supermemory (127.0.0.1:6767, container drive-ai-memory) using native supermemory_search, supermemory_list, and supermemory_save tools.
---

# Local Supermemory Usage

- `MEMORY.md` and `USER.md` are bootstrap scratchpads only. The owner's synced cross-session memory lives in local Supermemory (`http://127.0.0.1:6767`, container `drive-ai-memory`).
- **Search memory before claiming unknown context:**
  Use `supermemory_search(query="...", limit=5)`.
- **List/check recent stored memory (e.g. "what's the most recent thing in your memory?"):**
  Use `supermemory_list(limit=10, include_content=true)` — returns entries sorted newest-first by `createdAt`.
- **Persist a new durable fact with a stable ID:**
  Use `supermemory_save(content="Concise factual statement", customId="topic:stable-id")`.
- **Rules:**
  - Never shell out to `curl` or read `/proc/*/environ` or `/run/secrets/` to work around auth errors; use the native plugin tools and report errors directly.
  - Never dump raw JSON into chat; summarize the returned entries concisely.
  - Never restart `supermemory.service` mid-workflow (wedges async dreaming).
  - If Supermemory returns `Connection refused` or is unreachable, report the service outage immediately instead of recursively searching `/var/lib/hermes` or `/home` as a fallback.
