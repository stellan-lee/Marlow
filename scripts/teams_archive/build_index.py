"""Create the offline SQLite archive, using the Teams history import schema."""


def initialize(db, owner, start, end):
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE channels(
            id TEXT PRIMARY KEY, team TEXT NOT NULL, name TEXT NOT NULL,
            status TEXT NOT NULL, UNIQUE(team,name));
        CREATE TABLE messages(
            channel_id TEXT NOT NULL REFERENCES channels(id), id TEXT NOT NULL,
            root_id TEXT NOT NULL, created TEXT NOT NULL, author TEXT NOT NULL,
            subject TEXT NOT NULL, body TEXT NOT NULL, url TEXT NOT NULL,
            context_only INTEGER NOT NULL CHECK(context_only IN (0,1)),
            PRIMARY KEY(channel_id,id));
        CREATE INDEX by_thread ON messages(channel_id,root_id,created);
        CREATE INDEX by_time ON messages(created);
    """)
    db.executemany(
        "INSERT INTO metadata VALUES(?,?)",
        [("owner", owner), ("start", start.isoformat()), ("end", end.isoformat())],
    )


def finalize(db):
    db.executescript("""
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            subject,body,author,content='messages',content_rowid='rowid',tokenize='trigram');
        INSERT INTO messages_fts(messages_fts) VALUES('rebuild');
        INSERT INTO messages_fts(messages_fts,rank) VALUES('integrity-check',1);
        CREATE VIEW channel_text AS
            SELECT m.rowid AS idx,c.team,c.name AS channel,m.*,
                CASE WHEN context_only=1 THEN 'context'
                     WHEN m.id=m.root_id THEN 'post' ELSE 'reply' END AS role
            FROM messages m JOIN channels c ON c.id=m.channel_id;
    """)
    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute(
        "PRAGMA integrity_check"
    ).fetchall() != [("ok",)]:
        raise ValueError("Invalid Teams archive")
