# Microsoft Teams Gateway

The bundled Teams platform plugin exposes Marlow to Microsoft Teams through the
official `microsoft-teams-apps==2.0.16` SDK.

Runtime configuration is read from `config.yaml` under `teams:` and from the
profile secrets `TEAMS_CLIENT_SECRET` and, when using a separate Graph/RSC
application, `TEAMS_GRAPH_CLIENT_SECRET`. The plugin is disabled by default and
supports Milestone 1 personal chats, group chats, and standard channel threads
for one configured tenant.

## Bot and Graph identities

Marlow uses `teams.client_id` and `TEAMS_CLIENT_SECRET` for Bot Framework
messaging. Thread-context hydration uses the effective Graph identity:
`teams.graph_client_id` when configured, otherwise `teams.client_id`. If the
Graph identity differs from the Bot identity and `thread_context.enabled` is
`true`, `TEAMS_GRAPH_CLIENT_SECRET` is required. This lets a Teams app use one
Entra application for Bot Framework and a different Entra application for the
Team RSC grant.

## Acknowledgement reactions

Operators can enable a best-effort acknowledgement reaction for supported Teams
turns:

```yaml
teams:
  reactions:
    enabled: true
```

When enabled, Marlow schedules a non-blocking `👀` reaction on the exact
triggering user message as processing starts. Reaction delivery is optional:
normal Teams ingress, duplicate suppression, dispatch, and final text delivery
continue even if the reaction is throttled, delayed, or rejected. The feature is
disabled by default and does not require a Teams manifest change or Graph
permissions. Operators may also set `TEAMS_REACTIONS=true` to enable it without
editing YAML.

## Group chat mentions

To enable context for authorized group mentions, use an Entra public client
with device code flow enabled and delegated Microsoft Graph **Chat.Read**.
Grant consent according to tenant policy. No application permission is needed.
Set `TEAMS_CHAT_DELEGATED_CLIENT_ID` to that client UUID in both the gateway
environment and the sign-in shell. Install msal and httpx in the gateway venv.
From the repository root, in the same Marlow profile as the gateway, run

```sh
python -m plugins.platforms.teams.chat_context --tenant <tenant-uuid>
```

Complete sign-in for the person who will mention the bot. Restart the gateway
after changing its environment. Each sender needs their own sign-in. The
gateway stores refresh credentials under `MARLOW_HOME/teams-delegated` in
owner-only files. Use a private profile on a trusted host. Delete the
corresponding cache while stopped and revoke consent to disconnect. Unset
the client ID to disable all group backfill.

When mentioned, the gateway reads the triggering message and up to six preceding
messages from that chat, with one additional same-chat lookup for an older
quote. It passes a bounded text excerpt to the model as channel context, which
may be retained in normal session history. Inform chat participants before
enabling. Missing credentials or a Graph error leave the question usable with
an unavailable marker. No bot token or other person's credentials are tried.
DMs, slash commands and standard channel threads keep their existing behavior.

The read-only `teams_chat_history` tool lets the model continue before the
preview. The `teams-chat-context` skill explains when to use it. If you maintain
an explicit `platform_toolsets.teams` list, include `teams_chat_history` and
`skills` there. Calls with no filter walk backward, returning 12 messages by
default (1–30). A literal `query` scans up to 50 earlier messages per call.
Each normalized query has independent progress. The agent can stop early or
continue for up to eight calls per mention, with a 9,000-character page budget.
The tool accepts no identity, chat ID, timestamp or URL. It is unavailable
outside the original authenticated group turn or after a failed preview.

For a synthetic design review replay, run
`PYTHONPATH=. python tests/teams/test_chat_context.py` and repeat with
`--extra` to include the external audience requirement. Compare responses in
fresh sessions. The first prompt leaves the audience ambiguous.
