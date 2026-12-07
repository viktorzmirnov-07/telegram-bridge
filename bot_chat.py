"""Telegram chat controls. Image and LoRA permissions remain in Store."""
import json
import re
from bot_settings import Panel

MODEL = 'ministral-14b'
MODELS = {MODEL}
DEFAULT = {'promptModel':MODEL, 'reasoning':False, 'discussion':False}
PENDING = "('queued','thinking','answer','submitting','watching','delivering')"


class Controls:
    def __init__(self, store, fetch):
        self.store, self.fetch = store, fetch

    def read(self, db, chat):
        row=db.execute('SELECT template FROM chat_preferences WHERE chat=?',(chat,)).fetchone()
        return self.normalize({**DEFAULT, **(json.loads(row[0]) if row else {})})

    def models(self):
        return [m for m in self.fetch('/api/image-chat-models') if m['id'] in MODELS]

    @staticmethod
    def normalize(value):
        value={**value,'promptModel':value.get('promptModel') if value.get('promptModel') in MODELS else MODEL}
        return value

    def save(self, db, chat, value):
        value=self.normalize(value)
        db.execute('INSERT INTO chat_preferences(chat,template) VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET template=excluded.template',(chat,json.dumps(value)))

    def panel(self, current, message_id=None, models=False):
        if models:
            options=self.models()
            rows=[[(('✓ ' if m['id']==current['promptModel'] else '')+m['label'],'chatctl:model:'+m['id'])] for m in options if m['directAvailable'] or m['reasoningAvailable']]
            rows.append([('‹ Chat controls','chatctl:home')])
            return Panel('Choose the text model used to discuss and revise prompts.',rows,message_id)
        return Panel('💬 Chat controls\n\nMode: '+('Discussion — revise a draft without generating' if current['discussion'] else 'Auto generate — revise and generate')+
                     '\nText model: '+current['promptModel']+'\nReasoning: '+('On' if current['reasoning'] else 'Off')+
                     '\n\nGenerate uses the saved draft directly. Stop cancels only the current request. Separate Telegram system prompts are editable in Bridge Settings, with a snapshot saved for each request.',
                     [[('Discussion' if not current['discussion'] else 'Auto generate','chatctl:mode')],
                      [('Text model','chatctl:models'),('Reasoning '+('On' if current['reasoning'] else 'Off'),'chatctl:reasoning')],
                      [('Current prompt','chatctl:current'),('Retry failed request','chatctl:retry')],
                      [('Done','chatctl:done')]],message_id)

    def current(self, db, chat, session):
        next_id=db.execute('SELECT coalesce(max(id),0)+1 FROM jobs').fetchone()[0]
        history,_=self.store.context(dict(chat=chat,thread=session['thread'],reference=session['reference'],id=next_id))
        return next((item['currentScenePrompt'] for item in reversed(history) if item.get('currentScenePrompt')),None)

    def new(self, db, chat):
        # Never reuse an old thread number after navigating history.
        thread=db.execute('SELECT max(n)+1 FROM (SELECT thread n FROM sessions WHERE chat=? UNION ALL SELECT thread n FROM jobs WHERE chat=?)',(chat,chat)).fetchone()[0] or 1
        db.execute("UPDATE sessions SET thread=?,reference=NULL,mode='chat' WHERE chat=?",(thread,chat))
        db.execute('DELETE FROM lora_selections WHERE chat=?',(chat,))
        self.store.prune_history(db)
        return 'Chat cleared. Send a new scene or idea. Images remain in Gallery → Bot chats, in your album. Pending requests will finish separately, then their conversation text will be cleared.'

    def stop(self, db, chat, session):
        row=db.execute(f"SELECT id,state,stop_requested FROM jobs WHERE chat=? AND thread=? AND state IN {PENDING} ORDER BY CASE WHEN state='queued' THEN 1 ELSE 0 END,id LIMIT 1",(chat,session['thread'])).fetchone()
        if not row:return 'No active request in this scene.'
        db.execute('UPDATE jobs SET stop_requested=1 WHERE id=?',(row['id'],))
        return f"Stopping request #{row['id']}. Other queued requests will continue."

    def command(self, db, chat, session, command):
        if command in ('/new','/clear'):return self.new(db,chat)
        if command=='/stop':return self.stop(db,chat,session)
        if command=='/scenes':return 'Saved chat history is disabled. Your generated images are kept in Gallery → Bot chats, grouped by user.'
        if command=='/retry':return self.retry(db,chat,session)
        current=self.read(db,chat)
        if command in ('/discuss','/auto'):
            current['discussion']=command=='/discuss';self.save(db,chat,current)
            db.execute("UPDATE sessions SET mode='chat' WHERE chat=?",(chat,))
            return self.mode_text(current)
        return self.panel(current)

    @staticmethod
    def mode_text(current):
        return ('💬 Discussion\n\nDiscuss an idea or send feedback to revise the saved draft. No image is generated until you tap Generate.' if current['discussion'] else '💬 Chat · Auto generate\n\nSend a scene, then feedback. Each message revises the saved prompt and generates a new KREA 2 image.')+'\n\nChat controls: text model, reasoning and mode. New chat / Clear chat: reset the conversation while keeping your gallery images.'

    def callback(self, db, chat, session, action, message_id):
        current=self.read(db,chat)
        if action=='new':return self.new(db,chat)
        if action=='retry':return self.retry(db,chat,session)
        if action=='current':return '📄 Current prompt\n\n'+(self.current(db,chat,session) or 'No draft yet. Send a starting scene.')
        if action.startswith(('scenes:','scene:')):return 'Saved chat history is disabled. Images remain in your gallery album.'
        if action=='mode':
            current['discussion']=not current['discussion']
            db.execute("UPDATE sessions SET mode='chat' WHERE chat=?",(chat,))
            self.save(db,chat,current)
            return self.mode_text(current)
        elif action=='models':return self.panel(current,message_id,models=True)
        elif action=='reasoning' or re.fullmatch(r'model:[a-z0-9-]{1,32}',action):
            identity=action[6:] if action.startswith('model:') else current['promptModel']
            option=next((m for m in self.models() if m['id']==identity),None)
            if not option:return Panel('That text model is unavailable.',[[('‹ Chat controls','chatctl:home')]],message_id)
            reasoning=not current['reasoning'] if action=='reasoning' else current['reasoning']
            if not option['reasoningAvailable'] and reasoning:
                if action=='reasoning':return Panel('Reasoning is unavailable for this model. Choose a reasoning-capable model first.',[[('Text models','chatctl:models')]],message_id)
                reasoning=False
            if not reasoning and not option['directAvailable']:reasoning=True
            current.update(promptModel=identity,reasoning=reasoning)
        elif action=='done':return Panel('Chat controls saved.',[],message_id)
        self.save(db,chat,current)
        return self.panel(current,message_id)

    def retry(self, db, chat, session):
        job=db.execute('SELECT * FROM jobs WHERE chat=? AND thread=? ORDER BY id DESC LIMIT 1',(chat,session['thread'])).fetchone()
        if not job or job['state']!='failed' or job['prompt_id'] or job['stop_requested'] or job['failure_stage'] not in ('chat','submit'):
            return 'There is no safely retryable last request. Unconfirmed submissions cannot be retried automatically; check Bridge before sending another request.'
        db.execute("UPDATE jobs SET state='queued',notified=0,failure_status=NULL,acknowledged=1 WHERE id=?",(job['id'],))
        return f"Retrying request #{job['id']} with its saved prompt and settings."
