import argparse
import asyncio
import getpass
import os
import sys
import time
from pathlib import Path

from catalog import DATA_DIR, DOWNLOAD_DIR
from core import VERSION
from core.instance import single_instance
from engine import Engine, describe


def arguments():
    parser = argparse.ArgumentParser(description='Telegram Aulas 2 • gerenciador de downloads MTProto')
    parser.add_argument('--version', action='version', version=f'Telegram Aulas {VERSION}')
    parser.add_argument('--data-dir', type=Path, default=DATA_DIR)
    parser.add_argument('--downloads', type=Path, default=DOWNLOAD_DIR)
    parser.add_argument('--chat', type=int, action='append', help='ID autorizado de grupo, canal ou conversa. Repita para vários.')
    parser.add_argument('--once', action='store_true', help='Sincroniza, processa a fila e encerra.')
    parser.add_argument('--list-chats', action='store_true', help='Lista IDs de grupos/canais e encerra sem baixar.')
    parser.add_argument('--export', type=Path, help='Exporta o catálogo local em CSV ou JSON e encerra.')
    parser.add_argument('--diagnostic', type=Path, help='Gera diagnóstico ZIP e encerra.')
    parser.add_argument('--resume', action='store_true', help='Retoma a fila global e os grupos informados.')
    parser.add_argument('--verify', action='store_true', help='Verifica o SHA-256 dos arquivos já concluídos.')
    parser.add_argument('--workers', type=int)
    parser.add_argument('--bandwidth', type=int, help='Limite global em bytes/s. 0 desliga.')
    parser.add_argument('--disk-margin', type=int, help='Reserva de espaço em disco, em bytes.')
    return parser.parse_args()


def emit(event, data):
    if event in {'notice', 'error', 'auth_error'}:
        print(data, file=sys.stderr if event != 'notice' else sys.stdout, flush=True)


async def authenticate(engine):
    api_id = os.environ.get('API_ID') or engine.credentials.get('api_id')
    api_hash = os.environ.get('API_HASH') or engine.credentials.get('api_hash')
    session = os.environ.get('TELEGRAM_SESSION') or engine.credentials.get('session')
    if os.name != 'nt' and not (api_id and api_hash and session):
        raise ValueError('Em Linux, defina API_ID, API_HASH e TELEGRAM_SESSION no gerenciador de segredos do serviço.')
    if not api_id and sys.stdin.isatty():
        api_id = input('API ID: ').strip()
    if not api_hash and sys.stdin.isatty():
        api_hash = getpass.getpass('API Hash: ').strip()
    if not api_id or not api_hash:
        raise ValueError('Configure API_ID e API_HASH ou faça o primeiro login no Terminal interativo do Windows.')
    if session:
        await engine.connect(int(api_id), api_hash, session)
        if engine.authorized:
            await engine.load_chats()
            return
    if not sys.stdin.isatty() or os.name != 'nt':
        raise ValueError('A sessão expirou. Autorize novamente a conta antes de executar em segundo plano.')
    phone = input('Telefone com DDI e DDD: ').strip()
    await engine.send_code(api_id, api_hash, phone)
    if not engine.authorized:
        await engine.verify(getpass.getpass('Código do Telegram: ').strip())
    if not engine.authorized:
        await engine.verify(password=getpass.getpass('Senha de duas etapas: '))


def queue_counts(engine, ids):
    result = engine.catalog.db.execute(f'''SELECT status,count(*),coalesce(sum(max(size-bytes,0)),0)
        FROM media WHERE chat_id IN ({','.join('?' for _ in ids)}) GROUP BY status''', ids)
    return {status: (count, remaining) for status, count, remaining in result}


async def run(args):
    configured_chats = args.chat or [int(value) for value in os.environ.get('ALLOWED_CHAT_IDS', '').split(',') if value.strip()]
    chats = sorted(set(configured_chats))
    action_is_local = args.export or args.diagnostic
    if not action_is_local and not args.list_chats and not chats:
        raise ValueError('Downloads bloqueados. Informe --chat ID ou ALLOWED_CHAT_IDS.')
    engine = Engine(args.data_dir, args.downloads, emit, chat_ids=None if args.list_chats else frozenset(chats), run_downloads=False)
    try:
        if action_is_local:
            engine.export(action_is_local, diagnostic=bool(args.diagnostic))
            return 0
        await authenticate(engine)
        if args.list_chats:
            for chat_id, (title, _) in sorted(engine.chats.items()):
                print(f'{chat_id}\t{title}')
            return 0
        if missing := set(chats) - engine.chats.keys():
            raise ValueError(f'Conta sem acesso aos IDs: {", ".join(map(str, sorted(missing)))}.')
        settings = {key: value for key, value in [('concurrency', args.workers), ('bandwidth', args.bandwidth),
                                                   ('disk_margin', args.disk_margin)] if value is not None}
        if settings:
            engine.configure(settings)
        if args.downloads != DOWNLOAD_DIR:
            engine.configure({'destination': str(args.downloads)})
        started = time.time()
        for cid in chats:
            engine.catalog.watch(cid)
            if args.resume:
                engine.command(cid, 'pause', False)
            if args.verify:
                await engine.verify_local(cid, verify=True)
            engine.command(cid, 'all' if args.once else 'automatic', True)
        if args.resume:
            engine.command(None, 'global_pause', False)
        engine.run_downloads = True
        last = None
        while True:
            engine.prune_samples()
            counts = queue_counts(engine, chats)
            counts_only = {state: count for state, (count, _) in counts.items()}
            speed = round(sum(amount / 10 for _, _, amount in engine.transfers) / 1024)
            snapshot = counts_only, speed, engine.global_pause, max(0, int(engine.cooldown - time.time()))
            if snapshot != last:
                print(f'Estados {counts_only} | {speed} KiB/s | pausa {snapshot[2] or "—"} | FloodWait {snapshot[3]} s', flush=True)
                last = snapshot
            if args.once:
                if engine.global_pause:
                    return 2
                if any(engine.catalog.chat(cid)['paused'] for cid in chats):
                    print('Há grupos pausados. Use --resume para retomá-los.', file=sys.stderr)
                    return 2
                scanned = all(engine.catalog.chat(cid)['last_sync'] >= started for cid in chats)
                pending = any(counts_only.get(state, 0) for state in ('queued', 'retry_wait', 'active'))
                if scanned and not pending and not engine.scans:
                    return 3 if any(counts_only.get(state, 0) for state in ('failed', 'blocked')) else 0
            await asyncio.sleep(1)
    finally:
        await engine.close()


def main():
    args = arguments()
    try:
        with single_instance(args.data_dir):
            return asyncio.run(run(args))
    except KeyboardInterrupt:
        print('Encerrado. Estado da fila preservado.', file=sys.stderr)
        return 130
    except Exception as exc:
        print(describe(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
