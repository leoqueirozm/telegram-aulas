import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from core.downloader import hash_file
from core.sync import document_info
from engine import Engine


@unittest.skipUnless(os.environ.get('TELEGRAM_INTEGRATION') == '1', 'Integração Telegram exige configuração explícita')
class LiveTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_pdf_and_video(self):
        chat_id = int(os.environ['TELEGRAM_TEST_CHAT_ID'])
        message_ids = [int(os.environ[key]) for key in ('TELEGRAM_TEST_PDF_ID', 'TELEGRAM_TEST_VIDEO_ID')]
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            engine = Engine(directory, directory / 'out', lambda *_: None, chat_ids=frozenset({chat_id}), run_downloads=False)
            try:
                await engine.connect(int(os.environ['API_ID']), os.environ['API_HASH'], os.environ['TELEGRAM_SESSION'])
                self.assertTrue(engine.authorized)
                await engine.load_chats()
                peer = engine.chats[chat_id][1]
                messages = await engine.client.get_messages(peer, ids=message_ids)
                items = [document_info(chat_id, item) for item in messages]
                self.assertEqual([item['kind'] for item in items], ['pdf', 'video'])
                engine.select(chat_id)
                engine.next_scan[chat_id] = float('inf')
                engine.ingest(chat_id, None, items)
                engine.command(chat_id, 'selected', message_ids)
                engine.run_downloads = True
                async with asyncio.timeout(120):
                    while engine.jobs or any(engine.catalog.item(chat_id, mid)['status'] in {'queued', 'active', 'retry_wait'} for mid in message_ids):
                        await asyncio.sleep(.5)
                for mid in message_ids:
                    item = engine.catalog.item(chat_id, mid)
                    self.assertEqual(item['status'], 'done', item['error_code'])
                    self.assertEqual(hash_file(Path(item['local_path'])), item['sha256'])
            finally:
                await engine.close()
