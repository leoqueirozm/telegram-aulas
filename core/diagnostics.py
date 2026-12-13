import json
import logging
import sqlite3
import zipfile
from logging.handlers import RotatingFileHandler

from core import VERSION


def setup(root):
    root.mkdir(parents=True, exist_ok=True)
    logger = logging.Logger('telegram_aulas', logging.INFO)
    logs = RotatingFileHandler(root / 'downloader.log', maxBytes=5 * 1024 * 1024, backupCount=4, encoding='utf-8')
    logs.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(logs)
    return logger


def export_index(catalog, destination, chat_id=None):
    import csv

    query = '''SELECT media.chat_id,chats.title AS grupo,media.message_id,media.document_id,topics.title AS topico,
        media.topic_id,media.grouped_id,media.name,media.mime,media.kind,media.sent,media.edit_date,
        media.caption,media.size,media.status,media.error_code,media.source_deleted,media.local_path,media.sha256
        FROM media JOIN chats ON chats.id=media.chat_id LEFT JOIN topics USING(chat_id,topic_id)'''
    if chat_id is not None:
        query += ' WHERE media.chat_id=?'
    rows = catalog.db.execute(query + ' ORDER BY media.chat_id,media.message_id', () if chat_id is None else (chat_id,))
    fields = [column[0] for column in rows.description]
    temporary = destination.with_name(destination.name + '.tmp')
    try:
        if destination.suffix.lower() == '.json':
            with temporary.open('w', encoding='utf-8') as handle:
                handle.write('[\n')
                for index, row in enumerate(rows):
                    if index:
                        handle.write(',\n')
                    json.dump(dict(row), handle, ensure_ascii=False)
                handle.write('\n]\n')
        else:
            with temporary.open('w', encoding='utf-8-sig', newline='') as handle:
                writer = csv.writer(handle, delimiter=';')
                writer.writerow(fields)
                for row in rows:
                    # Prevent exported captions or filenames from becoming Excel formulas.
                    writer.writerow(["'" + value if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')) else value for value in row])
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def export_diagnostic(catalog, directory, destination):
    counts = dict(catalog.db.execute('SELECT status,count(*) FROM media GROUP BY status'))
    version = catalog.db.execute('PRAGMA user_version').fetchone()[0]
    temporary = destination.with_name(destination.name + '.tmp')
    try:
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('diagnostico.json', json.dumps({'app': VERSION, 'schema': version, 'sqlite': sqlite3.sqlite_version, 'estados': counts}))
            for path in directory.glob('downloader.log*'):
                archive.write(path, path.name)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
