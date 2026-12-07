"""Narrow Telegram Mini App API. Never proxies Bridge or exposes other users' files."""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qsl,urlsplit
from aiohttp import web
from PIL import Image,ImageOps
import bot_chat
import bot_gallery
import bot_settings

from bot_paths import DATA_DIR, SOURCE_DIR

ROOT = DATA_DIR
PENDING={'queued','thinking','answer','submitting','watching','delivering'}

class Problem(Exception):
    def __init__(self,status,text):self.status,self.text=status,text

def telegram_user(init_data,token,now=None):
    now=now or time.time()
    if not isinstance(init_data,str) or len(init_data)>16384:raise Problem(401,'Open this app from Telegram.')
    pairs=parse_qsl(init_data,keep_blank_values=True)
    data=dict(pairs)
    if len(data)!=len(pairs):raise Problem(401,'Invalid Telegram sign-in.')
    signature=data.pop('hash','')
    check='\n'.join(k+'='+v for k,v in sorted(data.items()))
    secret=hmac.new(b'WebAppData',token.encode(),hashlib.sha256).digest()
    expected=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature,expected):raise Problem(401,'Invalid Telegram sign-in.')
    try:
        age=now-int(data['auth_date']);user=json.loads(data['user'])
        if age < -60 or age>3600 or type(user['id']) is not int or user.get('is_bot'):raise ValueError()
    except (KeyError,ValueError,TypeError):raise Problem(401,'Reopen the Mini App from Telegram to sign in.')
    return user

class Service:
    def __init__(self,store,token,wake=lambda:None):
        self.store,self.token,self.wake=store,token,wake
        self.catalog_lock=threading.RLock()
        self.runtime_lock=threading.Lock()
        self.runtime_cached=None
        self.runtime_checked=0
        with store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS mini_roles(chat INTEGER PRIMARY KEY,admin INTEGER NOT NULL DEFAULT 1)')
            db.execute('CREATE TABLE IF NOT EXISTS mini_sessions(hash TEXT PRIMARY KEY,user INTEGER,chat INTEGER,expires REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS mini_requests(chat INTEGER,key TEXT,fingerprint TEXT,response TEXT,PRIMARY KEY(chat,key))')

    def admin(self,chat,db=None):
        if db is None:
            with self.store.connect() as connection:return self.admin(chat,connection)
        if not self.store.is_admin(chat,db=db):return False
        row=db.execute('SELECT admin FROM mini_roles WHERE chat=?',(chat,)).fetchone()
        return bool(row['admin']) if row else True

    def runtime(self,chat):
        # Authenticated, read-only status. Viewing the app must never launch a service.
        with self.runtime_lock:
            if self.runtime_cached is not None and time.monotonic()-self.runtime_checked<2:return self.runtime_cached
            try:
                value=self.store.chat_controls.fetch('/api/comfy/status')
                state=value.get('state') if isinstance(value,dict) else None
                if state not in ('ready','starting','stopped','failed'):raise ValueError('Invalid runtime status')
            except Exception:state='unavailable'
            messages={'ready':'ComfyUI is ready.','starting':'Starting ComfyUI. Your request stays saved on the server.',
                      'stopped':'ComfyUI will start automatically when a request needs it.',
                      'failed':'ComfyUI startup failed. Saved requests will retry shortly.',
                      'unavailable':'Cannot reach Bridge. Your saved requests are safe.'}
            self.runtime_cached=dict(state=state,message=messages[state],ready=state=='ready')
            self.runtime_checked=time.monotonic()
            return self.runtime_cached

    def role(self,chat,data):
        if set(data)!={'admin'} or type(data['admin']) is not bool:raise Problem(400,'Choose Admin or User mode.')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.store.is_admin(chat,db=db):raise Problem(403,'Only admins can switch roles.')
            db.execute('INSERT INTO mini_roles(chat,admin) VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET admin=excluded.admin',(chat,int(data['admin'])))
        return self.state(chat)

    def can_choose_model(self,chat,db=None):
        if db is None:
            with self.store.connect() as connection:return self.can_choose_model(chat,connection)
        return self.store.is_owner(chat,db=db) or self.admin(chat,db)

    def login(self,raw):
        user=telegram_user(raw,self.token)
        with self.store.connect() as db:
            row=db.execute('SELECT chat FROM users WHERE user=?',(user['id'],)).fetchone()
            if not row:raise Problem(403,'Join this bot using your invitation link first.')
            chat=row['chat'];self.store.save_profile(db,chat,user)
            db.execute('INSERT OR IGNORE INTO sessions(chat) VALUES(?)',(chat,))
            db.execute('DELETE FROM mini_sessions WHERE expires<?',(time.time(),))
            value=secrets.token_urlsafe(32)
            db.execute('INSERT INTO mini_sessions VALUES(?,?,?,?)',(hashlib.sha256(value.encode()).hexdigest(),user['id'],chat,time.time()+43200))
        return value

    def authenticate(self,value):
        if not value or len(value)>100:raise Problem(401,'Open this app from Telegram to sign in.')
        with self.store.connect() as db:
            row=db.execute('SELECT s.chat FROM mini_sessions s JOIN users u ON u.user=s.user AND u.chat=s.chat WHERE s.hash=? AND s.expires>?',(hashlib.sha256(value.encode()).hexdigest(),time.time())).fetchone()
        if not row:raise Problem(401,'Your session expired. Reopen the app in Telegram.')
        return row['chat']

    def image_url(self,job,key):
        if not key:return None
        path=(bot_gallery.OUTPUT/key).resolve()
        if bot_gallery.OUTPUT.resolve() not in path.parents:return None
        try:stat=path.stat()
        except OSError:return None
        return f'/media/{job}?v={stat.st_mtime_ns}-{stat.st_size}'

    def state(self,chat):
        with self.store.connect() as db:
            db.execute('INSERT OR IGNORE INTO sessions(chat) VALUES(?)',(chat,))
            session=db.execute('SELECT * FROM sessions WHERE chat=?',(chat,)).fetchone()
            preferences=self.store.chat_controls.read(db,chat)
            rows=db.execute('SELECT * FROM jobs WHERE chat=? AND thread=? AND history_cleared=0 ORDER BY id DESC LIMIT 80',(chat,session['thread'])).fetchall()
            owner=self.admin(chat,db=db)
            result=dict(thread=session['thread'],owner=owner,canChooseModel=self.can_choose_model(chat,db),canSwitchRole=self.store.is_admin(chat,db=db),name=self.store.profile(chat).get('display_name') or 'Your studio',
                        mode='prompt' if session['mode']=='prompt' else 'discuss' if preferences['discussion'] else 'auto',
                        promptModel=preferences['promptModel'],reasoning=preferences['reasoning'],
                        currentPrompt=self.store.chat_controls.current(db,chat,session) or '',
                        turns=[dict(id=r['id'],message='Generate saved draft' if r['origin']=='miniapp' and r['force_generate'] else r['prompt'],reply=r['reply_text'] or '',prompt=r['generated_prompt'] or '',
                                    stage='stopping' if r['stop_requested'] and r['state'] in PENDING else r['state'],
                                    image=self.image_url(r['id'],r['gallery_key']) if r['output_path'] else None) for r in reversed(rows)])
            if owner:
                result['image']=self.store.generation(db,chat)
                result['loras']=json.loads(self.store.lora_state(db,chat,session['mode'])['choices'])
        return result

    def catalog(self,chat):
        with self.catalog_lock:
            result={'models':self.store.chat_controls.models() if self.can_choose_model(chat) else []}
            if self.admin(chat):
                result['images']=self.store.catalog.read()
                result['loras']=[{k:o[k] for k in ('key','label','strength','installed')} for o in self.store.loras.read()['options'].values() if o['installed']]
            return result

    def settings(self,chat,data):
        if set(data)-{'mode','promptModel','reasoning','image','loras'}:raise Problem(400,'Unknown setting.')
        with self.catalog_lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if set(data)&{'image','loras'} and not self.admin(chat,db):raise Problem(403,'These settings are available only in Admin mode.')
            if set(data)&{'promptModel','reasoning'} and not self.can_choose_model(chat,db):raise Problem(403,'Text model settings are unavailable for this account.')
            session=db.execute('SELECT * FROM sessions WHERE chat=?',(chat,)).fetchone()
            preferences=self.store.chat_controls.read(db,chat)
            if 'mode' in data:
                if data['mode'] not in ('prompt','auto','discuss'):raise Problem(400,'Choose a chat mode.')
                db.execute('UPDATE sessions SET mode=? WHERE chat=?',('prompt' if data['mode']=='prompt' else 'chat',chat))
                if data['mode']!='prompt':preferences['discussion']=data['mode']=='discuss'
            if 'promptModel' in data or 'reasoning' in data:
                model=data.get('promptModel',preferences['promptModel']);reasoning=data.get('reasoning',preferences['reasoning'])
                if type(reasoning) is not bool:raise Problem(400,'Invalid reasoning choice.')
                option=next((o for o in self.store.chat_controls.models() if o['id']==model),None)
                if not option or not option['reasoningAvailable' if reasoning else 'directAvailable']:raise Problem(400,'That model does not support the selected reasoning mode.')
                preferences.update(promptModel=model,reasoning=reasoning)
            self.store.chat_controls.save(db,chat,preferences)
            base=self.store.generation(db,chat)
            if 'image' in data:
                value=data['image']
                if not isinstance(value,dict) or set(value)-{'model','workflow','aspectRatio','quality'}:raise Problem(400,'Invalid image settings.')
                for key in ('model','workflow'):
                    if key in value:base=self.store.catalog.select(base,key,value[key])
                if 'aspectRatio' in value:base=bot_settings.dimensions(base,'ratio',str(value['aspectRatio']))
                if 'quality' in value:base=bot_settings.dimensions(base,'quality',str(value['quality']))
                db.execute('INSERT INTO generation_settings(chat,template) VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET template=excluded.template',(chat,json.dumps(base)))
            if 'loras' in data:
                choices=data['loras']
                if not isinstance(choices,dict) or len(choices)>80:raise Problem(400,'Invalid LoRA choices.')
                self.store.loras.compose(base,choices)
                mode=db.execute('SELECT mode FROM sessions WHERE chat=?',(chat,)).fetchone()[0]
                self.store.save_loras(db,chat,mode,choices)
        return self.state(chat)

    def send(self,chat,data):
        key=data.get('requestKey','');fingerprint=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
        if not isinstance(key,str) or not re.fullmatch(r'[a-zA-Z0-9-]{16,64}',key):raise Problem(400,'Missing request identity.')
        text=data.get('message','');generate=data.get('generateNow',False)
        if not isinstance(text,str) or len(text)>8000 or type(generate) is not bool:raise Problem(400,'Message is too long or invalid.')
        text=text.strip()
        with self.catalog_lock,self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            duplicate=db.execute('SELECT * FROM mini_requests WHERE chat=? AND key=?',(chat,key)).fetchone()
            if duplicate:
                if duplicate['fingerprint']!=fingerprint:raise Problem(409,'This request identity was already used.')
                return json.loads(duplicate['response'])
            session=db.execute('SELECT * FROM sessions WHERE chat=?',(chat,)).fetchone()
            if not session or data.get('thread')!=session['thread']:raise Problem(409,'Chat was cleared elsewhere. Refresh before sending.')
            pending=db.execute("SELECT thread FROM jobs WHERE chat=? AND state IN ('queued','thinking','answer','submitting','watching','delivering')",(chat,)).fetchall()
            if len(pending)>=10:raise Problem(429,'You have ten pending requests. Wait for a result.')
            if generate:
                if text:raise Problem(400,'Send your changes first. Generate uses the saved draft.')
                if any(r['thread']==session['thread'] for r in pending):raise Problem(409,'Wait for the current request or stop it first.')
                text=self.store.chat_controls.current(db,chat,session)
                if not text:raise Problem(400,'Describe a scene first.')
            elif not text:raise Problem(400,'Write a message first.')
            mode='chat' if generate else session['mode']
            generation=self.store.request_generation(db,chat,mode) if self.admin(chat,db) else bot_settings.default()
            options=self.store.chat_controls.read(db,chat)
            update_id=db.execute('SELECT min(coalesce(min(update_id),0),0)-1 FROM jobs').fetchone()[0]
            db.execute("INSERT INTO jobs(update_id,chat,message,prompt,mode,thread,reference,generated_prompt,reply_text,reply_notified,acknowledged,generation,chat_options,origin,force_generate) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (update_id,chat,0,text,mode,session['thread'],session['reference'],text if generate else None,'Using the saved prompt without changes.' if generate else None,int(generate),1,json.dumps(generation),json.dumps(options),'miniapp',int(generate)))
            job=db.execute('SELECT last_insert_rowid()').fetchone()[0]
            if mode=='prompt' and self.admin(chat,db=db):self.store.save_loras(db,chat,'prompt',{})
            response=dict(id=job)
            db.execute('INSERT INTO mini_requests VALUES(?,?,?,?)',(chat,key,fingerprint,json.dumps(response)))
        self.wake();return response

    def action(self,chat,action,data):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            session=db.execute('SELECT * FROM sessions WHERE chat=?',(chat,)).fetchone()
            if not session or data.get('thread')!=session['thread']:raise Problem(409,'Chat changed elsewhere. Refresh and try again.')
            if action=='clear':self.store.chat_controls.new(db,chat)
            elif action=='stop':
                job=db.execute('SELECT id,state FROM jobs WHERE id=? AND chat=? AND thread=?',(data.get('id'),chat,session['thread'])).fetchone()
                if not job:raise Problem(404,'Request not found.')
                if job['state'] in PENDING:db.execute('UPDATE jobs SET stop_requested=1 WHERE id=?',(job['id'],))
            elif action=='retry':
                notice=self.store.chat_controls.retry(db,chat,session)
                if not notice.startswith('Retrying'):raise Problem(409,notice)
        self.wake();return self.state(chat)

    def gallery(self,chat):
        identity=bot_gallery.owner({},chat)['ownerKey']
        with self.store.connect() as db:rows=db.execute('SELECT * FROM gallery_assets').fetchall()
        items=[]
        for row in rows:
            metadata=json.loads(row['metadata']);path=(bot_gallery.OUTPUT/row['gallery_key']).resolve()
            if metadata['ownerKey']!=identity or bot_gallery.OUTPUT.resolve() not in path.parents or not path.is_file():continue
            job=metadata['job'];url=self.image_url(job,row['gallery_key'])
            if url:items.append(dict(id=job,image=url,thumbnail=url+'&thumbnail=1',modified=path.stat().st_mtime))
        return sorted(items,key=lambda item:item['id'],reverse=True)

    def media(self,chat,job,thumbnail=False):
        identity=bot_gallery.owner({},chat)['ownerKey']
        with self.store.connect() as db:rows=db.execute('SELECT * FROM gallery_assets').fetchall()
        row=next((r for r in rows if (m:=json.loads(r['metadata'])).get('job')==job and m['ownerKey']==identity),None)
        if not row:raise Problem(404,'Image not found.')
        path=(bot_gallery.OUTPUT/row['gallery_key']).resolve()
        if bot_gallery.OUTPUT.resolve() not in path.parents or not path.is_file():raise Problem(404,'Image not found.')
        if thumbnail:
            digest=hashlib.sha256((str(path)+str(path.stat().st_mtime_ns)).encode()).hexdigest()
            thumb=ROOT/'mini-thumbnails'/(digest+'.jpg')
            if not thumb.exists():
                thumb.parent.mkdir(exist_ok=True)
                with Image.open(path) as original:
                    preview=ImageOps.exif_transpose(original).convert('RGB');preview.thumbnail((480,480))
                    temporary=thumb.with_suffix('.'+secrets.token_hex(4)+'.tmp')
                    preview.save(temporary,format='JPEG',quality=82);temporary.replace(thumb)
            path=thumb
        return path

def application(service,origin='',secure=True):
    public=SOURCE_DIR/'miniapp'
    @web.middleware
    async def guard(request,handler):
        try:
            if request.method=='POST':
                if request.headers.get('X-Mini-App')!='1' or request.content_type!='application/json':raise Problem(403,'Invalid app request.')
                supplied=request.headers.get('Origin')
                if supplied and supplied!=origin:raise Problem(403,'Invalid app origin.')
            response=await handler(request)
        except Problem as error:response=web.json_response({'error':error.text},status=error.status)
        except (KeyError,ValueError,TypeError,OverflowError):response=web.json_response({'error':'Invalid or unavailable choice. Refresh and try again.'},status=400)
        except web.HTTPException:raise
        except Exception:response=web.json_response({'error':'Service temporarily unavailable. Your saved work is safe.'},status=503)
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
            'Content-Security-Policy':"default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; img-src 'self' blob:; connect-src 'self'; frame-ancestors https://web.telegram.org https://*.telegram.org; base-uri 'none'; form-action 'none'"})
        return response
    app=web.Application(middlewares=[guard],client_max_size=32768)
    async def login(request):
        data=await request.json();session=await asyncio.to_thread(service.login,data.get('initData'))
        chat=await asyncio.to_thread(service.authenticate,session)
        scope=hmac.new(service.token.encode(),('media-cache:'+str(chat)).encode(),hashlib.sha256).hexdigest()
        response=web.json_response({'ok':True,'session':session,'cacheScope':scope});response.set_cookie('mini_session',session,max_age=43200,httponly=True,secure=secure,samesite='Strict',path='/');return response
    def credential(request):
        value=request.headers.get('Authorization','')
        return value[7:] if value.startswith('Bearer ') else request.cookies.get('mini_session')
    async def api(request):
        chat=await asyncio.to_thread(service.authenticate,credential(request))
        name=request.match_info['name']
        if request.method=='GET':
            if name not in ('state','catalog','gallery','runtime'):raise web.HTTPNotFound()
            result=await asyncio.to_thread(getattr(service,name),chat)
        else:
            data=await request.json()
            if not isinstance(data,dict):raise Problem(400,'Invalid request.')
            if name in ('send','settings','role'):result=await asyncio.to_thread(getattr(service,name),chat,data)
            elif name in ('clear','stop','retry'):result=await asyncio.to_thread(service.action,chat,name,data)
            else:raise web.HTTPNotFound()
        return web.json_response(result)
    async def media(request):
        chat=await asyncio.to_thread(service.authenticate,credential(request))
        if not request.match_info['id'].isdigit():raise web.HTTPNotFound()
        path=await asyncio.to_thread(service.media,chat,int(request.match_info['id']),request.query.get('thumbnail')=='1')
        return web.FileResponse(path)
    async def static(request):
        name=request.match_info.get('name','index.html')
        if name not in ('index.html','app.js','app.css','icons.js','image-cache.js','image-zoom.js','lucide-LICENSE.txt'):raise web.HTTPNotFound()
        return web.FileResponse(public/name)
    app.router.add_post('/api/login',login);app.router.add_route('*','/api/{name}',api)
    app.router.add_get('/media/{id}',media);app.router.add_get('/',static);app.router.add_get('/{name}',static)
    return app

def start(store,token,wake,url=''):
    service=Service(store,token,wake);parsed=urlsplit(url);origin=parsed.scheme+'://'+parsed.netloc if url else ''
    app=application(service,origin)
    port = int(os.environ.get('TELEGRAM_BRIDGE_MINIAPP_PORT', '8093'))
    thread=threading.Thread(target=lambda:web.run_app(app,host='127.0.0.1',port=port,handle_signals=False,print=None,access_log=None),daemon=True,name='telegram-mini-app')
    thread.start();return thread
