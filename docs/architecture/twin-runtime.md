# ADR 003 • Marlow owns the digital twin

Status: proposed for the opt-in Twin profile. Supersedes the single-runtime
decision in Phase 2 for that profile only.

A colleague should be able to bring a question back after a restart, and get a
review based on a decision the owner has taught and released for that specific
reader. Losing all model-side history must not lose that decision.

## Ownership

* A dedicated profile is selected explicitly with `marlow twin init`. Presence
  of its `twin.json` makes routing exclusive. Reject invalid settings. Never
  fall back to a coding agent or inherit its credentials, workspace or tools.
* The existing CLI and Gateway are the entry points. Trusted direct-message
  identities select a principal before looking up anything. No wildcard guest.
* MarlowMemoryEngine owns source evidence, versions, corrections, publication
  and withdrawal. Task, confirmation, dispatch and metric data use the same
  SQLite transaction. An index is a replaceable private input. It does not
  authorize publishing documents or opinions from other people.
* A request gets a fresh context. The Responses adapter proposes a structured
  result. The host bounds reads and verifies application evidence and freshness.
  Colleagues see reviewed wording. Model output cannot write memory, grant
  access, choose a destination or claim delivery.
* The terminal ack for an external send may be lost. An uncertain send needs
  reconciliation. Do not replay it on startup. New evidence, revoked access
  and superseded answers take precedence over a stale draft.

This intentionally excludes general command execution, media forwarding,
background model polling and automatic migration of old private grants.
The existing work agent keeps its isolated Codex tools in other profiles.
Twin does not launch, subclass or require that runtime.
