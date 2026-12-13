ALTER TABLE chats ADD COLUMN kind TEXT NOT NULL DEFAULT '';
ALTER TABLE chats ADD COLUMN is_forum INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chats ADD COLUMN noforwards INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chats ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chats ADD COLUMN destination TEXT NOT NULL DEFAULT '';
ALTER TABLE chats ADD COLUMN last_sync REAL NOT NULL DEFAULT 0;
ALTER TABLE chats ADD COLUMN last_reconcile REAL NOT NULL DEFAULT 0;
ALTER TABLE chats ADD COLUMN monitored INTEGER NOT NULL DEFAULT 0;
UPDATE chats SET monitored = 1 WHERE automatic = 1 OR bulk = 1 OR paused = 1
    OR EXISTS (SELECT 1 FROM media WHERE media.chat_id = chats.id AND media.status IN ('queued', 'active'));

ALTER TABLE media ADD COLUMN topic_id INTEGER;
ALTER TABLE media ADD COLUMN grouped_id INTEGER;
ALTER TABLE media ADD COLUMN orig_name TEXT;
ALTER TABLE media ADD COLUMN ext TEXT;
ALTER TABLE media ADD COLUMN mime TEXT;
ALTER TABLE media ADD COLUMN edit_date TEXT;
ALTER TABLE media ADD COLUMN caption TEXT NOT NULL DEFAULT '';
ALTER TABLE media ADD COLUMN duration REAL;
ALTER TABLE media ADD COLUMN width INTEGER;
ALTER TABLE media ADD COLUMN height INTEGER;
ALTER TABLE media ADD COLUMN audio_kind TEXT;
ALTER TABLE media ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
ALTER TABLE media ADD COLUMN error_code TEXT NOT NULL DEFAULT '';
ALTER TABLE media ADD COLUMN error_detail TEXT NOT NULL DEFAULT '';
ALTER TABLE media ADD COLUMN local_path TEXT;
ALTER TABLE media ADD COLUMN sha256 TEXT;
ALTER TABLE media ADD COLUMN completed_at REAL;
ALTER TABLE media ADD COLUMN source_deleted INTEGER NOT NULL DEFAULT 0;
ALTER TABLE media ADD COLUMN source_status TEXT NOT NULL DEFAULT '';
ALTER TABLE media ADD COLUMN transfer_path TEXT;

CREATE TABLE topics (chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, title TEXT NOT NULL,
    PRIMARY KEY (chat_id, topic_id), FOREIGN KEY (chat_id) REFERENCES chats(id));
CREATE TABLE attempts (id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    document_id INTEGER NOT NULL, started_at REAL NOT NULL, finished_at REAL, bytes INTEGER NOT NULL DEFAULT 0,
    error_code TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '');
CREATE TABLE deletions (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY (chat_id, message_id));
CREATE INDEX ix_media_queue ON media(chat_id, status, priority DESC, message_id);
CREATE INDEX ix_media_retry ON media(status, retry_at);
CREATE INDEX ix_media_hash ON media(sha256) WHERE status = 'done';
CREATE INDEX ix_media_doc ON media(document_id) WHERE status = 'done';
CREATE INDEX ix_media_recent ON media(chat_id, sent DESC, message_id DESC);
CREATE INDEX ix_media_global_recent ON media(sent DESC, message_id DESC, chat_id);
CREATE INDEX ix_attempts_item ON attempts(chat_id, message_id, id);
