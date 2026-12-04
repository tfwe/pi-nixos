# skills-core

Immutable, NixOS-managed core skills mounted read-only at `/var/lib/hermes/skills-core`.

- Changes here are versioned in `pi-nixos` and deployed declaratively via NixOS.
- Agent-editable domain skills belong exclusively in `/var/lib/hermes/skills-mutable/` (Git-backed for clean `git revert` rollback).
