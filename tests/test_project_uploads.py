"""Integration regressions for atomic folder upload and existing permissions."""
import io
import json
import shutil
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app as hub
from werkzeug.datastructures import MultiDict

class ProjectUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.original=(hub.DB_PATH,hub.UPLOAD_DIR)
        self.old_testing = hub.app.config['TESTING']
        hub.DB_PATH=Path(self.temp.name)/'hub.db'
        hub.UPLOAD_DIR=Path(self.temp.name)/'uploads'
        shutil.copy2(self.original[0],hub.DB_PATH)
        shutil.copytree(self.original[1],hub.UPLOAD_DIR)
        hub.app.config['TESTING']=True
        hub.init_db()
        self.clients={}
        self.ids={}
        with hub.get_db() as db:
            for name,role in [('student','student'),('member','student'),('stranger','student'),('doctor','doctor'),('otherdoctor','doctor'),('admin','admin')]:
                uid=db.execute('INSERT INTO users(name,email,password,role,created_at,language) VALUES(?,?,?,?,?,?)',
                    ('QA '+name,'folder-'+name+'@example.invalid','not-a-login-password',role,'2026-01-01','en')).lastrowid
                self.ids[name]=uid
                c=hub.app.test_client()
                with c.session_transaction() as sess:sess['user_id']=uid
                self.clients[name]=c
            self.pid=db.execute("INSERT INTO projects(title,category,description,status,created_at,student_id,supervisor_id) VALUES(?,?,?,'Approved',?,?,?)",
                ('Folder Test','Web Application','Folder workflow','2026-01-01',self.ids['student'],self.ids['doctor'])).lastrowid
            db.execute('INSERT INTO project_members(project_id,user_id) VALUES(?,?)',(self.pid,self.ids['member']))

    def tearDown(self):
        hub.DB_PATH,hub.UPLOAD_DIR=self.original
        hub.app.config['TESTING']=self.old_testing
        self.temp.cleanup()

    def rows(self):
        with hub.get_db() as db:
            return db.execute('SELECT * FROM files WHERE project_id=? ORDER BY id',(self.pid,)).fetchall()

    def folder(self, entries, manifest=None, role='student'):
        paths=[p for p,d in entries]
        data=MultiDict([('project_id',str(self.pid)),('upload_kind','folder'),('folder_manifest',json.dumps(paths if manifest is None else manifest))])
        for path,content in entries:data.add('folder_files',(io.BytesIO(content),path))
        return self.clients[role].post('/files',data=data,follow_redirects=True)

    def packed(self,entries,mode='folder_zip'):
        raw=io.BytesIO()
        with zipfile.ZipFile(raw,'w',compression=zipfile.ZIP_DEFLATED) as z:
            for name,content in entries:z.writestr(name,content)
        raw.seek(0)
        return self.clients['student'].post('/files',data={'project_id':self.pid,'upload_kind':mode,'file':(raw,'project.zip')},follow_redirects=True)

    def test_native_folder_preserves_all_paths_bytes_and_access(self):
        entries=[('مشروعي/app.py',b'print("test")'),('مشروعي/templates/index.html',b'<h1>Hello</h1>'),
                 ('مشروعي/static/css/style.css',b'body{}'),('مشروعي/static/js/app.js',b'const x=1;'),
                 ('مشروعي/static/images/logo.png',b'png-test'),('مشروعي/data/config.json',b'{}'),
                 ('مشروعي/README.md',b'docs'),('مشروعي/other/app.py',b'# different')]
        r=self.folder(entries)
        self.assertIn('Folder uploaded.',r.get_data(as_text=True))
        f=self.rows()[0]
        self.assertEqual(f['filename'],'مشروعي.zip')
        download=f'/files/{f["id"]}/download'
        for role in ('student','member','doctor','admin'):
            c=self.clients[role]
            for lang in ('en','ar'):
                c.post('/language',data={'language':lang})
                page=c.get('/files').get_data(as_text=True)
                self.assertIn('مجلد كامل' if lang=='ar' else 'Folder',page)
                self.assertIn('QA student',page)
                with c.get(download) as res:
                    self.assertEqual(res.status_code,200)
                    self.assertIn('attachment',res.headers['Content-Disposition'])
                    self.assertEqual(res.headers['X-Content-Type-Options'],'nosniff')
                    with zipfile.ZipFile(io.BytesIO(res.data)) as z:
                        self.assertEqual(z.namelist(),[p for p,d in entries])
                        self.assertDictEqual({p:z.read(p) for p,d in entries},dict(entries))
        for role in ('stranger','otherdoctor'):
            self.assertEqual(self.clients[role].get(download).status_code,403)
            self.assertEqual(self.folder(entries,role=role).status_code,403)

    def test_individual_file_and_repeat_upload_do_not_overwrite(self):
        c=self.clients['student']
        for contents in (b'first',b'second'):
            response=c.post('/files',data={'project_id':self.pid,'file':(io.BytesIO(contents),'ملف.txt')},follow_redirects=True)
            self.assertIn('File uploaded.',response.get_data(as_text=True))
        rows=self.rows()
        self.assertEqual(len(rows),2)
        self.assertNotEqual(rows[0]['stored_name'],rows[1]['stored_name'])
        for row,expected in zip(rows,(b'first',b'second')):
            with c.get(f'/files/{row["id"]}/download') as r:self.assertEqual(r.data,expected)
        self.assertEqual(self.folder([('Root/a.txt',b'x')]).status_code,200)
        self.assertEqual(self.folder([('Root/a.txt',b'y')]).status_code,200)
        self.assertNotEqual(self.rows()[2]['stored_name'],self.rows()[3]['stored_name'])

    def test_invalid_folders_rejected_without_partial_storage(self):
        cases=[
            ([('Root/a.py',b'ok'),('Root/b.exe',b'bad')],None),
            ([('Root/../b.txt',b'bad')],None),
            ([('Root/a.txt',b'MZbad')],None),
            ([('Root/a.txt',b'ok')],['Root/a.txt','Root/b.txt']),
            ([('Root/a.txt',b'ok')],['Root/not-a.txt']),
            ([('Root/a.txt',b'ok'),('Other/b.txt',b'ok')],None),
            ([('Root/a.txt',b'ok'),('Root/A.TXT',b'ok')],None),
            ([('Root/a',b'ok'),('Root/a/b.txt',b'ok')],None),
            ([('Root/.env',b'secret')],None),
            ([('Root/a.txt',b'ok')],['/root/a.txt']),
        ]
        before=set(hub.UPLOAD_DIR.iterdir())
        for entries,manifest in cases:
            with self.subTest(entries=entries,manifest=manifest):
                response=self.folder(entries,manifest)
                self.assertIn('Folder upload failed. No files were saved.',response.get_data(as_text=True))
                self.assertEqual(self.rows(),[])
                self.assertEqual(set(hub.UPLOAD_DIR.iterdir()),before)

    def test_zip_fallback_empty_subfolders_and_normal_zip(self):
        entries=[('Root/empty/',b''),('Root/a.py',b'pass'),('Root/sub/b.txt',b'ok')]
        self.assertIn('Folder uploaded.',self.packed(entries).get_data(as_text=True))
        self.assertIn('File uploaded.',self.packed(entries,mode='file').get_data(as_text=True))
        for i,row in enumerate(self.rows()):
            self.assertEqual(row['stored_name'].startswith('folder_'),i==0)
            with self.clients['student'].get(f'/files/{row["id"]}/download') as r:
                with zipfile.ZipFile(io.BytesIO(r.data)) as z:
                    self.assertEqual(z.namelist(),[p for p,d in entries])
                    self.assertTrue(z.getinfo('Root/empty/').is_dir())

    def test_bad_zip_rejected_including_symlink_and_expansion_limit(self):
        link=zipfile.ZipInfo('Root/link.txt')
        link.create_system=3
        link.external_attr=(stat.S_IFLNK|0o777)<<16
        before=set(hub.UPLOAD_DIR.iterdir())
        for entries in [[('Root/../../escape.txt',b'bad')],[('Root/x.exe',b'bad')],[(link,b'../../etc/passwd')],[('Root/big.txt',b'x'*(26*1024*1024))]]:
            r=self.packed(entries)
            self.assertIn('Folder upload failed.',r.get_data(as_text=True))
        c=self.clients['student']
        r=c.post('/files',data={'project_id':self.pid,'upload_kind':'folder_zip','file':(io.BytesIO(b'not a zip'),'bad.zip')},follow_redirects=True)
        self.assertIn('The ZIP archive is invalid or damaged.',r.get_data(as_text=True))
        self.assertEqual(self.rows(),[])
        self.assertEqual(set(hub.UPLOAD_DIR.iterdir()),before)

    def test_write_failure_or_database_failure_cleans_up(self):
        before=set(hub.UPLOAD_DIR.iterdir())
        # Inject filesystem failure during archive construction.
        with patch('project_uploads.zipfile.ZipFile.writestr',side_effect=OSError('simulated disk failure')):
            r=self.folder([('Root/a.txt',b'ok')])
        self.assertNotIn('Folder uploaded.',r.get_data(as_text=True))
        self.assertEqual(self.rows(),[])
        self.assertEqual(set(hub.UPLOAD_DIR.iterdir()),before)
        # A trigger simulates an insert failure after the archive has been saved.
        with hub.get_db() as db:
            db.execute("CREATE TRIGGER reject_test_upload BEFORE INSERT ON files BEGIN SELECT RAISE(ABORT,'test failure'); END")
        r=self.folder([('Root/a.txt',b'ok')])
        self.assertNotIn('Folder uploaded.',r.get_data(as_text=True))
        self.assertEqual(self.rows(),[])
        self.assertEqual(set(hub.UPLOAD_DIR.iterdir()),before)

    def test_request_size_limit(self):
        data=MultiDict([('project_id',str(self.pid)),('upload_kind','folder'),('folder_manifest','["Root/big.txt"]'),
                        ('folder_files',(io.BytesIO(b'x'*(26*1024*1024)),'Root/big.txt'))])
        r=self.clients['student'].post('/files',data=data)
        self.assertEqual(r.status_code,413)
        self.assertEqual(self.rows(),[])

if __name__=='__main__':unittest.main(verbosity=2)
