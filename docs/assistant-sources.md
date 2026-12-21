# Assistant sources and private configuration

Use a private Marlow profile outside the checkout. Keep credentials, IDs, local
paths, channel names, archives, offline HTML, logs and backups out of Git.
Sharing is opt-in. With shared knowledge enabled, people admitted by the
gateway can read the connected sources, including searchable conversation
history. Only enable it for a trusted audience. Permissions for executing
commands and approving changes are separate.

## Teams channel reader on macOS

From the repository root use the Marlow environment with the
`teams-reader` extra and Marlow Memory Engine 0.3.0. The gateway bot uses
separate credentials. Configure an Entra public client with a desktop loopback
redirect and delegated User.Read, Team.ReadBasic.All, Channel.ReadBasic.All and
ChannelMessage.Read.All permissions. This reader issues GET requests for the
explicit channel mapping only. The underlying delegated grant can cover more
channels than the local allowlist.

Under the active profile, create `teams/connector.json` with mode 0600.
Use the application client ID, directory tenant ID and signed-in user's object
ID. Each local label has the form `Team / Channel`. Supply a team ID and
a channel ID for every channel. This example contains only invented values.

```json
{
  "client_id": "00000000-0000-4000-8000-000000000001",
  "tenant": "00000000-0000-4000-8000-000000000002",
  "user": "00000000-0000-4000-8000-000000000003",
  "channels": {
    "Example / Sample": {
      "team": "00000000-0000-4000-8000-000000000004",
      "id": "19:fictional-channel@thread.tacv2"
    }
  }
}
```

Earlier local deployments need the new `client_id` field. Preserve the tenant,
user, labels and channel mapping to keep the existing history binding. Use a
separate profile for a different account or channel set. The app reads the
private mapping at runtime. Restart existing sessions after changing the tool schema.

1. Run `python -m scripts.teams_login` from the checkout. Sign in to the
   configured account. Only a verified token cache goes into macOS Keychain.
2. For a fresh profile run `python -m scripts.teams_archive --import-history`
   to prepare local history and the initial sync positions. This reads up to
   one year of channel text. The generated search page contains message bodies.
3. Merge the settings below into the profile's existing `config.yaml` after
   confirming access for all intended readers. Keep the gateway authenticated.
   Reuse the existing Feishu profile and verified owner route for private reminders.

## Example schedules

```yaml
memory:
  personal_assistant:
    enabled: true
    shared_knowledge: true
    twin_enabled: true
    feishu_enabled: true
    okr_enabled: true
    notify_owner: false
    schedules:
      teams:
        sync:     {at: "00:00", every_minutes: 60}
        organize: {at: "00:00", every_minutes: 1440}
      feishu:
        sync:     {at: "00:00", every_minutes: 1440}
        organize: {at: "00:00", every_minutes: 1440}
```

The gateway checks for due jobs roughly once per minute. Quote the local time
and choose an interval from 5 to 1440 minutes that divides a day evenly. At
a shared boundary each source syncs before organizing. After sleep, the gateway
checks the latest missed slot. Teams resumes from the last successful position
per channel. It tracks text and visible changes, including replies to older
threads. Automatic summaries are linked to their source revisions. An offline
export remains a snapshot. Feishu still covers the previous day's eligible
documents, with summaries extracted during sync. Its organize job refreshes
Twin and checks existing private reminders.
