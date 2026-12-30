"""Non-destructive integration tests: use a temporary clone of the shipped database."""
import csv
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app as hub

class GraduationHubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.old_db, cls.old_upload=hub.DB_PATH,hub.UPLOAD_DIR
        hub.DB_PATH=Path(cls.tmp.name)/'hub.db'
        hub.UPLOAD_DIR=Path(cls.tmp.name)/'uploads'
        shutil.copy2(cls.old_db, hub.DB_PATH)
        shutil.copytree(cls.old_upload, hub.UPLOAD_DIR)
        hub.app.config['TESTING']=True
        hub.init_db()
        cls.clients={}
        cls.ids={}
        cls.previous_env={k:os.environ.get(k) for k in ('ADMIN_INVITE_CODE','DOCTOR_INVITE_CODE')}
        os.environ['ADMIN_INVITE_CODE']='test-admin-code'
        os.environ['DOCTOR_INVITE_CODE']='test-doctor-code'
        for role in ('student','doctor','admin'):
            c=hub.app.test_client()
            c.post('/language',data={'language':'ar'})
            email=f'qa-{role}@example.invalid'
            r=c.post('/register',data={'name':f'اختبار {role}','email':email,'password':'QA-Only-2026!', 'role':role,'invite_code':f'test-{role}-code'},follow_redirects=True)
            assert 'تم إنشاء الحساب' in r.get_data(as_text=True), role
            r=c.post('/login',data={'email':email,'password':'QA-Only-2026!','role':role},follow_redirects=True)
            assert 'مرحباً بعودتك' in r.get_data(as_text=True),role
            with c.session_transaction() as s: cls.ids[role]=s['user_id']
            cls.clients[role]=c

    @classmethod
    def tearDownClass(cls):
        hub.DB_PATH,hub.UPLOAD_DIR=cls.old_db,cls.old_upload
        cls.tmp.cleanup()
        for k,v in cls.previous_env.items():
            if v is None: os.environ.pop(k,None)
            else: os.environ[k]=v

    def post(self,role,path,data,expected=None,follow=True):
        response=self.clients[role].post(path,data=data,follow_redirects=follow)
        self.assertIn(response.status_code,(200,302))
        if expected: self.assertIn(expected,response.get_data(as_text=True))
        return response

    def test_01_landing_and_languages(self):
        c=hub.app.test_client()
        en=c.get('/').get_data(as_text=True)
        for marker in ('autoplay loop muted playsinline','graduation-promo.mp4','data-stat="projects"','Explore the platform'):
            self.assertIn(marker,en)
        self.assertIn('dir="ltr"',en)
        c.post('/language',data={'language':'ar'})
        ar=c.get('/').get_data(as_text=True)
        self.assertIn('dir="rtl"',ar)
        self.assertIn('من الفكرة',ar)
        for key,query in [('projects','SELECT COUNT(*) FROM projects'),('students',"SELECT COUNT(*) FROM users WHERE role='student'"),('doctors',"SELECT COUNT(*) FROM users WHERE role='doctor'")]:
            with hub.get_db() as db: count=db.execute(query).fetchone()[0]
            self.assertIn(f'data-stat="{key}">{count}</strong>', ar)
        with c.get('/static/video/graduation-promo.mp4',headers={'Range':'bytes=0-1000'}) as response:
            self.assertEqual(response.status_code,206)
        self.assertEqual(c.get('/tasks').status_code,302)
        self.assertIn('يرجى تسجيل الدخول',c.get('/login').get_data(as_text=True))
        fail=c.post('/login',data={'email':'qa-student@example.invalid','password':'wrong','role':'admin'})
        self.assertIn('غير صحيح',fail.get_data(as_text=True))

    def test_02_role_routes_and_language_isolation(self):
        all_pages=['/','/ideas','/tasks','/timeline','/feedback','/files','/chat','/assistant','/similarity','/leaderboard','/favorites','/notifications','/analytics']
        for role,c in self.clients.items():
            for language in ('ar','en'):
                c.post('/language',data={'language':language})
                for path in all_pages+['/evaluation','/students-projects','/data-entry','/data-entry/template','/data-entry/export']:
                    expected=403 if (path=='/evaluation' and role=='student' or path.startswith(('/students-projects','/data-entry')) and role!='admin') else 200
                    r=c.get(path)
                    self.assertEqual(r.status_code,expected,(role,language,path))
                    if r.mimetype=='text/html':
                        body=r.get_data(as_text=True)
                        self.assertIn('dir="rtl"' if language=='ar' else 'dir="ltr"',body)
                        self.assertEqual('css/arabic.css' in body,language=='ar')
                if language=='en':
                    self.assertIn('Dashboard',c.get('/').get_data(as_text=True))
                else: self.assertIn('لوحة التحكم',c.get('/').get_data(as_text=True))
            c.post('/language',data={'language':'ar'})

    def test_03_full_project_workflow(self):
        self.post('student','/ideas',{'title':'مشروع اختبار الجودة','category':'Web Application','description':'منصة تنظيم المكتبة والمهام','technology':'Flask'},'تم إرسال فكرة المشروع')
        with hub.get_db() as db:
            p=db.execute('SELECT * FROM projects WHERE title=?',('مشروع اختبار الجودة',)).fetchone()
            pid=p['id']
            self.assertEqual(p['category'],'Web Application')
            self.assertEqual(p['status'],'Pending')
        self.assertEqual(self.clients['student'].post(f'/ideas/{pid}/review',data={'status':'Approved'}).status_code,403)
        self.assertEqual(self.clients['student'].post('/tasks',data={'project_id':pid,'title':'مهمة غير مصرح بها'}).status_code,403)
        with hub.get_db() as db: other=db.execute('SELECT id FROM projects WHERE student_id IS NOT NULL AND student_id<>? LIMIT 1',(self.ids['student'],)).fetchone()
        if other:
            self.assertEqual(self.clients['student'].get('/chat',query_string={'project_id':other[0]}).status_code,403)
        self.post('doctor',f'/ideas/{pid}/review',{'status':'Approved','comment':'ملاحظات اختبار الجودة'},'تم حفظ المراجعة')
        self.assertIn('ملاحظات اختبار الجودة',self.clients['student'].get('/feedback').get_data(as_text=True))
        self.assertIn('تغيّرت حالة مشروعك',self.clients['student'].get('/notifications').get_data(as_text=True))
        self.post('doctor','/tasks',{'title':'مهمة اختبار','project_id':pid,'description':'تفاصيل التنفيذ','received_date':'2025-12-01','due_date':'2026-01-01'},'تمت إضافة المهمة')
        with hub.get_db() as db: tid=db.execute('SELECT id FROM tasks WHERE project_id=?',(pid,)).fetchone()[0]
        self.post('student',f'/tasks/{tid}/status',{'status':'Done'},'تم تحديث المهمة')
        self.post('doctor','/timeline',{'title':'مرحلة اختبار','project_id':pid,'description':'مرحلة موثقة','start_date':'2026-01-01','end_date':'2026-01-02'},'تمت إضافة المرحلة')
        self.assertIn('مرحلة اختبار',self.clients['student'].get('/timeline').get_data(as_text=True))
        self.post('student','/files',{'project_id':str(pid),'file':(io.BytesIO(b'qa-test-contents'),'ملف.txt')},'تم رفع الملف')
        with hub.get_db() as db: fid=db.execute('SELECT id FROM files WHERE project_id=?',(pid,)).fetchone()[0]
        with self.clients['student'].get(f'/files/{fid}/download') as response:
            self.assertEqual(response.data,b'qa-test-contents')
        with self.clients['doctor'].get(f'/files/{fid}/download') as response:
            self.assertEqual(response.data,b'qa-test-contents')
        self.post('student','/files',{'project_id':str(pid),'file':(io.BytesIO(b'no'),'bad.exe')},'نوع الملف غير مسموح')
        large=self.clients['student'].post('/files',data={'project_id':str(pid),'file':(io.BytesIO(b'x'*(26*1024*1024)),'big.txt')})
        self.assertEqual(large.status_code,413)
        self.assertIn('يتجاوز الملف',large.get_data(as_text=True))
        self.post('student','/chat',{'project_id':pid,'body':'رسالة اختبار'},'رسالة اختبار')
        self.post('doctor','/chat',{'project_id':pid,'body':'رد الدكتور'},'رد الدكتور')
        self.post('doctor','/evaluation',{'project_id':pid,'idea_quality':20,'design_quality':21,'programming_quality':22,'innovation':23,'notes':'ممتاز'},'تم حفظ تقييم المشروع')
        with hub.get_db() as db: self.assertEqual(db.execute('SELECT total_score FROM project_ratings WHERE project_id=?',(pid,)).fetchone()[0],86)
        self.assertIn('86.0/100',self.clients['doctor'].get('/evaluation').get_data(as_text=True))
        self.assertIn('مشروع اختبار الجودة',self.clients['student'].get('/leaderboard').get_data(as_text=True))
        self.post('student',f'/favorites/{pid}/toggle',{},'تمت إضافة المشروع')
        self.assertIn('مشروع اختبار الجودة',self.clients['student'].get('/favorites').get_data(as_text=True))
        self.post('student',f'/favorites/{pid}/toggle',{},'تمت إزالة المشروع')
        self.assertIn('100%',self.clients['doctor'].get('/analytics').get_data(as_text=True))
        self.post('student','/assistant',{'idea':'منصة للمكتبة'},'المشكلة والقيمة')
        self.post('student','/similarity',{'project_id':pid},'أقرب المشاريع تشابهاً')
        self.post('student','/similarity',{'project_id':'invalid'},'يرجى تحديد مشروع صالح')
        self.assertEqual(self.clients['student'].post('/data-entry',data={}).status_code,403)

    def test_04_archive_import_and_link(self):
        self.post('admin','/data-entry/students',{'name':'طالب أرشيف','email':'qa-archive@example.invalid','password':'QA-Only-2026!','university_id':'QA-001'},'تم إنشاء حساب الطالب')
        self.post('admin','/data-entry',{'title':'مشروع يدوي للاختبار','category':'IoT','description':'اختبار','student_name_manual':'طالب يدوي','status':'Approved'},'تمت إضافة المشروع رقم')
        with hub.get_db() as db:
            pid=db.execute("SELECT id FROM projects WHERE title='مشروع يدوي للاختبار'").fetchone()[0]
            sid=db.execute("SELECT id FROM users WHERE email='qa-archive@example.invalid'").fetchone()[0]
        self.post('admin',f'/data-entry/{pid}/link-student',{'student_id':sid},'تم ربط حساب الطالب')
        contents='student_email,title,category,description\nqa-archive@example.invalid,CSV QA project,Web Application,QA check\n'
        self.post('admin','/data-entry/import',{'csv_file':(io.BytesIO(contents.encode()),'test.csv')},'اكتمل الاستيراد')
        self.assertIn('CSV QA project',self.clients['admin'].get('/data-entry/export').get_data(as_text=True))
        self.assertIn('CSV QA project',self.clients['admin'].get('/students-projects').get_data(as_text=True))

    def test_05_language_and_logout(self):
        client=self.clients['student']
        client.post('/language',data={'language':'en'})
        self.assertIn('Sign in',client.get('/logout',follow_redirects=True).get_data(as_text=True))
        client.post('/language',data={'language':'ar'})
        self.assertIn('dir="rtl"',client.get('/login').get_data(as_text=True))

if __name__=='__main__': unittest.main(verbosity=2)
