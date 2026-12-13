import errno
import random

from telethon import errors


class DownloadError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def error_code(exc: Exception) -> str:
    if isinstance(exc, DownloadError):
        return exc.code
    name = type(exc).__name__
    if isinstance(exc, errors.FloodWaitError):
        return 'FLOOD_WAIT'
    if name == 'FileReferenceExpiredError':
        return 'FILE_REF'
    if name in {'ChannelPrivateError', 'ChatAdminRequiredError', 'UserBannedInChannelError', 'ChannelInvalidError'}:
        return 'NO_PERMISSION'
    if name in {'AuthKeyUnregisteredError', 'AuthKeyDuplicatedError', 'SessionRevokedError', 'UserDeactivatedError', 'UserDeactivatedBanError'}:
        return 'SESSION_INVALID'
    if name in {'ChatForwardsRestrictedError', 'ChatRestrictedError'}:
        return 'PROTECTED'
    if isinstance(exc, (TimeoutError, ConnectionError, errors.ServerError)):
        return 'TRANSIENT_NET'
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC or getattr(exc, 'winerror', 0) in {39, 112}:
            return 'DISK_FULL'
        if exc.errno in {errno.ECONNRESET, errno.ECONNABORTED, errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT}:
            return 'TRANSIENT_NET'
        return 'FS_ERROR'
    return 'UNEXPECTED'


MESSAGES = {
    'PROTECTED': 'Conteúdo protegido pelo Telegram.',
    'NO_PERMISSION': 'Sem permissão. Confira o acesso ao grupo e retome a fila.',
    'SESSION_INVALID': 'Sessão expirada. Faça login novamente.',
    'DISK_FULL': 'Espaço insuficiente. Libere espaço e retome a fila.',
    'STALL': 'O Telegram não enviou dados durante a tentativa.',
    'FS_ERROR': 'Falha ao gravar o arquivo. Confira a pasta e as permissões.',
    'SIZE_MISMATCH': 'O tamanho recebido difere do informado pelo Telegram.',
    'SOURCE_DELETED': 'A mensagem de origem foi apagada ou perdeu o documento.',
    'FILE_REF': 'O Telegram expirou a referência do arquivo.',
    'TRANSIENT_NET': 'A conexão com o Telegram foi interrompida.',
    'HASH_MISMATCH': 'O conteúdo local difere do SHA-256 registrado.',
}


def retry_delay(attempt: int, code: str) -> float:
    delays = (2, 5, 10) if code == 'FS_ERROR' else (5, 15, 45, 120, 300, 600)
    return delays[min(attempt, len(delays)) - 1] * random.uniform(0.8, 1.2)
