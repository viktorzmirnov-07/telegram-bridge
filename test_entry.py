import json,unittest
from unittest.mock import patch
import bot
from test_mini_app import Fixture

class EntryTests(Fixture,unittest.TestCase):
    def setUp(self):
        self.setup_fixture();self.store.mini_app_url='https://app.test/';self.counter=100
    def tearDown(self):self.cleanup_fixture()
    def message(self,text='',user=20,**extra):
        self.counter+=1
        return {'update_id':self.counter,'message':{'message_id':self.counter,'chat':{'id':user,'type':'private'},'from':{'id':user,'first_name':'Test'},'text':text,**extra}}
    def test_legacy_commands_prompts_and_uploads_do_not_queue_or_change_scene(self):
        before=self.service.state(20)['thread']
        for text in ('/chat','/generate','/clear','/new','/settings','/loras','A blue teapot'):
            answer=self.store.ingest(self.message(text),'invite')
            self.assertIn('Open app',answer[1])
        self.store.ingest(self.message(photo=[{'file_id':'photo','file_unique_id':'photo'}]),'invite')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM uploads').fetchone()[0],0)
        self.assertEqual(self.service.state(20)['thread'],before)
    def test_invitation_required_and_duplicates_ignored(self):
        denied=self.store.ingest(self.message('/start wrong',user=99),'invite')
        self.assertIn('invitation-only',denied[1])
        update=self.message('/start invite',user=99)
        self.assertIn('Welcome',self.store.ingest(update,'invite')[1])
        self.assertIsNone(self.store.ingest(update,'invite'))
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute('SELECT 1 FROM users WHERE user=99').fetchone())
        self.assertEqual(self.service.state(99)['mode'],'auto')
    def test_old_inline_controls_are_inert(self):
        for action in ('image:again:1','chatctl:new','settings:home','loras:fake:clear:0'):
            update=self.message();message=update.pop('message')
            update['callback_query']={'id':'fixture','from':message['from'],'message':message,'data':action}
            self.assertIn('Open app',self.store.ingest(update,'invite')[1])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0],0)
    def test_entry_removes_old_keyboard_and_images_link_to_app(self):
        transport=bot.Telegram('fake-token',self.store)
        with patch.object(transport,'call',return_value={}) as call:
            transport.text(20,'Open app')
            self.assertEqual(json.loads(call.call_args.args[1]['reply_markup']),{'remove_keyboard':True})
        job=self.send(20)
        with self.store.connect() as db:db.execute("UPDATE jobs SET state='delivering' WHERE id=?",(job['id'],))
        with patch.object(transport,'call',return_value={}) as call:
            transport.image(20,b'png',0)
            fields=call.call_args.args[1];markup=json.loads(fields['reply_markup'])
            self.assertEqual(markup['inline_keyboard'],[[{'text':'Open app','web_app':{'url':'https://app.test/'}}]])
            self.assertNotIn('callback_data',fields['reply_markup'])

if __name__=='__main__':unittest.main()
