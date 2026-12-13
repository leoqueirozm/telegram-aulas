import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon import errors, types

from catalog import file_path
from engine import CHUNK, Engine


def message(mid, name, mime, size):
    now = datetime.now(timezone.utc)
    document = types.Document(mid * 10, 0, b'', now, mime, size, 1, [])
    return SimpleNamespace(id=mid, document=document, date=now, video=None,
                           file=SimpleNamespace(name=name, ext=Path(name).suffix))


class FakeTelegram:
    def __init__(self, messages, payloads):
        self.messages = {item.id: item for item in messages}
        self.payloads = payloads
        self.offsets = []
        self.block = False
        self.flood = False
        self.waiting = asyncio.Event()

    async def iter_messages(self, peer, min_id, **kwargs):
        for mid in sorted(self.messages):
            if mid > min_id:
                yield self.messages[mid]

    async def get_messages(self, peer, ids):
        return self.messages.get(ids)

    def iter_download(self, document, offset, **kwargs):
        client = self

        async def chunks():
            client.offsets.append(offset)
            if client.flood:
                client.flood = False
                raise errors.FloodWaitError(None, capture=10)
            data = client.payloads[document.id]
            for index in range(offset, len(data), CHUNK):
                if client.block and index >= CHUNK:
                    client.waiting.set()
                    await asyncio.Event().wait()
                yield data[index:index + CHUNK]

        return Stream(chunks())

    async def disconnect(self):
        pass


class Stream:
    def __init__(self, generator):
        self.generator = generator

    async def __anext__(self):
        return await anext(self.generator)

    async def close(self):
        await self.generator.aclose()


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.chat_id = -123
        self.video = b'a' * CHUNK + b'b' * CHUNK + b'fim'
        self.pdf = b'%PDF-1.4'
        self.client = FakeTelegram([message(1, 'Aula.mp4', 'video/mp4', len(self.video)),
                                    message(2, 'Exercícios.PDF', 'application/octet-stream', len(self.pdf))],
                                   {10: self.video, 20: self.pdf})
        self.start_engine()

    def start_engine(self):
        self.engine = Engine(self.root, self.root / 'out', lambda *_: None)
        self.engine.client = self.client
        self.engine.catalog.remember_chat(self.chat_id, 'Turma')
        self.engine.chats = {self.chat_id: ('Turma', 'peer')}
        self.engine.select(self.chat_id)

    async def asyncTearDown(self):
        await self.engine.close()
        self.temp.cleanup()

    def items(self):
        return self.engine.catalog.view(self.chat_id, '', '', '', 0, 20)[3]

    async def wait_until(self, condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.03)

    async def test_download_all_during_initial_scan_and_resume_after_restart(self):
        self.client.block = True
        self.engine.command(self.chat_id, 'all')
        await asyncio.wait_for(self.client.waiting.wait(), 5)
        await self.wait_until(lambda: any(row['status'] == 'done' for row in self.items()))
        self.engine.command(self.chat_id, 'pause', True)
        await self.wait_until(lambda: any(row['status'] == 'queued' for row in self.items()))
        video_row = next(row for row in self.items() if row['kind'] == 'video')
        target = file_path(self.engine.download_dir, video_row)
        self.assertEqual(target.with_name(target.name + '.part').stat().st_size, CHUNK)
        self.assertEqual(self.engine.catalog.chat(self.chat_id)['cursor'], 2)
        await self.engine.close()

        self.client.block = False
        self.start_engine()
        self.assertTrue(self.engine.catalog.chat(self.chat_id)['paused'])
        self.engine.command(self.chat_id, 'pause', False)
        await self.wait_until(lambda: all(row['status'] == 'done' for row in self.items()))
        self.assertEqual(target.read_bytes(), self.video)
        self.assertEqual(self.client.offsets.count(CHUNK), 1)
        pdf = next(row for row in self.items() if row['kind'] == 'pdf')
        self.assertEqual(file_path(self.engine.download_dir, pdf).read_bytes(), self.pdf)
        self.assertEqual(len(self.items()), 2)

    async def test_automatic_post_after_history_and_flood_wait(self):
        self.engine.command(self.chat_id, 'automatic', True)
        await self.wait_until(lambda: len(self.items()) == 2 and all(row['status'] == 'done' for row in self.items()))
        self.client.messages[3] = message(3, 'Material.zip', 'application/zip', 3)
        self.client.payloads[30] = b'zip'
        self.client.flood = True
        self.engine.command(self.chat_id, 'scan')
        await self.wait_until(lambda: len(self.items()) == 3 and self.items()[0]['retry_at'] > 0)
        queued = self.items()[0]
        self.assertEqual((queued['kind'], queued['status'], queued['attempts']), ('archive', 'queued', 0))
        self.assertAlmostEqual(self.engine.cooldown, queued['retry_at'])
        self.engine.cooldown = 0
        self.engine.catalog.update(queued, 'queued', 0)
        await self.wait_until(lambda: self.items()[0]['status'] == 'done')
        self.assertEqual(file_path(self.engine.download_dir, queued).read_bytes(), b'zip')
