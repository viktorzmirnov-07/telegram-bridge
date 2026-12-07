"""Backfill existing Telegram results/uploads without sending messages or generating images."""
import base64
import hashlib
import json
from pathlib import Path
import bot
import bot_gallery


def digest(path):
    value=hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda:source.read(1024*1024),b''):value.update(chunk)
    return value.hexdigest()


def main():
    store=bot.Store(bot.ROOT/'queue.sqlite')
    config=json.loads((bot.ROOT/'config.json').read_text(encoding='utf-8'))
    telegram=bot.Telegram(bot.protect(base64.b64decode(config['token_dpapi']),decrypt=True).decode())
    bridge=bot.Bridge()
    with store.connect() as db:
        users=db.execute('SELECT chat FROM users').fetchall()
        jobs=db.execute("SELECT * FROM jobs WHERE output_path IS NOT NULL AND gallery_key IS NULL").fetchall()
        references=db.execute('SELECT chat,reference FROM jobs WHERE reference IS NOT NULL UNION SELECT chat,reference FROM sessions WHERE reference IS NOT NULL').fetchall()
    profiles=0
    for user in users:
        try:
            profile=telegram.call('getChat',{'chat_id':user['chat']})
            with store.connect() as db:store.save_profile(db,user['chat'],profile)
            profiles+=1
        except bot.ApiError:pass
    unmatched=[];linked=0
    for job in jobs:
        copy=(bot.ROOT/job['output_path']).resolve()
        if bot.ROOT.resolve() not in copy.parents or not copy.exists():continue
        sha=digest(copy);found=None
        if job['prompt_id']:
            try:
                history=bridge.local(bot.COMFY,'/history/'+job['prompt_id']).get(job['prompt_id'],{})
                for output in history.get('outputs',{}).values():
                    for item in output.get('images',[]):
                        if item.get('type')!='output':continue
                        key=bot_gallery.media_key(item);path=bot_gallery.OUTPUT/key
                        if path.exists() and digest(path)==sha:found=key;break
            except (bot.ApiError,ValueError):pass
        if found:
            store.update(job,gallery_key=found);linked+=1
        else:unmatched.append((job,sha,copy.stat().st_size))
    if unmatched:
        by_size={};by_hash={}
        for job,sha,size in unmatched:by_size.setdefault(size,set()).add(sha)
        for path in (bot_gallery.OUTPUT/'Images').rglob('*'):
            if not path.is_file() or path.suffix.lower() not in ('.png','.jpg','.jpeg','.webp'):continue
            if path.stat().st_size not in by_size:continue
            sha=digest(path)
            if sha in by_size[path.stat().st_size]:by_hash.setdefault(sha,path.relative_to(bot_gallery.OUTPUT).as_posix())
        for job,sha,size in unmatched:
            if sha in by_hash:store.update(job,gallery_key=by_hash[sha]);linked+=1
    legacy=0
    with store.connect() as db:
        for row in references:
            try:reference=json.loads(row['reference'])
            except (ValueError,TypeError):continue
            if not reference or reference.get('kind')!='telegram' or not reference.get('file_id'):continue
            legacy+=db.execute("INSERT OR IGNORE INTO uploads(chat,message,file_id,source_key,notified) VALUES(?,?,?,?,1)",(row['chat'],0,reference['file_id'],'legacy:'+reference['file_id'])).rowcount
    bot_gallery.publish(store)
    print('Backfill complete:',{'profiles_resolved':profiles,'results_linked':linked,'results_unmatched':len(jobs)-linked,'legacy_uploads_queued':legacy},flush=True)


if __name__=='__main__':main()
