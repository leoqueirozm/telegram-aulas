import os
import sqlite3
import time
from pathlib import Path

from core.paths import file_path as file_path
from core.search import search_key


DATA_DIR = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Telegram Aulas'
DOWNLOAD_DIR = Path.home() / 'Downloads' / 'Telegram Aulas'


SCHEMA_VERSION = 2
METADATA = ('topic_id', 'grouped_id', 'orig_name', 'ext', 'mime', 'edit_date', 'caption', 'duration',
            'width', 'height', 'audio_kind')


class Catalog:
    def __init__(self, path):
        path = Path(path)
        existed = path.exists() and path.stat().st_size > 0
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.create_function('casefold', 1, str.casefold)
        self.db.executescript('''
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            PRAGMA foreign_keys = ON;
            PRAGMA busy_timeout = 5000;
            PRAGMA secure_delete = ON;
        ''')
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version > SCHEMA_VERSION:
            self.db.close()
            raise RuntimeError('O catálogo requer uma versão mais recente do Telegram Aulas.')
        if version == 0:
            self.db.executescript('''
            BEGIN;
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
            PRAGMA user_version = 1;
            COMMIT;
        ''')
            version = 1
        if version == 1:
            if existed:
                self.backup(path, version)
            script = (Path(__file__).parent / 'migrations' / '0002_catalog.sql').read_text(encoding='utf-8')
            try:
                self.db.executescript('BEGIN IMMEDIATE;\n' + script + '\nPRAGMA user_version = 2;\nCOMMIT;')
            except sqlite3.Error:
                self.db.rollback()
                self.db.close()
                raise
        with self.db:
            self.db.execute("UPDATE media SET status = 'queued' WHERE status = 'active'")
            self.db.execute("UPDATE media SET status = 'queued' WHERE status = 'retry_wait' AND retry_at <= ?", (time.time(),))
            self.db.execute("UPDATE attempts SET finished_at = ?, error_code = 'INTERRUPTED' WHERE finished_at IS NULL", (time.time(),))
        self.reader = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
        self.reader.row_factory = sqlite3.Row
        self.reader.create_function('search_key', 1, search_key, deterministic=True)
        self.reader.execute('PRAGMA busy_timeout=5000')

    def close(self):
        self.reader.close()
        self.db.close()

    def backup(self, path, version):
        target = path.with_name(f'{path.name}.bak-v{version}')
        if target.exists():
            return
        temporary = target.with_suffix('.tmp')
        temporary.unlink(missing_ok=True)
        snapshot = sqlite3.connect(':memory:')
        try:
            self.db.backup(snapshot)
            with snapshot:
                snapshot.execute("DELETE FROM settings WHERE key IN ('api_id', 'api_hash')")
            snapshot.execute('VACUUM')
            connection = sqlite3.connect(temporary)
            try:
                snapshot.backup(connection)
            finally:
                connection.close()
            temporary.replace(target)
        finally:
            snapshot.close()
        copies = sorted(path.parent.glob(f'{path.name}.bak-v*'), key=lambda copy: copy.stat().st_mtime, reverse=True)
        for old in copies[3:]:
            old.unlink()

    def scrub_legacy_secrets(self):
        with self.db:
            self.db.execute("DELETE FROM settings WHERE key IN ('api_id', 'api_hash')")
        self.db.execute('VACUUM')
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def setting(self, key, default=''):
        row = self.db.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
        return row['value'] if row else default

    def save_setting(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (key, str(value)))

    def chat(self, chat_id):
        return self.db.execute('SELECT * FROM chats WHERE id = ?', (chat_id,)).fetchone()

    def remember_chat(self, chat_id, title, kind='', forum=False, protected=False):
        with self.db:
            self.db.execute('''INSERT INTO chats (id, title, kind, is_forum, noforwards) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET title = excluded.title, kind = excluded.kind,
                is_forum = excluded.is_forum, noforwards = excluded.noforwards''', (chat_id, title, kind, forum, protected))
            if protected:
                self.db.execute('''UPDATE media SET status='blocked', error_code='PROTECTED', error='Conteúdo protegido pelo Telegram.'
                    WHERE chat_id=? AND status IN ('new','queued','retry_wait','active')''', (chat_id,))
            else:
                self.db.execute('''UPDATE media SET status='queued', error='', error_code='', error_detail='', retry_at=0
                    WHERE chat_id=? AND status='blocked' AND error_code='PROTECTED' AND source_status!='protected' ''', (chat_id,))

    def watch(self, chat_id):
        with self.db:
            self.db.execute('UPDATE chats SET monitored=1 WHERE id=?', (chat_id,))

    def monitored(self):
        return self.db.execute('SELECT * FROM chats WHERE monitored=1 ORDER BY priority DESC, id').fetchall()

    def ingest(self, chat_id, cursor, documents, complete=False):
        with self.db:
            for item in documents:
                self.upsert(item)
            if cursor is not None:
                self.db.execute('UPDATE chats SET cursor = max(cursor, ?) WHERE id = ?', (cursor, chat_id))
            if complete:
                self.db.execute('UPDATE chats SET bulk = 0, last_sync=? WHERE id = ?', (time.time(), chat_id))

    def item(self, chat_id, message_id):
        return self.db.execute('SELECT * FROM media WHERE chat_id=? AND message_id=?', (chat_id, message_id)).fetchone()

    def upsert(self, item):
        chat_id, message_id = item['chat_id'], item['message_id']
        if self.db.execute('SELECT 1 FROM deletions WHERE chat_id=? AND message_id=?', (chat_id, message_id)).fetchone():
            return
        old = self.item(chat_id, message_id)
        data = {key: item.get(key, '' if key == 'caption' else None) for key in METADATA}
        if old and old['edit_date'] and old['edit_date'] > (data['edit_date'] or ''):
            return
        chat = self.chat(chat_id)
        protected = bool(chat['noforwards'] or item.get('protected'))
        data.update(item, source_status='protected' if item.get('protected') else '')
        keys = ('chat_id', 'message_id', 'document_id', 'name', 'kind', 'size', 'sent', *METADATA, 'source_status')
        if old is None:
            status = 'blocked' if protected else ('queued' if chat['automatic'] or chat['bulk'] else 'new')
            self.db.execute(f"INSERT INTO media ({','.join(keys)}, status, error_code, error) VALUES ({','.join(':'+key for key in keys)}, :state, :code, :error)",
                            dict(data, state=status, code='PROTECTED' if protected else '', error='Conteúdo protegido pelo Telegram.' if protected else ''))
        else:
            stale = old['document_id'] != item['document_id'] or old['size'] != item['size'] or old['source_deleted']
            if not stale and not data.get('orig_name'):
                data['name'] = old['name']
            self.db.execute('UPDATE media SET ' + ', '.join(f'{key}=:{key}' for key in keys[2:]) +
                            ' WHERE chat_id=:chat_id AND message_id=:message_id', data)
            if stale:
                self.db.execute('''UPDATE media SET status=?, bytes=0, sha256=NULL, local_path=NULL, transfer_path=NULL, completed_at=NULL,
                    source_deleted=0, attempts=0, retry_at=0, error_code='', error='', error_detail='' WHERE chat_id=? AND message_id=?''',
                    ('queued', chat_id, message_id))
            if protected and (stale or old['status'] in {'new', 'queued', 'active', 'retry_wait', 'blocked'}):
                self.db.execute("UPDATE media SET status='blocked', error_code='PROTECTED', error='Conteúdo protegido pelo Telegram.' WHERE chat_id=? AND message_id=?", (chat_id, message_id))
            elif old['status'] == 'blocked' and old['error_code'] == 'PROTECTED' and not protected:
                self.db.execute("UPDATE media SET status='queued', error_code='', error='', error_detail='' WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        if item.get('topic_id') and item.get('topic_title'):
            self.db.execute('''INSERT INTO topics VALUES (?, ?, ?) ON CONFLICT(chat_id,topic_id) DO UPDATE SET title=excluded.title''',
                            (chat_id, item['topic_id'], item['topic_title']))

    def deleted(self, chat_id, ids, tombstone=True):
        with self.db:
            for mid in ids:
                if tombstone:
                    self.db.execute('INSERT OR IGNORE INTO deletions VALUES (?, ?)', (chat_id, mid))
                self.db.execute('UPDATE media SET source_deleted=1 WHERE chat_id=? AND message_id=?', (chat_id, mid))
                self.db.execute("""UPDATE media SET status='failed', error_code='SOURCE_DELETED', error='Mensagem de origem indisponível.'
                    WHERE chat_id=? AND message_id=? AND status NOT IN ('done','missing','skipped')""", (chat_id, mid))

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
        sql = '''UPDATE media SET status = 'queued', attempts = 0, retry_at = 0, error = '', error_code='', error_detail=''
                 WHERE chat_id = ? AND status = ? AND source_deleted=0 AND source_status!='protected'
                 AND NOT EXISTS (SELECT 1 FROM chats WHERE id=media.chat_id AND noforwards=1)'''
        with self.db:
            if ids is None:
                self.db.execute(sql, (chat_id, status))
            else:
                self.db.executemany(sql + ' AND message_id = ?', ((chat_id, status, mid) for mid in ids))

    def ready(self, chat_id, limit):
        return self.db.execute('''SELECT media.*, topics.title AS topic_title FROM media
            LEFT JOIN topics USING(chat_id, topic_id) WHERE media.chat_id = ? AND status IN ('queued','retry_wait')
            AND source_deleted=0 AND retry_at <= ? ORDER BY priority DESC, message_id LIMIT ?''', (chat_id, time.time(), limit)).fetchall()

    def update(self, item, status, count, attempts=0, retry_at=0, error='', code='', detail='', active_only=False):
        with self.db:
            self.db.execute('''UPDATE media SET status = ?, bytes = ?, attempts = ?, retry_at = ?, error = ?, error_code=?, error_detail=?
                WHERE chat_id = ? AND message_id = ? AND document_id=? AND (NOT ? OR status='active')''',
                (status, count, attempts, retry_at, error, code, detail, *self.identity(item), active_only))

    @staticmethod
    def identity(item):
        return item['chat_id'], item['message_id'], item['document_id']

    def transfer_path(self, item, path):
        with self.db:
            self.db.execute('UPDATE media SET transfer_path=? WHERE chat_id=? AND message_id=? AND document_id=?', (str(path), *self.identity(item)))

    def stage_digest(self, item, digest):
        with self.db:
            self.db.execute("UPDATE media SET sha256=? WHERE chat_id=? AND message_id=? AND document_id=? AND status='active'",
                            (digest, *self.identity(item)))

    def complete(self, item, path, digest, attempt=None):
        with self.db:
            self.db.execute('''UPDATE media SET status='done', local_path=?, sha256=?, completed_at=?, bytes=size,
                transfer_path=NULL, retry_at=0, error='', error_code='', error_detail=''
                WHERE chat_id=? AND message_id=? AND document_id=? AND status IN ('active','done')''',
                (str(path), digest, time.time(), *self.identity(item)))
            if attempt is not None:
                self.end_attempt(attempt, item['size'])

    def duplicate(self, item, digest=None):
        return self.db.execute('''SELECT local_path,sha256 FROM media WHERE status='done' AND size=?
            AND local_path IS NOT NULL AND sha256 IS NOT NULL AND (document_id=? OR sha256=?)
            AND NOT (chat_id=? AND message_id=?)''',
            (item['size'], item['document_id'], digest, item['chat_id'], item['message_id'])).fetchall()

    def start_attempt(self, item):
        with self.db:
            return self.db.execute('INSERT INTO attempts(chat_id,message_id,document_id,started_at) VALUES(?,?,?,?)',
                                   (*self.identity(item), time.time())).lastrowid

    def end_attempt(self, attempt, count, code='', detail=''):
        self.db.execute('UPDATE attempts SET finished_at=?, bytes=?, error_code=?,detail=? WHERE id=?',
                        (time.time(), count, code, detail, attempt))

    def set_chat(self, chat_id, **values):
        if not set(values) <= {'destination', 'priority', 'last_reconcile', 'monitored'}:
            raise ValueError('Configuração de grupo inválida.')
        with self.db:
            self.db.execute('UPDATE chats SET ' + ','.join(f'{key}=?' for key in values) + ' WHERE id=?', (*values.values(), chat_id))

    def prioritize(self, chat_id, ids):
        with self.db:
            priority = self.db.execute('SELECT max(priority) FROM media').fetchone()[0] or 0
            self.db.executemany('UPDATE media SET priority=? WHERE chat_id=? AND message_id=?',
                                ((priority + 1, chat_id, mid) for mid in ids))

    def skip(self, chat_id, ids):
        with self.db:
            self.db.executemany("UPDATE media SET status='skipped' WHERE chat_id=? AND message_id=? AND status NOT IN ('done','blocked')",
                                ((chat_id, mid) for mid in ids))

    def missing(self, item, code, detail):
        with self.db:
            self.db.execute("UPDATE media SET status='missing', error_code=?, error=?,error_detail=? WHERE chat_id=? AND message_id=? AND document_id=? AND status='done'",
                            (code, detail, detail, *self.identity(item)))

    def completed(self, chat_id, ids=None):
        sql = "SELECT * FROM media WHERE chat_id=? AND status='done'"
        args = [chat_id]
        if ids:
            sql += f" AND message_id IN ({','.join('?' for _ in ids)})"
            args.extend(ids)
        return self.db.execute(sql, args).fetchall()

    @staticmethod
    def scope(chat_id):
        if chat_id == 0:
            return 'WHERE chat_id IN (SELECT id FROM chats WHERE monitored=1)', []
        return 'WHERE chat_id = ?', [chat_id]

    def query_filter(self, chat_id, kind, status, search, topic, date_from, date_to):
        where, args = self.scope(chat_id)
        for column, value in (('kind', kind), ('status', status)):
            if value and value not in {'attention', 'working'}:
                where += f' AND {column} = ?'
                args.append(value)
        if status == 'attention':
            where += " AND status IN ('failed','blocked','retry_wait')"
        elif status == 'working':
            where += " AND status IN ('queued','active','retry_wait')"
        if search:
            where += ' AND (instr(search_key(name), ?) > 0 OR instr(search_key(caption), ?) > 0)'
            args.extend([search_key(search)] * 2)
        if topic:
            where += ' AND topic_id = ?'
            args.append(topic)
        for operator, value in (('>=', date_from), ('<=', date_to)):
            if value:
                where += f' AND substr(sent,1,10) {operator} ?'
                args.append(value)
        return where, args

    def matching_downloads(self, chat_id, kind, status, search, topic='', date_from='', date_to=''):
        where, args = self.query_filter(chat_id, kind, status, search, topic, date_from, date_to)
        return [tuple(row) for row in self.reader.execute(f'''SELECT chat_id,message_id,size FROM media {where}
            AND status IN ('new','failed','skipped') AND source_deleted=0 AND source_status!='protected'
            AND NOT EXISTS (SELECT 1 FROM chats WHERE id=media.chat_id AND noforwards=1)''', args)]

    def kinds(self, chat_id):
        where, args = self.scope(chat_id)
        return {kind: (count, size) for kind, count, size in self.reader.execute(
            f'SELECT kind,count(*),coalesce(sum(size),0) FROM media {where} GROUP BY kind', args)}

    def view(self, chat_id, kind, status, search, page, page_size, topic='', date_from='', date_to=''):
        scope, scope_args = self.scope(chat_id)
        summary = dict(self.reader.execute(f'SELECT status, count(*) FROM media {scope} GROUP BY status', scope_args))
        where, args = self.query_filter(chat_id, kind, status, search, topic, date_from, date_to)
        count = self.reader.execute(f'SELECT count(*) FROM media {where}', args).fetchone()[0]
        page = min(page, max(0, (count - 1) // page_size))
        rows = self.reader.execute(f'''SELECT *, (SELECT title FROM topics WHERE topics.chat_id=media.chat_id AND topics.topic_id=media.topic_id) topic_title,
            (SELECT title FROM chats WHERE chats.id=media.chat_id) chat_title,
            (SELECT noforwards FROM chats WHERE chats.id=media.chat_id) protected_chat
            FROM media {where} ORDER BY sent DESC,message_id DESC,chat_id
            LIMIT ? OFFSET ?''', (*args, page_size, page * page_size)).fetchall()
        return summary, count, page, [dict(row) for row in rows]
