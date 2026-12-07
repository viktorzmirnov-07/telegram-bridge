import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot


def message(update, user=10, chat=10, text="A blue teapot", kind="private"):
    return {"update_id": update, "message": {"message_id": update + 100,
            "chat": {"id": chat, "type": kind}, "from": {"id": user}, "text": text}}


def callback(update, action, job, user=10, chat=10, result_message=999, kind='private'):
    return {'update_id':update,'callback_query':{'id':f'query-{update}',
        'from':{'id':user},'data':f'image:{action}:{job}',
        'message':{'message_id':result_message,'chat':{'id':chat,'type':kind}}}}


class Telegram:
    def __init__(self):
        self.texts, self.images = [], []

    def text(self, *args):
        self.texts.append(args)

    def image(self, *args):
        self.images.append(args)


class Bridge:
    def __init__(self):
        self.calls = []
        self.blocked = False
        self.error = None
        self.ready = False

    def local(self,base,path,data=None,timeout=30):
        return dict(text="Fixture system prompt for "+path,revision="fixture-v1")

    def busy(self):
        return self.blocked

    def submit(self, text,output_prefix=None,generation=None):
        self.calls.append(bot.payload(text,output_prefix,generation))
        if self.error:
            raise self.error
        return "test-prompt-id"

    def result(self, job):
        return {"filename": "test.png", "type": "output", "subfolder": "Images"} if self.ready else None

    def image(self, item):
        return b"PNG-test-original"


class Tests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.old_root=bot.ROOT
        bot.ROOT=Path(self.folder.name)
        self.old_manifest,self.old_output=bot.bot_gallery.MANIFEST,bot.bot_gallery.OUTPUT
        bot.bot_gallery.MANIFEST=bot.ROOT/'telegram-gallery.json';bot.bot_gallery.OUTPUT=bot.ROOT/'gallery'
        self.store = bot.Store(Path(self.folder.name) / "test.sqlite")
        self.telegram, self.bridge = Telegram(), Bridge()

    def tearDown(self):
        bot.ROOT=self.old_root
        bot.bot_gallery.MANIFEST,bot.bot_gallery.OUTPUT=self.old_manifest,self.old_output
        self.folder.cleanup()

    def invite(self, user=10):
        self.assertIsNotNone(self.store.ingest(message(user, user, user, "/start secret"), "secret"))

    def step(self):
        bot.work_once(self.store, self.bridge, self.telegram)

    def test_invite_required_and_groups_rejected(self):
        self.store.ingest(message(1), "secret")
        self.assertIsNone(self.store.next())
        self.store.ingest(message(2, text="/start wrong"), "secret")
        self.assertIsNone(self.store.next())
        self.store.ingest(message(3, text="/start secret", kind="group"), "secret")
        self.store.ingest(message(4), "secret")
        self.assertIsNone(self.store.next())

    def test_two_users_receive_only_their_own_images_and_exact_recipe(self):
        self.invite(10)
        self.invite(20)
        self.store.ingest(message(100, 10, 10, "Owner prompt"), "secret")
        self.store.ingest(message(101, 20, 20, "Friend prompt"), "secret")
        self.step()
        self.assertTrue(self.bridge.calls[0]['outputPrefix'].startswith('Images/Telegram/'))
        self.assertEqual({k:v for k,v in self.bridge.calls[0].items() if k!='outputPrefix'}, {"workflow": "T2I-Lustify-P4", "checkpointPreset": "sick-ollie",
            "positivePrompt": "Owner prompt\nrggl", "negativePrompt": "", "width": 1024, "height": 1024,
            "loraWeights": {"GoodGirl": 1.0}, "additionalLoras": []})
        self.bridge.ready = True
        self.step()
        self.step()
        self.step()
        self.assertEqual([item[0] for item in self.telegram.images], [10, 20])
        self.assertEqual([item[2] for item in self.telegram.images], [200, 201])
        self.assertEqual(self.bridge.calls[1]["positivePrompt"], "Friend prompt\nrggl")
        self.assertIsNone(self.store.next())

    def test_updates_and_offset_survive_restart_without_duplicate_jobs(self):
        self.invite()
        self.store.ingest(message(100), "secret")
        self.store.ingest(message(100), "secret")
        self.assertEqual(self.store.meta("offset"), 101)
        recovered = bot.Store(self.store.path)
        self.assertEqual(recovered.next()["prompt"], "A blue teapot")
        self.assertEqual(recovered.meta("offset"), 101)
        self.step()
        recovered.recover()
        self.assertEqual(recovered.next()["state"], "watching")
        self.bridge.ready = True
        bot.work_once(recovered, self.bridge, self.telegram)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_model_busy_and_known_rejection_retry_without_duplicates(self):
        self.invite()
        self.store.ingest(message(100), "secret")
        self.bridge.blocked = True
        self.step()
        self.assertFalse(self.bridge.calls)
        self.bridge.blocked = False
        self.bridge.error = bot.ApiError(423)
        self.step()
        self.assertEqual(self.store.next()["state"], "queued")
        self.bridge.error = None
        self.step()
        self.assertEqual(self.store.next()["state"], "watching")

    def test_uncertain_submission_never_automatically_resubmitted(self):
        self.invite()
        self.store.ingest(message(100), "secret")
        self.bridge.error = bot.ApiError()
        self.step()
        self.assertEqual(self.store.next()["state"], "uncertain")
        self.step()
        self.assertIsNone(self.store.next())
        self.assertEqual(len(self.bridge.calls), 1)
        self.assertIn("won't queue it twice", self.telegram.texts[-1][1])

    def test_crash_during_submission_is_not_resubmitted(self):
        self.invite()
        self.store.ingest(message(100), "secret")
        self.store.update(self.store.next(), state="submitting")
        self.store.recover()
        self.step()
        self.assertFalse(self.bridge.calls)

    def test_unicode_prompts(self):
        self.invite()
        text="\u041f\u0440\u0438\u0432\u0456\u0442 \U0001f30a"
        self.store.ingest(message(100,text=text), "secret")
        self.assertEqual(self.store.next()["prompt"],text)

    def test_trigger_not_duplicated(self):
        self.assertEqual(bot.payload("rggl by a window")["positivePrompt"], "rggl by a window")

    def test_delivery_retry_keeps_original_chat_and_no_new_generation(self):
        self.invite()
        self.store.ingest(message(100), "secret")
        self.step()
        self.bridge.ready = True
        with patch.object(self.telegram, "image", side_effect=bot.ApiError()):
            with self.assertRaises(bot.ApiError):
                self.step()
        self.assertEqual(self.store.next()["state"], "delivering")
        self.step()
        self.assertEqual(self.telegram.images[0][0], 10)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_modes_are_private_and_snapshotted(self):
        self.invite(10);self.invite(20)
        self.store.ingest(message(100,text="/chat"),"secret")
        self.store.ingest(message(101,text="A red-haired adult at a cafe"),"secret")
        self.store.ingest(message(102,text="/edit"),"secret")
        self.assertEqual(self.store.next()["mode"],"chat")
        self.store.ingest(message(103,20,20,"A teapot"),"secret")
        with self.store.connect() as db:
            self.assertEqual(db.execute("select mode from jobs where chat=20").fetchone()[0],"prompt")

    def test_chat_answers_questions_without_generation(self):
        self.invite();self.store.ingest(message(100,text="/chat"),"secret")
        self.store.ingest(message(101,text="What lighting would work?"),"secret")
        self.bridge.converse=lambda *args,**kwargs:{"action":"reply","reply":"Try soft window light.","positivePrompt":""}
        self.step();self.assertEqual(self.store.next()["state"],"answer")
        self.step();self.assertFalse(self.bridge.calls)
        self.assertEqual(self.telegram.texts[-1][1],"Try soft window light.")

    def test_chat_failure_reports_pre_generation_stage_without_queuing_image(self):
        self.invite();self.store.ingest(message(100,text='/chat A blue teapot'),'secret')
        def failed(*args,**kwargs):raise bot.ApiError(502)
        self.bridge.converse=failed
        self.step()
        failed_job=self.store.next()
        self.assertEqual(failed_job['state'],'failed')
        self.assertEqual(failed_job['failure_stage'],'chat');self.assertEqual(failed_job['failure_status'],502)
        self.step();self.assertFalse(self.bridge.calls)
        self.assertIn('Chat',self.telegram.texts[-1][1])
        self.assertIn('no image was queued',self.telegram.texts[-1][1])
        self.assertNotIn('removed',self.telegram.texts[-1][1])

    def test_submit_failure_is_distinguished_from_chat_and_render_failures(self):
        self.invite();self.store.ingest(message(100,text='A blue teapot'),'secret')
        self.bridge.error=bot.ApiError(400)
        self.step();failed=self.store.next()
        self.assertEqual(failed['failure_stage'],'submit')
        self.step();self.assertIn('could not be submitted',self.telegram.texts[-1][1])
        self.assertNotIn('removed',self.telegram.texts[-1][1])

    def test_chat_generates_fresh_image_with_resolved_prompt(self):
        self.invite();self.store.ingest(message(100,text="/chat"),"secret")
        self.store.ingest(message(101,text="Make her hair red"),"secret")
        self.bridge.converse=lambda *args,**kwargs:{"action":"generate","reply":"I will change only her hair.","positivePrompt":"An adult woman with long red hair beside a cafe window."}
        self.step();self.assertFalse(self.bridge.calls)
        self.step();self.assertIn("long red hair",self.bridge.calls[0]["positivePrompt"])
        self.assertEqual(self.bridge.calls[0]["checkpointPreset"],"sick-ollie")

    def test_edit_command_is_disabled_without_queuing_work(self):
        self.invite()
        answer=self.store.ingest(message(100,text='/edit Make the light warmer'),'secret')
        self.assertIn('paused',answer[1]);self.assertIsNone(self.store.next())

    def test_photo_upload_cannot_enter_image_edit_or_vision_flow(self):
        self.invite();self.store.ingest(message(100,text='/chat'),'secret')
        update=message(101,text='Make the light warmer');update['message']['photo']=[{'file_id':'photo1'}]
        answer=self.store.ingest(update,'secret')
        self.assertIn('gallery',answer[1]);self.assertIsNone(self.store.next())
        with self.store.connect() as db:self.assertIsNone(db.execute('select reference from sessions where chat=10').fetchone()[0])

    def test_new_clears_history_and_references_only_for_current_user(self):
        self.invite();self.store.ingest(message(100,text="/chat"),"secret")
        self.store.ingest(message(101,text="My old scene"),"secret");old=self.store.next()
        self.store.update(old,state="done",generated_prompt="Old prompt")
        self.store.ingest(message(102,text="/new"),"secret")
        self.store.ingest(message(103,text="New scene"),"secret")
        current=self.store.next();self.assertNotEqual(old["thread"],current["thread"])
        self.assertEqual(self.store.context(current),([],None))

    def test_reply_cannot_reference_another_users_result(self):
        self.invite(10);self.invite(20)
        self.store.ingest(message(100,20,20,"Private scene"),"secret");private=self.store.next()
        self.store.update(private,state="done",output_path="images/private.png",result_message=999)
        self.store.ingest(message(101,text="/chat"),"secret")
        update=message(102,text="Change it");update["message"]["reply_to_message"]={"message_id":999}
        self.store.ingest(update,"secret");history,reference=self.store.context(self.store.next())
        self.assertEqual(history,[]);self.assertIsNone(reference)

    def test_restart_recovers_thinking_without_losing_chat(self):
        self.invite();self.store.ingest(message(100,text="/chat"),"secret")
        self.store.ingest(message(101,text="An adult woman in a cafe"),"secret")
        self.store.update(self.store.next(),state="thinking");self.store.recover()
        self.assertEqual(self.store.next()["mode"],"chat");self.assertEqual(self.store.next()["state"],"queued")

    def test_replayed_reset_is_idempotent(self):
        self.invite();self.store.ingest(message(100,text="/new"),"secret");self.store.ingest(message(100,text="/new"),"secret")
        with self.store.connect() as db:self.assertEqual(db.execute("select thread from sessions where chat=10").fetchone()[0],1)

    def test_readable_buttons_and_selected_mode(self):
        self.invite();self.store.ingest(message(100,text="💬 Chat"),"secret")
        self.assertEqual(self.store.mode(10),"chat")
        self.assertIn("✅ 💬 Chat",bot.json.dumps(bot.json.loads(bot.keyboard(self.store.mode(10))),ensure_ascii=False))
        self.store.ingest(message(101,text="🖌 Image edit"),"secret");self.assertEqual(self.store.mode(10),"chat")
        self.store.ingest(message(102,text="➕ New chat"),"secret");self.assertEqual(self.store.mode(10),"chat")
        with self.store.connect() as db:self.assertIsNone(db.execute("select reference from sessions where chat=10").fetchone()[0])

    def test_immediate_ack_persisted_separately_from_gpu_work(self):
        self.invite();self.store.ingest(message(100,text="/chat"),"secret")
        answer=self.store.ingest(message(101,text="An adult woman in a cafe"),"secret")
        self.assertEqual(answer[0],10);self.assertIn("Feedback received",answer[1]);self.assertEqual(answer[2],201)
        self.assertEqual(self.store.next()["acknowledged"],2)
        self.store.acknowledge(101,True);self.assertEqual(self.store.next()["acknowledged"],1)

    def test_interrupted_ack_retries_after_restart(self):
        self.invite();self.store.ingest(message(100,text="A teapot"),"secret")
        self.assertEqual(self.store.next()["acknowledged"],2)
        self.store.recover();self.assertEqual(self.store.next()["acknowledged"],0)

    def test_history_keeps_full_current_scene_once(self):
        self.invite();self.store.ingest(message(100,text="/chat"),"secret")
        scene="A 25-year-old adult woman with long wavy black hair, dark brown almond-shaped eyes and an oval face."
        for i in range(101,107):
            self.store.ingest(message(i,text="Make the light warmer"),"secret")
            self.store.update(self.store.next(),state="done",generated_prompt=scene,reply_text="Only the light changes.")
        self.store.ingest(message(107,text="Add a cup"),"secret")
        history,_=self.store.context(self.store.next())
        self.assertEqual(sum(scene in str(item) for item in history),1)
        self.assertEqual(history[-1]["currentScenePrompt"],scene)

    def test_windows_token_encryption(self):
        token = b"test-not-a-real-token"
        encrypted = bot.protect(token)
        self.assertNotIn(token, encrypted)
        self.assertEqual(bot.protect(encrypted, decrypt=True), token)

    def completed(self, mode='prompt', reference=None):
        self.invite()
        self.store.ingest(message(100,text='/'+mode+' A blue teapot'), 'secret')
        job=self.store.next()
        if reference:
            with self.store.connect() as db:
                db.execute('UPDATE jobs SET reference=? WHERE id=?',(bot.json.dumps(reference),job['id']))
        self.store.update(job,state='done',output_path='images/teapot.png',result_message=999,
                          generated_prompt='A glossy blue teapot on a wooden table.' if mode=='chat' else None)
        return job['id']

    def test_image_discuss_selects_exact_result_without_generation(self):
        job=self.completed()
        answer=self.store.ingest(callback(101,'discuss',job),'secret')
        self.assertIn('Revise prompt',answer[1])
        self.assertEqual(self.store.mode(10),'chat');self.assertIsNone(self.store.next())
        self.store.ingest(message(102,text='Make it green'),'secret')
        current=self.store.next()
        self.assertEqual(bot.json.loads(current['reference'])['kind'],'prompt')
        self.assertEqual(bot.json.loads(current['reference'])['prompt'],'A blue teapot')
        self.assertEqual(current['mode'],'chat')

    def test_old_edit_button_is_disabled(self):
        job=self.completed()
        answer=self.store.ingest(callback(101,'edit',job),'secret')
        self.assertIn('paused',answer[1]);self.assertIsNone(self.store.next())
        self.assertEqual(self.store.mode(10),'prompt')

    def test_discuss_older_result_overrides_unrelated_latest_scene(self):
        job=self.completed()
        self.store.ingest(message(101,text='An unrelated red car'),'secret')
        self.store.update(self.store.next(),state='done',output_path='images/car.png',generated_prompt='A red car.',result_message=1000)
        self.store.ingest(callback(102,'discuss',job),'secret')
        self.store.ingest(message(103,text='Make it green'),'secret')
        history,reference=self.store.context(self.store.next())
        self.assertEqual(history[-1]['currentScenePrompt'],'A blue teapot')
        self.assertEqual(reference['kind'],'prompt')

    def test_again_uses_resolved_prompt_once_without_changing_mode(self):
        job=self.completed(mode='chat')
        answer=self.store.ingest(callback(101,'again',job),'secret')
        self.assertIn('same prompt',answer[1])
        current=self.store.next()
        self.assertEqual(current['prompt'],'A glossy blue teapot on a wooden table.')
        self.assertEqual(current['mode'],'prompt');self.assertEqual(self.store.mode(10),'chat')
        self.assertEqual(current['source_job'],job)
        self.store.ingest(callback(102,'again',job),'secret')
        self.store.ingest(callback(102,'again',job),'secret')
        with self.store.connect() as db:self.assertEqual(db.execute('select count(*) from jobs').fetchone()[0],2)
        self.step();self.assertEqual(len(self.bridge.calls),1)

    def test_legacy_edit_results_cannot_repeat_an_edit(self):
        job=self.completed()
        with self.store.connect() as db:db.execute("UPDATE jobs SET mode='edit' WHERE id=?",(job,))
        answer=self.store.ingest(callback(101,'again',job),'secret')
        self.assertIn('paused',answer[1]);self.assertIsNone(self.store.next())

    def test_image_buttons_reject_foreign_users_groups_and_wrong_messages(self):
        job=self.completed()
        self.store.ingest(message(101,20,20,'/start secret'),'secret')
        self.store.ingest(callback(102,'show',job,user=20,chat=20),'secret')
        self.store.ingest(callback(103,'again',job,result_message=888),'secret')
        self.assertIsNone(self.store.ingest(callback(104,'again',job,kind='group'),'secret'))
        self.assertIsNone(self.store.ingest(callback(105,'again',job,user=30,chat=30),'secret'))
        self.assertIsNone(self.store.next())
        self.assertEqual(self.store.mode(10),'prompt')

    def test_show_prompt_and_status_do_not_queue_gpu_work(self):
        job=self.completed(mode='chat')
        result=self.store.ingest(callback(101,'show',job),'secret')
        self.assertIn('A glossy blue teapot',result[1]);self.assertIsNone(self.store.next())
        self.store.ingest(message(102,text='A red teapot'),'secret')
        result=self.store.ingest(message(103,text='📋 Status'),'secret')
        self.assertIn('1 pending',result[1]);self.assertIn('Waiting',result[1])
        self.assertNotIn('A red teapot',result[1])

    def test_status_is_private_and_new_chat_does_not_hide_pending_requests(self):
        self.invite(10);self.invite(20)
        self.store.ingest(message(100,20,20,'Private scene'),'secret')
        self.store.ingest(message(101,text='My scene'),'secret')
        self.store.ingest(message(102,text='/new'),'secret')
        status=self.store.ingest(message(103,text='/status'),'secret')[1]
        self.assertIn('1 pending',status);self.assertIn('earlier chat',status)
        self.assertNotIn('Private scene',status)
        self.assertNotIn('#1 ·',status)

    def test_empty_generate_guides_user_without_gpu_request(self):
        self.invite()
        answer=self.store.ingest(message(100,text='/generate'),'secret')
        self.assertIn('Describe a scene first',answer[1]);self.assertIsNone(self.store.next())

    def test_keyboard_is_two_columns_and_generate_is_chat_only(self):
        for mode in bot.MODE_NAMES:
            data=bot.json.loads(bot.keyboard(mode))
            self.assertTrue(all(len(row)==2 for row in data['keyboard']))
            self.assertEqual('🎨 Generate' in str(data),mode=='chat')
            self.assertIn('📋 Status',str(data))
        controls=bot.json.loads(bot.result_controls(123))
        self.assertEqual(len(controls['inline_keyboard']),2)
        for row in controls['inline_keyboard']:
            for button in row:self.assertLessEqual(len(button['callback_data'].encode()),64)

    def test_transport_text_is_clean_and_long_prompt_splits_without_data_loss(self):
        telegram=bot.Telegram('test',self.store)
        text='Sample prompt 🌊 '*800
        with patch.object(telegram,'call',return_value={'message_id':42}) as send:
            telegram.text(10,text,200)
        parts=[call.args[1] for call in send.call_args_list]
        self.assertEqual(''.join(part['text'] for part in parts),text)
        self.assertTrue(all(len(part['text'].encode('utf-16-le'))//2<=4096 for part in parts))
        self.assertEqual(sum('reply_markup' in part for part in parts),1)

    def test_transport_attaches_controls_to_correct_image_only(self):
        job=self.completed()
        with self.store.connect() as db:db.execute("UPDATE jobs SET state='delivering' WHERE id=?",(job,))
        telegram=bot.Telegram('test',self.store)
        with patch.object(telegram,'call',return_value={'message_id':42}) as send:
            telegram.image(10,b'png',200)
        fields=send.call_args.args[1]
        self.assertIn(f'Image #{job}',fields['caption'])
        self.assertIn(f'image:again:{job}',fields['reply_markup'])
        with patch.object(telegram,'call',return_value={'message_id':42}) as send:
            telegram.image(20,b'png',200)
        self.assertNotIn('reply_markup',send.call_args.args[1])

    def test_feedback_loop_carries_latest_complete_prompt_and_only_submits_t2i(self):
        self.invite();self.store.ingest(message(100,text='/new'),'secret')
        scenes=['A blue teapot on a wooden table in cool window light.',
                'A red teapot on a wooden table in cool window light.',
                'A red teapot on a wooden table in warm window light.']
        observed=[]
        def revise(text,history,force,**kwargs):
            index=len(observed);observed.append((text,history,force))
            return dict(action='generate',reply='Preparing your next image.',positivePrompt=scenes[index])
        self.bridge.converse=revise;self.bridge.ready=True
        for index,text in enumerate(['A blue teapot on a wooden table','Make it red','The lighting is too cold']):
            self.store.ingest(message(101+index,text=text),'secret')
            self.step();self.step();self.step()
            self.assertIsNone(self.store.next())
        self.assertTrue(all(turn[2] for turn in observed))
        self.assertEqual(observed[1][1][-1]['currentScenePrompt'],scenes[0])
        self.assertEqual(observed[2][1][-1]['currentScenePrompt'],scenes[1])
        self.assertEqual([p['positivePrompt'] for p in self.bridge.calls],[scene+'\nrggl' for scene in scenes])
        self.assertTrue(all(p['workflow']=='T2I-Lustify-P4' and p['checkpointPreset']=='sick-ollie' for p in self.bridge.calls))
        self.assertTrue(all('image' not in p and 'images' not in p for p in self.bridge.calls))
        current=self.store.ingest(message(104,text='/current'),'secret')
        self.assertIn(scenes[-1],current[1])

    def test_queued_feedback_accumulates_and_explicit_reselection_can_branch(self):
        source=self.completed()
        self.store.ingest(callback(101,'discuss',source),'secret')
        self.store.ingest(message(102,text='Make it red'),'secret')
        first=self.store.next()
        self.store.ingest(message(103,text='Make the lighting warm'),'secret')
        self.store.update(first,state='done',generated_prompt='A red teapot in cool window light.',output_path='images/red.png')
        second=self.store.next();history,_=self.store.context(second)
        self.assertEqual(history[-1]['currentScenePrompt'],'A red teapot in cool window light.')
        self.store.update(second,state='done',generated_prompt='A red teapot in warm window light.',output_path='images/warm.png')
        self.store.ingest(callback(104,'discuss',source),'secret')
        self.store.ingest(message(105,text='Try a different table'),'secret')
        history,_=self.store.context(self.store.next())
        self.assertEqual(history[-1]['currentScenePrompt'],'A blue teapot')

    def test_chat_transport_is_text_only(self):
        bridge=bot.Bridge()
        with patch.object(bridge,'local',return_value={'action':'generate'}) as send:
            bridge.converse('Warmer light',[{'currentScenePrompt':'A teapot.'}],True,options={**bot.bot_chat.DEFAULT,'systemPrompt':'Fixture instructions'})
        data=send.call_args.args[2]
        self.assertEqual(send.call_args.args[1],'/api/image-chat/respond')
        self.assertNotIn('image',data);self.assertNotIn('images',data)
        self.assertTrue(data['forceGenerate'])

    def test_old_edit_sessions_and_unsubmitted_jobs_are_retired(self):
        self.invite();self.store.ingest(message(100,text='A blue teapot'),'secret')
        with self.store.connect() as db:
            db.execute("UPDATE sessions SET mode='edit',reference=? WHERE chat=10",(bot.json.dumps({'kind':'telegram','file_id':'old'}),))
            db.execute("UPDATE jobs SET mode='edit' WHERE state='queued'")
        migrated=bot.Store(self.store.path)
        self.assertEqual(migrated.mode(10),'chat');self.assertIsNone(migrated.next())
        with migrated.connect() as db:
            self.assertIsNone(db.execute('SELECT reference FROM sessions WHERE chat=10').fetchone()[0])
            self.assertEqual(db.execute('SELECT state FROM jobs').fetchone()[0],'cancelled')

    def test_greeting_never_reuses_saved_scene_to_generate(self):
        self.completed(mode='chat')
        for update,text in enumerate(['Приветствую','Hello!','/chat Привет'],101):
            answer=self.store.ingest(message(update,text=text),'secret')
            self.assertIsNotNone(answer);self.assertIsNone(self.store.next())
        self.assertFalse(self.bridge.calls)

    def test_profiles_names_prefixes_and_manifest_are_attributed_per_user(self):
        self.invite(10);self.invite(20)
        for index,(user,name) in enumerate([(10,'Anna'),(20,'Марія')],100):
            update=message(index,user,user,'A teapot');update['message']['from'].update(first_name=name,username='user'+str(user))
            self.store.ingest(update,'secret')
        first=self.store.next();self.store.update(first,gallery_key='Images/Telegram/Anna.png',state='done')
        second=self.store.next();self.store.update(second,gallery_key='Images/Telegram/Maria.png',state='done')
        bot.bot_gallery.publish(self.store)
        items=bot.json.loads(bot.bot_gallery.MANIFEST.read_text(encoding='utf-8'))['items']
        self.assertEqual(items['Images/Telegram/Anna.png']['ownerName'],'Anna')
        self.assertEqual(items['Images/Telegram/Maria.png']['ownerName'],'Марія')
        self.assertNotEqual(items['Images/Telegram/Anna.png']['ownerKey'],items['Images/Telegram/Maria.png']['ownerKey'])
        prefix=bot.bot_gallery.prefix({'display_name':'../Name: bad/path'},10,5)
        self.assertTrue(prefix.startswith('Images/Telegram/'));self.assertNotIn('..',prefix)
        self.assertTrue(prefix.endswith('job-5'))

    def test_upload_is_saved_unchanged_separately_without_generation(self):
        import io
        from PIL import Image
        self.invite()
        update=message(100,text='');update['message']['photo']=[{'file_id':'file-1','file_unique_id':'unique-1'}]
        update['message']['from'].update(first_name='Anna')
        self.store.ingest(update,'secret');self.store.ingest(update,'secret')
        out=io.BytesIO();Image.new('RGB',(16,16),'blue').save(out,format='PNG');data=out.getvalue()
        self.telegram.download=lambda file_id:data
        bot.upload_once(self.store,self.telegram)
        self.assertIsNone(self.store.next());self.assertFalse(self.bridge.calls)
        with self.store.connect() as db:
            uploads=db.execute('SELECT * FROM uploads').fetchall()
        self.assertEqual(len(uploads),1);self.assertEqual(uploads[0]['state'],'done')
        self.assertEqual((bot.bot_gallery.OUTPUT/uploads[0]['path']).read_bytes(),data)
        self.assertTrue(uploads[0]['path'].startswith('Images/Telegram-Uploads/'))
        item=bot.json.loads(bot.bot_gallery.MANIFEST.read_text(encoding='utf-8'))['items'][uploads[0]['path']]
        self.assertEqual(item['category'],'upload');self.assertEqual(item['ownerName'],'Anna')

    def test_unauthorized_images_never_enter_upload_queue(self):
        update=message(100,text='');update['message']['photo']=[{'file_id':'file-1'}]
        self.assertIsNone(self.store.ingest(update,'secret'))
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM uploads').fetchone()[0],0)


if __name__ == "__main__":
    unittest.main()
