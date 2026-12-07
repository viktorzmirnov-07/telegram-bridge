"""Chat parity and permission regression tests; no real Telegram or GPU requests."""
import json
import threading
from unittest.mock import call, patch
import bot
import bot_chat
from test_settings import SettingsTests
from test_bot import message


class ChatTests(SettingsTests):
    def setUp(self):
        super().setUp()
        self.chat_models=[dict(id='qwen3-vl-4b',label='Fast',directAvailable=True,reasoningAvailable=False),
                          dict(id='ministral-14b',label='Ministral',directAvailable=True,reasoningAvailable=True)]
        self.store.chat_controls.fetch=lambda path:self.chat_models
        self.plans=[]
        self.decision=dict(action='reply',reply='Here is the revised draft.',positivePrompt='A blue ceramic teapot on a wooden table in soft daylight.')
        def converse(text,history,force,**kwargs):
            self.plans.append((text,history,kwargs))
            return self.decision
        self.bridge.converse=converse

    def control(self,action,user=10,chat=None):
        self.offset+=1
        return self.store.ingest({'update_id':self.offset,'callback_query':{'id':str(self.offset),'from':{'id':user},'data':'chatctl:'+action,
            'message':{'message_id':900,'chat':{'id':chat or user,'type':'private'}}}},'secret')

    def step(self):bot.work_once(self.store,self.bridge,self.telegram)

    def rows(self):
        with self.store.connect() as db:return [dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY id')]

    def test_discussion_then_direct_generate_without_second_model_call(self):
        self.send('/discuss');self.send('Draft a teapot scene')
        self.decision['action']='generate' # Defense even if a model violates discussion mode.
        self.step();self.step()
        self.assertFalse(self.bridge.calls)
        self.assertIn(self.decision['positivePrompt'],self.send('/current')[1])
        self.assertEqual(self.plans[0][2]['options']['systemPromptRevision'],'fixture-v1')
        self.assertTrue(self.plans[0][2]['options']['discussion'])
        self.assertIn('/api/system-prompts/telegram-discussion',self.plans[0][2]['options']['systemPrompt'])
        self.assertEqual(self.plans[0][2]['options']['systemPromptId'],'telegram-discussion')
        self.send('/generate');self.step()
        self.assertEqual(len(self.plans),1)
        self.assertEqual(self.bridge.calls[0]['positivePrompt'],self.decision['positivePrompt']+'\nrggl')
        self.assertTrue(json.loads(self.rows()[0]['chat_options'])['discussion'])

    def test_question_keeps_saved_draft_and_queued_revision_builds_on_it(self):
        self.send('/discuss');self.send('Draft the scene');self.step();self.step()
        draft=self.decision['positivePrompt']
        self.decision=dict(action='reply',reply='Warm light would work.',positivePrompt='')
        self.send('Would warm light work?');self.step();self.step()
        self.assertIn(draft,self.send('/current')[1])
        self.send('Yes, make it warmer');self.step()
        self.assertEqual(self.plans[-1][1][-1]['currentScenePrompt'],draft)

    def test_model_reasoning_settings_snapshot_and_user_isolation(self):
        self.send('/chat',20);self.control('model:ministral-14b',20);self.control('reasoning',20)
        self.send('A scene for friend',20)
        self.assertIn('unavailable',self.control('model:qwen3-vl-4b',20)[1].text)
        self.control('reasoning',20)
        options=json.loads(self.rows()[0]['chat_options'])
        self.assertEqual(options['promptModel'],'ministral-14b');self.assertTrue(options['reasoning'])
        with self.store.connect() as db:
            self.assertEqual(self.store.chat_controls.read(db,10),bot_chat.DEFAULT)
            self.assertFalse(self.store.chat_controls.read(db,20)['reasoning'])
        self.step()
        self.assertTrue(self.plans[0][2]['options']['reasoning'])
        self.assertEqual(self.plans[0][2]['options']['promptModel'],'ministral-14b')
        self.assertIn('/api/system-prompts/telegram-chat',self.plans[0][2]['options']['systemPrompt'])
        self.assertEqual(self.plans[0][2]['options']['systemPromptId'],'telegram-chat')

    def test_unsupported_reasoning_rejected_and_callbacks_scoped(self):
        self.chat_models[1]['reasoningAvailable']=False
        self.assertIn('unavailable',self.control('reasoning',20)[1].text)
        self.assertIsNone(self.control('model:ministral-14b',user=20,chat=10))
        self.assertIn('unavailable',self.control('model:made-up',20)[1].text)
        self.assertFalse(self.rows())

    def test_quality_ratio_settings_owner_only_and_preserved_across_model_change(self):
        for user in (10,20):
            self.choose('ratio:16:9',user=user);self.choose('quality:1536',user=user)
        self.choose('model:moody')
        self.send('Owner image');self.send('Friend image',20)
        owner,friend=self.rows()
        own=bot.payload(owner['prompt'],generation=json.loads(owner['generation']))
        other=bot.payload(friend['prompt'],generation=json.loads(friend['generation']))
        self.assertEqual((own['width'],own['height']),(2048,1152))
        self.assertEqual((other['width'],other['height']),(1024,1024))
        self.assertNotIn('Image settings',bot.keyboard('chat',False))
        self.assertNotIn('LoRAs',bot.keyboard('chat',False))
        self.assertEqual(other['checkpointPreset'],'sick-ollie')
        self.assertEqual(other['loraWeights'],{'GoodGirl':1})

    def test_scoped_stop_keeps_next_request_and_other_user(self):
        self.send('/chat');self.send('First scene');self.send('Second change');self.send('Friend prompt',20)
        first=self.rows()[0]
        self.send('/stop');self.step()
        rows=self.rows()
        self.assertEqual(rows[0]['state'],'stopped')
        self.assertEqual([r['state'] for r in rows[1:]],['queued','queued'])
        self.assertFalse(self.plans);self.assertFalse(self.bridge.calls)
        self.assertFalse(self.store.update(first,state='queued',generated_prompt='late response'))
        restarted=bot.Store(self.store.path,owner_user_id=10,catalog=self.catalog);restarted.recover()
        self.assertEqual(restarted.next()['id'],rows[1]['id'])

    def test_stop_while_planner_runs_discards_late_answer(self):
        self.send('/chat');self.send('Scene one');self.send('Scene two')
        entered=threading.Event();release=threading.Event()
        def slow(*args,**kwargs):
            entered.set();self.assertTrue(release.wait(5));return dict(action='generate',reply='Late reply',positivePrompt=self.decision['positivePrompt'])
        self.bridge.converse=slow
        thread=threading.Thread(target=self.step);thread.start();self.assertTrue(entered.wait(5))
        self.send('/stop');release.set();thread.join(5);self.assertFalse(thread.is_alive())
        self.assertIsNone(self.rows()[0]['generated_prompt'])
        self.step();self.assertEqual(self.rows()[0]['state'],'stopped')
        self.assertEqual(self.rows()[1]['state'],'queued');self.assertFalse(self.bridge.calls)

    def test_stop_during_submit_captures_id_and_interrupts_only_it(self):
        self.send('Scene one');self.send('Scene two')
        entered=threading.Event();release=threading.Event()
        def submit(*args):entered.set();release.wait(5);return 'own-prompt-id'
        self.bridge.submit=submit
        thread=threading.Thread(target=self.step);thread.start();self.assertTrue(entered.wait(5))
        self.send('/stop');release.set();thread.join(5)
        stopped=[];self.bridge.stop_image=lambda identity:stopped.append(identity) or True
        self.step()
        self.assertEqual(stopped,['own-prompt-id'])
        self.assertEqual(self.rows()[0]['state'],'stopped');self.assertEqual(self.rows()[1]['state'],'queued')

    def test_stop_image_skips_an_absent_job(self):
        bridge = bot.Bridge()
        queue = {"queue_running": [[0, "other"]], "queue_pending": []}
        with patch.object(bridge, "local", return_value=queue) as local:
            self.assertTrue(bridge.stop_image("finished"))
        local.assert_called_once_with(bot.COMFY, "/queue")

    def test_stop_image_cancels_only_the_requested_pending_or_running_job(self):
        bridge = bot.Bridge()
        other_running = {"queue_running": [[0, "other"]], "queue_pending": []}
        pending = {**other_running, "queue_pending": [[1, "mine"]]}
        running = {"queue_running": [[1, "mine"]], "queue_pending": [[2, "other"]]}
        for before, after, finished in [(pending, other_running, True),
                                        (running, running, False),
                                        (running, other_running, True)]:
            with self.subTest(before=before, after=after):
                with patch.object(bridge, "local", side_effect=[before, {"cancelled": True}, after]) as local:
                    self.assertEqual(bridge.stop_image("mine"), finished)
                self.assertEqual(local.call_args_list, [
                    call(bot.COMFY, "/queue"),
                    call(bot.COMFY, "/api/jobs/mine/cancel", {}, allow_empty=True),
                    call(bot.COMFY, "/queue"),
                ])

    def test_empty_comfy_response_is_valid_only_for_successful_cancel(self):
        bridge = bot.Bridge()
        response = bot.requests.Response()
        response.status_code = 200
        response._content = b""
        with patch.object(bridge.session, "request", return_value=response):
            self.assertIsNone(bridge.local(bot.COMFY, "/api/jobs/mine/cancel", {}, allow_empty=True))
            with self.assertRaises(bot.ApiError):
                bridge.local(bot.COMFY, "/queue")
            response._content = b"not JSON"
            with self.assertRaises(bot.ApiError):
                bridge.local(bot.COMFY, "/api/jobs/mine/cancel", {}, allow_empty=True)
            response._content = b""
            response.status_code = 503
            with self.assertRaises(bot.ApiError):
                bridge.local(bot.COMFY, "/api/jobs/mine/cancel", {}, allow_empty=True)

    def test_history_is_disabled_and_clear_removes_conversation_text(self):
        self.send('/discuss');self.send('First scene');self.step();self.step()
        self.send('/new');self.send('Second scene');self.step();self.step()
        self.assertIn('disabled',self.send('/scenes')[1])
        self.assertIn('disabled',self.control('scene:0',20)[1])
        self.assertIn('disabled',self.control('scene:0')[1])
        self.assertEqual(self.rows()[0]['prompt'],'')
        self.assertIsNone(self.rows()[0]['generated_prompt'])
        self.assertNotIn('Scenes',bot.keyboard('chat'))
        self.send('/clear');self.send('Third scene')
        self.assertEqual(self.rows()[-1]['thread'],2)
        self.assertFalse(self.store.context(self.store.next())[0])

    def test_generate_deduplicates_and_does_not_revise_inline_changes(self):
        self.send('/discuss');self.send('Draft');self.step();self.step()
        self.assertIn('regular Chat message',self.send('/generate make it red')[1])
        self.send('/generate');self.assertIn('pending',self.send('/generate')[1])
        self.assertEqual(len(self.rows()),2)

    def test_discussion_transport_uses_shared_prompt_and_disables_force(self):
        bridge=bot.Bridge();options={**bot_chat.DEFAULT,'discussion':True,'systemPrompt':'Saved Bridge discussion prompt'}
        with patch.object(bridge,'local',return_value={}) as local:
            bridge.converse('Discuss',[],True,options=options,request_id='a'*32)
            data=local.call_args.args[2]
            self.assertFalse(data['forceGenerate']);self.assertEqual(data['systemPrompt'],options['systemPrompt'])
            self.assertEqual(data['requestId'],'a'*32);self.assertTrue(data['discussion'])

    def test_long_discussion_preserves_canonical_draft(self):
        self.send('/discuss');self.send('Draft');self.step();self.step()
        draft=self.decision['positivePrompt']
        self.decision=dict(action='reply',reply='A useful answer.',positivePrompt='')
        for index in range(12):self.send('Question '+str(index));self.step();self.step()
        self.assertIn(draft,self.send('/current')[1])

    def test_uncertain_submission_after_stop_is_not_spammed_or_retried(self):
        self.send('A scene')
        def submit(*args):self.send('/stop');raise bot.ApiError()
        self.bridge.submit=submit
        self.step();self.assertEqual(self.rows()[0]['state'],'uncertain')
        self.step();self.assertIsNone(self.store.next())
        self.assertIn('no safely retryable',self.send('/retry')[1])

    def test_retry_uses_saved_options_and_does_not_retry_later_messages(self):
        self.send('/discuss');self.send('Draft')
        with patch.object(self.bridge,'converse',side_effect=bot.ApiError(502)):self.step()
        self.send('/auto')
        self.assertIn('Retrying',self.send('/retry')[1]);self.step();self.step()
        self.assertTrue(self.plans[-1][2]['options']['discussion'])
        self.send('Next message');self.assertIn('no safely retryable',self.send('/retry')[1])

    def test_selected_dimensions_survive_restart_and_new_chat(self):
        self.choose('ratio:3:4');self.choose('quality:1280');self.send('/new')
        restarted=bot.Store(self.store.path,owner_user_id=10,catalog=self.catalog)
        with restarted.connect() as db:
            size=restarted.generation(db,10)
            self.assertEqual((size['width'],size['height']),(1104,1472))
            self.assertEqual(restarted.generation(db,20),bot.bot_settings.default())

    def test_stop_after_restart_stays_requested_and_keeps_queue(self):
        self.send('/chat');self.send('One');self.send('Two')
        first=self.store.next();self.store.update(first,state='thinking',request_id='a'*32)
        self.send('/stop')
        restarted=bot.Store(self.store.path,owner_user_id=10,catalog=self.catalog);restarted.recover()
        bot.work_once(restarted,self.bridge,self.telegram)
        self.assertEqual(self.rows()[0]['state'],'stopped');self.assertEqual(self.rows()[1]['state'],'queued')

    def test_missing_lora_does_not_block_polling_or_lose_draft(self):
        self.send('/discuss');self.send('Draft');self.step();self.step()
        with patch.object(self.store,'request_generation',side_effect=ValueError('Unavailable')):
            self.assertIn('draft is saved',self.send('/generate')[1])
        self.assertEqual(len(self.rows()),1)
        self.assertIn(self.decision['positivePrompt'],self.send('/current')[1])

    def test_clear_keeps_gallery_provenance_and_original_image(self):
        self.send('/chat');self.send('A blue teapot')
        job=self.store.next();image=self.root/'original.png';image.write_bytes(b'original-image')
        self.store.update(job,state='done',output_path=str(image),gallery_key='Images/Test/original.png',generated_prompt='A blue ceramic teapot beside a bright window.')
        bot.bot_gallery.publish(self.store)
        self.send('/clear')
        self.assertEqual(image.read_bytes(),b'original-image')
        self.assertEqual(self.rows()[0]['prompt'],'');self.assertIsNone(self.rows()[0]['reply_text'])
        with self.store.connect() as db:db.execute('DELETE FROM jobs')
        bot.bot_gallery.publish(self.store)
        manifest=json.loads(bot.bot_gallery.MANIFEST.read_text(encoding='utf-8'))
        self.assertEqual(manifest['items']['Images/Test/original.png']['category'],'bot-chat')
        self.assertTrue(manifest['items']['Images/Test/original.png']['ownerKey'])

    def test_clear_waits_for_old_queue_then_prunes_without_affecting_other_user(self):
        self.send('/chat');self.send('First scene');self.send('Make it warmer')
        self.send('/chat',20);self.send('Friend scene',20)
        first,second,friend=self.rows()
        self.store.update(first,state='done',generated_prompt='A full saved scene with a ceramic teapot and window.')
        self.send('/clear')
        self.assertEqual(self.rows()[0]['prompt'],'First scene')
        self.assertEqual(self.store.context(second)[0][-1]['currentScenePrompt'],'A full saved scene with a ceramic teapot and window.')
        self.store.update(second,state='done')
        with self.store.connect() as db:self.store.prune_history(db)
        self.assertEqual([r['prompt'] for r in self.rows()],['','','Friend scene'])


if __name__=='__main__':
    import unittest
    unittest.main()
