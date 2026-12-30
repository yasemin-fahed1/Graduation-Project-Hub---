"""Regression tests on a database copy and a local HTTP Ollama protocol fixture."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as hub
from kora_chat import chat_payload, local_url, model_name


class OllamaFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == '/api/chat'
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(payload)
        self.send_response(200)
        if not payload['stream']:
            result = json.dumps({'message': {'content': 'Analysis result'}}).encode()
            self.send_header('Content-Length', str(len(result)))
            self.end_headers()
            self.wfile.write(result)
            return
        self.send_header('Content-Type', 'application/x-ndjson')
        self.end_headers()
        def send(content='', done=False, error=None):
            record = {'message': {'content': content}, 'done': done}
            if error:
                record['error'] = error
            if done:
                record['done_reason'] = getattr(self.server,'done_reason','stop')
            self.wfile.write((json.dumps(record, ensure_ascii=False)+'\n').encode())
            self.wfile.flush()
        try:
            send('مرحباً ')
            self.server.first_sent.set()
            self.server.unblock.wait(timeout=5)
            if self.server.fail:
                return  # Deliberate EOF without done.
            send('Kora')
            send(done=True)
        except (BrokenPipeError, ConnectionResetError):
            pass


class KoraTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = hub.DB_PATH
        self.old_config = dict(hub.app.config)
        hub.DB_PATH = Path(self.tmp.name)/'hub.db'
        shutil.copy2(self.old_db, hub.DB_PATH)
        hub.app.config.update(TESTING=True, TEST_CSRF=True)
        hub.init_db()
        self.clients = {}
        with hub.get_db() as db:
            for role in ('student', 'doctor', 'admin'):
                uid = db.execute("INSERT INTO users(name,email,password,role,created_at,language) VALUES(?,?,?,?,?,?)",
                    ('Test '+role, role+'@kora.invalid','unused',role,'2026-01-01','en')).lastrowid
                client=hub.app.test_client()
                with client.session_transaction() as sess:
                    sess['user_id']=uid
                    sess['_csrf']='test-token'
                self.clients[role] = client
        self.client = self.clients['student']
        self.server = ThreadingHTTPServer(('127.0.0.1',0), OllamaFixture)
        self.server.requests=[]; self.server.fail=False
        self.server.unblock=threading.Event(); self.server.first_sent=threading.Event()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.env=patch.dict(os.environ, {'OLLAMA_BASE_URL':f'http://127.0.0.1:{self.server.server_port}', 'OLLAMA_MODEL':'llama3.2'})
        self.env.start()
        self.cid=self.new(self.client)
        self.path=f'/ai-assistant/{self.cid}/send'

    def tearDown(self):
        self.server.unblock.set()
        self.server.shutdown(); self.server.server_close()
        self.env.stop()
        hub.DB_PATH=self.old_db
        hub.app.config.clear();hub.app.config.update(self.old_config)
        self.tmp.cleanup()

    def new(self, client):
        response=client.post('/ai-assistant/new',data={'_csrf':'test-token'})
        self.assertEqual(response.status_code,302)
        return int(response.location.split('=')[-1])

    def send(self, message, client=None, **extra):
        return (client or self.client).post(self.path,json={'message':message,'_csrf':'test-token'},
                    headers={'Accept':'application/x-ndjson'},**extra)

    def test_stream_protocol_persistence_context_and_roles(self):
        response=self.send('My project uses Flask and SQLite',buffered=False)
        self.assertEqual(response.status_code,200)
        self.assertIn('application/x-ndjson',response.content_type)
        iterator=iter(response.response)
        accepted=json.loads(next(iterator))
        self.assertEqual(accepted['type'],'accepted')
        delta=json.loads(next(iterator))
        self.assertEqual(delta,{'type':'delta','text':'مرحباً '})
        self.assertFalse(self.server.unblock.is_set())
        with hub.get_db() as db:
            rows=db.execute('SELECT role,content FROM ai_messages WHERE conversation_id=?',(self.cid,)).fetchall()
            self.assertEqual([tuple(x) for x in rows],[('user','My project uses Flask and SQLite')])
        # Other roles cannot access this student's conversation, even while streaming.
        for role in ('doctor','admin'):
            self.assertEqual(self.clients[role].get(f'/ai-assistant?conversation_id={self.cid}').status_code,404)
            self.assertEqual(self.send('private?',client=self.clients[role]).status_code,404)
        self.assertEqual(self.send('another').status_code,409)
        self.server.unblock.set()
        self.assertEqual([json.loads(x)['type'] for x in iterator],['delta','done'])
        response.close()
        with hub.get_db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT role,content FROM ai_messages WHERE conversation_id=? ORDER BY id',(self.cid,))],
                             [('user','My project uses Flask and SQLite'),('assistant','مرحباً Kora')])
        response=self.send('What database did I mention?',buffered=True)
        self.assertEqual(json.loads(response.data.splitlines()[-1])['type'],'done')
        payload=self.server.requests[-1]
        self.assertEqual(payload['model'],'llama3.2')
        self.assertEqual(payload['keep_alive'],'20m')
        self.assertTrue(payload['stream'])
        self.assertIn({'role':'user','content':'My project uses Flask and SQLite'},payload['messages'])
        self.assertIn({'role':'assistant','content':'مرحباً Kora'},payload['messages'])
        self.assertIn('مرحباً Kora',self.client.get(f'/ai-assistant?conversation_id={self.cid}').get_data(as_text=True))

    def test_failure_and_recovery_and_legacy_json(self):
        self.server.fail=True; self.server.unblock.set()
        response=self.send('First attempt',buffered=True)
        self.assertEqual([json.loads(x)['type'] for x in response.data.splitlines()],['accepted','delta','error'])
        with hub.get_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_messages WHERE conversation_id=? AND role='assistant'",(self.cid,)).fetchone()[0],0)
        self.server.fail=False
        response=self.client.post(self.path,json={'message':'Retry','_csrf':'test-token'})
        self.assertEqual(response.json,{'ok':True,'answer':'مرحباً Kora'})
        self.assertEqual(self.client.post(self.path,json={'message':'No csrf'}).status_code,400)

    def test_closed_stream_releases_slot_and_length_limit_is_reported(self):
        response=self.send('Close before generation',buffered=False)
        self.assertEqual(json.loads(next(iter(response.response)))['type'],'accepted')
        response.close()
        self.server.unblock.set()
        self.server.done_reason='length'
        response=self.send('Continue after close',buffered=True)
        self.assertTrue(json.loads(response.data.splitlines()[-1])['limited'])
        with hub.get_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_messages WHERE conversation_id=? AND role='assistant'",(self.cid,)).fetchone()[0],1)

    def test_latest_context_bounded_and_first_anchor_preserved(self):
        rows=[{'id':i,'role':'user' if i%2 else 'assistant','content':('info '+str(i)+' ')*600} for i in range(1,30)]
        first={'id':0,'role':'user','content':'Important project name: Atlas'}
        p=chat_payload('Follow up','ar',rows[-12:],first)
        history=p['messages'][1:-1]
        self.assertEqual(history[0]['content'],first['content'])
        self.assertIn('29',history[-1]['content'])
        self.assertLessEqual(sum(len(m['content']) for m in history),6000)
        self.assertEqual(p['messages'][-1]['content'],'Follow up')
        self.assertIn('Reply in Arabic',p['messages'][0]['content'])
        self.assertGreater(chat_payload('شرح مفصل','ar',[],None)['options']['num_predict'],p['options']['num_predict'])

    def test_local_only_and_idea_analysis(self):
        with patch.dict(os.environ,{'OLLAMA_BASE_URL':'https://external.invalid'}):
            with self.assertRaises(ValueError): local_url()
        with patch.dict(os.environ,{'OLLAMA_MODEL':'other-model'}):
            with self.assertRaises(ValueError): model_name()
        self.assertEqual(hub.external_analysis({'title':'Test'},'en'),'Analysis result')
        self.assertFalse(self.server.requests[-1]['stream'])

    def test_bilingual_ui_and_all_roles(self):
        for role, client in self.clients.items():
            cid=self.new(client)
            url=f'/ai-assistant?conversation_id={cid}'
            for lang, expected in (('en','Kora, Your AI Assistant'),('ar','كورا، مساعدك الذكي')):
                client.post('/language',data={'language':lang,'_csrf':'test-token'})
                body=client.get(url).get_data(as_text=True)
                self.assertIn(expected,body)
                self.assertIn('dir="'+('rtl' if lang=='ar' else 'ltr')+'"',body)
                self.assertIn('محادثة جديدة' if lang=='ar' else 'New conversation',body)
                self.assertIn('إرسال الرسالة' if lang=='ar' else 'Send message',body)
                if lang=='ar':
                    self.assertNotIn('>New conversation',body)
                    self.assertNotIn('>Previous conversations',body)


if __name__=='__main__':
    unittest.main()
