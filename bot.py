"""Private Telegram -> Bridge image generation with owner-only generation settings."""
from __future__ import annotations

import argparse
import base64
import ctypes
from contextlib import contextmanager
import getpass
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import threading
import time
from urllib.parse import quote

import requests
import bot_gallery
from bot_paths import DATA_DIR
import bot_settings
import bot_loras
import bot_chat
import uuid

ROOT = DATA_DIR
KEY_FILE = os.environ.get("TELEGRAM_BRIDGE_HUB_KEY_FILE")
BRIDGE = os.environ.get("TELEGRAM_BRIDGE_URL", "http://127.0.0.1:8090").rstrip("/")
COMFY = os.environ.get("TELEGRAM_COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
RECIPE = "KREA 2 · Sick Ollie + Realistic Good Girl"
MODE_NAMES={"prompt":"📝 Prompt", "chat":"💬 Chat"}
HELP = "KREA 2 image generation\n\n📝 Prompt — generate from your text.\n💬 Chat — discuss or revise a saved scene.\n\n/discuss prepares a draft without images. /auto revises and generates after each message. /generate uses the saved draft directly, without calling AI.\n\n/chatsettings chooses the text model and reasoning. /current shows your prompt. /clear or /new resets the conversation and keeps gallery images. /stop stops only the current request.\n\nEach user has separate scenes, settings and requests. You can close Telegram while work continues."
STATE_NAMES = {'queued':'Waiting','thinking':'AI is thinking','answer':'Sending reply',
               'submitting':'Starting generation','watching':'Generating','delivering':'Sending image'}
WAKE=threading.Event()
UPLOAD_WAKE=threading.Event()
GREETINGS=re.compile(r'^(?:hi|hello|hey|good morning|good evening|привет(?:ствую)?|здравствуй(?:те)?|добрый (?:день|вечер)|доброго (?:дня|вечора)|вітаю|привіт)[!.\s👋]*$',re.I)
def keyboard(mode="prompt",settings=False):
    modes={key:("✅ " if key==mode else "")+name for key,name in MODE_NAMES.items()}
    rows=[[modes['prompt'],modes['chat']],["➕ New chat","📋 Status"],
          ["🎨 Generate" if mode=='chat' else "📄 Current prompt","❔ Help"]]
    if mode=='chat':rows=[[modes['prompt'],modes['chat']],['💬 Chat controls','🧹 Clear chat'],['🎨 Generate','⏹ Stop'],['➕ New chat','📋 Status']]
    if settings:rows.append(['🧩 LoRAs','⚙ Image settings'])
    return json.dumps({"keyboard":rows,
        "resize_keyboard":True,"is_persistent":True,"input_field_placeholder":{
            'prompt':'Describe the image to generate…','chat':'Send a prompt or feedback for the next image…'}[mode]})

def result_controls(job):
    return json.dumps({"inline_keyboard":[
        [{"text":"💬 Revise prompt","callback_data":f"image:discuss:{job}"}],
        [{"text":"🔄 Generate again","callback_data":f"image:again:{job}"},
         {"text":"📄 Show prompt","callback_data":f"image:show:{job}"}]]})

BUTTONS={label: "/"+key for key,name in MODE_NAMES.items() for label in (name,"✅ "+name)}
BUTTONS.update({"💬 Chat controls":"/chatsettings","🗂 Scenes":"/scenes","🧹 Clear chat":"/clear","⏹ Stop":"/stop","⚙ Image settings":"/settings","➕ New chat":"/new","🎨 Generate":"/generate","📋 Status":"/status","❔ Help":"/help","📄 Current prompt":"/current",
                "🖌 Image edit":"/edit","✅ 🖌 Image edit":"/edit","⚙ Settings":"/settings","🧩 LoRAs":"/loras"})

def prompt_reference(job, selection=None):
    reference={'kind':'prompt','job':job['id'],'prompt':job['generated_prompt'] or job['prompt']}
    if selection is not None:reference.update(selected=True,selection=selection)
    return reference


def payload(prompt,output_prefix=None,generation=None):
    generation=generation or bot_settings.default()
    for trigger in generation['triggers']:
        if not re.search(r'\b'+re.escape(trigger)+r'\b',prompt,re.I):prompt+='\n'+trigger
    result=dict(workflow=generation['workflow'], checkpointPreset=generation['model'],
                positivePrompt=prompt, negativePrompt=generation.get("negativePrompt",""), width=generation.get("width",1024), height=generation.get("height",1024),
                loraWeights=generation['loraWeights'], additionalLoras=generation.get('additionalLoras',[]))
    if output_prefix:result['outputPrefix']=output_prefix
    return result


def protect(value, decrypt=False):
    """Windows DPAPI: only this Windows user can decrypt the bot token."""
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    function = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise RuntimeError("Windows could not protect/read the bot token.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


class ApiError(Exception):
    def __init__(self, status=None):
        self.status = status
        super().__init__(f"API request failed ({status or 'connection'})")


class Telegram:
    def __init__(self, token, store=None):
        self.store=store
        self.base = "https://api.telegram.org/bot" + token + "/"
        self.session = requests.Session()

    def call(self, method, data=None, files=None, timeout=40):
        try:
            response = self.session.post(self.base + method, data=data, files=files, timeout=timeout)
            body = response.json()
        except (requests.RequestException, ValueError):
            raise ApiError() from None  # Never expose a URL containing the token.
        if not response.ok or not body.get("ok"):
            raise ApiError(body.get("error_code", response.status_code))
        return body["result"]

    def text(self, chat, text, reply=None):
        mode=self.store.mode(chat) if self.store else "prompt"
        if isinstance(text,bot_settings.Panel):
            fields={'chat_id':chat,'text':text.text,'reply_markup':text.markup()}
            if text.message_id:
                fields['message_id']=text.message_id
                try:return self.call('editMessageText',fields)
                except ApiError as error:
                    if error.status!=400:raise
                    # Already-selected buttons can produce Telegram's "message not modified".
                    return None
            return self.call('sendMessage',fields)
        # Telegram counts UTF-16 units, so also handle long, emoji-heavy prompts.
        chunks=[];chunk='';units=0
        for char in text:
            size=2 if ord(char)>0xFFFF else 1
            if units+size>3900: chunks.append(chunk);chunk='';units=0
            chunk+=char;units+=size
        if chunk:chunks.append(chunk)
        result=None
        for index,part in enumerate(chunks):
            fields = {"chat_id": chat, "text": part}
            if index==len(chunks)-1:fields['reply_markup']=json.dumps({'remove_keyboard':True}) if self.store and self.store.mini_app_url else keyboard(mode,self.store.is_admin(chat) if self.store else False)
            if reply:
                fields["reply_parameters"] = json.dumps({"message_id": reply, "allow_sending_without_reply": True})
            result=self.call("sendMessage", fields)
        return result

    def image(self, chat, image, reply, caption=None):
        fields={
            "chat_id": chat, "caption": caption or RECIPE + " · 1024 × 1024"
        }
        if reply:fields['reply_parameters']=json.dumps({"message_id":reply,"allow_sending_without_reply":True})
        if self.store:
            with self.store.connect() as db:
                job=db.execute("SELECT id,generation FROM jobs WHERE chat=? AND message=? AND state='delivering' ORDER BY id DESC LIMIT 1",(chat,reply)).fetchone()
            if job:
                if not caption:
                    generation=json.loads(job['generation']) if job['generation'] else bot_settings.default()
                    fields['caption']=bot_settings.recipe(generation)+f" · {generation.get('width',1024)} × {generation.get('height',1024)}"
                    if generation.get('loraChoices'):fields['caption']+='\nLoRAs: '+bot_loras.summary(generation)
                fields['caption']=f"Image #{job['id']} · "+fields['caption']
                fields['reply_markup']=json.dumps({'inline_keyboard':[[{'text':'Open app','web_app':{'url':self.store.mini_app_url}}]]}) if self.store.mini_app_url else result_controls(job['id'])
        return self.call("sendDocument", fields, files={"document": ("generated.png", image, "image/png")}, timeout=120)

    def download(self,file_id):
        info=self.call('getFile',{'file_id':file_id})
        if info.get('file_size',0)>20_000_000:raise ApiError(413)
        token=self.base.split('/bot',1)[1].rstrip('/')
        try:
            with self.session.get('https://api.telegram.org/file/bot'+token+'/'+info['file_path'],stream=True,timeout=60) as response:
                if not response.ok:raise ApiError(response.status_code)
                data=bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data)>20_000_000:raise ApiError(413)
                return bytes(data)
        except requests.RequestException:raise ApiError() from None



class Store:
    def __init__(self, path,owner_user_id=None,catalog=None,mini_app_url=None,admin_user_ids=None):
        self.path = path
        self.mini_app_url=mini_app_url if isinstance(mini_app_url,str) and mini_app_url.startswith("https://") else None
        self.owner_user_id=owner_user_id if isinstance(owner_user_id,int) and not isinstance(owner_user_id,bool) else None
        self.admin_user_ids={value for value in (admin_user_ids or []) if type(value) is int}
        if self.owner_user_id is not None:self.admin_user_ids.add(self.owner_user_id)
        self.catalog=catalog or bot_settings.Catalog(lambda path:Bridge().local(BRIDGE,path,timeout=5))
        self.loras=bot_loras.Catalog(self.catalog)
        self.chat_controls=bot_chat.Controls(self,lambda path:Bridge().local(BRIDGE,path,timeout=10))
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS users(user INTEGER PRIMARY KEY, chat INTEGER UNIQUE NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs(
                    id INTEGER PRIMARY KEY, update_id INTEGER UNIQUE NOT NULL,
                    chat INTEGER NOT NULL, message INTEGER NOT NULL, prompt TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', prompt_id TEXT, submitted REAL,
                    acknowledged INTEGER NOT NULL DEFAULT 0, notified INTEGER NOT NULL DEFAULT 0);
            """)
            db.execute("CREATE TABLE IF NOT EXISTS sessions(chat INTEGER PRIMARY KEY, mode TEXT NOT NULL DEFAULT 'prompt', thread INTEGER NOT NULL DEFAULT 0, reference TEXT)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            additions = {"mode":"TEXT NOT NULL DEFAULT 'prompt'", "thread":"INTEGER NOT NULL DEFAULT 0", "reference":"TEXT", "force_generate":"INTEGER NOT NULL DEFAULT 0", "generated_prompt":"TEXT", "reply_text":"TEXT", "reply_notified":"INTEGER NOT NULL DEFAULT 0", "output_path":"TEXT", "result_message":"INTEGER", "source_job":"INTEGER", "failure_stage":"TEXT", "failure_status":"INTEGER", "gallery_key":"TEXT"}
            for name, declaration in additions.items():
                if name not in columns:
                    db.execute("ALTER TABLE jobs ADD COLUMN " + name + " " + declaration)
            for name,declaration in {'chat_options':'TEXT','request_id':'TEXT','stop_requested':'INTEGER NOT NULL DEFAULT 0','history_cleared':'INTEGER NOT NULL DEFAULT 0','origin':"TEXT NOT NULL DEFAULT 'telegram'"}.items():
                if name not in columns:db.execute('ALTER TABLE jobs ADD COLUMN '+name+' '+declaration)
            db.execute('CREATE TABLE IF NOT EXISTS chat_preferences(chat INTEGER PRIMARY KEY,template TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS gallery_assets(gallery_key TEXT PRIMARY KEY,metadata TEXT NOT NULL)')
            if 'generation' not in columns:db.execute('ALTER TABLE jobs ADD COLUMN generation TEXT')
            db.execute('CREATE TABLE IF NOT EXISTS generation_settings(chat INTEGER PRIMARY KEY,template TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS lora_selections(chat INTEGER NOT NULL,scope TEXT NOT NULL,token TEXT NOT NULL,choices TEXT NOT NULL,PRIMARY KEY(chat,scope))')
            user_columns={r[1] for r in db.execute('PRAGMA table_info(users)')}
            for name in ('display_name','username'):
                if name not in user_columns:db.execute('ALTER TABLE users ADD COLUMN '+name+' TEXT')
            db.execute("CREATE TABLE IF NOT EXISTS uploads(id INTEGER PRIMARY KEY,update_id INTEGER UNIQUE,chat INTEGER NOT NULL,message INTEGER,file_id TEXT NOT NULL,source_key TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'queued',path TEXT,notified INTEGER NOT NULL DEFAULT 0,UNIQUE(chat,source_key))")
            db.execute("UPDATE sessions SET mode='chat',thread=thread+1,reference=NULL WHERE mode='edit'")
            db.execute("UPDATE jobs SET state='cancelled',notified=1 WHERE mode='edit' AND state IN ('queued','thinking','answer')")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def meta(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    @staticmethod
    def save_profile(db,chat,sender):
        if sender.get('first_name') or sender.get('username'):
            name=' '.join(str(sender.get(key) or '').strip() for key in ('first_name','last_name')).strip() or sender['username']
            db.execute('UPDATE users SET display_name=?,username=? WHERE chat=?',(name[:120],str(sender.get('username') or '')[:64],chat))

    def profile(self,chat):
        with self.connect() as db:
            row=db.execute('SELECT display_name,username FROM users WHERE chat=?',(chat,)).fetchone()
            return dict(row) if row else {}

    def is_owner(self,chat,user=None,db=None):
        if self.owner_user_id is None or (user is not None and user!=self.owner_user_id):return False
        if db is not None:return bool(db.execute('SELECT 1 FROM users WHERE user=? AND chat=?',(self.owner_user_id,chat)).fetchone())
        with self.connect() as connection:return self.is_owner(chat,user,connection)

    def is_admin(self,chat,user=None,db=None):
        if user is not None and user not in self.admin_user_ids:return False
        if db is None:
            with self.connect() as connection:return self.is_admin(chat,user,connection)
        row=db.execute('SELECT user FROM users WHERE chat=?',(chat,)).fetchone()
        return bool(row and row['user'] in self.admin_user_ids and (user is None or row['user']==user))

    def generation(self,db,chat):
        if not self.is_admin(chat,db=db):return bot_settings.default()
        row=db.execute('SELECT template FROM generation_settings WHERE chat=?',(chat,)).fetchone()
        return json.loads(row[0]) if row else bot_settings.default()

    def lora_state(self,db,chat,scope):
        row=db.execute('SELECT * FROM lora_selections WHERE chat=? AND scope=?',(chat,scope)).fetchone()
        if not row:
            self.save_loras(db,chat,scope,{})
            row=db.execute('SELECT * FROM lora_selections WHERE chat=? AND scope=?',(chat,scope)).fetchone()
        return dict(row)

    @staticmethod
    def save_loras(db,chat,scope,choices,token=None):
        db.execute('INSERT INTO lora_selections(chat,scope,token,choices) VALUES(?,?,?,?) ON CONFLICT(chat,scope) DO UPDATE SET token=excluded.token,choices=excluded.choices',
                   (chat,scope,token or secrets.token_hex(4),json.dumps(choices)))

    def request_generation(self,db,chat,mode,choices=None):
        base=self.generation(db,chat)
        if not self.is_admin(chat,db=db):return base
        if choices is None:choices=json.loads(self.lora_state(db,chat,mode)['choices'])
        return self.loras.compose(base,choices)

    def restore_loras(self,db,chat,job):
        if self.is_admin(chat,db=db):
            generation=json.loads(job['generation']) if job['generation'] else {}
            self.save_loras(db,chat,'chat',generation.get('loraChoices',{}))

    def ingest_entry(self,update,pair_code):
        """Telegram is an invitation/launch surface; all creation happens in the app."""
        query=update.get('callback_query')
        message=query.get('message',{}) if query else update.get('message',{})
        chat=message.get('chat',{});sender=(query or message).get('from',{})
        text=(message.get('text') or '').strip() if not query else ''
        answer=None
        with self.connect() as db:
            row=db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
            if row and update['update_id']<json.loads(row[0]):return None
            private=chat.get('type')=='private' and sender.get('id') and not sender.get('is_bot')
            invited=private and not query and secrets.compare_digest(text.encode('utf-8'),('/start '+pair_code).encode('utf-8'))
            if invited:
                db.execute('INSERT INTO users(user,chat) VALUES(?,?) ON CONFLICT(user) DO UPDATE SET chat=excluded.chat',(sender['id'],chat['id']))
            allowed=private and db.execute('SELECT 1 FROM users WHERE user=? AND chat=?',(sender['id'],chat['id'])).fetchone()
            if allowed:
                self.save_profile(db,chat['id'],sender)
                db.execute("INSERT OR IGNORE INTO sessions(chat,mode) VALUES(?,'chat')",(chat['id'],))
                answer=('Welcome to Bridge Studio. ' if invited else '')+'Tap Open app below to create images, discuss prompts, and browse your gallery. Finished images will still arrive here.'
            elif private:
                answer='This studio is invitation-only. Ask the owner for an invitation link, then open it to join.'
            db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)",(json.dumps(update['update_id']+1),))
        return (chat.get('id'),answer,None) if answer else None

    def ingest(self, update, pair_code):
        if self.mini_app_url:return self.ingest_entry(update,pair_code)
        if 'callback_query' in update:
            return self.callback(update)
        message = update.get("message", {})
        chat, sender = message.get("chat", {}), message.get("from", {})
        text = (message.get("text") or message.get("caption") or "").strip()
        text=BUTTONS.get(text,text)
        answer = None
        with self.connect() as db:
            previous_offset=db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
            if previous_offset and update["update_id"] < json.loads(previous_offset[0]): return None
            private = chat.get("type") == "private" and sender.get("id") and not sender.get("is_bot")
            if private and secrets.compare_digest(text.encode("utf-8"), ("/start " + pair_code).encode("utf-8")):
                db.execute("INSERT INTO users(user,chat) VALUES(?,?) ON CONFLICT(user) DO UPDATE SET chat=excluded.chat", (sender["id"], chat["id"]))
                self.save_profile(db,chat['id'],sender)
                answer = "Connected. " + HELP
            elif private and db.execute("SELECT 1 FROM users WHERE user=? AND chat=?", (sender["id"], chat["id"])).fetchone():
                self.save_profile(db,chat['id'],sender)
                db.execute("INSERT OR IGNORE INTO sessions(chat) VALUES(?)", (chat["id"],))
                session = dict(db.execute("SELECT * FROM sessions WHERE chat=?", (chat["id"],)).fetchone())
                pieces=text.split(maxsplit=1)
                command=pieces[0] if pieces else ""
                rest=pieces[1] if len(pieces)>1 else ""
                command = command.split("@")[0].lower()
                if command in ('/chatsettings','/discuss','/auto','/scenes','/stop','/new','/clear','/retry'):
                    answer=self.chat_controls.command(db,chat['id'],session,command)
                elif command in ("/prompt", "/chat"):
                    session["mode"] = command[1:]
                    db.execute("UPDATE sessions SET mode=? WHERE chat=?", (session["mode"], chat["id"]))
                    text = rest.strip()
                    if not text:
                        if session['mode']=='chat':answer=self.chat_controls.mode_text(self.chat_controls.read(db,chat['id']))
                        else:
                            generation=self.generation(db,chat['id'])
                            answer='📝 Prompt\n\nSend a description to generate an image directly.\n'+bot_settings.recipe(generation)+f" · {generation.get('width',1024)} × {generation.get('height',1024)}"
                elif command == '/edit':
                    answer='Image editing is paused. Tap 💬 Chat to create images from a prompt and revise it with feedback.'
                elif command in ('/generate','/again'):
                    scene=self.chat_controls.current(db,chat['id'],session)
                    pending=db.execute("SELECT 1 FROM jobs WHERE chat=? AND thread=? AND state IN ('queued','thinking','answer','submitting','watching','delivering')",(chat['id'],session['thread'])).fetchone()
                    if rest.strip():answer='Send changes as a regular Chat message. Generate uses the saved prompt without calling AI.'
                    elif pending:answer='This scene already has a pending request. Wait for it to finish, or use Stop.'
                    elif not scene:answer='Describe a scene first. Use Discussion to prepare a draft before generating.'
                    else:
                        try:generation=self.request_generation(db,chat['id'],'chat')
                        except (ApiError,KeyError,ValueError):answer='Your image settings or LoRAs are unavailable. Update them, then use Generate again. Your draft is saved.'
                        else:
                            db.execute("INSERT INTO jobs(update_id,chat,message,prompt,mode,thread,reference,generated_prompt,reply_text,reply_notified,acknowledged,generation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                (update['update_id'],chat['id'],message['message_id'],scene,'chat',session['thread'],session['reference'],scene,'Generating the saved prompt.',1,2,json.dumps(generation)))
                            db.execute("UPDATE sessions SET mode='chat' WHERE chat=?",(chat['id'],))
                            answer='Generating the saved prompt directly. No text-model call.'
                elif command == '/current':
                    next_id=db.execute('SELECT coalesce(max(id),0)+1 FROM jobs').fetchone()[0]
                    history,_=self.context(dict(chat=chat['id'],thread=session['thread'],reference=session['reference'],id=next_id))
                    scene=next((item['currentScenePrompt'] for item in reversed(history) if 'currentScenePrompt' in item),None)
                    answer='📄 Current prompt\n\n'+scene if scene else 'No scene yet. Send a starting prompt in Chat.'
                elif command == "/status":
                    answer=self.status(db,chat['id'],session)
                elif command == '/settings':
                    answer=self.catalog.panel(self.generation(db,chat['id'])) if self.is_admin(chat['id'],sender['id'],db) else 'Settings are not available for this account.'
                elif command == '/loras':
                    if not self.is_admin(chat['id'],sender['id'],db):answer='LoRAs are not available for this account.'
                    else:
                        state=self.lora_state(db,chat['id'],session['mode'])
                        try:answer=self.loras.panel(self.generation(db,chat['id']),json.loads(state['choices']),session['mode'],state['token'])
                        except (ApiError,KeyError,ValueError):answer='LoRA catalog is unavailable. Check that Bridge is running and try /loras again.'
                elif text.startswith("/"):
                    answer = HELP
                    if self.is_admin(chat['id'],db=db):answer+='\n\n🧩 LoRAs chooses strengths for your next Prompt image or your current Chat scene. Chat keeps them until changed or New chat.'
                if not answer and session['mode']=='chat' and not message.get('photo') and not message.get('document') and GREETINGS.fullmatch(text):
                    answer='Привет! Пришли описание сцены или изменения к текущему промпту.' if re.search('[А-Яа-яЁёІіЇїЄє]',text) else 'Hi! Send a scene prompt or feedback for your current scene.'
                reference = None
                if not answer and (message.get('photo') or message.get('document')):
                    photo=message.get('photo',[]);document=message.get('document',{})
                    image=photo[-1] if photo else document
                    if not photo and document.get('mime_type') not in ('image/png','image/jpeg'):
                        answer='Please send a photo or PNG/JPEG file.'
                    elif image.get('file_size',0)>20_000_000:
                        answer='Please send an image smaller than 20 MB.'
                    else:
                        source=image.get('file_unique_id') or image['file_id']
                        db.execute('INSERT OR IGNORE INTO uploads(update_id,chat,message,file_id,source_key) VALUES(?,?,?,?,?)',(update['update_id'],chat['id'],message['message_id'],image['file_id'],source))
                        answer='Photo received. I will save it in the Telegram uploads gallery. Send scene feedback as text to generate your next image.'
                        UPLOAD_WAKE.set()
                if not answer and message.get('reply_to_message') and session['mode']=='chat':
                    previous=db.execute("SELECT * FROM jobs WHERE chat=? AND result_message=? AND state='done' AND history_cleared=0 AND mode IN ('chat','prompt')",(chat['id'],message['reply_to_message']['message_id'])).fetchone()
                    if previous and previous['output_path']:
                        reference=prompt_reference(previous,update['update_id'])
                        current=json.loads(session['reference']) if session['reference'] else {}
                        if current.get('job')!=previous['id']:self.restore_loras(db,chat['id'],previous)
                if reference and not answer:
                    db.execute('UPDATE sessions SET reference=? WHERE chat=?',(json.dumps(reference),chat['id']))
                if not answer and text:
                    pending = db.execute("SELECT COUNT(*) FROM jobs WHERE chat=? AND state IN ('queued','thinking','answer','submitting','watching','delivering')", (chat["id"],)).fetchone()[0]
                    if pending >= 10:
                        answer = "You already have 10 pending requests. Please wait for some results."
                    else:
                        try:generation=self.request_generation(db,chat['id'],session['mode'])
                        except (ApiError,KeyError,ValueError):
                            answer='Your selected LoRAs are unavailable or cannot be combined. Open LoRAs to change them or reset to workflow defaults, then send your prompt again.'
                            generation=None
                    if pending<10 and generation is not None:
                        db.execute("INSERT OR IGNORE INTO jobs(update_id,chat,message,prompt,mode,thread,reference,force_generate,generation) VALUES(?,?,?,?,?,?,?,?,?)",
                            (update["update_id"],chat["id"],message["message_id"],text,session["mode"],session["thread"],json.dumps(reference) if reference else session["reference"],int(session["mode"]=="chat"),json.dumps(generation)))
                        options=self.chat_controls.read(db,chat['id'])
                        db.execute('UPDATE jobs SET chat_options=? WHERE update_id=?',(json.dumps(options),update['update_id']))
                        if self.is_admin(chat['id'],db=db) and session['mode']=='prompt':self.save_loras(db,chat['id'],'prompt',{})
                        db.execute("UPDATE jobs SET acknowledged=2 WHERE update_id=?",(update["update_id"],))
                        ahead=db.execute("SELECT count(*) FROM jobs WHERE id<(SELECT id FROM jobs WHERE update_id=?) AND state IN ('queued','thinking','submitting','watching','delivering','answer')",(update["update_id"],)).fetchone()[0]
                        job_id=db.execute("SELECT id FROM jobs WHERE update_id=?",(update['update_id'],)).fetchone()[0]
                        answer={"prompt":"Prompt received.","chat":"Feedback received. Preparing the next KREA 2 image."}[session["mode"]]+f" · #{job_id}"+(f"\nWaiting behind {ahead} earlier request(s)." if ahead else "")
                        if session['mode']=='chat' and options['discussion']:answer=f"Discussion saved · #{job_id}. I'll reply and update the draft; no image will be generated."
                        if generation.get('loraChoices'):answer+='\nLoRAs: '+bot_loras.summary(generation)
            offset = max(self.meta("offset", 0), update["update_id"] + 1)
            db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)", (json.dumps(offset),))
        WAKE.set()
        return (chat.get("id"), answer, message.get("message_id")) if answer else None

    def status(self, db, chat, session):
        rows=db.execute("SELECT id,mode,state,thread,stop_requested FROM jobs WHERE chat=? AND state IN ('queued','thinking','answer','submitting','watching','delivering') ORDER BY id",(chat,)).fetchall()
        reference=json.loads(session['reference']) if session['reference'] else None
        label='No scene yet — send a starting prompt'
        if reference and reference.get('prompt'):
            match=re.fullmatch(r'images/job-(\d+)\.png',reference.get('path',''))
            label='Prompt for image #'+str(reference['job']) if reference.get('job') else 'Prompt for image #'+match[1] if match else 'Saved scene prompt'
        generation=self.generation(db,chat)
        lines=[MODE_NAMES[session['mode']],f"Scene: {label}",'Generation: '+bot_settings.recipe(generation),"",f"Your requests · {len(rows)} pending"]
        if self.is_admin(chat,db=db):
            choices=json.loads(self.lora_state(db,chat,session['mode'])['choices'])
            lines.insert(3,'LoRAs: '+bot_loras.summary(dict(loraChoices=choices)))
        for row in rows[:8]:
            lines.append(f"#{row['id']} · {MODE_NAMES.get(row['mode'],'Previous mode')} · "+('Stopping' if row['stop_requested'] else STATE_NAMES[row['state']])+(' · earlier chat' if row['thread']!=session['thread'] else ''))
        if len(rows)>8:lines.append(f"…and {len(rows)-8} more")
        if not rows:lines.append('Ready for your next idea.')
        else:lines.append('\nRequests are saved on the server. You can close Telegram.')
        return '\n'.join(lines)

    def callback(self, update):
        if update['callback_query'].get('data','').startswith('chatctl:'):return self.chat_callback(update)
        if update['callback_query'].get('data','').startswith('settings:'):return self.settings_callback(update)
        if update['callback_query'].get('data','').startswith('loras:'):return self.loras_callback(update)
        query=update['callback_query'];message=query.get('message',{})
        chat=message.get('chat',{});sender=query.get('from',{})
        answer=None
        with self.connect() as db:
            offset=db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
            if offset and update['update_id']<json.loads(offset[0]):return None
            authorized=chat.get('type')=='private' and not sender.get('is_bot') and db.execute('SELECT 1 FROM users WHERE user=? AND chat=?',(sender.get('id'),chat.get('id'))).fetchone()
            if authorized:
                self.save_profile(db,chat['id'],sender)
                match=re.fullmatch(r'image:(discuss|edit|again|show):(\d+)',query.get('data',''))
                job=db.execute("SELECT * FROM jobs WHERE id=? AND chat=? AND state='done' AND history_cleared=0 AND result_message=? AND output_path IS NOT NULL",(int(match[2]),chat['id'],message.get('message_id'))).fetchone() if match else None
                if not job:
                    answer='This image action is no longer available. Please use a result sent to this chat.'
                elif match[1]=='show':
                    answer=f"📄 Image #{job['id']} · "+('Edit instruction' if job['mode']=='edit' else 'Generation prompt')+'\n\n'+(job['generated_prompt'] or job['prompt'])
                elif match[1]=='edit' or job['mode']=='edit':
                    answer='Image editing is paused. Start a New chat with a full scene prompt to generate with KREA 2.'
                else:
                    db.execute('INSERT OR IGNORE INTO sessions(chat) VALUES(?)',(chat['id'],))
                    session=db.execute('SELECT * FROM sessions WHERE chat=?',(chat['id'],)).fetchone()
                    reference=json.dumps(prompt_reference(job,update['update_id']))
                    if match[1]=='discuss':
                        db.execute("UPDATE sessions SET mode='chat',reference=? WHERE chat=?",(reference,chat['id']))
                        self.restore_loras(db,chat['id'],job)
                        answer=f"💬 Revise prompt · image #{job['id']}\n\nSend your feedback. I'll revise this scene's text prompt and generate a new KREA 2 image."
                    else:
                        pending=db.execute("SELECT id,source_job FROM jobs WHERE chat=? AND state IN ('queued','thinking','answer','submitting','watching','delivering')",(chat['id'],)).fetchall()
                        if any(row['source_job']==job['id'] for row in pending):
                            answer=f"A new version of image #{job['id']} is already queued. Tap Status to check it."
                        elif len(pending)>=10:
                            answer='You already have 10 pending requests. Please wait for some results.'
                        else:
                            saved=json.loads(job['generation']) if job['generation'] else {}
                            choices=saved.get('loraChoices',{})
                            if self.is_admin(chat['id'],db=db):
                                draft=json.loads(self.lora_state(db,chat['id'],session['mode'])['choices'])
                                current=json.loads(session['reference']) if session['reference'] else {}
                                if draft or session['mode']=='chat' and current.get('job')==job['id']:choices=draft
                            try:generation=self.request_generation(db,chat['id'],session['mode'],choices=choices)
                            except (ApiError,KeyError,ValueError):answer='Those LoRAs are unavailable. Select Revise prompt, then open LoRAs to change them.'
                            else:
                                db.execute("INSERT INTO jobs(update_id,chat,message,prompt,mode,thread,reference,acknowledged,source_job,generation) VALUES(?,?,?,?,?,?,?,?,?,?)",(update['update_id'],chat['id'],message['message_id'],job['generated_prompt'] or job['prompt'],'prompt',session['thread'],session['reference'],2,job['id'],json.dumps(generation)))
                                new_id=db.execute('SELECT last_insert_rowid()').fetchone()[0]
                                options=self.chat_controls.read(db,chat['id'])
                                db.execute('UPDATE jobs SET chat_options=? WHERE update_id=?',(json.dumps(options),update['update_id']))
                                if self.is_admin(chat['id'],db=db) and session['mode']=='prompt':self.save_loras(db,chat['id'],'prompt',{})
                                answer=f"🔄 Request #{new_id} saved\n\nGenerating another KREA 2 version of image #{job['id']} with the same prompt."
                                if generation.get('loraChoices'):answer+='\nLoRAs: '+bot_loras.summary(generation)
            db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)",(json.dumps(update['update_id']+1),))
        WAKE.set()
        return (chat.get('id'),answer,message.get('message_id')) if answer else None

    def chat_callback(self,update):
        query=update['callback_query'];message=query.get('message',{});chat=message.get('chat',{});sender=query.get('from',{});answer=None
        with self.connect() as db:
            offset=db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
            if offset and update['update_id']<json.loads(offset[0]):return None
            invited=chat.get('type')=='private' and not sender.get('is_bot') and db.execute('SELECT 1 FROM users WHERE user=? AND chat=?',(sender.get('id'),chat.get('id'))).fetchone()
            if invited:
                db.execute('INSERT OR IGNORE INTO sessions(chat) VALUES(?)',(chat['id'],))
                session=db.execute('SELECT * FROM sessions WHERE chat=?',(chat['id'],)).fetchone()
                try:answer=self.chat_controls.callback(db,chat['id'],session,query['data'][8:],message.get('message_id'))
                except (ApiError,KeyError,ValueError):answer='Chat controls are temporarily unavailable. Check Bridge and try again.'
            db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)",(json.dumps(update['update_id']+1),))
        WAKE.set()
        return (chat.get('id'),answer,None) if answer else None

    def loras_callback(self,update):
        query=update['callback_query'];message=query.get('message',{})
        chat=message.get('chat',{});sender=query.get('from',{});answer=None
        with self.connect() as db:
            offset=db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
            if offset and update['update_id']<json.loads(offset[0]):return None
            invited=chat.get('type')=='private' and not sender.get('is_bot') and db.execute('SELECT 1 FROM users WHERE user=? AND chat=?',(sender.get('id'),chat.get('id'))).fetchone()
            if invited and not self.is_admin(chat['id'],sender.get('id'),db):answer='LoRAs are not available for this account.'
            elif invited:
                match=re.fullmatch(r'loras:([a-f0-9]{8}):(page|item|toggle|up|down|reset|clear|done):([A-Za-z0-9-]{1,32})',query.get('data',''))
                state=db.execute('SELECT * FROM lora_selections WHERE chat=? AND token=?',(chat['id'],match[1])).fetchone() if match else None
                session=db.execute('SELECT mode FROM sessions WHERE chat=?',(chat['id'],)).fetchone()
                if not state or not session or session['mode']!=state['scope']:
                    answer='That LoRA picker belongs to an earlier prompt or scene. Open 🧩 LoRAs again for your current request.'
                else:
                    choices=json.loads(state['choices']);base=self.generation(db,chat['id']);action,key=match[2],match[3];message_id=message.get('message_id')
                    try:
                        if action=='done':
                            text='LoRAs ready for '+('this Chat scene.' if state['scope']=='chat' else 'your next Prompt image.')+'\n\n'+bot_loras.summary(dict(loraChoices=choices))
                            answer=bot_settings.Panel(text,[],message_id)
                        else:
                            if action in ('toggle','up','down','reset'):
                                choices=self.loras.change(base,choices,action,key)
                                self.save_loras(db,chat['id'],state['scope'],choices,state['token'])
                            elif action=='clear':
                                choices={};self.save_loras(db,chat['id'],state['scope'],choices,state['token'])
                            answer=self.loras.panel(base,choices,state['scope'],state['token'],
                                'item' if action in ('item','toggle','up','down','reset') else 'page',
                                key if action not in ('clear',) else '0',message_id)
                    except (ApiError,KeyError,ValueError):
                        if action=='clear':answer=bot_settings.Panel('LoRAs reset to workflow defaults. Send your next prompt or Chat feedback when ready.',[],message_id)
                        else:
                            answer=bot_settings.Panel('That LoRA or combination is unavailable. Your request has not been queued. Reset to workflow defaults or choose another LoRA.',
                                [[('Reset to workflow defaults',f'loras:{state["token"]}:clear:0')],[('‹ All LoRAs',f'loras:{state["token"]}:page:0')]],message_id)
            db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)",(json.dumps(update['update_id']+1),))
        return (chat.get('id'),answer,None) if answer else None

    def settings_callback(self,update):
        query=update['callback_query'];message=query.get('message',{})
        chat=message.get('chat',{});sender=query.get('from',{});answer=None
        with self.connect() as db:
            offset=db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
            if offset and update['update_id']<json.loads(offset[0]):return None
            invited=chat.get('type')=='private' and not sender.get('is_bot') and db.execute('SELECT 1 FROM users WHERE user=? AND chat=?',(sender.get('id'),chat.get('id'))).fetchone()
            if invited and not self.is_admin(chat['id'],sender.get('id'),db):
                answer='Settings are not available for this account.'
            elif invited:
                current=self.generation(db,chat['id']);action=query.get('data','');message_id=message.get('message_id')
                try:
                    if action=='settings:done':
                        answer=bot_settings.Panel('Generation settings saved.\n\n'+bot_settings.recipe(current),[],message_id)
                    elif action in ('settings:home','settings:models','settings:workflows','settings:ratios','settings:quality'):
                        answer=self.catalog.panel(current,action.split(':')[1],message_id)
                    elif re.fullmatch(r'settings:(ratio|quality):[0-9:]{3,5}',action):
                        _,kind,value=action.split(':',2)
                        current=bot_settings.dimensions(current,kind,value)
                        db.execute('INSERT INTO generation_settings(chat,template) VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET template=excluded.template',(chat['id'],json.dumps(current)))
                        answer=self.catalog.panel(current,message_id=message_id,note='Saved for your next generation.')
                    elif re.fullmatch(r'settings:(model|workflow):[A-Za-z0-9-]{1,44}',action):
                        _,kind,identity=action.split(':',2)
                        current=self.catalog.select(current,kind,identity)
                        db.execute('INSERT INTO generation_settings(chat,template) VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET template=excluded.template',(chat['id'],json.dumps(current)))
                        answer=self.catalog.panel(current,message_id=message_id,note='Saved for your next generation.')
                    else:answer=self.catalog.panel(current,message_id=message_id,note='Unknown selection. Please use the buttons below.')
                except (ApiError,KeyError,ValueError):
                    answer=self.catalog.panel(self.generation(db,chat['id']),message_id=message_id,note='That choice is unavailable. Check that Bridge is running and choose an installed option.')
            db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)",(json.dumps(update['update_id']+1),))
        return (chat.get('id'),answer,None) if answer else None

    def prune_history(self, db):
        eligible="history_cleared=0 AND EXISTS (SELECT 1 FROM sessions s WHERE s.chat=jobs.chat AND s.thread<>jobs.thread) AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.chat=jobs.chat AND j.thread=jobs.thread AND j.state IN ('queued','thinking','answer','submitting','watching','delivering'))"
        if not db.execute('SELECT 1 FROM jobs WHERE '+eligible+' LIMIT 1').fetchone():return 0
        bot_gallery.archive(db)
        return db.execute("UPDATE jobs SET prompt='',generated_prompt=NULL,reply_text=NULL,reference=NULL,chat_options=NULL,request_id=NULL,history_cleared=1,notified=1,acknowledged=1,reply_notified=1 WHERE "+eligible).rowcount

    def mode(self, chat):
        with self.connect() as db:
            row=db.execute("SELECT mode FROM sessions WHERE chat=?",(chat,)).fetchone()
            return row[0] if row else "prompt"

    def acknowledge(self, update_id, success):
        with self.connect() as db:
            db.execute("UPDATE jobs SET acknowledged=? WHERE update_id=? AND acknowledged=2",(1 if success else 0,update_id))

    def context(self, job):
        with self.connect() as db:
            older=db.execute("SELECT * FROM jobs WHERE chat=? AND thread=? AND id<? AND state='done' AND history_cleared=0 AND mode IN ('chat','prompt') ORDER BY id DESC LIMIT 10",(job['chat'],job['thread'],job['id'])).fetchall()
            latest=db.execute("SELECT * FROM jobs WHERE chat=? AND thread=? AND id<? AND state='done' AND history_cleared=0 AND mode IN ('chat','prompt') AND (length(trim(generated_prompt))>0 OR output_path IS NOT NULL) ORDER BY id DESC LIMIT 1",(job['chat'],job['thread'],job['id'])).fetchone()
        reference=json.loads(job['reference']) if job['reference'] else None
        if reference and not reference.get('prompt'):reference=None
        if reference is None and latest:reference=prompt_reference(latest)
        history=[{'user':row['prompt'],'assistant':row['reply_text'] or 'Image generated.'} for row in reversed(older[:6])]
        while history and len(json.dumps(history,ensure_ascii=False))>6500:history.pop(0)
        selected=reference and reference.get('selected') and reference.get('prompt')
        # Feedback queued from the same selection builds on earlier completed revisions.
        # Each explicit selection has a unique token, so selecting an old result again starts a branch.
        continued_selection=bool(selected and latest and latest['generated_prompt'] and latest['reference'] and json.loads(latest['reference'])==reference)
        if selected and not continued_selection:
            history.append({'currentScenePrompt':reference['prompt'],'promptSelection':'The user selected this saved text prompt as the scene to revise.'})
        elif latest:
            history.append({'currentScenePrompt':latest['generated_prompt'] or latest['prompt']})
        elif reference and reference.get('prompt'):
            history.append({'currentScenePrompt':reference['prompt']})
        while len(history)>1 and len(json.dumps(history,ensure_ascii=False))>22000:history.pop(0)
        return history,reference

    def update(self, job, allow_stop=False, **fields):
        allowed = {"state", "prompt_id", "submitted", "acknowledged", "notified", "generated_prompt", "reply_text", "reply_notified", "output_path", "result_message", "failure_stage", "failure_status", "gallery_key", "chat_options", "request_id", "stop_requested"}
        assert fields.keys() <= allowed
        with self.connect() as db:
            changed=db.execute("UPDATE jobs SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?"+('' if allow_stop else ' AND stop_requested=0'),
                       (*fields.values(), job["id"])).rowcount
        WAKE.set()
        return bool(changed)

    def next(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM jobs WHERE state IN ('queued','answer','watching','delivering') OR (stop_requested=1 AND state IN ('thinking','submitting')) OR (state IN ('uncertain','failed') AND notified=0) ORDER BY stop_requested DESC,id LIMIT 1").fetchone()

    def recover(self):
        with self.connect() as db:
            # A crash during POST may already have enqueued an image. Never blindly submit twice.
            db.execute("UPDATE jobs SET state='uncertain' WHERE state='submitting'")
            db.execute("UPDATE jobs SET state='queued' WHERE state='thinking'")
            db.execute("UPDATE jobs SET acknowledged=0 WHERE acknowledged=2")
            db.execute("UPDATE uploads SET state='queued' WHERE state='downloading'")


class Bridge:
    def __init__(self):
        self.session = requests.Session()
        self.session.trust_env = False  # Local services must not go through an external proxy.

    def local(self, base, path, data=None, timeout=30, *, allow_empty=False):
        headers = {}
        if base == BRIDGE and KEY_FILE:
            headers["X-Hub-Internal-Key"] = Path(KEY_FILE).read_text(encoding="utf-8").strip()
        try:
            response = self.session.request("POST" if data is not None else "GET", base + path,
                                            headers=headers, json=data, timeout=timeout, allow_redirects=False)
        except requests.RequestException:
            raise ApiError() from None
        if not 200 <= response.status_code < 300:
            raise ApiError(response.status_code)
        if allow_empty and not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise ApiError() from None

    def busy(self):
        status=self.local(BRIDGE, "/api/resources")
        return status.get("modelBusy",False) or status.get("comfyBusy",False)

    def submit(self, text,output_prefix=None,generation=None):
        result = self.local(BRIDGE, "/api/queue-text", payload(text,output_prefix,generation), timeout=180)
        if not result.get("promptId"):
            raise ApiError()
        return result["promptId"]

    def converse(self, text, history, force=True, options=None, request_id=None):
        options=options or bot_chat.DEFAULT
        return self.local(BRIDGE,"/api/image-chat/respond",dict(message=text,history=history,
            forceGenerate=force and not options.get('discussion'),promptModel=options['promptModel'],
            reasoning=options['reasoning'],discussion=options['discussion'],systemPrompt=options['systemPrompt'],requestId=request_id),timeout=900)

    def cancel_plan(self,request_id):
        return self.local(BRIDGE,'/api/telegram/chat/stop',{'requestId':request_id},timeout=10)

    def stop_image(self, prompt_id):
        def in_queue():
            queue = self.local(COMFY, "/queue")
            return any(item[1] == prompt_id for group in ("queue_running", "queue_pending")
                       for item in queue[group])

        if not in_queue():
            return True
        # ComfyUI checks the ID under its queue lock before interrupting a running job.
        self.local(COMFY, f"/api/jobs/{quote(prompt_id, safe='')}/cancel", {}, allow_empty=True)
        return not in_queue()

    def result(self, job):
        prompt_id = job["prompt_id"]
        history = self.local(COMFY, "/history/" + prompt_id).get(prompt_id)
        if not history:
            if time.time() - job["submitted"] > 180:
                queue = self.local(COMFY, "/queue")
                ids = [item[1] for group in ("queue_running", "queue_pending") for item in queue.get(group, [])]
                if prompt_id not in ids:
                    raise ApiError(404)
            return None
        status = history.get("status", {})
        if status.get("status_str") == "error":
            raise ApiError(422)
        for node in history.get("outputs", {}).values():
            for item in node.get("images", []):
                if item.get("type") == "output":
                    return item
        if status.get("completed"):
            raise ApiError(422)
        return None

    def image(self, item):
        try:
            with self.session.get(COMFY + "/view", params=item, stream=True, timeout=60) as response:
                if not response.ok:
                    raise ApiError(response.status_code)
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > 49_000_000:
                        raise ApiError(413)
                if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ApiError(415)
                return bytes(data)
        except requests.RequestException:
            raise ApiError() from None


def work_once(store, bridge, telegram):
    job = store.next()
    if job is None: return
    if job['origin']=='miniapp':
        # The app displays progress and replies; Telegram receives the finished image only.
        delivery=telegram
        class AppDelivery:
            def text(self,*args):return None
            def image(self,*args):return delivery.image(*args)
        telegram=AppDelivery()
    if job['stop_requested'] and job['state'] not in ('uncertain','failed'):
        if job['prompt_id'] and not bridge.stop_image(job['prompt_id']):return
        store.update(job,allow_stop=True,state='stopped',notified=1)
        telegram.text(job['chat'],f"Stopped request #{job['id']}. Other queued requests will continue.",job['message'])
        return
    if job["state"] in ("failed", "uncertain"):
        text = ("Submission could not be confirmed. I won't queue it twice. Check Bridge/ComfyUI before sending it again."
                if job["state"] == "uncertain" else
                "Chat couldn't finish a complete response. Your message is saved; no image was queued. You can send it again."
                if job['failure_stage']=='chat' or (job['mode']=='chat' and not job['prompt_id'] and not job['generated_prompt']) else
                "The image request could not be submitted. No image was queued. You can send it again."
                if job['failure_stage']=='submit' else
                "The generated image could not be downloaded. Your generation was not repeated."
                if job['failure_stage']=='download' else
                "Image generation failed or was removed from ComfyUI. You can send it again.")
        telegram.text(job["chat"],text,job["message"]);store.update(job,allow_stop=True,notified=1);return
    if job["state"] == "answer":
        telegram.text(job["chat"],job["reply_text"],job["message"]);store.update(job,state="done");return
    if not job["acknowledged"]:
        recipe=bot_settings.recipe(json.loads(job['generation']) if job['generation'] else bot_settings.default())
        text={"prompt":"Prompt saved. Generating with "+recipe+"; waiting for the existing queue if needed.","chat":"Feedback saved. I will revise the current prompt and generate the next KREA 2 image when the GPU is free."}[job["mode"]]
        if job['chat_options'] and json.loads(job['chat_options']).get('discussion'):text='Discussion saved. I will reply and update the draft when the GPU is free. No image will be generated.'
        telegram.text(job["chat"],text,job["message"]);store.update(job,acknowledged=1)
    if job["state"] == "queued":
        if bridge.busy(): return
        if job['mode']=='chat' and not job['generated_prompt']:
            history,_=store.context(job)
            options=json.loads(job['chat_options']) if job['chat_options'] else dict(bot_chat.DEFAULT)
            if 'systemPrompt' not in options:
                system_prompt_id='telegram-discussion' if options['discussion'] else 'telegram-chat'
                view=bridge.local(BRIDGE,'/api/system-prompts/'+system_prompt_id)
                options.update(systemPrompt=view['text'],systemPromptRevision=view['revision'],systemPromptId=system_prompt_id)
            request_id=uuid.uuid4().hex
            if not store.update(job,state='thinking',chat_options=json.dumps(options),request_id=request_id):return
            started=time.monotonic()
            try:decision=bridge.converse(job['prompt'],history,True,options=options,request_id=request_id)
            except ApiError as error:
                logging.warning('Chat request #%s failed: HTTP %s after %.1fs',job['id'],error.status or 'connection',time.monotonic()-started)
                store.update(job,state='queued' if error.status in (None,423,429,503) else 'failed',failure_stage='chat',failure_status=error.status);return
            logging.info('Prompt revision completed in %.1fs; action=%s',time.monotonic()-started,decision.get('action'))
            if options['discussion'] or decision.get('action')=='reply':
                draft=decision.get('positivePrompt','').strip()
                store.update(job,state='answer',reply_text=decision['reply'],generated_prompt=draft if len(draft)>=30 else None);return
            store.update(job,state='queued',generated_prompt=decision['positivePrompt'],reply_text=decision['reply'],failure_stage=None,failure_status=None)
            return
        if job["mode"] == "chat" and not job["reply_notified"]:
            telegram.text(job["chat"],job["reply_text"],job["message"]);store.update(job,reply_notified=1)
        if not store.update(job,state="submitting",submitted=time.time()):return
        try:
            prompt_id=bridge.submit(job["generated_prompt"] or job["prompt"],bot_gallery.prefix(store.profile(job['chat']),job['chat'],job['id']),json.loads(job['generation']) if job['generation'] else bot_settings.default())
        except ApiError as error:
            store.update(job,allow_stop=True,state="queued" if error.status in (423,429,503) else "uncertain" if error.status is None else "failed",failure_stage='submit',failure_status=error.status);return
        store.update(job,allow_stop=True,state="watching",prompt_id=prompt_id);return
    try: item=bridge.result(job)
    except ApiError as error:
        if error.status in (404,422):store.update(job,state="failed",failure_stage='render',failure_status=error.status);return
        raise
    if item:
        store.update(job,gallery_key=bot_gallery.media_key(item))
        try: image=bridge.image(item)
        except ApiError as error:
            if error.status in (413,415):store.update(job,state="failed",failure_stage='download',failure_status=error.status);return
            raise
        relative="images/job-"+str(job["id"])+".png"
        path=ROOT/relative;path.parent.mkdir(exist_ok=True)
        temporary=path.with_suffix('.tmp');temporary.write_bytes(image);temporary.replace(path)
        if not store.update(job,state="delivering",output_path=relative):return
        bot_gallery.publish(store)
        sent=telegram.image(job['chat'],image,job['message'])
        store.update(job,state="done",result_message=sent.get("message_id") if isinstance(sent,dict) else None)
        with store.connect() as db:
            reference=json.dumps(prompt_reference(job))
            db.execute("UPDATE sessions SET reference=? WHERE chat=? AND thread=? AND reference IS ?",(reference,job["chat"],job["thread"],job["reference"]))


def worker(store, telegram):
    bridge = Bridge()
    while True:
        try:
            work_once(store, bridge, telegram)
            with store.connect() as db:store.prune_history(db)
        except Exception as error:
            # Do not log request URLs, prompts, credentials, or response bodies.
            logging.warning("Worker retry: %s", type(error).__name__)
        WAKE.wait(1.0)
        WAKE.clear()


def cancel_worker(store):
    bridge=Bridge()
    while True:
        try:
            with store.connect() as db:
                rows=db.execute("SELECT request_id FROM jobs WHERE state='thinking' AND stop_requested=1 AND request_id IS NOT NULL").fetchall()
            for row in rows:bridge.cancel_plan(row['request_id'])
        except Exception as error:logging.warning('Cancellation retry: %s',type(error).__name__)
        time.sleep(.5)


def upload_once(store,telegram):
    with store.connect() as db:
        upload=db.execute("SELECT * FROM uploads WHERE state='queued' OR (state IN ('done','failed') AND notified=0) ORDER BY id LIMIT 1").fetchone()
        if upload is None:return
        if upload['state']=='queued':db.execute("UPDATE uploads SET state='downloading' WHERE id=?",(upload['id'],))
    state=upload['state']
    if state=='queued':
        try:
            data=telegram.download(upload['file_id'])
            path=bot_gallery.save_upload(upload,store.profile(upload['chat']),data)
            state='done'
            with store.connect() as db:db.execute("UPDATE uploads SET state='done',path=? WHERE id=?",(path,upload['id']))
        except ApiError as error:
            state='queued' if error.status in (None,429,500,502,503,504) else 'failed'
            with store.connect() as db:db.execute('UPDATE uploads SET state=? WHERE id=?',(state,upload['id']))
            if state=='queued':return
        except (ValueError,OSError):
            state='failed'
            with store.connect() as db:db.execute("UPDATE uploads SET state='failed' WHERE id=?",(upload['id'],))
    if state=='done':bot_gallery.publish(store)
    if not upload['notified']:
        telegram.text(upload['chat'],'Saved in the Telegram uploads gallery.' if state=='done' else 'I could not save that image. Please send a PNG/JPEG smaller than 20 MB.',upload['message'])
        with store.connect() as db:db.execute('UPDATE uploads SET notified=1 WHERE id=?',(upload['id'],))


def upload_worker(store,telegram):
    while True:
        try:upload_once(store,telegram)
        except Exception as error:logging.warning('Upload retry: %s',type(error).__name__)
        UPLOAD_WAKE.wait(2.0);UPLOAD_WAKE.clear()


def setup():
    if (ROOT / "config.json").exists():
        print("Already configured. Use Start-Telegram-Bot.bat.")
        return
    print("First time? Open https://t.me/BotFather in Telegram, send /newbot, choose a name and a username ending in bot. Copy the token it gives you.")
    token = getpass.getpass("Paste the bot token from @BotFather (hidden): ").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
        raise RuntimeError("That does not look like a BotFather token.")
    api = Telegram(token)
    identity = api.call("getMe")
    webhook = api.call("getWebhookInfo")
    if webhook.get("url"):
        raise RuntimeError("This bot already has a webhook. Use a new BotFather bot to avoid interrupting it.")
    config = {"token_dpapi": base64.b64encode(protect(token.encode())).decode(), "pair_code": secrets.token_urlsafe(18)}
    temporary = ROOT / "config.tmp"
    temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
    temporary.replace(ROOT / "config.json")
    link = "https://t.me/" + identity["username"] + "?start=" + config["pair_code"]
    (ROOT / "Invite-Telegram.txt").write_text("Open this invitation link in Telegram and tap Start. You can share it with trusted friends:\n\n" + link + "\n", encoding="utf-8")
    print("Token saved with Windows user encryption.\nOpen this link and tap Start:\n" + link)
    print("To start the bot, run Start-Telegram-Bot.bat. To enable startup at sign-in, run Install-Task.ps1.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true")
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    if args.setup:
        setup()
        return
    config_file = ROOT / "config.json"
    if not config_file.exists():
        print("Run Setup-Telegram-Bot.bat first.")
        return
    import msvcrt
    lock = (ROOT / "bot.lock").open("a+b")
    lock.seek(0)
    if not lock.read(1):
        lock.write(b"0"); lock.flush()
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return  # A scheduled or manually started instance is already running.
    handler = RotatingFileHandler(ROOT / "bot.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(handlers=[handler], level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = json.loads(config_file.read_text(encoding="utf-8"))
    token = protect(base64.b64decode(config["token_dpapi"]), decrypt=True).decode()
    store = Store(ROOT / "queue.sqlite",owner_user_id=config.get('owner_user_id'),mini_app_url=config.get('mini_app_url'),admin_user_ids=config.get('admin_user_ids'))
    telegram = Telegram(token,store)
    store.recover()
    from mini_app import start as start_mini_app
    start_mini_app(store,token,WAKE.set,config.get('mini_app_url',''))
    threading.Thread(target=worker, args=(store, Telegram(token,store)), daemon=True).start()
    threading.Thread(target=cancel_worker,args=(store,),daemon=True).start()
    threading.Thread(target=upload_worker,args=(store,Telegram(token,store)),daemon=True).start()
    logging.info("Bot started · Mini App entry and image delivery")
    try:
        commands=[{'command':'start','description':'Open Bridge Studio'},{'command':'help','description':'How to open the Mini App'}]
        telegram.call('setMyCommands',{'commands':json.dumps(commands)})
        if store.mini_app_url:
            telegram.call('setChatMenuButton',{'menu_button':json.dumps({'type':'web_app','text':'Open app','web_app':{'url':store.mini_app_url}})})
        # Remove historical per-chat owner commands so everyone inherits the minimal menu.
        with store.connect() as db:chats=[r['chat'] for r in db.execute('SELECT chat FROM users')]
        for chat in chats:
            telegram.call('deleteMyCommands',{'scope':json.dumps({'type':'chat','chat_id':chat})})
    except ApiError: logging.warning("Could not update the commands menu")
    while True:
        try:
            updates = telegram.call("getUpdates", {"offset": store.meta("offset", 0), "timeout": 25,
                                                   "allowed_updates": json.dumps(["message","callback_query"])}, timeout=35)
            for update in updates:
                if 'callback_query' in update:
                    try:telegram.call('answerCallbackQuery',{'callback_query_id':update['callback_query']['id']})
                    except ApiError:logging.warning('Could not dismiss an image action spinner')
                answer = store.ingest(update, config["pair_code"])
                if answer:
                    try:
                        telegram.text(*answer)
                        store.acknowledge(update["update_id"],True)
                    except ApiError:
                        store.acknowledge(update["update_id"],False)
                        logging.warning("Control message delivery failed; request acknowledgement will retry if queued")
        except Exception as error:
            logging.warning("Polling retry: %s", type(error).__name__)
            time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("Could not start: " + str(error) if isinstance(error, (RuntimeError, ApiError)) else "Could not start: " + type(error).__name__)
        sys.exit(1)
