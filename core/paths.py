import os
import re
import unicodedata
from pathlib import Path


FOLDERS = {'video': 'Vídeos', 'pdf': 'PDFs', 'audio': 'Áudios', 'image': 'Imagens',
           'archive': 'Compactados', 'file': 'Outros arquivos', 'other': 'Outros arquivos'}
RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])$', re.I)
INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
TEMPLATE_FIELDS = {'topico', 'data', 'nome', 'mensagem', 'documento'}


def clean(value: str) -> str:
    value = ''.join('_' if unicodedata.category(char) in {'Cc', 'Cf', 'Cs'} else char for char in unicodedata.normalize('NFC', value))
    value = INVALID.sub('_', value).strip(' .') or 'arquivo'
    return '_' + value if RESERVED.fullmatch(value.partition('.')[0].rstrip()) else value


def trim(value: str, size: int) -> str:
    return value.encode('utf-16-le', errors='replace')[:max(0, size) * 2].decode('utf-16-le', errors='ignore')


def units(value: str) -> int:
    return len(value.encode('utf-16-le', errors='replace')) // 2


def windows_path(path: Path) -> Path:
    name = str(path.absolute())
    if os.name != 'nt' or name.startswith('\\\\?\\') or units(name) < 240:
        return path
    return Path('\\\\?\\UNC\\' + name[2:] if name.startswith('\\\\') else '\\\\?\\' + name)


def validate_template(template: str) -> None:
    fields = set(re.findall(r'\{([^{}]*)\}', template))
    if (not template or len(template) > 180 or not fields <= TEMPLATE_FIELDS
            or re.search(r'[{}]', re.sub(r'\{[^{}]*\}', '', template))
            or any(part in {'', '.', '..'} for part in template.split('/'))
            or len(template.split('/')) > 5):
        raise ValueError('Modelo inválido. Use até cinco componentes e {topico}, {data}, {nome}, {mensagem} ou {documento}.')


def file_path(root: Path, item, template: str = '') -> Path:
    data = dict(item)
    name = clean(data['name'])
    stem, suffix = os.path.splitext(name)
    suffix = trim(suffix, 16).rstrip(' .')
    prefix = f"{data['message_id']}_{data['document_id']}_"
    folder = root / str(data['chat_id']) / FOLDERS[data['kind']]
    if template:
        validate_template(template)
        values = dict(topico=data.get('topic_title') or str(data.get('topic_id') or 'Geral'),
                      data=data['sent'][:10], nome=stem, mensagem=data['message_id'], documento=data['document_id'])
        *subdirs, stem = (clean(part.format_map(values)) for part in template.split('/'))
        for part in subdirs:
            folder /= trim(part, 50).rstrip(' .') or 'arquivo'
    available = 239 - units(str(folder.absolute())) - units(prefix) - units(suffix) - len('.part') - 1
    stem = trim(stem, min(95, max(12, available))).rstrip(' .') or 'arquivo'
    return windows_path(folder / (prefix + stem + suffix))


def legacy_path(root: Path, item) -> Path:
    stem, suffix = os.path.splitext(re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', item['name']).strip(' .'))
    name = f"{item['message_id']}_{item['document_id']}_{stem[:95].rstrip(' .') or 'arquivo'}{suffix[:16].rstrip(' .')}"
    return windows_path(root / str(item['chat_id']) / FOLDERS[item['kind']] / name)
