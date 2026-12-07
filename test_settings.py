import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bot
import bot_settings
from test_bot import Bridge,Telegram,message


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.patch_root=patch.object(bot,'ROOT',self.root);self.patch_root.start()
        self.patch_manifest=patch.object(bot.bot_gallery,'MANIFEST',self.root/'manifest.json');self.patch_manifest.start()
        self.fetches=[]
        self.models=[{'id':key,'label':label,'installed':key!='missing'} for key,label in
                     [('sick-ollie','Sick Ollie'),('moody','Moody'),('krea2-turbo','Krea 2 Turbo'),('missing','Missing model')]]
        self.bases=[{'id':'T2I-Lustify-P'+str(i),'baseId':key,'baseLabel':label,'label':label,'extraLoras':[],
                     'loras':[{'key':key,'strength':strength}]} for i,(key,label,strength) in enumerate([
                         ('SNOFS','SNOFS',1),('BetterNudes','BetterNudes',.8),('BloomGirls','BloomGirls',1),
                         ('NiceGirls','NiceGirls',.65),('GoodGirl','Realistic Good Girl',1)])]
        def fetch(path):
            self.fetches.append(path)
            return self.models if 'checkpoints' in path else {'bases':self.bases}
        self.catalog=bot_settings.Catalog(fetch)
        self.store=bot.Store(self.root/'jobs.sqlite',owner_user_id=10,catalog=self.catalog)
        with self.store.connect() as db:
            db.executemany('INSERT INTO users(user,chat) VALUES(?,?)',[(10,10),(20,20)])
        self.offset=100;self.bridge=Bridge();self.telegram=Telegram()

    def tearDown(self):
        self.patch_manifest.stop();self.patch_root.stop();self.temp.cleanup()

    def send(self,text,user=10):
        self.offset+=1
        return self.store.ingest(message(self.offset,user,user,text),'secret')

    def choose(self,action,user=10,chat=None,kind='private',username=None):
        self.offset+=1
        update={'update_id':self.offset,'callback_query':{'id':str(self.offset),'from':{'id':user,'username':username},
            'message':{'message_id':900,'chat':{'id':chat or user,'type':kind}},'data':'settings:'+action}}
        return self.store.ingest(update,'secret')

    def preferences(self,store=None,user=10):
        store=store or self.store
        with store.connect() as db:return store.generation(db,user)

    def test_settings_button_and_panel_are_owner_only(self):
        self.assertTrue(self.store.is_owner(10));self.assertFalse(self.store.is_owner(20))
        self.assertIn('Image settings',bot.keyboard('chat',self.store.is_owner(10)))
        self.assertNotIn('Image settings',bot.keyboard('chat',self.store.is_owner(20)))
        panel=self.send('/settings')[1]
        self.assertIsInstance(panel,bot_settings.Panel)
        self.assertIn('Sick Ollie',panel.text)
        self.assertIn('not available',self.send('/settings',20)[1])
        self.assertIsNone(self.store.next());self.assertFalse(self.fetches)

    def test_callback_permissions_cannot_be_spoofed_by_username_or_chat(self):
        denied=self.choose('model:moody',user=20,username='twodaystwodies')
        self.assertIn('not available',denied[1])
        self.assertIsNone(self.choose('model:moody',user=10,chat=20))
        self.assertIsNone(self.choose('model:moody',user=10,kind='group'))
        self.assertFalse(self.fetches)
        self.assertEqual(self.preferences()['model'],'sick-ollie')
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM generation_settings').fetchone()[0],0)

    def test_owner_choices_persist_and_do_not_change_friends_defaults(self):
        self.choose('model:moody');self.choose('workflow:T2I-Lustify-P0')
        loaded=bot.Store(self.store.path,owner_user_id=10,catalog=self.catalog)
        self.assertEqual(self.preferences(loaded)['model'],'moody')
        self.assertEqual(self.preferences(loaded)['loraWeights'],{'SNOFS':1})
        self.assertEqual(self.preferences(loaded,user=20),bot_settings.default())
        self.send('/new')
        self.assertEqual(self.preferences()['model'],'moody')

    def test_unavailable_models_and_arbitrary_effect_routes_are_rejected(self):
        self.choose('model:missing');self.choose('workflow:T2I-Lustify-Arbitrary-Effect')
        self.choose('model:../outside')
        self.assertEqual(self.preferences(),bot_settings.default())
        picker=self.choose('models')[1]
        self.assertNotIn('Missing model',picker.markup())
        for row in picker.buttons:
            for _,data in row:self.assertLessEqual(len(data.encode()),64)

    def test_jobs_snapshot_choices_and_friend_uses_original_recipe(self):
        self.choose('model:moody');self.choose('workflow:T2I-Lustify-P0')
        self.send('A blue teapot');first=self.store.next()
        self.send('A red teapot',20)
        self.choose('model:krea2-turbo');self.choose('workflow:T2I-Lustify-P2')
        self.send('A green teapot')
        self.bridge.ready=True
        for _ in range(6):bot.work_once(self.store,self.bridge,self.telegram)
        calls=self.bridge.calls
        self.assertEqual([(c['checkpointPreset'],c['workflow']) for c in calls],[
            ('moody','T2I-Lustify-P0'),('sick-ollie','T2I-Lustify-P4'),('krea2-turbo','T2I-Lustify-P2')])
        self.assertEqual(calls[0]['loraWeights'],{'SNOFS':1})
        self.assertNotIn('rggl',calls[0]['positivePrompt']);self.assertIn('rggl',calls[1]['positivePrompt'])
        self.assertEqual(calls[2]['loraWeights'],{'BloomGirls':1})
        self.assertEqual(json.loads(first['generation'])['model'],'moody')

    def test_chat_revision_uses_queued_settings_not_later_changes(self):
        self.choose('model:moody');self.choose('workflow:T2I-Lustify-P3')
        self.send('/chat A blue teapot on a wooden table.')
        self.choose('model:krea2-turbo')
        self.bridge.converse=lambda *args,**kwargs:dict(action='generate',reply='Preparing the scene.',positivePrompt='A blue teapot on a wooden table in soft window light.')
        bot.work_once(self.store,self.bridge,self.telegram);bot.work_once(self.store,self.bridge,self.telegram)
        self.assertEqual(self.bridge.calls[0]['checkpointPreset'],'moody')
        self.assertEqual(self.bridge.calls[0]['loraWeights'],{'NiceGirls':.65})
        self.assertEqual(self.store.mode(10),'chat')

    def test_legacy_queued_job_keeps_original_defaults(self):
        self.send('A blue teapot');job=self.store.next()
        with self.store.connect() as db:db.execute('UPDATE jobs SET generation=NULL WHERE id=?',(job['id'],))
        self.choose('model:moody')
        bot.work_once(self.store,self.bridge,self.telegram)
        self.assertEqual(self.bridge.calls[0]['checkpointPreset'],'sick-ollie')

    def test_alternate_base_does_not_add_anatomy_trigger_list(self):
        self.bases[1]['triggerWords']=['shaved pussy','anus','hairy pussy']
        self.choose('workflow:T2I-Lustify-P1')
        result=bot.payload('A fully clothed adult in a green sweater.',generation=self.preferences())
        self.assertEqual(result['positivePrompt'],'A fully clothed adult in a green sweater.')
        self.assertEqual(result['loraWeights'],{'BetterNudes':.8})

    def test_settings_panel_edits_and_does_not_generate(self):
        panel=self.choose('models')[1]
        api=bot.Telegram('test',self.store)
        with patch.object(api,'call',return_value={'message_id':900}) as call:
            api.text(10,panel)
        self.assertEqual(call.call_args.args[0],'editMessageText')
        self.assertEqual(call.call_args.args[1]['message_id'],900)
        self.assertIsNone(self.store.next())

    def test_generate_again_uses_owners_current_generation_choices(self):
        self.send('A blue teapot');job=self.store.next()
        self.store.update(job,state='done',output_path='images/teapot.png',result_message=999)
        self.choose('model:moody');self.choose('workflow:T2I-Lustify-P0')
        self.offset+=1
        event={'update_id':self.offset,'callback_query':{'id':str(self.offset),'from':{'id':10},
            'message':{'message_id':999,'chat':{'id':10,'type':'private'}},'data':f'image:again:{job["id"]}'}}
        self.store.ingest(event,'secret')
        bot.work_once(self.store,self.bridge,self.telegram)
        self.assertEqual(self.bridge.calls[0]['checkpointPreset'],'moody')
        self.assertEqual(self.bridge.calls[0]['workflow'],'T2I-Lustify-P0')

    def test_result_caption_uses_saved_request_recipe(self):
        self.choose('model:moody');self.choose('workflow:T2I-Lustify-P2')
        self.send('A blue teapot');job=self.store.next()
        self.store.update(job,state='delivering')
        api=bot.Telegram('test',self.store)
        with patch.object(api,'call',return_value={'message_id':42}) as call:api.image(10,b'png',job['message'])
        caption=call.call_args.args[1]['caption']
        self.assertIn('Moody',caption);self.assertIn('BloomGirls',caption)
        self.assertNotIn('Realistic Good Girl',caption)


if __name__=='__main__':unittest.main()
