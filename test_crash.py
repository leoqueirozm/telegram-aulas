import argparse
import asyncio
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

from engine import CHUNK, Engine
from test_engine import FakeTelegram, message


PAYLOAD = b'a' * CHUNK + b'b' * CHUNK + b'fim'
STAGES = ('cursor', 'active', 'block', 'digest', 'promote')
CHAT = -123


def engine_for(root):
    media = message(1, 'Aula.mp4', 'video/mp4', len(PAYLOAD))
    engine = Engine(root, root / 'out', lambda *_: None)
    engine.client = FakeTelegram([media], {10: PAYLOAD})
    engine.catalog.remember_chat(CHAT, 'Curso')
    engine.chats[CHAT] = ('Curso', 'peer')
    engine.select(CHAT)
    engine.margin = 0
    engine.command(CHAT, 'all')
    return engine


async def abrupt_worker(root, stage):
    engine = engine_for(root)
    if stage == 'cursor':
        original = engine.catalog.ingest

        def stop_after_cursor(chat, cursor, items, complete=False):
            original(chat, cursor, items, complete)
            if complete:
                os._exit(72)

        engine.catalog.ingest = stop_after_cursor
    elif stage == 'active':
        engine.reserve_space = lambda *_: os._exit(72)
    elif stage == 'block':
        engine.record_bytes = lambda *_: os._exit(72)
    elif stage == 'digest':
        original = engine.catalog.stage_digest

        def stop_after_digest(item, digest):
            original(item, digest)
            os._exit(72)

        engine.catalog.stage_digest = stop_after_digest
    else:
        engine.catalog.complete = lambda *_, **__: os._exit(72)
    await asyncio.sleep(12)
    await engine.close()
    raise RuntimeError(f'Ponto de interrupção não atingido: {stage}')


async def crash_recovery(stage):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        command = await asyncio.create_subprocess_exec(sys.executable, __file__, '--worker', str(root), stage,
                                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(command.communicate(), 30)
        if command.returncode != 72:
            raise AssertionError(f'Falha no processo de teste ({stage}): {err.decode(errors="replace")}')
        engine = engine_for(root)
        try:
            before = engine.catalog.item(CHAT, 1)
            assert before['status'] == 'queued', (stage, before['status'])
            assert engine.catalog.chat(CHAT)['cursor'] == 1
            async with asyncio.timeout(8):
                while (item := engine.catalog.item(CHAT, 1))['status'] != 'done':
                    await asyncio.sleep(.02)
            target = Path(item['local_path'])
            assert target.read_bytes() == PAYLOAD
            assert item['sha256'] == hashlib.sha256(PAYLOAD).hexdigest()
            assert not list((root / 'out').rglob('*.part'))
            assert engine.catalog.db.execute("SELECT count(*) FROM media WHERE status='active'").fetchone()[0] == 0
        finally:
            await engine.close()


async def exercise(count):
    slots = asyncio.Semaphore(6)

    async def run(index):
        async with slots:
            await crash_recovery(STAGES[index % len(STAGES)])

    await asyncio.gather(*(run(index) for index in range(count)))


class AbruptShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_crash_points(self):
        await exercise(len(STAGES))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker', nargs=2)
    parser.add_argument('--runs', default=5, type=int)
    args = parser.parse_args()
    if args.worker:
        asyncio.run(abrupt_worker(Path(args.worker[0]), args.worker[1]))
    else:
        asyncio.run(exercise(args.runs))
        print(f'{args.runs} interrupções abruptas recuperadas com sucesso.')
