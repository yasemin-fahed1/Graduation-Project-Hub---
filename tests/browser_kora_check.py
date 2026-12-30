"""Headless Chromium checks for auth alignment and real browser streaming.

Uses a temporary database and local HTTP Ollama protocol fixture, not Llama inference.
Run with CHROME_PATH set to a locally installed Chromium executable.
"""
import os, sys, tempfile, threading
from pathlib import Path
from http.server import ThreadingHTTPServer
from werkzeug.serving import make_server
from werkzeug.security import generate_password_hash
from playwright.sync_api import sync_playwright
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from test_kora import OllamaFixture
import app as hub

with tempfile.TemporaryDirectory() as tmp:
    hub.DB_PATH=Path(tmp)/'test.db'
    hub.init_db()
    with hub.get_db() as db:
        db.execute("INSERT INTO users(name,email,password,role,created_at,language) VALUES(?,?,?,?,?,?)",
                   ('Browser Student','browser@kora.invalid',generate_password_hash('Test-pass-123'),'student','2026-01-01','en'))
    ollama=ThreadingHTTPServer(('127.0.0.1',0),OllamaFixture)
    ollama.requests=[];ollama.fail=False;ollama.unblock=threading.Event();ollama.first_sent=threading.Event()
    os.environ['OLLAMA_BASE_URL']=f'http://127.0.0.1:{ollama.server_port}'
    os.environ['OLLAMA_MODEL']='llama3.2'
    threading.Thread(target=ollama.serve_forever,daemon=True).start()
    server=make_server('127.0.0.1',0,hub.app,threaded=True)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    url=f'http://127.0.0.1:{server.server_port}'
    output=Path(os.environ['KORA_SCREENSHOTS']) if os.environ.get('KORA_SCREENSHOTS') else None
    if output: output.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ.get('CHROME_PATH'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu'])
        context=browser.new_context()
        context.route('https://**/*',lambda r:r.abort())
        page=context.new_page()
        errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        measurements=0
        for lang in ('en','ar'):
            for endpoint in ('login','register'):
                for width,height in ((1440,1000),(1366,768),(1024,768),(390,844),(320,568)):
                    page.set_viewport_size({'width':width,'height':height})
                    page.goto(url+'/'+endpoint,wait_until='domcontentloaded')
                    if page.locator('html').get_attribute('lang')!=lang:
                        page.locator('.language-toggle').click()
                    page.evaluate('document.fonts.ready')
                    rect=page.locator('.auth-card').bounding_box()
                    topbar=page.locator('.topbar').bounding_box()
                    assert abs(rect['x']+rect['width']/2-width/2)<2,(lang,endpoint,width,rect)
                    assert rect['x']>=0 and rect['x']+rect['width']<=width+1
                    assert rect['y']>=topbar['y']+topbar['height']-1
                    if width>=1024 or (width==390 and height==844):
                        assert abs(rect['y']+rect['height']/2-height/2)<3,(lang,endpoint,width,rect)
                    else:
                        # Scroll only when the card and header cannot fit comfortably.
                        assert page.evaluate('document.documentElement.scrollHeight')>=rect['y']+rect['height']-1
                    assert page.evaluate('document.documentElement.scrollWidth')<=width+1
                    measurements+=1
                    print('AUTH',lang,endpoint,width,height,round(rect['x']+rect['width']/2,1),round(rect['y']+rect['height']/2,1),'height',round(rect['height'],1))
                    if output and width in (1440,1366):page.screenshot(path=str(output/f'{lang}-{endpoint}-{width}.png'))
        page.set_viewport_size({'width':1440,'height':900})
        page.goto(url+'/login')
        page.fill('input[name=email]','browser@kora.invalid')
        page.fill('input[name=password]','Test-pass-123')
        page.select_option('select[name=role]','student')
        page.locator('.auth-card button[type=submit]').click()
        page.goto(url+'/ai-assistant')
        page.locator('.ai-history button').click()
        page.wait_for_url('**/ai-assistant?conversation_id=*')
        for lang in ('en','ar'):
            if page.locator('html').get_attribute('lang')!=lang:page.locator('.language-toggle').click()
            assert page.locator('h1').inner_text()==('كورا، مساعدك الذكي' if lang=='ar' else 'Kora, Your AI Assistant')
            location=page.url
            page.evaluate('window.qaNoReload = 123')
            ollama.unblock.clear();ollama.first_sent.clear();ollama.fail=False
            page.fill('#aiMessage','اختبار البث' if lang=='ar' else 'Streaming example')
            page.locator('#aiSendForm button').click()
            page.wait_for_function("document.querySelector('.ai-message.assistant:last-child .ai-message-content')?.textContent === 'مرحباً '")
            assert page.locator('#aiWait').is_visible()
            assert page.locator('#aiSendForm button').is_disabled()
            assert not ollama.unblock.is_set()
            assert page.evaluate('window.qaNoReload')==123 and page.url==location
            ollama.unblock.set()
            page.wait_for_function("document.querySelector('.ai-message.assistant:last-child .ai-message-content')?.textContent === 'مرحباً Kora'")
            page.wait_for_function("document.querySelector('#aiWait').hidden")
            assert page.locator('#aiSendForm button').is_enabled()
            if output:page.screenshot(path=str(output/f'{lang}-chat.png'))
            for width in (390,320):
                page.set_viewport_size({'width':width,'height':844})
                assert page.evaluate('document.documentElement.scrollWidth')<=width+1,(lang,'chat',width)
                for selector in ('#aiMessage','#aiSendForm button'):
                    bounds=page.locator(selector).bounding_box()
                    assert bounds['x']>=0 and bounds['x']+bounds['width']<=width+1,(lang,selector,bounds)
            page.set_viewport_size({'width':1440,'height':900})
            page.reload()
            assert 'مرحباً Kora' in page.locator('#aiMessages').inner_text()
        ollama.fail=True;ollama.unblock.set()
        page.fill('#aiMessage','اختبار انقطاع الاتصال')
        page.locator('#aiSendForm button').click()
        page.wait_for_function("document.querySelector('#aiStatus').textContent.length > 0")
        assert 'تعذّر' in page.locator('#aiStatus').inner_text()
        assert page.locator('.ai-incomplete').is_visible()
        assert page.locator('#aiSendForm button').is_enabled()
        assert not errors,errors
        print(f'PASS: {measurements} auth layouts, two streaming languages, saved history, network failure recovery.')
        browser.close()
    server.shutdown();ollama.shutdown()
