"""Integration and non-destructive migration tests against a temporary database clone."""
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from werkzeug.security import generate_password_hash
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app as hub
from enhancements import task_stats

class EnhancementTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.original=hub.DB_PATH
        self.original_upload=hub.UPLOAD_DIR
        hub.DB_PATH=Path(self.temp.name)/'hub.db'
        hub.UPLOAD_DIR=Path(self.temp.name)/'uploads'
        shutil.copy2(self.original,hub.DB_PATH)
        shutil.copytree(self.original_upload,hub.UPLOAD_DIR)
        hub.app.config.update(TESTING=True,TEST_CSRF=False)
        hub.init_db()
        self.ids={};self.clients={}
        with hub.get_db() as db:
            for name,role in [('Student One','student'),('Student Two','student'),('Doctor One','doctor'),('Doctor Two','doctor'),('System Admin','admin')]:
                uid=db.execute('INSERT INTO users(name,email,password,role,created_at,language) VALUES(?,?,?,?,?,?)',
                    (name,name.replace(' ','').lower()+'@test.invalid',generate_password_hash('tests-only-password'),role,'2026-01-01','en')).lastrowid
                self.ids[name]=uid
                c=hub.app.test_client()
                with c.session_transaction() as session: session['user_id']=uid;session['language']='en'
                self.clients[name]=c
        self.s1=self.clients['Student One'];self.s2=self.clients['Student Two'];self.d1=self.clients['Doctor One'];self.d2=self.clients['Doctor Two'];self.admin=self.clients['System Admin']
    def tearDown(self):
        hub.DB_PATH=self.original;hub.UPLOAD_DIR=self.original_upload;hub.app.config['TEST_CSRF']=False
        self.temp.cleanup()
    def post(self,c,path,data,code=302):
        r=c.post(path,data=data)
        self.assertEqual(r.status_code,code,(path,r.get_data(as_text=True)[:300]));return r
    def create(self,c,title,doctor=None):
        self.post(c,'/ideas',{'title':title,'category':'Web Application','description':'Unique project functions and a practical workflow'})
        with hub.get_db() as db: pid=db.execute('SELECT id FROM projects WHERE title=?',(title,)).fetchone()[0]
        if doctor: self.post(doctor,f'/ideas/{pid}/review',{'status':'Approved'})
        return pid
    def task(self,pid,title='Build API',**extra):
        return dict(project_id=pid,title=title,description='Implement project endpoints and validate data.',received_date='2026-01-01',due_date='2026-01-02',**extra)
    def phase(self,pid,title='Requirements',**extra):
        d=dict(project_id=pid,title=title,description='Collect and verify requirements',start_date='2026-01-01',end_date='2026-01-02',progress=50,status='In Progress')
        d.update(extra);return d

    def test_migrations_idempotent_and_preserve_rows(self):
        with sqlite3.connect(self.original) as base,hub.get_db() as migrated:
            for table in ('users','projects','tasks','milestones','comments','files','messages','notifications','project_members','project_team_entries','evaluations','project_ratings','favorites'):
                cols=[r[1] for r in base.execute(f'PRAGMA table_info({table})')]
                # All original record values unchanged except explicitly documented safe link fields;
                # historic NULL project IDs may be resolved if unambiguous.
                if table in ('tasks','milestones'): cols=[c for c in cols if c!='project_id']
                rows=base.execute(f"SELECT {','.join(cols)} FROM {table} ORDER BY id").fetchall()
                got=migrated.execute(f"SELECT {','.join(cols)} FROM {table} WHERE id IN (SELECT id FROM {table}) ORDER BY id").fetchall()
                self.assertEqual([tuple(x) for x in got[:len(rows)]],rows,table)
            before=migrated.execute('SELECT COUNT(*) FROM task_progress_history').fetchone()[0]
        hub.init_db();hub.init_db()
        with hub.get_db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM task_progress_history').fetchone()[0],before)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())

    def test_idea_owner_scope_and_assignment(self):
        p1=self.create(self.s1,'Owner Project One');p2=self.create(self.s2,'Owner Project Two')
        body=self.d1.get('/ideas').get_data(as_text=True)
        for t in ('Owner Project One','Owner Project Two','Student One','Student Two'):self.assertIn(t,body)
        self.post(self.d1,f'/ideas/{p1}/review',{'status':'Needs changes','comment':'Revise the purpose'})
        self.post(self.d2,f'/ideas/{p1}/review',{'status':'Approved'},403)
        self.post(self.s2,f'/ideas/{p1}/review',{'status':'Approved'},403)
        self.assertNotIn('Owner Project One',self.d2.get('/ideas').get_data(as_text=True))
        self.assertNotIn('Owner Project Two',self.s1.get('/ideas').get_data(as_text=True))
        self.post(self.admin,f'/ideas/{p2}/review',{'status':'Approved','supervisor_id':self.ids['Doctor Two']})
        with hub.get_db() as db:
            self.assertEqual(db.execute('SELECT supervisor_id FROM projects WHERE id=?',(p2,)).fetchone()[0],self.ids['Doctor Two'])
            self.assertEqual(db.execute('SELECT author_id FROM comments WHERE project_id=?',(p1,)).fetchone()[0],self.ids['Doctor One'])
        self.assertIn('Revise the purpose',self.s1.get('/feedback').get_data(as_text=True))

    def test_task_validation_assignment_mutation_and_live_stats(self):
        pid=self.create(self.s1,'Smart Compass Assistant',self.d1)
        other=self.create(self.s2,'Other Task Project',self.d2)
        with hub.get_db() as db:
            db.execute('INSERT INTO project_members(project_id,user_id) VALUES(?,?)',(pid,self.ids['Student Two']))
        self.post(self.d2,'/tasks',self.task(pid),403)
        self.post(self.d1,'/tasks',self.task(pid,assignee_id=self.ids['Doctor Two']),400)
        self.post(self.d1,'/tasks',dict(self.task(pid),due_date='2025-01-01'),400)
        self.post(self.d1,'/tasks',dict(self.task(pid),description=''),400)
        self.post(self.d1,'/tasks',self.task(pid,assignee_id=self.ids['Student One']))
        self.post(self.d1,'/tasks',self.task(pid,assignee_id=self.ids['Student One']))
        with hub.get_db() as db:
            rows=db.execute('SELECT * FROM tasks WHERE project_id=?',(pid,)).fetchall(); self.assertEqual(len(rows),1)
            tid=rows[0]['id'];self.assertEqual(rows[0]['assignee_id'],self.ids['Student One'])
            self.assertEqual(task_stats(db,pid)['percent'],0)
        self.assertIn('Implement project endpoints',self.s1.get('/tasks').get_data(as_text=True))
        self.assertNotIn('Implement project endpoints',self.s2.get('/tasks').get_data(as_text=True))
        self.post(self.s2,f'/tasks/{tid}/status',{'status':'Done'},403)
        self.post(self.s1,f'/tasks/{tid}/status',{'status':'Done'})
        self.post(self.d1,f'/tasks/{tid}/edit',dict(self.task(pid,assignee_id=self.ids['Student One']),description='Updated requirements and tests'))
        self.assertIn('Updated requirements',self.s1.get('/tasks').get_data(as_text=True))
        self.assertIn('100%',self.d1.get(f'/analytics?project_id={pid}').get_data(as_text=True))
        self.assertEqual(self.d2.get(f'/analytics?project_id={pid}').status_code,403)
        self.post(self.d2,f'/tasks/{tid}/delete',{},403)
        self.post(self.d1,f'/tasks/{tid}/delete',{})
        with hub.get_db() as db:
            self.assertIsNone(task_stats(db,pid)['percent'])
            self.assertIsNotNone(db.execute('SELECT deleted_at FROM tasks WHERE id=?',(tid,)).fetchone()[0])
            self.assertGreaterEqual(db.execute('SELECT COUNT(*) FROM task_progress_history WHERE project_id=?',(pid,)).fetchone()[0],3)
        self.assertIn('Insufficient task data',self.d1.get('/analytics').get_data(as_text=True))

    def test_milestone_validation_overlap_and_translation(self):
        pid=self.create(self.s1,'Smart Compass Assistant',self.d1)
        self.post(self.d1,'/timeline',self.phase(pid,progress=101),400)
        self.post(self.d1,'/timeline',self.phase(pid,start_date='2026-02-01'),400)
        self.post(self.d2,'/timeline',self.phase(pid),403)
        self.post(self.d1,'/timeline',self.phase(pid,progress=100))
        with hub.get_db() as db:
            m=db.execute('SELECT * FROM milestones WHERE project_id=?',(pid,)).fetchone()
            self.assertEqual(m['status'],'Completed');self.assertEqual(m['progress'],100);mid=m['id']
        r=self.d1.post('/timeline',data=self.phase(pid,'Testing Phase'),follow_redirects=True)
        self.assertIn('overlaps other phases',r.get_data(as_text=True))
        self.post(self.d1,f'/timeline/{mid}/edit',self.phase(pid,'Design',progress=65))
        self.post(self.s1,'/language',{'language':'ar'})
        body=self.s1.get('/timeline').get_data(as_text=True)
        for term in ('التصميم','مرحلة الاختبار','المساعد الذكي للبوصلة','65%'):self.assertIn(term,body)
        self.post(self.d2,f'/timeline/{mid}/delete',{},403)
        self.post(self.s1,f'/timeline/{mid}/delete',{},403)
        self.post(self.d1,f'/timeline/{mid}/delete',{})
        with hub.get_db() as db: self.assertIsNotNone(db.execute('SELECT deleted_at FROM milestones WHERE id=?',(mid,)).fetchone()[0])

    def test_notes_permissions(self):
        pid=self.create(self.s1,'Note Project',self.d1)
        form=dict(project_id=pid,title='Improve design',body='Specific note contents',note_type='Required change')
        self.post(self.d2,'/feedback',form,403);self.post(self.s1,'/feedback',form,403)
        self.post(self.d1,'/feedback',form);self.post(self.admin,'/feedback',dict(form,title='Administrative note'))
        with hub.get_db() as db:
            note=db.execute("SELECT id,author_id,author_role FROM comments WHERE project_id=? AND title='Improve design'",(pid,)).fetchone()
            admin_note=db.execute("SELECT id FROM comments WHERE project_id=? AND title='Administrative note'",(pid,)).fetchone()[0]
            self.assertEqual(note['author_role'],'doctor');self.assertEqual(note['author_id'],self.ids['Doctor One'])
        for c in (self.s1,self.d1,self.admin):
            body=c.get('/feedback').get_data(as_text=True)
            self.assertIn('Specific note contents',body);self.assertIn('Doctor One',body)
        for c in (self.s2,self.d2): self.assertNotIn('Specific note contents',c.get('/feedback').get_data(as_text=True))
        self.post(self.d1,f'/feedback/{admin_note}/edit',form,403)
        self.post(self.admin,f'/feedback/{note["id"]}/edit',dict(form,body='Revised note'))
        self.assertIn('Revised note',self.s1.get('/feedback').get_data(as_text=True))
        self.post(self.d1,f'/feedback/{note["id"]}/delete',{})
        self.assertNotIn('Revised note',self.s1.get('/feedback').get_data(as_text=True))

    def test_guide_draft_analysis_pdf_similarity_resubmit(self):
        self.create(self.s2,'Related library system',self.d2)
        data=dict(title='Library Research Proposal',category='Web Application',description='A connected library booking system for students and readers with project functions and practical workflow.',
                  problem='Students cannot locate available seats quickly',audience='University students and librarians',
                  solution='Display library seats and support booking',features='Search seat availability booking cancellation reminders practical workflow',technology='Flask SQLite',action='analyze')
        r=self.post(self.s1,'/assistant',data)
        with hub.get_db() as db:
            p=db.execute('SELECT * FROM projects WHERE title=?',(data['title'],)).fetchone()
            pid=p['id'];result=json.loads(p['idea_analysis'])
            self.assertEqual(p['status'],'Draft');self.assertEqual(result['mode'],'local');self.assertTrue(result['matches']);self.assertTrue(result['rubric'])
        self.assertNotIn(data['title'],self.d1.get('/ideas').get_data(as_text=True))
        self.assertNotIn(data['title'],self.admin.get('/data-entry/export').get_data(as_text=True))
        self.assertEqual(self.s2.get(f'/assistant?project_id={pid}').status_code,403)
        self.assertEqual(self.d1.get(f'/assistant/{pid}/report.pdf').status_code,403)
        for lang in ('en','ar'):
            self.post(self.s1,'/language',{'language':lang})
            pdf=self.s1.get(f'/assistant/{pid}/report.pdf')
            self.assertEqual(pdf.status_code,200);self.assertTrue(pdf.data.startswith(b'%PDF-'));self.assertGreater(len(pdf.data),5000);pdf.close()
        self.post(self.s1,'/assistant',dict(data,action='submit',project_id=pid))
        self.post(self.d1,f'/ideas/{pid}/review',{'status':'Needs changes','comment':'Add accessibility'})
        self.assertIn('Add accessibility',self.s1.get(f'/assistant?project_id={pid}').get_data(as_text=True))
        self.post(self.s1,'/assistant',dict(data,project_id=pid,action='submit',features='Booking search accessibility and reminders'))
        with hub.get_db() as db:
            p=db.execute('SELECT * FROM projects WHERE id=?',(pid,)).fetchone()
            self.assertEqual(p['status'],'Pending');self.assertEqual(p['supervisor_id'],self.ids['Doctor One'])
            self.assertEqual(p['features'],'Booking search accessibility and reminders')
        self.post(self.s2,'/assistant',dict(data,project_id=pid,action='save'),403)
        # The shipped app uses local Ollama; test its result and offline fallback using a stub.
        with patch.object(hub,'external_analysis',return_value='Configured provider result'):
            r=self.post(self.s2,'/assistant',dict(data,title='Provider proposal',action='ai'))
            with hub.get_db() as db:
                p=db.execute("SELECT idea_analysis FROM projects WHERE title='Provider proposal'").fetchone()
                self.assertEqual(json.loads(p[0])['mode'],'ollama')
        with patch.object(hub,'external_analysis',side_effect=RuntimeError('test provider outage')):
            r=self.s2.post('/assistant',data=dict(data,title='Fallback proposal',action='ai'),follow_redirects=True)
            self.assertIn('Ollama is unavailable',r.get_data(as_text=True))
            with hub.get_db() as db:
                p=db.execute("SELECT idea_analysis FROM projects WHERE title='Fallback proposal'").fetchone()
                self.assertEqual(json.loads(p[0])['mode'],'local')

    def test_csrf_and_language(self):
        hub.app.config['TEST_CSRF']=True
        self.post(self.s1,'/language',{'language':'ar'},400)
        self.s1.get('/')
        with self.s1.session_transaction() as s: token=s['_csrf']
        self.post(self.s1,'/language',{'language':'ar','_csrf':token})
        for path in ('/ideas','/tasks','/timeline','/feedback','/analytics','/assistant','/similarity'):
            r=self.s1.get(path)
            self.assertEqual(r.status_code,200)
            self.assertIn('dir="rtl"',r.get_data(as_text=True))
        self.post(self.s1,'/language',{'language':'en','_csrf':token})
        self.assertIn('dir="ltr"',self.s1.get('/').get_data(as_text=True))

if __name__=='__main__': unittest.main(verbosity=2)
