"""Telegram provenance and upload storage. No generation or image editing."""
import hashlib
import io
import json
from pathlib import Path
import re
import os
import threading
from PIL import Image
from bot_paths import DATA_DIR

OUTPUT = Path(os.environ.get("TELEGRAM_BRIDGE_GALLERY_ROOT", DATA_DIR / "gallery"))
MANIFEST = Path(os.environ.get("TELEGRAM_BRIDGE_GALLERY_MANIFEST", DATA_DIR / "telegram-gallery.json"))
_publish_lock=threading.Lock()


def safe_name(name):
    clean=re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_',name).strip(' .')[:48]
    return 'user_'+(clean or 'Telegram')


def owner(profile,chat):
    name=profile.get('display_name') or profile.get('username') or 'Telegram user'
    return {'ownerName':name,'ownerUsername':profile.get('username') or '',
            'ownerKey':hashlib.sha256(str(chat).encode()).hexdigest()[:16]}


def prefix(profile,chat,job):
    slug=safe_name(profile.get('display_name') or profile.get('username') or 'Telegram')
    return f'Images/Telegram/{slug}_{owner(profile,chat)["ownerKey"]}/{slug}_job-{job}'


def media_key(item):
    name=item['filename'];folder=item.get('subfolder','').replace('\\','/').strip('/')
    if name!=Path(name).name or '/' in name or '\\' in name:raise ValueError('Invalid gallery filename')
    key=(folder+'/'+name).lstrip('/')
    if not key.startswith('Images/') or any(p in ('.','..') for p in key.split('/')):raise ValueError('Invalid gallery path')
    return key


def archive(db):
    """Durable media provenance, independent of conversational text and jobs."""
    profiles={r['chat']:dict(r) for r in db.execute('SELECT chat,display_name,username FROM users')}
    rows=db.execute('SELECT id,chat,mode,source_job,gallery_key FROM jobs ORDER BY id').fetchall()
    chat_jobs=set()
    for row in rows:
        if row['mode']=='chat' or row['source_job'] in chat_jobs:chat_jobs.add(row['id'])
        if not row['gallery_key']:continue
        entry={'category':'bot-chat' if row['id'] in chat_jobs else 'bot','job':row['id'],**owner(profiles.get(row['chat'],{}),row['chat'])}
        db.execute('INSERT INTO gallery_assets(gallery_key,metadata) VALUES(?,?) ON CONFLICT(gallery_key) DO UPDATE SET metadata=excluded.metadata',(row['gallery_key'],json.dumps(entry,ensure_ascii=False)))


def publish(store):
    with _publish_lock:
        with store.connect() as db:
            archive(db)
            profiles={r['chat']:dict(r) for r in db.execute('SELECT chat,display_name,username FROM users')}
            items={r['gallery_key']:json.loads(r['metadata']) for r in db.execute('SELECT * FROM gallery_assets')}
            for r in db.execute("SELECT id,chat,path FROM uploads WHERE state='done' AND path IS NOT NULL"):
                items[r['path']]={'category':'upload','upload':r['id'],**owner(profiles.get(r['chat'],{}),r['chat'])}
        MANIFEST.parent.mkdir(parents=True,exist_ok=True)
        temporary=MANIFEST.with_suffix('.tmp')
        temporary.write_text(json.dumps({'items':items},ensure_ascii=False),encoding='utf-8')
        temporary.replace(MANIFEST)


def save_upload(upload,profile,data):
    if len(data)>20_000_000:raise ValueError('Image is larger than 20 MB')
    with Image.open(io.BytesIO(data)) as picture:
        if picture.format not in ('JPEG','PNG') or picture.width*picture.height>40_000_000:
            raise ValueError('Unsupported image')
        extension='.png' if picture.format=='PNG' else '.jpg'
        picture.verify()
    slug=safe_name(profile.get('display_name') or profile.get('username') or 'Telegram')
    folder=f'Images/Telegram-Uploads/{slug}_{owner(profile,upload["chat"])["ownerKey"]}'
    relative=f'{folder}/{slug}_upload-{upload["id"]}{extension}'
    path=OUTPUT/relative;path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp');temporary.write_bytes(data);temporary.replace(path)
    return relative
