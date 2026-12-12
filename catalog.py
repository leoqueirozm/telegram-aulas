import os
import re
import sqlite3
import time
from pathlib import Path


DATA_DIR = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Telegram Aulas'
DOWNLOAD_DIR = Path.home() / 'Downloads' / 'Telegram Aulas'


def file_path(root, item):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', item['name']).strip(' .')
    stem, suffix = os.path.splitext(name)
    stem = stem[:95].rstrip(' .') or 'arquivo'
    suffix = suffix[:16].rstrip(' .')
    folder = {'video': 'Vídeos', 'pdf': 'PDFs', 'file': 'Outros arquivos'}[item['kind']]
    return root / str(item['chat_id']) / folder / (
        f"{item['message_id']}_{item['document_id']}_{stem}{suffix}"
    )


class Catalog:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chats (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
                automatic INTEGER NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0,
                bulk INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS media (
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, document_id INTEGER NOT NULL,
                name TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL, sent TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new', bytes INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '', PRIMARY KEY (chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS media_queue ON media (chat_id, status, message_id);
        ''')
        with self.db:
            self.db.execute("UPDATE media SET status = 'queued' WHERE status = 'active'")

    def setting(self, key, default=''):
        row = self.db.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
        return row['value'] if row else default

    def save_setting(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (key, str(value)))

    def chat(self, chat_id):
        return self.db.execute('SELECT * FROM chats WHERE id = ?', (chat_id,)).fetchone()

    def remember_chat(self, chat_id, title):
        with self.db:
            self.db.execute('''INSERT INTO chats (id, title) VALUES (?, ?)
                ON CONFLICT(id) DO UPDATE SET title = excluded.title''', (chat_id, title))

    def ingest(self, chat_id, cursor, documents, complete=False):
        with self.db:
            self.db.executemany('''
                INSERT OR IGNORE INTO media
                    (chat_id, message_id, document_id, name, kind, size, sent, status)
                SELECT :chat_id, :message_id, :document_id, :name, :kind, :size, :sent,
                    CASE WHEN automatic = 1 OR bulk = 1 THEN 'queued' ELSE 'new' END
                FROM chats WHERE id = :chat_id
            ''', documents)
            self.db.execute('UPDATE chats SET cursor = max(cursor, ?) WHERE id = ?', (cursor, chat_id))
            if complete:
                self.db.execute('UPDATE chats SET bulk = 0 WHERE id = ?', (chat_id,))

    def enqueue_all(self, chat_id):
        with self.db:
            self.db.execute('UPDATE chats SET bulk = 1 WHERE id = ?', (chat_id,))
            self.db.execute("UPDATE media SET status = 'queued' WHERE chat_id = ? AND status = 'new'", (chat_id,))

    def automatic(self, chat_id, enabled):
        with self.db:
            self.db.execute('UPDATE chats SET automatic = ? WHERE id = ?', (enabled, chat_id))
            if enabled:
                self.db.execute("UPDATE media SET status = 'queued' WHERE chat_id = ? AND status = 'new'", (chat_id,))

    def pause(self, chat_id, enabled):
        with self.db:
            self.db.execute('UPDATE chats SET paused = ? WHERE id = ?', (enabled, chat_id))

    def enqueue(self, chat_id, status, ids=None):
        sql = '''UPDATE media SET status = 'queued', attempts = 0, retry_at = 0, error = ''
                 WHERE chat_id = ? AND status = ?'''
        with self.db:
            if ids is None:
                self.db.execute(sql, (chat_id, status))
            else:
                self.db.executemany(sql + ' AND message_id = ?', ((chat_id, status, mid) for mid in ids))

    def ready(self, chat_id, limit):
        return self.db.execute('''SELECT * FROM media WHERE chat_id = ? AND status = 'queued'
            AND retry_at <= ? ORDER BY message_id LIMIT ?''', (chat_id, time.time(), limit)).fetchall()

    def update(self, item, status, count, attempts=0, retry_at=0, error=''):
        with self.db:
            self.db.execute('''UPDATE media SET status = ?, bytes = ?, attempts = ?, retry_at = ?, error = ?
                WHERE chat_id = ? AND message_id = ?''',
                (status, count, attempts, retry_at, error, item['chat_id'], item['message_id']))

    def view(self, chat_id, kind, status, search, page, page_size):
        summary = dict(self.db.execute('SELECT status, count(*) FROM media WHERE chat_id = ? GROUP BY status', (chat_id,)))
        where, args = 'WHERE chat_id = ?', [chat_id]
        for column, value in (('kind', kind), ('status', status)):
            if value:
                where += f' AND {column} = ?'
                args.append(value)
        if search:
            where += ' AND instr(casefold(name), ?) > 0'
            args.append(search.casefold())
            self.db.create_function('casefold', 1, str.casefold)
        count = self.db.execute(f'SELECT count(*) FROM media {where}', args).fetchone()[0]
        page = min(page, max(0, (count - 1) // page_size))
        rows = self.db.execute(f'''SELECT * FROM media {where} ORDER BY message_id DESC
            LIMIT ? OFFSET ?''', (*args, page_size, page * page_size)).fetchall()
        return summary, count, page, [dict(row) for row in rows]
