import hashlib,hmac,json,tempfile,time,unittest,uuid
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch
from aiohttp.test_utils import TestClient,TestServer
import bot,bot_settings,bot_gallery,mini_app

TOKEN='test-token-never-used-with-telegram'
def signed(user=10,stamp=None):
    data={'user':json.dumps({'id':user,'first_name':'Owner' if user==10 else 'Friend'}),'auth_date':str(int(stamp or time.time()))}
    secret=hmac.new(b'WebAppData',TOKEN.encode(),hashlib.sha256).digest()
    data['hash']=hmac.new(secret,'\n'.join(k+'='+v for k,v in sorted(data.items())).encode(),hashlib.sha256).hexdigest()
    return urlencode(data)

class Fixture:
    def setup_fixture(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.patches=[patch.object(bot_gallery,'OUTPUT',self.root/'gallery'),patch.object(bot_gallery,'MANIFEST',self.root/'manifest.json'),patch.object(bot,'ROOT',self.root),patch.object(mini_app,'ROOT',self.root),patch.object(mini_app,'SOURCE_DIR',self.root)]
        for p in self.patches:p.start()
        (self.root/'miniapp').mkdir();(self.root/'miniapp/index.html').write_text('<h1>Bridge Studio</h1>')
        self.models=[dict(id='qwen3-vl-4b',label='Fast',directAvailable=True,reasoningAvailable=False),dict(id='ministral-14b',label='Reasoning',directAvailable=True,reasoningAvailable=True)]
        def fetch(path):
            if path=='/api/t2i-checkpoints':return [dict(id='sick-ollie',label='Sick Ollie',installed=True),dict(id='turbo',label='Turbo',installed=True)]
            if path=='/api/t2i-extra-loras':return [dict(key='Style',label='Style',strength=1,installed=True,triggerWords=[])]
            return {'bases':[dict(id='T2I-Lustify-P4',baseId='GoodGirl',baseLabel='Realistic Good Girl',label='Realistic Good Girl',extraLoras=[],loras=[dict(key='GoodGirl',strength=1)])],'effects':[],'options':[]}
        self.store=bot.Store(self.root/'test.sqlite',owner_user_id=10,catalog=bot_settings.Catalog(fetch))
        self.store.chat_controls.fetch=lambda path:self.models
        with self.store.connect() as db:
            for user in (10,20):
                db.execute('INSERT INTO users(user,chat) VALUES(?,?)',(user,user));db.execute("INSERT INTO sessions(chat,mode) VALUES(?,'chat')",(user,))
        self.service=mini_app.Service(self.store,TOKEN)
    def cleanup_fixture(self):
        for p in reversed(self.patches):p.stop()
        self.tmp.cleanup()
    def send(self,chat=10,text='A blue teapot on a table.',**extra):
        return self.service.send(chat,dict(thread=self.service.state(chat)['thread'],message=text,requestKey=str(uuid.uuid4()),**extra))

class MiniAppTests(Fixture,unittest.TestCase):
    def setUp(self):self.setup_fixture()
    def tearDown(self):self.cleanup_fixture()
    def test_runtime_status_cached_and_sanitized(self):
        calls=[]
        def fetch(path):
            calls.append(path);return dict(state='starting',message='private details',ready=False)
        self.store.chat_controls.fetch=fetch
        value=self.service.runtime(10)
        self.assertEqual(value['state'],'starting');self.assertNotIn('private',value['message'])
        self.assertEqual(self.service.runtime(20),value);self.assertEqual(calls,['/api/comfy/status'])
        self.service.runtime_checked=0
        def fail(path):raise ConnectionError('private internal error')
        self.store.chat_controls.fetch=fail
        self.assertEqual(self.service.runtime(10)['state'],'unavailable')
    def test_telegram_signature_age_and_invitation(self):
        session=self.service.login(signed());self.assertEqual(self.service.authenticate(session),10)
        for value in (signed().replace('Owner','Hacker'),signed(stamp=time.time()-4000),signed(stamp=time.time()+500),signed()+'&user=duplicate'):
            with self.assertRaises(mini_app.Problem):self.service.login(value)
        with self.assertRaises(mini_app.Problem):self.service.login(signed(99))
        with self.assertRaises(mini_app.Problem):self.service.authenticate('forged')
    def test_revoked_user_loses_existing_session(self):
        session=self.service.login(signed())
        with self.store.connect() as db:db.execute('DELETE FROM users WHERE user=10')
        with self.assertRaises(mini_app.Problem):self.service.authenticate(session)
    def test_sessions_survive_restart(self):
        session=self.service.login(signed())
        self.assertEqual(mini_app.Service(self.store,TOKEN).authenticate(session),10)
    def test_send_is_idempotent_and_keeps_telegram_offset(self):
        data=dict(thread=0,message='A scene',requestKey=str(uuid.uuid4()))
        first=self.service.send(10,data);self.assertEqual(first,self.service.send(10,data))
        with self.assertRaises(mini_app.Problem):self.service.send(10,{**data,'message':'Changed'})
        self.assertIsNone(self.store.meta('offset'))
        self.assertEqual(self.store.next()['origin'],'miniapp');self.assertLess(self.store.next()['update_id'],0)
    def test_owner_only_settings_enforced_without_ui(self):
        for data in ({'image':{'model':'turbo'}},{'loras':{'Style':1}},{'promptModel':'ministral-14b'},{'reasoning':True}):
            with self.assertRaises(mini_app.Problem) as error:self.service.settings(20,data)
            self.assertEqual(error.exception.status,403)
        self.assertNotIn('image',self.service.state(20));self.assertNotIn('images',self.service.catalog(20));self.assertNotIn('loras',self.service.catalog(20))
        self.service.settings(10,{'image':{'model':'turbo','aspectRatio':'16:9','quality':1536},'loras':{'Style':.7}})
        self.send();self.send(20)
        with self.store.connect() as db:rows=db.execute('SELECT generation FROM jobs ORDER BY id').fetchall()
        owner,friend=[json.loads(r[0]) for r in rows]
        self.assertEqual((owner['model'],owner['width'],owner['height']),('turbo',2048,1152));self.assertEqual(owner['loraChoices'],{'Style':.7})
        self.assertEqual(friend,bot_settings.default())
    def test_additional_admin_grants_controls_without_owner_or_cross_user_access(self):
        self.store.admin_user_ids.add(20)
        self.assertTrue(self.store.is_admin(20));self.assertFalse(self.store.is_owner(20))
        self.assertFalse(self.store.is_admin(10,user=20))
        state=self.service.state(20);self.assertTrue(state['owner']);self.assertTrue(state['canSwitchRole'])
        self.service.settings(20,{'image':{'model':'turbo','quality':1536},'loras':{'Style':.5},'reasoning':True})
        self.send(20)
        with self.store.connect() as db:
            options=json.loads(db.execute('SELECT generation FROM jobs WHERE chat=20').fetchone()[0])
        self.assertEqual(options['model'],'turbo');self.assertEqual(options['loraChoices'],{'Style':.5})
        self.assertEqual(self.service.state(10)['image']['model'],bot_settings.default()['model'])
        self.assertEqual(self.service.state(10)['turns'],[])
        with self.assertRaises(mini_app.Problem):self.service.media(20,999)
        self.service.role(20,{'admin':False});self.assertFalse(self.service.state(20)['owner'])
        self.assertFalse(self.service.state(20)['canChooseModel'])
        self.assertEqual(self.service.catalog(20)['models'],[])
        with self.assertRaises(mini_app.Problem):self.service.settings(20,{'reasoning':False})
        self.service.role(20,{'admin':True});self.assertTrue(self.service.state(20)['owner'])
        self.store.admin_user_ids.remove(20)
        self.assertFalse(self.service.state(20)['canSwitchRole'])
        with self.assertRaises(mini_app.Problem):self.service.role(20,{'admin':True})
        with self.assertRaises(mini_app.Problem):self.service.settings(20,{'reasoning':False})

    def test_owner_user_mode_persists_and_uses_regular_generation(self):
        self.service.settings(10,{'image':{'model':'turbo','quality':1536},'loras':{'Style':.7}})
        state=self.service.role(10,{'admin':False})
        self.assertFalse(state['owner']);self.assertTrue(state['canSwitchRole'])
        self.assertNotIn('image',state);self.assertTrue(state['canChooseModel']);self.assertTrue(self.service.catalog(10)['models'])
        self.service.settings(10,{'promptModel':'ministral-14b','reasoning':True})
        self.assertTrue(self.service.state(10)['reasoning'])
        restarted=mini_app.Service(self.store,TOKEN)
        self.assertFalse(restarted.state(10)['owner'])
        for data in ({'image':{'model':'turbo'}},{'loras':{}}):
            with self.assertRaises(mini_app.Problem) as error:self.service.settings(10,data)
            self.assertEqual(error.exception.status,403)
        self.service.settings(10,{'mode':'prompt'});self.send()
        with self.store.connect() as db:
            generation=json.loads(db.execute('SELECT generation FROM jobs ORDER BY id DESC LIMIT 1').fetchone()[0])
        self.assertEqual(generation,bot_settings.default())
        restored=self.service.role(10,{'admin':True})
        self.assertTrue(restored['owner']);self.assertEqual(restored['image']['model'],'turbo')
        self.assertEqual(restored['image']['quality'],1536)
        self.assertFalse(self.service.state(20)['canSwitchRole'])
        for data in ({'admin':True},{'admin':False}):
            with self.assertRaises(mini_app.Problem) as error:self.service.role(20,data)
            self.assertEqual(error.exception.status,403)
        with self.assertRaises(mini_app.Problem):self.service.role(10,{'admin':'false'})

    def test_retired_mistral_small_selection_is_unavailable(self):
        self.models.append(dict(id='mistral-small-24b',label='Mistral Small 24B',directAvailable=True,reasoningAvailable=False))
        with self.assertRaises(mini_app.Problem):self.service.settings(10,{'promptModel':'mistral-small-24b','reasoning':False})
        self.assertEqual(self.service.state(10)['promptModel'],'ministral-14b')
        self.send()
        with self.store.connect() as db:
            options=json.loads(db.execute('SELECT chat_options FROM jobs ORDER BY id DESC LIMIT 1').fetchone()[0])
        self.assertEqual(options['promptModel'],'ministral-14b');self.assertFalse(options['reasoning'])
        self.assertEqual(self.service.state(20)['promptModel'],'ministral-14b')
        self.service.settings(10,{'reasoning':True})
        with self.assertRaises(mini_app.Problem):self.service.settings(20,{'promptModel':'mistral-small-24b','reasoning':False})

    def test_retired_nymphaea_preferences_migrate_before_snapshot(self):
        self.models.append(dict(id='nymphaea-14b',label='Nymphaea 14B',directAvailable=True,reasoningAvailable=False))
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO chat_preferences(chat,template) VALUES(?,?)',(10,json.dumps({'promptModel':'nymphaea-14b','reasoning':False})))
        self.assertEqual(self.service.state(10)['promptModel'],'ministral-14b')
        self.send()
        with self.store.connect() as db:
            options=json.loads(db.execute('SELECT chat_options FROM jobs ORDER BY id DESC LIMIT 1').fetchone()[0])
        self.assertEqual(options['promptModel'],'ministral-14b');self.assertFalse(options['reasoning'])
        self.assertEqual(self.service.state(20)['promptModel'],'ministral-14b')
        self.service.settings(10,{'reasoning':True})
        with self.assertRaises(mini_app.Problem):self.service.settings(20,{'promptModel':'nymphaea-14b','reasoning':False})

    def test_retired_gemma_preference_migrates(self):
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO chat_preferences(chat,template) VALUES(?,?)',(10,json.dumps({'promptModel':'gemma3-12b','reasoning':True})))
        state=self.service.state(10)
        self.assertEqual(state['promptModel'],'ministral-14b');self.assertTrue(state['reasoning'])

    def test_model_reasoning_and_mode_snapshot(self):
        self.service.settings(10,{'promptModel':'ministral-14b','reasoning':True,'mode':'discuss'});self.send(10)
        self.service.settings(10,{'reasoning':False,'mode':'auto'})
        options=json.loads(self.store.next()['chat_options']);self.assertTrue(options['discussion']);self.assertTrue(options['reasoning'])
        with self.assertRaises(mini_app.Problem):self.service.settings(10,{'promptModel':'qwen3-vl-4b'})
        self.assertEqual([m['id'] for m in self.service.catalog(10)['models']],['ministral-14b'])
        self.assertEqual(self.service.catalog(20)['models'],[])
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO chat_preferences(chat,template) VALUES(?,?)',(20,json.dumps({'promptModel':'qwen3-vl-4b','reasoning':False})))
        self.service.settings(20,{'mode':'discuss'});self.send(20)
        with self.store.connect() as db:
            options=json.loads(db.execute('SELECT chat_options FROM jobs WHERE chat=20').fetchone()[0])
        self.assertEqual(options['promptModel'],'ministral-14b')
        self.assertTrue(options['discussion'])
    def test_generate_skips_model_and_rejects_pending_or_unsent_changes(self):
        self.send();job=self.store.next();self.store.update(job,state='done',generated_prompt='A blue teapot beside a window, in warm afternoon light.')
        self.send(text='',generateNow=True)
        queued=self.store.next();self.assertEqual(queued['generated_prompt'],'A blue teapot beside a window, in warm afternoon light.')
        with self.assertRaises(mini_app.Problem):self.send(text='',generateNow=True)
        with self.assertRaises(mini_app.Problem):self.send(text='change',generateNow=True)
    def test_stop_is_exact_user_and_request(self):
        one=self.send();two=self.send();friend=self.send(20)
        with self.assertRaises(mini_app.Problem):self.service.action(20,'stop',{'thread':0,'id':one['id']})
        self.service.action(10,'stop',{'thread':0,'id':one['id']})
        with self.store.connect() as db:self.assertEqual([r[0] for r in db.execute('SELECT stop_requested FROM jobs ORDER BY id')],[1,0,0])
    def test_clear_preserves_images_and_disables_stale_send(self):
        self.send();job=self.store.next();path=bot_gallery.OUTPUT/'Images/a.png';path.parent.mkdir(parents=True);path.write_bytes(b'original')
        self.store.update(job,state='done',gallery_key='Images/a.png',output_path='images/a.png',generated_prompt='A ceramic teapot beside a window in warm daylight.');bot_gallery.publish(self.store)
        self.service.action(10,'clear',{'thread':0})
        self.assertEqual(self.service.state(10)['turns'],[]);self.assertEqual(len(self.service.gallery(10)),1);self.assertEqual(self.service.gallery(20),[])
        self.assertEqual(self.service.media(10,job['id']).read_bytes(),b'original')
        with self.assertRaises(mini_app.Problem):self.service.media(20,job['id'])
        with self.assertRaises(mini_app.Problem):self.service.send(10,dict(thread=0,message='stale',requestKey=str(uuid.uuid4())))
    def test_image_versions_change_and_missing_files_are_not_relisted(self):
        path=bot_gallery.OUTPUT/'Images/version.png';path.parent.mkdir(parents=True);path.write_bytes(b'one')
        first=self.service.image_url(1,'Images/version.png')
        path.write_bytes(b'replacement image')
        self.assertNotEqual(first,self.service.image_url(1,'Images/version.png'))
        path.unlink();self.assertIsNone(self.service.image_url(1,'Images/version.png'))
        self.assertIsNone(self.service.image_url(1,'../outside.png'))

    def test_payload_limits_and_arbitrary_settings_rejected(self):
        with self.assertRaises(mini_app.Problem):self.send(text='x'*8001)
        with self.assertRaises(mini_app.Problem):self.service.settings(20,{'owner':True})
        for i in range(10):self.send()
        with self.assertRaises(mini_app.Problem) as error:self.send()
        self.assertEqual(error.exception.status,429)
    def test_miniapp_delivery_omits_invalid_reply_message_and_progress_spam(self):
        from test_bot import Telegram,Bridge
        self.service.settings(10,{'mode':'prompt'});self.send()
        telegram=Telegram();bridge=Bridge();bot.work_once(self.store,bridge,telegram)
        self.assertEqual(telegram.texts,[])
        transport=bot.Telegram('fake-token')
        with patch.object(transport,'call',return_value={}) as call:
            transport.image(10,b'png',0);self.assertNotIn('reply_parameters',call.call_args.args[1])

class MiniAppHttpTests(Fixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_fixture();self.client=TestClient(TestServer(mini_app.application(self.service,'https://app.test',secure=False)));await self.client.start_server()
    async def asyncTearDown(self):await self.client.close();self.cleanup_fixture()
    async def test_http_boundary_and_auth(self):
        response=await self.client.get('/');self.assertEqual(response.status,200)
        response=await self.client.get('/api/state');self.assertEqual(response.status,401)
        response=await self.client.get('/api/runtime');self.assertEqual(response.status,401)
        response=await self.client.post('/api/login',json={'initData':signed()});self.assertEqual(response.status,403)
        headers={'X-Mini-App':'1','Origin':'https://evil.test'}
        response=await self.client.post('/api/login',json={'initData':signed()},headers=headers);self.assertEqual(response.status,403)
        headers['Origin']='https://app.test'
        response=await self.client.post('/api/login',json={'initData':signed()},headers=headers);self.assertEqual(response.status,200)
        auth=await response.json();self.assertTrue(auth['session']);self.assertRegex(auth['cacheScope'],r'^[a-f0-9]{64}$');
        second=await self.client.post('/api/login',json={'initData':signed()},headers=headers);self.assertEqual((await second.json())['cacheScope'],auth['cacheScope'])
        friend=await self.client.post('/api/login',json={'initData':signed(20)},headers=headers);self.assertNotEqual((await friend.json())['cacheScope'],auth['cacheScope'])
        self.assertIn('HttpOnly',response.headers['Set-Cookie'])
        response=await self.client.get('/api/state',headers={'Authorization':'Bearer '+auth['session']});self.assertEqual(response.status,200)
        response=await self.client.get('/api/runtime',headers={'Authorization':'Bearer '+auth['session']});self.assertEqual(response.status,200)
        self.assertEqual((await response.json())['state'],'unavailable')
        for path in ('/config.json','/queue.sqlite','/api/queue-text','/api/system-prompts'):
            response=await self.client.get(path);self.assertEqual(response.status,404)

if __name__=='__main__':unittest.main()
