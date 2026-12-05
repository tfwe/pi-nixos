---
name: supermemory
description: Query, list, and persist cross-session facts in local Supermemory (127.0.0.1:6767, container drive-ai-memory) using sm-search and sm-add.
---

# Local Supermemory Usage

- `MEMORY.md` and `USER.md` are bootstrap scratchpads only. the owner's synced cross-session memory lives in local Supermemory (`http://127.0.0.1:6767`, container `drive-ai-memory`).
- **Search memory before claiming unknown context:**
  `sm-search "query terms"`
- **List/summarize stored memory (e.g. when asked "what's in your memory?"):**
  `sm-search --list`
- **Persist a new durable fact with a stable ID:**
  `sm-add "topic:stable-id" "Concise factual statement"`
- **Rules:**
  - Never dump raw JSON into chat; summarize the returned entries concisely.
  - Never restart `supermemory.service` mid-workflow (wedges async dreaming).
