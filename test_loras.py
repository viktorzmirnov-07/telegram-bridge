import json
import unittest
from unittest.mock import patch

import bot
import bot_loras
import bot_settings
from test_bot import message,callback
import test_settings as fixtures


class LoRATests(unittest.TestCase):
    setUpBase=fixtures.SettingsTests.setUp
    tearDown=fixtures.SettingsTests.tearDown
    send=fixtures.SettingsTests.send
    choose=fixtures.SettingsTests.choose
    preferences=fixtures.SettingsTests.preferences

    def setUp(self):
        self.setUpBase()
        self.effects=[{'key':key,'lora':{'key':key,'filename':key+'.safetensors','strength':strength},'triggerWords':triggers}
                      for key,strength,triggers in [('Cutifier',1,[]),('Lipstick',1.5,['d33p']),('Mood',.8,['happy','quiet'])]]
        self.extras=[dict(key=key,label=label,strength=strength,installed=installed,triggerWords=triggers) for key,label,strength,installed,triggers in [
            ('GoodGirl','Realistic Good Girl',1,True,['rggl']),('SNOFS','SNOFS',1,True,[]),
            ('RealismEngine','Realism Engine',.9,True,[]),('BloomGirls','BloomGirls',1,True,['bl00m']),
            ('CameraZoom','Camera zoom',0,True,[]),('Missing','Not installed',1,False,[])]]
        self.routes=[[base['id']+f'-E{mask}',index,mask] for index,base in enumerate(self.bases) for mask in range(1,8) if mask!=3]
        def fetch(path):
            self.fetches.append(path)
            if 'checkpoints' in path:return self.models
            if 'extra-loras' in path:return self.extras
            return dict(bases=self.bases,effects=self.effects,options=self.routes)
        self.catalog.fetch=fetch
        self.store.loras=bot_loras.Catalog(self.catalog,installed=lambda filename:True)

    def state(self,scope=None):
        with self.store.connect() as db:
            return self.store.lora_state(db,10,scope or self.store.mode(10))

    def pick(self,action,key='0',user=10,chat=None,kind='private',token=None):
        token=token or self.state()['token'];self.offset+=1
        update={'update_id':self.offset,'callback_query':{'id':str(self.offset),'from':{'id':user,'username':'twodaystwodies'},
            'message':{'message_id':900,'chat':{'id':chat or user,'type':kind}},'data':f'loras:{token}:{action}:{key}'}}
        return self.store.ingest(update,'secret')

    def queued(self):
        with self.store.connect() as db:return [dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY id')]

    def test_owner_only_picker_and_callback_authorization(self):
        self.assertIn('LoRAs',bot.keyboard('prompt',True));self.assertNotIn('LoRAs',bot.keyboard('prompt',False))
        self.assertIn('not available',self.send('/loras',20)[1]);self.assertFalse(self.fetches)
        self.assertIn('not available',self.pick('toggle','RealismEngine',user=20,token='12345678')[1])
        self.assertIsNone(self.pick('toggle','RealismEngine',user=10,chat=20,token='12345678'))
        self.assertIsNone(self.pick('toggle','RealismEngine',kind='group',token='12345678'))
        self.assertFalse(self.fetches)
        panel=self.send('🧩 LoRAs')[1]
        self.assertIsInstance(panel,bot_settings.Panel);self.assertIn('next Prompt',panel.text)
        self.assertNotIn('Not installed',panel.markup())
        self.assertIsNone(self.store.next())

    def test_prompt_selection_is_consumed_once_and_job_is_snapshot(self):
        self.send('/loras');old=self.state()['token']
        self.pick('toggle','RealismEngine');self.pick('up','RealismEngine')
        self.send('A blue teapot')
        first=self.queued()[0];generation=json.loads(first['generation'])
        self.assertEqual(generation['additionalLoras'],['RealismEngine'])
        self.assertEqual(generation['loraWeights']['RealismEngine'],1)
        self.assertEqual(json.loads(self.state()['choices']),{})
        self.assertNotEqual(self.state()['token'],old)
        self.assertIn('earlier prompt',self.pick('toggle','RealismEngine',token=old)[1])
        self.send('A red teapot');self.pick('toggle','CameraZoom')
        self.bridge.ready=True
        for _ in range(4):bot.work_once(self.store,self.bridge,self.telegram)
        self.assertEqual(self.bridge.calls[0]['additionalLoras'],['RealismEngine'])
        self.assertEqual(self.bridge.calls[1]['additionalLoras'],[])

    def test_chat_persists_restarts_and_new_chat_clears_not_base_settings(self):
        self.choose('model:moody');self.send('/chat');self.pick('toggle','RealismEngine')
        self.send('A blue teapot');self.send('warmer light')
        for job in self.queued():self.assertEqual(json.loads(job['generation'])['additionalLoras'],['RealismEngine'])
        loaded=bot.Store(self.store.path,owner_user_id=10,catalog=self.catalog)
        with loaded.connect() as db:self.assertEqual(json.loads(loaded.lora_state(db,10,'chat')['choices']),{'RealismEngine':.9})
        old=self.state()['token'];self.send('/new')
        self.assertIn('earlier prompt',self.pick('up','RealismEngine',token=old)[1])
        self.assertEqual(json.loads(self.state()['choices']),{});self.assertEqual(self.preferences()['model'],'moody')
        self.send('A green teapot');self.assertNotIn('loraChoices',json.loads(self.queued()[-1]['generation']))

    def test_prompt_and_chat_drafts_are_separate(self):
        self.send('/loras');self.pick('toggle','RealismEngine');old=self.state()['token']
        self.send('/chat');self.pick('toggle','CameraZoom')
        self.assertIn('earlier prompt',self.pick('up','RealismEngine',token=old)[1])
        self.send('A blue teapot');self.send('/prompt A red teapot')
        self.assertEqual(json.loads(self.queued()[0]['generation'])['additionalLoras'],['CameraZoom'])
        self.assertEqual(json.loads(self.queued()[1]['generation'])['additionalLoras'],['RealismEngine'])
        self.assertEqual(json.loads(self.state('chat')['choices']),{'CameraZoom':1.0})

    def test_route_effects_and_additional_loras_reach_real_payload(self):
        self.send('/loras');self.pick('toggle','Lipstick');self.pick('toggle','RealismEngine')
        self.send('A blue teapot');bot.work_once(self.store,self.bridge,self.telegram)
        payload=self.bridge.calls[0]
        self.assertEqual(payload['workflow'],'T2I-Lustify-P4-E2')
        self.assertEqual(payload['additionalLoras'],['RealismEngine'])
        self.assertEqual(payload['loraWeights']['Lipstick'],1.5)
        self.assertIn('d33p',payload['positivePrompt'])

    def test_base_strength_override_does_not_load_base_twice(self):
        self.send('/loras');self.pick('down','GoodGirl')
        self.send('A blue teapot');g=json.loads(self.queued()[0]['generation'])
        self.assertEqual(g['loraWeights']['GoodGirl'],.9);self.assertEqual(g['additionalLoras'],[])
        self.send('/loras');self.pick('toggle','GoodGirl');self.send('A green teapot')
        payload=bot.payload('A green teapot',generation=json.loads(self.queued()[1]['generation']))
        self.assertEqual(payload['loraWeights']['GoodGirl'],0);self.assertNotIn('rggl',payload['positivePrompt'])

    def test_invalid_combination_and_missing_loras_do_not_overwrite_selection(self):
        self.send('/loras');self.pick('toggle','Cutifier')
        self.assertIn('unavailable',self.pick('toggle','Lipstick')[1].text)
        self.assertEqual(json.loads(self.state()['choices']),{'Cutifier':1})
        self.assertIn('unavailable',self.pick('toggle','Missing')[1].text)
        self.assertIn('unavailable',self.pick('toggle','Unknown')[1].text)
        self.assertEqual(json.loads(self.state()['choices']),{'Cutifier':1})
        self.pick('clear');self.assertEqual(json.loads(self.state()['choices']),{})

    def test_disabled_catalog_can_reset_without_losing_prompt(self):
        self.send('/loras');self.pick('toggle','RealismEngine')
        self.store.loras.data['options']['RealismEngine']['installed']=False
        self.assertIn('unavailable',self.send('A blue teapot')[1]);self.assertIsNone(self.store.next())
        self.assertEqual(json.loads(self.state()['choices']),{'RealismEngine':.9})
        self.pick('clear');self.send('A blue teapot');self.assertIsNotNone(self.store.next())

    def test_picker_pagination_callback_limits_and_strength_bounds(self):
        self.send('/loras')
        for page in (0,1):
            panel=self.pick('page',str(page))[1]
            for row in panel.buttons:
                for _,data in row:self.assertLessEqual(len(data.encode()),64)
        self.assertIn('Realism Engine',self.pick('item','RealismEngine')[1].text)
        self.pick('toggle','RealismEngine')
        for _ in range(25):self.pick('up','RealismEngine')
        self.assertEqual(json.loads(self.state()['choices'])['RealismEngine'],2)
        self.pick('reset','RealismEngine')
        self.assertEqual(json.loads(self.state()['choices'])['RealismEngine'],.9)
        self.pick('toggle','RealismEngine');self.assertEqual(json.loads(self.state()['choices']),{})

    def test_multicue_effect_does_not_append_conflicting_alternatives(self):
        self.send('/loras');self.pick('toggle','Mood');self.send('A blue teapot')
        payload=bot.payload('A blue teapot',generation=json.loads(self.queued()[0]['generation']))
        self.assertNotIn('happy',payload['positivePrompt']);self.assertNotIn('quiet',payload['positivePrompt'])

    def complete(self):
        job=self.store.next();self.store.update(job,state='done',generated_prompt=job['prompt'],output_path='images/teapot.png',result_message=999)
        return self.queued()[-1]

    def test_revise_result_restores_its_loras_and_invalidates_old_picker(self):
        self.send('/loras');self.pick('toggle','RealismEngine');self.send('A blue teapot');job=self.complete()
        self.send('/chat');self.pick('toggle','CameraZoom');old=self.state()['token']
        self.offset+=1;self.store.ingest(callback(self.offset,'discuss',job['id']),'secret')
        self.assertEqual(json.loads(self.state()['choices']),{'RealismEngine':.9})
        self.assertNotEqual(self.state()['token'],old)
        self.send('warmer light');self.assertEqual(json.loads(self.queued()[-1]['generation'])['additionalLoras'],['RealismEngine'])

    def test_generate_again_reuses_image_loras_with_current_base_settings(self):
        self.send('/loras');self.pick('toggle','RealismEngine');self.send('A blue teapot');job=self.complete()
        self.choose('model:moody');self.offset+=1
        self.store.ingest(callback(self.offset,'again',job['id']),'secret')
        generation=json.loads(self.queued()[-1]['generation'])
        self.assertEqual(generation['additionalLoras'],['RealismEngine']);self.assertEqual(generation['model'],'moody')

    def test_reply_to_current_result_keeps_intentional_lora_changes(self):
        self.send('/chat A blue teapot');job=self.complete()
        with self.store.connect() as db:db.execute('UPDATE sessions SET reference=? WHERE chat=10',(json.dumps(bot.prompt_reference(job)),))
        self.pick('toggle','RealismEngine');self.offset+=1
        update=message(self.offset,text='warmer light');update['message']['reply_to_message']={'message_id':999}
        self.store.ingest(update,'secret')
        self.assertEqual(json.loads(self.queued()[-1]['generation'])['additionalLoras'],['RealismEngine'])

    def test_friend_jobs_and_result_caption(self):
        self.send('/loras');self.pick('toggle','RealismEngine');self.send('A blue teapot');job=self.store.next()
        self.send('A red teapot',20)
        self.assertEqual(json.loads(self.queued()[-1]['generation']),bot_settings.default())
        self.store.update(job,state='delivering');api=bot.Telegram('test',self.store)
        with patch.object(api,'call',return_value={'message_id':42}) as call:api.image(10,b'png',job['message'])
        self.assertIn('Realism Engine 0.9',call.call_args.args[1]['caption'])


if __name__=='__main__':unittest.main()
