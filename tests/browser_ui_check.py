"""Local end-to-end UI check on synthetic accounts/database."""
import sys, tempfile, threading, io, zipfile, json, os
from pathlib import Path
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler
from werkzeug.security import generate_password_hash

project=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(project))
import app as hub

class Silent(WSGIRequestHandler):
    def log(self,*args,**kwargs):pass

with tempfile.TemporaryDirectory() as tmp:
    path=Path(tmp)
    hub.DB_PATH=path/'test.db';hub.UPLOAD_DIR=path/'uploads';hub.UPLOAD_DIR.mkdir()
    hub.init_db()
    ids={}
    with hub.get_db() as db:
        for role in ('student','doctor','admin'):
            ids[role]=db.execute('INSERT INTO users(name,email,password,role,created_at,language) VALUES(?,?,?,?,?,?)',
                ('QA '+role,role+'@example.invalid',generate_password_hash('UI-test-only!'),role,'2026-01-01','en')).lastrowid
        pid=db.execute("INSERT INTO projects(title,category,description,status,created_at,student_id,supervisor_id) VALUES(?,?,?,'Approved',?,?,?)",
             ('Graduation Hub UI — A project with a long title اختبار مشروع بعنوان طويل','Web Application','Description','2026-01-01',ids['student'],ids['doctor'])).lastrowid
    clients={}
    hub.app.config['TESTING']=True
    for role,uid in ids.items():
        client=hub.app.test_client()
        with client.session_transaction() as s:s['user_id']=uid
        clients[role]=client
    assert clients['doctor'].post('/tasks',data={'title':'Build the interactive project dashboard — اختبار مهمة ذات اسم طويل','project_id':pid,'description':'Complete all screens and verify the layout.','received_date':'2026-01-01','due_date':'2027-01-01'}).status_code==302
    assert clients['doctor'].post('/timeline',data={'title':'Implementation — مرحلة تنفيذ المشروع','description':'Implementation of the system, with testing and documentation.','project_id':pid,'start_date':'2026-01-01','end_date':'2027-01-01','progress':50,'status':'In Progress'}).status_code==302
    assert clients['doctor'].post('/feedback',data={'project_id':pid,'title':'Review notes','note_type':'General note','body':'Longer supervisor note: check the implementation and validate the results.'}).status_code==302
    with hub.get_db() as db:
        for i in range(12):
            q=pid if i==0 else db.execute("INSERT INTO projects(title,category,description,status,created_at,student_id,supervisor_id) VALUES(?,?,?,'Approved',?,?,?)",
                ('Rated project '+str(i),'Web Application','Description','2026-01-01',ids['student'],ids['doctor'])).lastrowid
            db.execute('INSERT INTO project_ratings(project_id,doctor_id,idea_quality,design_quality,programming_quality,innovation,total_score,created_at) VALUES(?,?,?,?,?,?,?,?)',
                (q,ids['doctor'],25-i,25,25,25,100-i,'2026-01-01'))
    hub.app.config['TESTING']=False
    server=make_server('127.0.0.1',0,hub.app,threaded=True,request_handler=Silent)
    base=f'http://127.0.0.1:{server.server_port}'
    th=threading.Thread(target=server.serve_forever,daemon=True); th.start()
    fixture=path/'مشروع تجريبي';(fixture/'static'/'css').mkdir(parents=True);(fixture/'templates').mkdir()
    (fixture/'app.py').write_text('print("OK")')
    (fixture/'static'/'css'/'style.css').write_text('body{}')
    (fixture/'templates'/'index.html').write_text('<h1>Test</h1>')
    (fixture/'README.md').write_text('Test')
    failures=[]; count=0; screenshots=path/'ui-check';screenshots.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ.get('CHROME_PATH'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote'])
        for role in ids:
            ctx=browser.new_context(viewport={'width':1440,'height':1000},accept_downloads=True)
            ctx.route('https://**/*',lambda route:route.abort())
            page=ctx.new_page()
            page.on('pageerror',lambda e:failures.append('JS: '+str(e)))
            page.goto(base+'/login',wait_until='domcontentloaded')
            page.fill('input[name=email]',role+'@example.invalid');page.fill('input[name=password]','UI-test-only!');page.select_option('select[name=role]',role)
            page.locator('.auth-card button[type=submit]').click()
            page.wait_for_url(base+'/')
            for lang in ('en','ar'):
                if page.locator('html').get_attribute('lang')!=lang:
                    page.locator('.language-toggle').click()
                page.evaluate("localStorage.setItem('project-hub-theme','dark'); localStorage.setItem('project-hub-theme-ar','dark')")
                for width in (1440,1024,390,320):
                    page.set_viewport_size({'width':width,'height':900})
                    for url in ('/tasks','/timeline','/feedback','/similarity','/notifications','/analytics?project_id='+str(pid),'/leaderboard'):
                        response=page.goto(base+url,wait_until='domcontentloaded')
                        assert response.status==200,(role,lang,width,url,response.status)
                        page.evaluate("document.fonts.ready")
                        if role=='doctor' and lang=='ar' and width in (1440,390):
                            if url in ('/tasks','/timeline','/feedback'):
                                page.evaluate("document.querySelectorAll('details.create-record').forEach(d => d.open=true)")
                            if url!='/tasks':
                                page.screenshot(path=str(screenshots/(url.split('?')[0].strip('/')+f'-{width}.png')),full_page=False)
                        metrics=page.evaluate("""() => {
                            const wrapper=document.querySelector('.compact-workspace');
                            const pg=document.querySelector('.page');
                            const button=document.querySelector('.task-update-button');
                            const card=document.querySelector('.leaderboard-card');
                            const surface=wrapper || document.querySelector('.leaderboard-panel');
                            const pgRect=pg.getBoundingClientRect();
                            const pgStyle=getComputedStyle(pg);
                            const rtl=document.documentElement.dir==='rtl';
                            const startGap=surface ? (rtl
                                ? pgRect.right-parseFloat(pgStyle.paddingRight)-surface.getBoundingClientRect().right
                                : surface.getBoundingClientRect().left-pgRect.left-parseFloat(pgStyle.paddingLeft)) : null;
                            const rowFields=card ? [card.querySelector('.leaderboard-rank'),card.querySelector('h3'),
                                ...card.querySelectorAll('.leaderboard-details>div'),card.querySelector('form')] : [];
                            const fieldRects=rowFields.map(e=>e.getBoundingClientRect());
                            const ordered=fieldRects.every((r,i)=>i===0 || (rtl
                                ? fieldRects[i-1].left>=r.right-1 : fieldRects[i-1].right<=r.left+1));
                            const ratio=wrapper ? wrapper.getBoundingClientRect().width/(pg.clientWidth-parseFloat(getComputedStyle(pg).paddingLeft)-parseFloat(getComputedStyle(pg).paddingRight)) : null;
                            return {body:document.documentElement.scrollWidth, viewport:innerWidth,ratio,
                              button:button?{text:button.innerText,line:getComputedStyle(button).whiteSpace,scroll:button.scrollWidth,width:button.clientWidth,height:button.clientHeight}:null,
                              cards:document.querySelectorAll('.leaderboard-card').length, startGap, ordered,
                              direction:card?getComputedStyle(card).flexDirection:null,
                              theme:document.documentElement.dataset.theme};
                        }""")
                        tag=f'{role} {lang} {width} {url}'
                        count+=1
                        if metrics['body']>width+2:failures.append(f'Overflow {tag}: {metrics}')
                        if metrics['theme']!='dark':failures.append(f'Theme {tag}')
                        if metrics['startGap'] is not None and abs(metrics['startGap'])>2:
                            failures.append(f'Inline start alignment {tag}: {metrics["startGap"]}')
                        ratio=metrics['ratio']
                        if ratio and width==1440 and abs(ratio-.5)>.025:failures.append(f'Width {tag}: {ratio}')
                        if ratio and width<=950 and abs(ratio-1)>.025:failures.append(f'Mobile width {tag}: {ratio}')
                        if url=='/tasks':
                            button=metrics['button']
                            if not button or button['text']!=('تحديث' if lang=='ar' else 'Update') or button['line']!='nowrap' or button['scroll']>button['width'] or button['height']<40:
                                failures.append(f'Update button {tag}: {button}')
                            if role=='student' and lang=='ar' and width in (1440,390):
                                page.screenshot(path=str(screenshots/f'tasks-{width}.png'),full_page=False)
                        if url=='/leaderboard':
                            if metrics['cards']!=10 or metrics['direction']!='row' or not metrics['ordered']: failures.append(f'Leaderboard {tag}: {metrics}')
                            assert page.locator('.leaderboard-score').all_inner_texts()==[str(float(100-i))+'/100' for i in range(10)]
                # Check light-mode remains selectable and protected pages retain full width.
                page.set_viewport_size({'width':390,'height':900})
                for url in ('/files','/chat')+ (('/evaluation',) if role!='student' else ()):
                    r=page.goto(base+url)
                    assert r.status==200 and page.locator('.compact-workspace').count()==0
                    if url=='/files':
                        page.locator('details.project-folder-upload summary').click()
                        assert page.locator('form[data-folder-upload]').is_visible()
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+2')
                page.locator('#themeToggle').click()
                assert page.locator('html').get_attribute('data-theme')=='light'
                page.locator('#themeToggle').click()
                page.set_viewport_size({'width':1440,'height':900})
                if role=='student' and lang=='ar':
                    page.goto(base+'/files')
                    page.locator('details.project-folder-upload summary').click()
                    page.locator('form[data-folder-upload] select').select_option(str(pid))
                    page.locator('input[name=folder_files]').set_input_files(str(fixture))
                    manifest=page.locator('input[name=folder_manifest]').input_value()
                    print('Native folder manifest:',manifest)
                    assert len(json.loads(manifest))==4
                    with page.expect_navigation():
                        page.locator('form[data-folder-upload] button').click()
                    assert 'تم رفع المجلد بالكامل بنجاح' in page.locator('body').inner_text(),page.locator('.flash').all_inner_texts()
                    row=page.locator('table tbody tr').filter(has_text='مشروع تجريبي.zip')
                    assert row.count()==1
                    with page.expect_download() as info:row.locator('a').click()
                    with zipfile.ZipFile(info.value.path()) as z:
                        assert set(z.namelist())=={str(p.relative_to(fixture.parent)) for p in fixture.rglob('*') if p.is_file()}
                    print('Browser folder upload and ZIP download: OK')
                    page.screenshot(path=str(screenshots/'files.png'),full_page=False)
                    # Verify normal file through native form too.
                    page.locator('.project-upload-panel form').first.locator('select').select_option(str(pid))
                    page.locator('.project-upload-panel form').first.locator('input[type=file]').set_input_files(str(fixture/'README.md'))
                    with page.expect_navigation():page.locator('.project-upload-panel form').first.locator('button').click()
                    assert 'تم رفع الملف بنجاح' in page.locator('body').inner_text()
            ctx.close()
        browser.close()
    print('UI page checks:',count)
    print('Failures:',len(failures))
    for f in failures:print(f)
    server.shutdown()
    if failures:sys.exit(1)
