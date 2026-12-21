# Teams text archive

Run from the repository root in the Marlow environment after setting up the Teams reader, its private channel allowlist and delegated sign-in. Select a profile outside any Git checkout. The archive uses the same Graph reader as hourly sync and requires SQLite with FTS5 trigram support.

```sh
python -m scripts.teams_archive
```

Each run creates a new private `teams/archive-*` directory under the active Marlow profile. Open `search.html` locally, or query `index.sqlite` through its `channel_text` view and `messages_fts` index. Both files contain channel text and names. Keep both private. Search works offline. Following an original-message link opens Teams and requires Teams permissions.

The time window covers the last 365 days by creation time, displayed in UTC. Replies to older posts retain the root as context when available. Deleted messages, system events and messages without text are omitted. Images and files are never downloaded. The archive is a static copy, so later edits and deletions do not update it.

For a new profile with Marlow Memory Engine installed, use the following command **instead** to also import the archive and initialize incremental sync positions. Only do this when the configured channel content is approved for the profile’s shared knowledge audience.

```sh
python -m scripts.teams_archive --import-history
```

This option refuses an existing Teams history. Use scheduled sync for an initialized profile. The command never changes the gateway schedule or sends messages.
