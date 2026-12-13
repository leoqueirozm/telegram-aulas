import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from catalog import Catalog
from core.paths import file_path, units
from core.secrets import Vault
from core.scheduler import Bandwidth, round_robin
from core.sync import document_info
from engine import CHUNK, Engine
from test_engine import FakeTelegram, message


def record(chat_id=-123, message_id=1, document_id=10, name='Aula.mp4'):
    return dict(chat_id=chat_id, message_id=message_id, document_id=document_id, name=name,
                kind='video', size=3, sent='2026-01-01T00:00:00+00:00')


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def open(self, path):
        catalog = Catalog(path)
        self.addCleanup(catalog.close)
        return catalog

    def test_legacy_backup_never_writes_the_api_hash(self):
        path = self.root / 'catalogo.sqlite3'
        with sqlite3.connect(path) as old:
            old.executescript('''
                CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE chats(id INTEGER PRIMARY KEY,title TEXT NOT NULL,cursor INTEGER DEFAULT 0,
                    automatic INTEGER DEFAULT 0,paused INTEGER DEFAULT 0,bulk INTEGER DEFAULT 0);
                CREATE TABLE media(chat_id INTEGER,message_id INTEGER,document_id INTEGER,name TEXT,kind TEXT,size INTEGER,
                    sent TEXT,status TEXT,bytes INTEGER DEFAULT 0,attempts INTEGER DEFAULT 0,retry_at REAL DEFAULT 0,
                    error TEXT DEFAULT '',PRIMARY KEY(chat_id,message_id));
                INSERT INTO chats VALUES(-123,'Curso',51,1,0,0);
                INSERT INTO media(chat_id,message_id,document_id,name,kind,size,sent,status,bytes)
                    VALUES(-123,51,510,'Aula.pdf','pdf',600000,'2026-01-01T00:00:00+00:00','active',524288);
            ''')
            marker = 'test-only-api-hash-should-not-be-in-backup'
            old.execute('INSERT INTO settings VALUES (?,?)', ('api_hash', marker))
        old.close()
        catalog = self.open(path)
        self.assertEqual(catalog.db.execute('PRAGMA user_version').fetchone()[0], 2)
        self.assertEqual(catalog.chat(-123)['cursor'], 51)
        self.assertEqual((catalog.item(-123, 51)['status'], catalog.item(-123, 51)['bytes']), ('queued', CHUNK))
        backup = path.with_name('catalogo.sqlite3.bak-v1')
        self.assertTrue(backup.is_file())
        self.assertNotIn(marker.encode(), backup.read_bytes())
        if os.name == 'nt':
            vault = Vault(self.root)
            vault.migrate(catalog, self.root / 'telegram.session')
            self.assertEqual(vault.load()['api_hash'], marker)
            self.assertFalse(catalog.setting('api_hash'))
            self.assertNotIn(marker.encode(), vault.path.read_bytes())
            self.assertNotIn(marker.encode(), path.read_bytes())

    def test_cursor_and_event_order_with_content_changes_and_deletion(self):
        catalog = self.open(self.root / 'cursor.sqlite3')
        catalog.remember_chat(-123, 'Curso')
        caption = '=HYPERLINK("https://example.org")'
        first = dict(record(), caption=caption)
        catalog.ingest(-123, 1, [first])
        newest = dict(record(message_id=25, document_id=50), edit_date='2026-01-01T00:02:00+00:00')
        catalog.ingest(-123, None, [newest])
        self.assertEqual(catalog.chat(-123)['cursor'], 1)
        catalog.ingest(-123, 25, [dict(newest, document_id=49, edit_date=None)])
        self.assertEqual(catalog.item(-123, 25)['document_id'], 50)
        catalog.enqueue(-123, 'new', [25])
        self.assertEqual([entry['message_id'] for entry in catalog.view(-123, '', 'working', '', 0, 10)[3]], [25])
        catalog.deleted(-123, [25])
        catalog.ingest(-123, 25, [newest])
        self.assertEqual(catalog.item(-123, 25)['error_code'], 'SOURCE_DELETED')
        self.assertEqual(catalog.view(-123, '', '', 'hyperlink', 0, 10)[1], 1)

    def test_windows_paths_normalize_and_keep_identity(self):
        for name in ('CON.txt', 'LPT1.pdf', 'NUL.mp4', 'A<>B?.pdf', 'Cafe\u0301.mp4', '😀' * 120 + '.mkv'):
            with self.subTest(name=name):
                path = file_path(self.root, record(name=name), '{topico}/{nome}')
                self.assertTrue(path.name.startswith('1_10_'))
                self.assertNotIn('<', path.name)
                self.assertNotIn('?', path.name)
                self.assertNotIn('\u0301', path.name)
                self.assertLess(units(path.name), 255)
        self.assertIn('_CON', file_path(self.root, record(name='CON.txt')).name)
        with self.assertRaises(ValueError):
            file_path(self.root, record(), '../{nome}')

    def test_classification_and_metadata(self):
        video = message(1, 'Aula.WEBM', 'application/octet-stream', 3)
        video.grouped_id, video.message = 778, 'Aula 1'
        video.reply_to = SimpleNamespace(forum_topic=True, reply_to_top_id=99)
        result = document_info(-123, video, True)
        self.assertEqual((result['kind'], result['topic_id'], result['grouped_id'], result['caption']), ('video', 99, 778, 'Aula 1'))
        self.assertEqual(document_info(-123, message(2, 'x', 'application/pdf', 10))['kind'], 'pdf')

    def test_catalog_paginates_fifty_thousand_rows(self):
        catalog = self.open(self.root / 'many.sqlite3')
        catalog.remember_chat(-123, 'Curso')
        catalog.watch(-123)
        with catalog.db:
            catalog.db.executemany('''INSERT INTO media(chat_id,message_id,document_id,name,kind,size,sent)
                VALUES(-123,?,?,?,'video',20,'2026-01-01T00:00:00+00:00')''',
                ((index, index, f'Aula {index}') for index in range(1, 50_001)))
        started = time.monotonic()
        summary, count, page, rows = catalog.view(0, '', '', 'Aula', 7, 150)
        self.assertEqual((count, summary['new'], page, len(rows)), (50_000, 50_000, 7, 150))
        self.assertLess(time.monotonic() - started, 2)

    def test_scheduler_rotates_three_chats(self):
        chats = [{'id': 1}, {'id': 2}, {'id': 3}]
        order, previous = [], None
        for _ in range(6):
            previous = round_robin(chats, previous)[0]
            order.append(previous)
        self.assertEqual(order, [1, 2, 3, 1, 2, 3])

    def test_marking_filtered_files_excludes_deleted_and_protected_items(self):
        catalog = self.open(self.root / 'selection.sqlite3')
        catalog.remember_chat(-123, 'Física')
        catalog.watch(-123)
        entries = [record(message_id=i, name=f'Introdução {i}.mp4') for i in range(1, 5)]
        entries[1]['protected'] = True
        catalog.ingest(-123, 4, entries)
        catalog.deleted(-123, [3])
        catalog.update(catalog.item(-123, 4), 'done', 3)
        matches = catalog.matching_downloads(0, 'video', '', 'introducao')
        self.assertEqual(matches, [(-123, 1, 3)])
        self.assertEqual(catalog.kinds(-123)['video'], (4, 12))


class EngineV2Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.payload = b'a' * CHUNK + b'last'
        self.media = message(1, 'Aula.mp4', 'video/mp4', len(self.payload))
        self.client = FakeTelegram([self.media], {10: self.payload})
        self.engine = Engine(self.root, self.root / 'out', lambda *_: None)
        self.addAsyncCleanup(self.engine.close)
        self.engine.client = self.client
        self.engine.margin = 0

    def monitor(self, cid, protected=False):
        self.engine.catalog.remember_chat(cid, str(cid), protected=protected)
        self.engine.chats[cid] = (str(cid), cid)
        self.engine.select(cid)
        self.engine.command(cid, 'all')

    async def wait(self, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.025)

    async def test_resume_with_fraction_then_detect_same_size_corruption(self):
        self.monitor(-123)
        row = document_info(-123, self.media)
        target = file_path(self.engine.download_dir, row)
        target.parent.mkdir(parents=True)
        target.with_name(target.name + '.part').write_bytes(self.payload[:CHUNK] + b'xx')
        await self.wait(lambda: (item := self.engine.catalog.item(-123, 1)) and item['status'] == 'done')
        item = self.engine.catalog.item(-123, 1)
        self.assertEqual(self.client.offsets, [CHUNK])
        self.assertEqual(item['sha256'], hashlib.sha256(self.payload).hexdigest())
        target.write_bytes(b'z' + self.payload[1:])
        await self.engine.verify_local(-123, True)
        self.assertEqual(self.engine.catalog.item(-123, 1)['error_code'], 'HASH_MISMATCH')

    async def test_round_robin_deduplicates_and_blocks_protected_group(self):
        for cid in (-10, -20, -30):
            self.monitor(cid, protected=cid == -30)
        await self.wait(lambda: all((row := self.engine.catalog.item(cid, 1)) and row['status'] in {'done', 'blocked'} for cid in (-10, -20, -30)))
        self.assertEqual(self.client.offsets, [0])
        for cid in (-10, -20):
            row = self.engine.catalog.item(cid, 1)
            self.assertEqual(Path(row['local_path']).read_bytes(), self.payload)
            self.assertEqual(row['sha256'], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(self.engine.catalog.item(-30, 1)['error_code'], 'PROTECTED')

    async def test_edit_replaces_catalog_item_and_preserves_old_file(self):
        self.monitor(-123)
        await self.wait(lambda: (row := self.engine.catalog.item(-123, 1)) and row['status'] == 'done')
        old = Path(self.engine.catalog.item(-123, 1)['local_path'])
        editing = message(1, 'Versão.mp4', 'video/mp4', 4)
        editing.document.id = 1000
        editing.edit_date = datetime.now(timezone.utc)
        self.client.messages[1] = editing
        self.client.payloads[1000] = b'novo'
        await self.engine.telegram_message(SimpleNamespace(chat_id=-123, message=editing))
        await self.wait(lambda: self.engine.catalog.item(-123, 1)['status'] == 'done')
        self.assertTrue(old.exists())
        new = self.engine.catalog.item(-123, 1)
        self.assertEqual(Path(new['local_path']).read_bytes(), b'novo')
        self.engine.mark_deleted(-123, [1])
        self.assertEqual(self.engine.catalog.item(-123, 1)['status'], 'done')
        self.assertEqual(self.engine.catalog.item(-123, 1)['source_deleted'], 1)

    async def test_disk_error_pauses_without_consuming_attempt(self):
        self.monitor(-123)
        with patch('core.downloader.available_disk', return_value=0), patch('engine.available_disk', return_value=0):
            await self.wait(lambda: self.engine.global_pause == 'DISK_FULL')
        item = self.engine.catalog.item(-123, 1)
        self.assertEqual((item['status'], item['attempts'], item['error_code']), ('queued', 0, 'DISK_FULL'))

    async def test_json_export_has_no_formula_mutation(self):
        self.monitor(-123)
        await self.wait(lambda: (row := self.engine.catalog.item(-123, 1)) and row['status'] == 'done')
        output = self.root / 'index.json'
        self.engine.export(output)
        data = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(data[0]['chat_id'], -123)
        self.assertEqual(data[0]['sha256'], hashlib.sha256(self.payload).hexdigest())

    async def test_bandwidth_bucket_with_parallel_workers(self):
        block, speed, requests = 4096, 32768, 18
        limiter = Bandwidth(block)
        started = time.monotonic()
        await asyncio.gather(*(limiter.acquire(block, lambda: speed) for _ in range(requests)))
        actual = (requests - 1) * block / (time.monotonic() - started)
        self.assertGreaterEqual(actual, speed * .90)
        self.assertLessEqual(actual, speed * 1.10)

    async def test_watchdog_requeues_stalled_transfer(self):
        self.engine.stall_timeout = .08
        self.client.block = True
        self.monitor(-123)
        await self.wait(lambda: (item := self.engine.catalog.item(-123, 1)) and item['status'] == 'retry_wait')
        item = self.engine.catalog.item(-123, 1)
        self.assertEqual((item['error_code'], item['attempts'], item['bytes']), ('STALL', 1, CHUNK))

    async def test_reference_refresh_resumes_same_attempt(self):
        from telethon.errors import FileReferenceExpiredError

        original = self.client.iter_download
        seen = False

        def interrupted(document, offset, **kwargs):
            nonlocal seen
            stream = original(document, offset, **kwargs)
            if seen:
                return stream
            seen = True

            async def expired():
                try:
                    yield await anext(stream)
                    raise FileReferenceExpiredError(None)
                finally:
                    await stream.close()

            from test_engine import Stream
            return Stream(expired())

        self.client.iter_download = interrupted
        self.monitor(-123)
        await self.wait(lambda: (item := self.engine.catalog.item(-123, 1)) and item['status'] == 'done')
        self.assertEqual(self.client.offsets, [0, CHUNK])
        self.assertEqual(self.engine.catalog.db.execute('SELECT count(*) FROM attempts').fetchone()[0], 1)
