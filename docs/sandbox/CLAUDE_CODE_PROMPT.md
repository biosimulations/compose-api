# Continue the sandbox discussion in Claude Code

Paste the following into Claude Code from the Compose API checkout.

```text
Facilitate a joint design review of sandbox execution in Compose API. We are still deciding
product behavior and architectural principles. Keep replies short, conversational and focused
on one decision at a time. Ask one question, then wait for my answer.

Read the repository instructions, docs/sandbox/background-goals-and-strategy.md and
docs/sandbox/FIRECRACKER_CLAUDE_HANDOFF.md. Use the current code to check assumptions.
Treat older sandbox execution plans as historical context. If a referenced repository is
unavailable, say what remains uncertain. Stay read-only. Do not write a plan, edit files,
run jobs or contact infrastructure unless I ask.

Firecracker is selected. Only process-bigraph workflows are in scope. Evaluate trust in
executable components and dependencies, independently of scientific graph validation.
Treat owner-only access as a proposal. Explore what a collaborator needs to review results,
rerun a version or edit a copy. Keep public release separate. Use the shared documents as
the source of context. Do not assume all participants agree or have access to private notes.
Compose builds reusable
environments for users. Private catalog entries are a promising proposal. Environment
derivation is optional. Builder exceptions, accepted source formats and component defaults
are still open. Leave detailed workload permissions for later.

Start with a researcher who edits a short Python adapter between two registered components.
It initially needs no extra packages. Give me a brief recommendation on explicit private
registration, automatic registration or keeping the adapter with the run. Explain the main
tradeoff for a one-line edit and a reproducible rerun. Ask which experience I prefer and stop.
Later we can discuss what changes when the adapter needs a conflicting dependency.
```
