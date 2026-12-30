from flask import Flask, render_template, request, redirect, url_for, flash, session, send_from_directory, abort, jsonify, Response
from werkzeug.security import generate_password_hash, check_password_hash
from pathlib import Path
from datetime import date, datetime
from functools import wraps
from contextlib import contextmanager, closing
import sqlite3, os, re, math, csv, io, json, secrets, hmac, threading
from urllib.parse import urlsplit
from enhancements import (migrate, team, task_key, task_stats, snapshot, valid_date, phase_status, now, TASK_STATES, PHASE_STATES, NOTE_TYPES, IDEA_FIELDS, CATEGORIES)
from collections import Counter
from i18n import translate, format_date
from idea_guide import local_analysis, ollama_analysis, ollama_available, academic_description
from project_uploads import stage_upload, is_folder, UploadError
from kora_chat import chat_payload, stream_chunks

# Backward-compatible internal alias; the implementation now calls local Ollama.
external_analysis = ollama_analysis

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / 'database'; DB_DIR.mkdir(exist_ok=True)
DB_PATH = DB_DIR / 'hub.db'
UPLOAD_DIR = BASE_DIR / 'uploads'; UPLOAD_DIR.mkdir(exist_ok=True)
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', MAX_CONTENT_LENGTH=25 * 1024 * 1024)
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024


@contextmanager
def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def init_db():
    """Create the database and apply safe additive migrations."""
    with get_db() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL CHECK(length(trim(name)) >= 2),
            email TEXT UNIQUE NOT NULL COLLATE NOCASE,
            password TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'student' CHECK(role IN ('student','doctor','admin')),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS projects(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL, category TEXT NOT NULL, description TEXT NOT NULL,
            technology TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'Pending',
            created_at TEXT NOT NULL,
            student_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            supervisor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            academic_year TEXT DEFAULT '',
            student_name_manual TEXT DEFAULT '',
            student_university_id_manual TEXT DEFAULT '',
            supervisor_name_manual TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS comments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,
            author TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            project_name TEXT NOT NULL, assignee TEXT DEFAULT '', due_date TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'To do' CHECK(status IN ('To do','In progress','Done')),
            project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS milestones(
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            project_name TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Planned',
            project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
            CHECK(end_date >= start_date)
        );
        CREATE TABLE IF NOT EXISTS notifications(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            message TEXT NOT NULL, created_at TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
            FOREIGN KEY(sender_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS files(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, filename TEXT NOT NULL, stored_name TEXT NOT NULL UNIQUE,
            uploaded_at TEXT NOT NULL,
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS evaluations(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,
            supervisor_id INTEGER NOT NULL, criteria TEXT NOT NULL,
            score REAL NOT NULL CHECK(score >= 0 AND score <= 100), notes TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
            FOREIGN KEY(supervisor_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS project_team_entries(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            member_name TEXT NOT NULL,
            member_university_id TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS project_members(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            member_role TEXT DEFAULT 'Member',
            UNIQUE(project_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS project_ratings(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            doctor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            idea_quality REAL NOT NULL CHECK(idea_quality BETWEEN 0 AND 25),
            design_quality REAL NOT NULL CHECK(design_quality BETWEEN 0 AND 25),
            programming_quality REAL NOT NULL CHECK(programming_quality BETWEEN 0 AND 25),
            innovation REAL NOT NULL CHECK(innovation BETWEEN 0 AND 25),
            total_score REAL NOT NULL CHECK(total_score BETWEEN 0 AND 100), notes TEXT DEFAULT '', created_at TEXT NOT NULL,
            UNIQUE(project_id, doctor_id));
        CREATE TABLE IF NOT EXISTS favorites(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL, UNIQUE(user_id, project_id));
        CREATE INDEX IF NOT EXISTS idx_project_ratings_project ON project_ratings(project_id);
        CREATE INDEX IF NOT EXISTS idx_favorites_user ON favorites(user_id);
        CREATE INDEX IF NOT EXISTS idx_project_members_project ON project_members(project_id);
        CREATE INDEX IF NOT EXISTS idx_projects_student ON projects(student_id);
        CREATE INDEX IF NOT EXISTS idx_projects_supervisor ON projects(supervisor_id);
        CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
        CREATE INDEX IF NOT EXISTS idx_milestones_project ON milestones(project_id);
        CREATE INDEX IF NOT EXISTS idx_notifications_user_read ON notifications(user_id, read);
        CREATE INDEX IF NOT EXISTS idx_messages_project ON messages(project_id);
        CREATE INDEX IF NOT EXISTS idx_files_project ON files(project_id);
        CREATE INDEX IF NOT EXISTS idx_evaluations_project ON evaluations(project_id);
        ''')
        # Additive migrations for databases from earlier prototype versions.
        for table, col, definition in [
            ('projects','student_id','INTEGER REFERENCES users(id) ON DELETE SET NULL'),
            ('projects','supervisor_id','INTEGER REFERENCES users(id) ON DELETE SET NULL'),
            ('tasks','project_id','INTEGER REFERENCES projects(id) ON DELETE CASCADE'),
            ('milestones','project_id','INTEGER REFERENCES projects(id) ON DELETE CASCADE')]:
            cols=[r['name'] for r in db.execute(f'PRAGMA table_info({table})')]
            if col not in cols:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {col} {definition}')
        user_cols=[r['name'] for r in db.execute('PRAGMA table_info(users)')]
        if 'university_id' not in user_cols:
            db.execute('ALTER TABLE users ADD COLUMN university_id TEXT')
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_university_id ON users(university_id) WHERE university_id IS NOT NULL AND university_id <> \'\'")
        project_cols=[r['name'] for r in db.execute('PRAGMA table_info(projects)')]
        if 'academic_year' not in project_cols:
            db.execute("ALTER TABLE projects ADD COLUMN academic_year TEXT DEFAULT ''")
        for col in ('student_name_manual','student_university_id_manual','supervisor_name_manual'):
            if col not in project_cols:
                db.execute(f"ALTER TABLE projects ADD COLUMN {col} TEXT DEFAULT ''")
        if 'language' not in user_cols:
            db.execute("ALTER TABLE users ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")

        migrate(db)

        db.executescript('''
        CREATE TABLE IF NOT EXISTS ai_conversations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL DEFAULT 'New conversation',
            language TEXT NOT NULL DEFAULT 'en',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ai_messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL REFERENCES ai_conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK(role IN ('user','assistant')),
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ai_conversations_user ON ai_conversations(user_id, updated_at);
        CREATE INDEX IF NOT EXISTS idx_ai_messages_conversation ON ai_messages(conversation_id, id);
        ''')

def current_user():
    if not session.get('user_id'): return None
    with get_db() as db: return db.execute('SELECT * FROM users WHERE id=?',(session['user_id'],)).fetchone()

def login_required(fn):
    @wraps(fn)
    def wrapped(*a,**kw):
        if not current_user(): flash('Please sign in first.','error'); return redirect(url_for('login'))
        return fn(*a,**kw)
    return wrapped

def roles(*allowed):
    def deco(fn):
        @wraps(fn)
        def wrapped(*a,**kw):
            u=current_user()
            if not u: return redirect(url_for('login'))
            if u['role'] not in allowed: abort(403)
            return fn(*a,**kw)
        return wrapped
    return deco

def notify(user_id, message):
    if user_id:
        with get_db() as db: db.execute('INSERT INTO notifications(user_id,message,created_at) VALUES(?,?,?)',(user_id,message,datetime.now().strftime('%Y-%m-%d %H:%M')))

def visible_projects(db, user, review=False, drafts=False):
    base="""SELECT p.*,COALESCE(NULLIF(u.name,''),NULLIF(p.student_name_manual,'')) AS student_name
         FROM projects p LEFT JOIN users u ON u.id=p.student_id"""
    if user['role']=='admin':
        return db.execute(base+" WHERE p.status<>'Draft' ORDER BY p.id DESC").fetchall()
    if user['role']=='doctor':
        condition="(p.supervisor_id=?"
        if review: condition+=" OR (p.supervisor_id IS NULL AND p.status IN ('Pending','Under review','Needs changes'))"
        return db.execute(base+" WHERE "+condition+") AND p.status<>'Draft' ORDER BY p.id DESC",(user['id'],)).fetchall()
    return db.execute(base+""" WHERE (p.student_id=? OR EXISTS(SELECT 1 FROM project_members pm
       WHERE pm.project_id=p.id AND pm.user_id=?)) AND (p.status<>'Draft' OR (? AND p.student_id=?))
       ORDER BY p.id DESC""",(user['id'],user['id'],drafts,user['id'])).fetchall()

def get_project_or_404(project_id, db, user, review=False, drafts=False):
    p=db.execute('SELECT * FROM projects WHERE id=?',(project_id,)).fetchone()
    if not p: abort(404)
    if p['status']=='Draft' and not (drafts and user['role']=='student' and p['student_id']==user['id']): abort(403)
    if user['role']=='doctor' and p['supervisor_id']!=user['id']:
        if not (review and p['supervisor_id'] is None and p['status'] in ('Pending','Under review','Needs changes')): abort(403)
    if user['role']=='student' and p['student_id']!=user['id']:
        if not db.execute('SELECT 1 FROM project_members WHERE project_id=? AND user_id=?',(project_id,user['id'])).fetchone(): abort(403)
    return p

def csrf_token():
    if '_csrf' not in session: session['_csrf']=secrets.token_urlsafe(32)
    return session['_csrf']

@app.before_request
def verify_csrf():
    if request.method=='POST' and (not app.testing or app.config.get('TEST_CSRF')):
        token=session.get('_csrf','')
        supplied=request.form.get('_csrf','') or (request.get_json(silent=True) or {}).get('_csrf','')
        if not token or not hmac.compare_digest(token,supplied): abort(400)

def safe_back(default):
    target=request.referrer
    if target and urlsplit(target).netloc==urlsplit(request.host_url).netloc and urlsplit(target).scheme in ('http','https'):
        return target
    return url_for(default)

@app.context_processor
def inject_globals():
    u=current_user(); count=0
    if u:
        with get_db() as db: count=db.execute('SELECT COUNT(*) FROM notifications WHERE user_id=? AND read=0',(u['id'],)).fetchone()[0]
    language=u['language'] if u and 'language' in u.keys() else session.get('language','en')
    return {'user':u,'notification_count':count,'language':language,'tr':lambda value: translate(value,language), 'csrf_token':csrf_token, 'fmt_date':lambda value: format_date(value,language), 'categories':CATEGORIES,'task_states':TASK_STATES,'phase_states':PHASE_STATES,'note_types':NOTE_TYPES,'today':date.today().isoformat()}

@app.route('/language', methods=['POST'])
def set_language():
    language=request.form.get('language','en')
    if language not in ('en','ar'):
        language='en'
    u=current_user()
    if u:
        with get_db() as db:
            db.execute('UPDATE users SET language=? WHERE id=?',(language,u['id']))
    session['language']=language
    return redirect(safe_back('dashboard'))


@app.route('/register',methods=['GET','POST'])
def register():
    if request.method=='POST':
        name=request.form.get('name','').strip(); email=request.form.get('email','').strip().lower(); password=request.form.get('password','')
        role=request.form.get('role','student').strip().lower(); invite=request.form.get('invite_code','')
        if role not in ('admin','doctor','student'): role='student'
        invite_ok = (role=='student' or (role=='admin' and os.environ.get('ADMIN_INVITE_CODE') and invite==os.environ.get('ADMIN_INVITE_CODE')) or (role=='doctor' and os.environ.get('DOCTOR_INVITE_CODE') and invite==os.environ.get('DOCTOR_INVITE_CODE')))
        if not name or not email or len(password)<8: flash('Enter your name, valid email and password (8 characters minimum).','error')
        elif not invite_ok: flash('A valid role invitation code is required for this account type.','error')
        else:
            try:
                with get_db() as db: db.execute('INSERT INTO users(name,email,password,role,created_at,language) VALUES(?,?,?,?,?,?)',(name,email,generate_password_hash(password),role,date.today().isoformat(),session.get('language','en')))
                flash('Account created. You can sign in now.','success'); return redirect(url_for('login'))
            except sqlite3.IntegrityError: flash('This email is already registered.','error')
    return render_template('auth.html',mode='register')

@app.route('/login',methods=['GET','POST'])
def login():
    if current_user(): return redirect(url_for('dashboard'))
    if request.method=='POST':
        email=request.form.get('email','').strip().lower(); password=request.form.get('password',''); role=request.form.get('role','student').strip().lower()
        with get_db() as db: u=db.execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
        if u and u['role']==role and check_password_hash(u['password'],password): session.clear(); session['user_id']=u['id']; session['language']=u['language'] if 'language' in u.keys() else 'en'; flash('Welcome back, '+u['name']+'.','success'); return redirect(url_for('dashboard'))
        flash('Email, password, or account type is incorrect.','error')
    return render_template('auth.html',mode='login')

@app.route('/logout')
def logout():
    language=session.get('language','en')
    session.clear()
    if language=='ar': session['language']='ar'
    return redirect(url_for('dashboard'))

@app.route('/')
def dashboard():
    u=current_user()
    if not u:
        with get_db() as db:
            stats = {
                'projects': db.execute("SELECT COUNT(*) FROM projects WHERE status<>'Draft'").fetchone()[0],
                'students': db.execute("SELECT COUNT(*) FROM users WHERE role='student'").fetchone()[0],
                'doctors': db.execute("SELECT COUNT(*) FROM users WHERE role='doctor'").fetchone()[0],
                # Approval is not completion; the existing workflow does not offer a completion status.
                'completed': db.execute("SELECT COUNT(*) FROM projects WHERE lower(trim(status)) IN ('completed','complete','done','finished','مكتمل','مكتملة','منجز')").fetchone()[0]
            }
        return render_template('landing.html',stats=stats)
    with get_db() as db:
        projects=visible_projects(db,u); ids=[p['id'] for p in projects]
        if ids:
            marks=','.join('?' for _ in ids)
            tasks=db.execute(f'SELECT t.*,p.title AS current_project FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.deleted_at IS NULL AND t.project_id IN ({marks}) ORDER BY t.id DESC', ids).fetchall()
        else: tasks=[]
        if u['role']=='student': tasks=[t for t in tasks if t['assignee_id'] in (None,u['id'])]
        pcount=len(projects); pending=sum(p['status'] in ('Pending','Under review') for p in projects); done=sum(t['status']=='Done' for t in tasks)
        unread=db.execute('SELECT COUNT(*) FROM notifications WHERE user_id=? AND read=0',(u['id'],)).fetchone()[0]
        role_stats={}
        if u['role']=='admin':
            role_stats['users']=db.execute('SELECT COUNT(*) FROM users').fetchone()[0]
            role_stats['doctors']=db.execute("SELECT COUNT(*) FROM users WHERE role='doctor'").fetchone()[0]
        elif u['role']=='doctor':
            role_stats['supervised']=db.execute('SELECT COUNT(*) FROM projects WHERE supervisor_id=?',(u['id'],)).fetchone()[0]
            role_stats['unassigned']=db.execute('SELECT COUNT(*) FROM projects WHERE supervisor_id IS NULL AND status IN (\'Pending\',\'Under review\',\'Needs changes\')').fetchone()[0]
        else:
            role_stats['evaluations']=db.execute('SELECT COUNT(*) FROM evaluations e JOIN projects p ON p.id=e.project_id WHERE p.student_id=?',(u['id'],)).fetchone()[0]
    return render_template('index.html',projects=projects[:5],recent_tasks=tasks[:6],project_count=pcount,pending_count=pending,task_count=len(tasks),done_count=done,unread=unread,role_stats=role_stats)

@app.route('/ideas',methods=['GET','POST'])
@login_required
def ideas():
    u=current_user()
    if request.method=='POST' and u['role']!='student': abort(403)
    if request.method=='POST':
        title=request.form.get('title','').strip(); category=request.form.get('category','').strip(); desc=request.form.get('description','').strip(); tech=request.form.get('technology','').strip()
        if not title or not category or not desc: flash('Complete the required fields.','error')
        else:
            with get_db() as db:
                if db.execute('SELECT 1 FROM projects WHERE student_id=? AND lower(trim(title))=lower(trim(?))',(u['id'],title)).fetchone():
                    flash('This student already has a project with the same title.','error'); return redirect(url_for('ideas'))
                db.execute('INSERT INTO projects(title,category,description,technology,status,created_at,student_id) VALUES(?,?,?,?,?,?,?)',(title,category,desc,tech,'Pending',date.today().isoformat(),u['id']))
            flash('Project idea submitted.','success'); return redirect(url_for('ideas'))
    with get_db() as db:
        projects=visible_projects(db,u,review=True,drafts=True)
        doctors=db.execute("SELECT id,name FROM users WHERE role='doctor' ORDER BY name").fetchall() if u['role']=='admin' else []
    return render_template('ideas.html',projects=projects,doctors=doctors)

@app.route('/ideas/<int:project_id>/review',methods=['POST'])
@roles('doctor','admin')
def review_idea(project_id):
    status=request.form.get('status','Under review'); body=request.form.get('comment','').strip()
    if status not in ('Pending','Under review','Approved','Needs changes','Rejected'): abort(400)
    u=current_user()
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        p=get_project_or_404(project_id,db,u,review=True)
        supervisor=p['supervisor_id'] if u['role']=='admin' else u['id']
        if u['role']=='admin' and request.form.get('supervisor_id') is not None:
            raw=request.form.get('supervisor_id')
            if raw!='keep':
                if raw and not raw.isdigit(): abort(400)
                supervisor=int(raw) if raw else None
            if raw!='keep' and supervisor and not db.execute("SELECT id FROM users WHERE id=? AND role='doctor'",(supervisor,)).fetchone(): abort(400)
        db.execute('UPDATE projects SET status=?,supervisor_id=? WHERE id=?',(status,supervisor,project_id))
        if body: db.execute('INSERT INTO comments(project_id,author,body,created_at,author_id,author_role,title,note_type) VALUES(?,?,?,?,?,?,?,?)',(project_id,u['name'],body,now(),u['id'],u['role'],'Idea review','Required change' if status=='Needs changes' else 'Guidance'))
    notify(p['student_id'],f'Your project “{p["title"]}” status changed to {status}.')
    flash('Review saved.','success'); return redirect(url_for('ideas'))

def active_projects(db,u):
    return visible_projects(db,u)

def project_options(db,projects):
    result=[]
    for p in projects:
        members=[dict(m) for m in team(db,p['id'])]
        manual=[r[0] for r in db.execute('SELECT member_name FROM project_team_entries WHERE project_id=?',(p['id'],))]
        names=list(dict.fromkeys([m['name'] for m in members]+([p['student_name_manual']] if p['student_name_manual'] else [])+manual))
        result.append(dict(p,members=members,team_names=', '.join(names)))
    return result

def task_access(db,u,t):
    p=get_project_or_404(t['project_id'],db,u)
    if u['role']=='student' and t['assignee_id'] not in (None,u['id']): abort(403)
    return p

def read_task_form(db,u,existing=None):
    pid=request.form.get('project_id',type=int)
    p=get_project_or_404(pid,db,u)
    title=request.form.get('title','').strip()
    description=request.form.get('description','').strip()
    received=request.form.get('received_date','')
    due=request.form.get('due_date','')
    if not title or not description or len(title)>250 or len(description)>10000: abort(400)
    if not valid_date(received) or not valid_date(due) or due<received: abort(400)
    raw=request.form.get('assignee_id','')
    assignment=request.form.get('assignee','').strip()
    assignee_id=None
    members=team(db,pid)
    if raw:
        if not raw.isdigit(): abort(400)
        member=next((m for m in members if m['id']==int(raw)),None)
        if not member: abort(400)
        assignee_id=member['id']; assignment=member['name']
    elif assignment:
        matches=[m for m in members if m['name']==assignment]
        if len(matches)==1: assignee_id=matches[0]['id']
        elif existing and existing['project_id']==pid and existing['assignee']==assignment and existing['assignee_id'] is None: pass
        else: abort(400)
    return dict(project_id=pid,project_name=p['title'],title=title,description=description,
                received_date=received,due_date=due,assignee=assignment,assignee_id=assignee_id)

def duplicate_task(db,data,exclude=None):
    return any(r['id']!=exclude and task_key(r)==task_key(data) for r in
        db.execute('SELECT * FROM tasks WHERE project_id=? AND deleted_at IS NULL',(data['project_id'],)))

@app.route('/tasks',methods=['GET','POST'])
@login_required
def tasks():
    u=current_user()
    with get_db() as db:
        projects=active_projects(db,u)
        if request.method=='POST':
            if u['role']=='student': abort(403)
            data=read_task_form(db,u)
            if duplicate_task(db,data): flash('An identical task already exists.','error')
            else:
                db.execute("""INSERT INTO tasks(project_id,project_name,title,description,received_date,due_date,assignee,assignee_id,status)
                    VALUES(:project_id,:project_name,:title,:description,:received_date,:due_date,:assignee,:assignee_id,'To do')""",data)
                snapshot(db,data['project_id'])
                flash('Task added.','success')
            return redirect(url_for('tasks'))
        ids=[p['id'] for p in projects]
        rows=[]
        if ids:
            rows=db.execute('SELECT t.*,p.title AS current_project FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.deleted_at IS NULL AND t.project_id IN ('+','.join('?'*len(ids))+') ORDER BY t.id DESC',ids).fetchall()
            if u['role']=='student': rows=[t for t in rows if t['assignee_id'] in (None,u['id'])]
        options=project_options(db,projects)
    return render_template('tasks.html',tasks=rows,projects=options)

@app.route('/tasks/<int:task_id>/status',methods=['POST'])
@login_required
def update_task(task_id):
    status=request.form.get('status','To do')
    if status not in TASK_STATES: abort(400)
    u=current_user()
    with get_db() as db:
        t=db.execute('SELECT * FROM tasks WHERE id=? AND deleted_at IS NULL',(task_id,)).fetchone()
        if not t: abort(404)
        task_access(db,u,t)
        db.execute('UPDATE tasks SET status=? WHERE id=?',(status,task_id))
        snapshot(db,t['project_id'])
    flash('Task updated.','success'); return redirect(url_for('tasks'))

@app.route('/tasks/<int:task_id>/edit',methods=['POST'])
@roles('admin','doctor')
def edit_task(task_id):
    u=current_user()
    with get_db() as db:
        t=db.execute('SELECT * FROM tasks WHERE id=? AND deleted_at IS NULL',(task_id,)).fetchone()
        if not t: abort(404)
        task_access(db,u,t)
        data=read_task_form(db,u,t)
        if duplicate_task(db,data,task_id): flash('An identical task already exists.','error')
        else:
            db.execute("""UPDATE tasks SET project_id=:project_id,project_name=:project_name,title=:title,
                description=:description,received_date=:received_date,due_date=:due_date,assignee=:assignee,
                assignee_id=:assignee_id WHERE id=:id""",dict(data,id=task_id))
            snapshot(db,t['project_id']); snapshot(db,data['project_id'])
            flash('Task updated.','success')
    return redirect(url_for('tasks'))

@app.route('/tasks/<int:task_id>/delete',methods=['POST'])
@roles('admin','doctor')
def delete_task(task_id):
    with get_db() as db:
        t=db.execute('SELECT * FROM tasks WHERE id=? AND deleted_at IS NULL',(task_id,)).fetchone()
        if not t: abort(404)
        task_access(db,current_user(),t)
        db.execute('UPDATE tasks SET deleted_at=? WHERE id=?',(now(),task_id))
        snapshot(db,t['project_id'])
    flash('Task deleted.','success'); return redirect(url_for('tasks'))

def milestone_form(db,u,exclude=None):
    pid=request.form.get('project_id',type=int)
    p=get_project_or_404(pid,db,u)
    title=request.form.get('title','').strip(); desc=request.form.get('description','').strip()
    start=request.form.get('start_date',''); end=request.form.get('end_date','')
    status=request.form.get('status','Not Started')
    raw=request.form.get('progress','0')
    try: progress=int(raw)
    except ValueError: abort(400)
    if not title or not desc or not valid_date(start) or not valid_date(end) or end<start or not 0<=progress<=100 or status not in PHASE_STATES: abort(400)
    if progress==100 or status=='Completed': status='Completed'; progress=100
    elif status=='Not Started' and progress>0: status='In Progress'
    overlaps=db.execute("""SELECT title FROM milestones WHERE project_id=? AND deleted_at IS NULL
        AND id<>? AND start_date<=? AND end_date>=?""",(pid,exclude or -1,end,start)).fetchall()
    if overlaps: flash('Warning: this phase overlaps other phases of the same project. Verify that parallel work is intentional.','warning')
    return (title,p['title'],desc,start,end,status,progress,pid)

@app.route('/timeline',methods=['GET','POST'])
@login_required
def timeline():
    u=current_user()
    with get_db() as db:
        projects=active_projects(db,u)
        if request.method=='POST':
            if u['role']=='student': abort(403)
            values=milestone_form(db,u)
            db.execute('INSERT INTO milestones(title,project_name,description,start_date,end_date,status,progress,project_id) VALUES(?,?,?,?,?,?,?,?)',values)
            flash('Milestone added.','success'); return redirect(url_for('timeline'))
        ids=[p['id'] for p in projects]; milestones=[]
        if ids:
            rows=db.execute('SELECT m.*,p.title AS current_project FROM milestones m JOIN projects p ON p.id=m.project_id WHERE m.deleted_at IS NULL AND m.project_id IN ('+','.join('?'*len(ids))+') ORDER BY m.start_date,m.id',ids).fetchall()
            milestones=[dict(m,display_status=phase_status(m)) for m in rows]
    return render_template('timeline.html',milestones=milestones,projects=projects)

@app.route('/timeline/<int:milestone_id>/edit',methods=['POST'])
@roles('admin','doctor')
def edit_milestone(milestone_id):
    with get_db() as db:
        u=current_user(); m=db.execute('SELECT * FROM milestones WHERE id=? AND deleted_at IS NULL',(milestone_id,)).fetchone()
        if not m: abort(404)
        get_project_or_404(m['project_id'],db,u)
        values=milestone_form(db,u,milestone_id)
        db.execute('UPDATE milestones SET title=?,project_name=?,description=?,start_date=?,end_date=?,status=?,progress=?,project_id=? WHERE id=?',(*values,milestone_id))
    flash('Milestone updated.','success'); return redirect(url_for('timeline'))

@app.route('/timeline/<int:milestone_id>/delete',methods=['POST'])
@roles('admin','doctor')
def delete_milestone(milestone_id):
    with get_db() as db:
        m=db.execute('SELECT * FROM milestones WHERE id=? AND deleted_at IS NULL',(milestone_id,)).fetchone()
        if not m: abort(404)
        get_project_or_404(m['project_id'],db,current_user())
        db.execute('UPDATE milestones SET deleted_at=? WHERE id=?',(now(),milestone_id))
    flash('Milestone deleted.','success'); return redirect(url_for('timeline'))

def note_form(db,u):
    pid=request.form.get('project_id',type=int)
    get_project_or_404(pid,db,u)
    title=request.form.get('title','').strip(); body=request.form.get('body','').strip()
    typ=request.form.get('note_type','General note')
    if not title or not body or typ not in NOTE_TYPES or len(title)>250 or len(body)>10000: abort(400)
    return pid,title,body,typ

@app.route('/feedback',methods=['GET','POST'])
@login_required
def feedback():
    u=current_user()
    with get_db() as db:
        projects=active_projects(db,u); ids=[p['id'] for p in projects]; comments=[]
        if request.method=='POST':
            if u['role']=='student': abort(403)
            pid,title,body,typ=note_form(db,u)
            db.execute('INSERT INTO comments(project_id,author,body,created_at,author_id,author_role,title,note_type) VALUES(?,?,?,?,?,?,?,?)',(pid,u['name'],body,now(),u['id'],u['role'],title,typ))
            flash('Note added.','success'); return redirect(url_for('feedback'))
        if ids:
            comments=db.execute('SELECT c.*,p.title AS project_title,COALESCE(u.name,c.author) AS author_name FROM comments c JOIN projects p ON p.id=c.project_id LEFT JOIN users u ON u.id=c.author_id WHERE c.deleted_at IS NULL AND c.project_id IN ('+','.join('?'*len(ids))+') ORDER BY c.id DESC',ids).fetchall()
        options=project_options(db,projects)
    return render_template('feedback.html',comments=comments,projects=options)

def editable_note(db,note_id,u):
    c=db.execute('SELECT * FROM comments WHERE id=? AND deleted_at IS NULL',(note_id,)).fetchone()
    if not c: abort(404)
    get_project_or_404(c['project_id'],db,u)
    if u['role']!='admin' and c['author_id']!=u['id']: abort(403)
    return c

@app.route('/feedback/<int:note_id>/edit',methods=['POST'])
@roles('admin','doctor')
def edit_note(note_id):
    with get_db() as db:
        u=current_user(); editable_note(db,note_id,u)
        pid,title,body,typ=note_form(db,u)
        db.execute('UPDATE comments SET project_id=?,title=?,body=?,note_type=? WHERE id=?',(pid,title,body,typ,note_id))
    flash('Note updated.','success'); return redirect(url_for('feedback'))

@app.route('/feedback/<int:note_id>/delete',methods=['POST'])
@roles('admin','doctor')
def delete_note(note_id):
    with get_db() as db:
        editable_note(db,note_id,current_user())
        db.execute('UPDATE comments SET deleted_at=? WHERE id=?',(now(),note_id))
    flash('Note deleted.','success'); return redirect(url_for('feedback'))

@app.route('/files',methods=['GET','POST'])
@login_required
def project_files():
    u=current_user()
    if request.method=='POST':
        saved=None
        try:
            with get_db() as db:
                pid=request.form.get('project_id',type=int)
                if pid is None:
                    raise UploadError('Choose a project and a file.')
                # Exact same project authorization as the existing upload/download.
                p=get_project_or_404(pid,db,u)
                saved, display=stage_upload(request.form,request.files,UPLOAD_DIR)
                db.execute('INSERT INTO files(project_id,user_id,filename,stored_name,uploaded_at) VALUES(?,?,?,?,?)',
                    (p['id'],u['id'],display,saved.name,datetime.now().strftime('%Y-%m-%d %H:%M')))
            # The transaction and the complete archive must both succeed first.
        except UploadError as exc:
            if saved: saved.unlink(missing_ok=True)
            if request.form.get('upload_kind') in ('folder','folder_zip'):
                flash('Folder upload failed. No files were saved.','error')
            flash(str(exc),'error')
            if exc.path: flash(exc.path,'error')
        except (OSError,sqlite3.Error):
            if saved: saved.unlink(missing_ok=True)
            app.logger.exception('File upload failed')
            if request.form.get('upload_kind') in ('folder','folder_zip'):
                flash('Folder upload failed. No files were saved.','error')
            flash('The file could not be uploaded. Please try again.','error')
        else:
            flash('Folder uploaded.' if is_folder(saved.name) else 'File uploaded.','success')
        return redirect(url_for('project_files'))
    with get_db() as db:
        projects=visible_projects(db,u)
        ids=[p['id'] for p in projects]; rows=[]
        if ids:
            rows=db.execute("""SELECT f.*,p.title AS project_title,u.name AS uploader,
                COALESCE(NULLIF(s.name,''),NULLIF(p.student_name_manual,''),'—') AS student_name
                FROM files f JOIN projects p ON p.id=f.project_id
                JOIN users u ON u.id=f.user_id LEFT JOIN users s ON s.id=p.student_id
                WHERE f.project_id IN ("""+','.join('?'*len(ids))+') ORDER BY f.id DESC',ids).fetchall()
        rows=[dict(f, is_folder=is_folder(f['stored_name'])) for f in rows]
    return render_template('files.html',projects=projects,files=rows)

@app.route('/files/<int:file_id>/download')
@login_required
def download_file(file_id):
    u=current_user()
    with get_db() as db:
        f=db.execute('SELECT f.*,p.student_id FROM files f JOIN projects p ON p.id=f.project_id WHERE f.id=?',(file_id,)).fetchone()
        if not f: abort(404)
        get_project_or_404(f['project_id'],db,u)
    response=send_from_directory(UPLOAD_DIR,f['stored_name'],as_attachment=True,download_name=f['filename'])
    response.headers['X-Content-Type-Options']='nosniff'
    return response

@app.route('/chat',methods=['GET','POST'])
@login_required
def chat():
    u=current_user()
    with get_db() as db:
        projects=visible_projects(db,u)
        pid=request.values.get('project_id', type=int) or (projects[0]['id'] if projects else None)
        p=get_project_or_404(pid,db,u) if pid else None
        if request.method=='POST' and p:
            body=request.form.get('body','').strip()
            if body:
                db.execute('INSERT INTO messages(project_id,sender_id,body,created_at) VALUES(?,?,?,?)',(p['id'],u['id'],body,datetime.now().strftime('%Y-%m-%d %H:%M')))
                if u['role']=='student':
                    doc=db.execute("SELECT id FROM users WHERE role='doctor' AND id=?",(p['supervisor_id'],)).fetchone()
                    if doc: db.execute('INSERT INTO notifications(user_id,message,created_at) VALUES(?,?,?)',(doc['id'],f'New message about {p["title"]} from {u["name"]}.',datetime.now().strftime('%Y-%m-%d %H:%M')))
            return redirect(url_for('chat',project_id=p['id']))
        msgs=[]
        if p: msgs=db.execute('SELECT m.*,u.name AS sender,u.role FROM messages m JOIN users u ON u.id=m.sender_id WHERE m.project_id=? ORDER BY m.id',(p['id'],)).fetchall()
    return render_template('chat.html',projects=projects,project=p,messages=msgs)

@app.route('/notifications')
@login_required
def notifications():
    u=current_user()
    with get_db() as db:
        rows=db.execute('SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC',(u['id'],)).fetchall(); db.execute('UPDATE notifications SET read=1 WHERE user_id=?',(u['id'],))
    return render_template('notifications.html',notifications=rows)

@app.route('/evaluation',methods=['GET','POST'])
@login_required
def evaluation():
    u=current_user()
    if u['role'] not in ('doctor','admin'): abort(403)
    with get_db() as db:
        projects=visible_projects(db,u)
        if request.method=='POST':
            pid=request.form.get('project_id',type=int)
            p=get_project_or_404(pid,db,u)
            fields=['idea_quality','design_quality','programming_quality','innovation']
            scores=[request.form.get(k,type=float) for k in fields]
            notes=request.form.get('notes','').strip()
            if any(v is None or not 0 <= v <= 25 for v in scores):
                flash('Enter a score from 0 to 25 for every criterion.','error')
            else:
                total=round(sum(scores),2)
                sql="""INSERT INTO project_ratings(project_id,doctor_id,idea_quality,design_quality,programming_quality,innovation,total_score,notes,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,doctor_id) DO UPDATE SET
                    idea_quality=excluded.idea_quality,design_quality=excluded.design_quality,
                    programming_quality=excluded.programming_quality,innovation=excluded.innovation,
                    total_score=excluded.total_score,notes=excluded.notes,created_at=excluded.created_at"""
                db.execute(sql,(pid,u['id'],*scores,total,notes,date.today().isoformat()))
                flash('Project evaluation saved.','success')
            return redirect(url_for('evaluation'))
        ids=[p['id'] for p in projects]; ratings=[]
        if ids:
            placeholders=','.join('?' for _ in ids)
            sql=f"""SELECT r.*,p.title AS project_title,u.name AS evaluator FROM project_ratings r
                JOIN projects p ON p.id=r.project_id JOIN users u ON u.id=r.doctor_id
                WHERE r.project_id IN ({placeholders}) ORDER BY r.created_at DESC,r.id DESC"""
            ratings=db.execute(sql,ids).fetchall()
    return render_template('evaluation.html',projects=projects,ratings=ratings)

@app.route('/leaderboard')
@login_required
def leaderboard():
    with get_db() as db:
        projects=db.execute("""SELECT p.id,p.title,p.category,p.status,COALESCE(u.name,p.student_name_manual,'—') AS student_name,
            ROUND(AVG(r.total_score),2) AS average_score,COUNT(r.id) AS rating_count
            FROM projects p JOIN project_ratings r ON r.project_id=p.id LEFT JOIN users u ON u.id=p.student_id
            WHERE p.status<>'Draft' GROUP BY p.id ORDER BY average_score DESC,rating_count DESC,p.title COLLATE NOCASE LIMIT 10""").fetchall()
    return render_template('leaderboard.html',projects=projects)

@app.route('/favorites')
@login_required
def favorites():
    u=current_user()
    with get_db() as db:
        projects=db.execute("""SELECT p.*,COALESCE(u.name,p.student_name_manual,'—') AS student_name,
            (SELECT ROUND(AVG(total_score),2) FROM project_ratings WHERE project_id=p.id) AS average_score
            FROM favorites f JOIN projects p ON p.id=f.project_id LEFT JOIN users u ON u.id=p.student_id
            WHERE f.user_id=? AND p.status<>'Draft' ORDER BY f.created_at DESC""",(u['id'],)).fetchall()
    return render_template('favorites.html',projects=projects)

@app.route('/favorites/<int:project_id>/toggle',methods=['POST'])
@login_required
def toggle_favorite(project_id):
    u=current_user()
    with get_db() as db:
        if not db.execute("SELECT id FROM projects WHERE id=? AND status<>'Draft'",(project_id,)).fetchone(): abort(404)
        existing=db.execute('SELECT id FROM favorites WHERE user_id=? AND project_id=?',(u['id'],project_id)).fetchone()
        if existing:
            db.execute('DELETE FROM favorites WHERE id=?',(existing['id'],))
            flash('Project removed from favorites.','success')
        else:
            db.execute('INSERT INTO favorites(user_id,project_id,created_at) VALUES(?,?,?)',(u['id'],project_id,datetime.now().isoformat(timespec='seconds')))
            flash('Project added to favorites.','success')
    return redirect(safe_back('leaderboard'))

@app.route('/analytics')
@login_required
def analytics():
    u=current_user()
    selected=request.args.get('project_id',type=int)
    with get_db() as db:
        projects=active_projects(db,u); stats=[]; detail=None
        if selected: get_project_or_404(selected,db,u)
        for p in projects:
            data=task_stats(db,p['id'])
            data.update(id=p['id'],title=p['title'],late_phases=sum(phase_status(m)=='Delayed' for m in db.execute('SELECT * FROM milestones WHERE project_id=? AND deleted_at IS NULL',(p['id'],))))
            stats.append(data)
            if selected==p['id']:
                history=db.execute('SELECT * FROM task_progress_history WHERE project_id=? ORDER BY id',(selected,)).fetchall()
                detail=dict(data,history=[dict(h,percent=round(h['done']*100/h['total'],1) if h['total'] else None) for h in history])
                if u['role']=='student': detail['tasks']=[t for t in detail['tasks'] if t['assignee_id'] in (None,u['id'])]
    return render_template('analytics.html',stats=stats,detail=detail)

def idea_matches(db,data,exclude=None):
    rows=db.execute("SELECT id,title,category,description,technology,status FROM projects WHERE status NOT IN ('Rejected','Draft') AND id<>?",(exclude or -1,)).fetchall()
    q=similarity_tokens(' '.join(data.get(k,'') for k in IDEA_FIELDS))
    docs=[similarity_tokens(' '.join(str(r[k] or '') for k in ('title','category','description','technology'))) for r in rows]
    if not q or not docs: return []
    matches=[]
    for score,i in sorted(cosine_tfidf(q,docs),reverse=True)[:5]:
        if score<0.08: continue
        p=rows[i]
        shared=sorted(set(q)&set(docs[i]),key=lambda v:(-len(v.split()),v))[:8]
        distinct=sorted(set(q)-set(docs[i]),key=lambda v:(-len(v.split()),v))[:8]
        matches.append(dict(id=p['id'],title=p['title'],category=p['category'],score=round(score*100),
                            shared=shared,distinct=distinct,same_category=p['category']==data.get('category')))
    return matches

def guide_record(db,u,pid,editable=False):
    p=get_project_or_404(pid,db,u,review=not editable,drafts=True)
    if editable and (u['role']!='student' or p['student_id']!=u['id'] or p['status'] not in ('Draft','Needs changes')): abort(403)
    return p

def decode_analysis(p):
    try: return json.loads(p['idea_analysis']) if p and p['idea_analysis'] else None
    except (ValueError,TypeError): return None


@app.route('/ai-assistant', methods=['GET'])
@login_required
def ai_assistant():
    u=current_user()
    with get_db() as db:
        conversations=db.execute("SELECT id,title,updated_at FROM ai_conversations WHERE user_id=? ORDER BY updated_at DESC",(u['id'],)).fetchall()
        selected=request.args.get('conversation_id',type=int)
        conversation=None; messages=[]
        if selected:
            conversation=db.execute("SELECT * FROM ai_conversations WHERE id=? AND user_id=?",(selected,u['id'])).fetchone()
            if not conversation: abort(404)
            messages=db.execute("SELECT role,content,created_at FROM ai_messages WHERE conversation_id=? ORDER BY id",(selected,)).fetchall()
    return render_template('ai_assistant.html',conversations=conversations,conversation=conversation,messages=messages,
                           ai_ready=ollama_available())

@app.route('/ai-assistant/new', methods=['POST'])
@login_required
def ai_assistant_new():
    u=current_user(); stamp=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with get_db() as db:
        cur=db.execute("INSERT INTO ai_conversations(user_id,title,language,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (u['id'],'New conversation',u['language'],stamp,stamp))
        cid=cur.lastrowid
    return redirect(url_for('ai_assistant',conversation_id=cid))

# Prevent overlapping generations for one conversation in this local Flask process.
_kora_active = set()
_kora_lock = threading.Lock()


@app.route('/ai-assistant/<int:conversation_id>/send', methods=['POST'])
@login_required
def ai_assistant_send(conversation_id):
    u=current_user()
    language=u['language']; uid=u['id']
    tr=lambda msg: translate(msg, language)
    payload=request.get_json(silent=True)
    message=payload.get('message','').strip() if isinstance(payload,dict) and isinstance(payload.get('message'),str) else ''
    if not message or len(message)>12000:
        return jsonify(ok=False,error=tr('Please enter a message (up to 12,000 characters).')),400
    with get_db() as db:
        conv=db.execute("SELECT * FROM ai_conversations WHERE id=? AND user_id=?",(conversation_id,uid)).fetchone()
    if not conv:
        return jsonify(ok=False,error=tr('Conversation not found.')),404

    with _kora_lock:
        if conversation_id in _kora_active:
            return jsonify(ok=False,error=tr('Kora is already answering in this conversation. Please wait.')),409
        _kora_active.add(conversation_id)

    released=False
    def release():
        nonlocal released
        with _kora_lock:
            if not released:
                _kora_active.discard(conversation_id)
                released=True

    try:
        with get_db() as db:
            # Re-read after acquiring the generation slot; all writes finish before network I/O.
            conv=db.execute("SELECT * FROM ai_conversations WHERE id=? AND user_id=?",(conversation_id,uid)).fetchone()
            if not conv:
                release()
                return jsonify(ok=False,error=tr('Conversation not found.')),404
            prior=db.execute("SELECT id,role,content FROM ai_messages WHERE conversation_id=? ORDER BY id DESC LIMIT 12",(conversation_id,)).fetchall()
            first=db.execute("SELECT id,role,content FROM ai_messages WHERE conversation_id=? AND role='user' ORDER BY id LIMIT 1",(conversation_id,)).fetchone()
            stamp=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            db.execute("INSERT INTO ai_messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)",(conversation_id,'user',message,stamp))
            title=conv['title']
            if title=='New conversation':
                title=message[:55]+('…' if len(message)>55 else '')
            db.execute("UPDATE ai_conversations SET title=?,updated_at=? WHERE id=?",(title,stamp,conversation_id))
    except Exception:
        release()
        raise

    def event(kind, **data):
        return json.dumps(dict(type=kind, **data),ensure_ascii=False)+'\n'

    def events():
        chunks=[]; limited=False
        try:
            yield event('accepted',title=title)
            with closing(stream_chunks(chat_payload(message, language, list(reversed(prior)), first))) as incoming:
                for part in incoming:
                    if 'text' in part:
                        chunks.append(part['text'])
                        yield event('delta',text=part['text'])
                    elif part.get('done_reason')=='length':
                        limited=True
            answer=''.join(chunks).strip()
            if not answer:
                raise ValueError('Empty response from Ollama')
            # Only a completed answer is stored; a broken stream is never marked complete.
            with get_db() as db:
                if not db.execute("SELECT 1 FROM ai_conversations WHERE id=? AND user_id=?",(conversation_id,uid)).fetchone():
                    raise ValueError('Conversation no longer available')
                stamp=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                db.execute("INSERT INTO ai_messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)",(conversation_id,'assistant',answer,stamp))
                db.execute("UPDATE ai_conversations SET updated_at=? WHERE id=?",(stamp,conversation_id))
            yield event('done',ok=True,limited=limited)
        except Exception as exc:
            app.logger.warning('Kora response failed: %s',type(exc).__name__)
            yield event('error',error=tr('Kora could not complete the response. Make sure Ollama is running with Llama 3.2, then try again.'))
        finally:
            release()

    # Preserve the existing JSON API for clients that do not request streaming.
    if 'application/x-ndjson' not in request.headers.get('Accept',''):
        answer=[]
        with closing(events()) as response_events:
            for line in response_events:
                data=json.loads(line)
                if data['type']=='delta': answer.append(data['text'])
                elif data['type']=='error': return jsonify(ok=False,error=data['error']),503
        return jsonify(ok=True,answer=''.join(answer).strip())
    response=Response(events(),mimetype='application/x-ndjson',headers={
        'Cache-Control':'no-cache, no-transform', 'X-Accel-Buffering':'no'})
    response.call_on_close(release)
    return response

@app.route('/assistant',methods=['GET','POST'])
@login_required
def assistant():
    u=current_user(); data={k:'' for k in IDEA_FIELDS}; result=None; record=None
    pid=request.values.get('project_id',type=int)
    with get_db() as db:
        if pid:
            record=guide_record(db,u,pid)
            data={k:record[k] or '' for k in IDEA_FIELDS}; result=decode_analysis(record)
        if request.method=='POST':
            action=request.form.get('action','analyze')
            if action not in ('analyze','save','submit','ai'): abort(400)
            data={k:request.form.get(k,'').strip() for k in IDEA_FIELDS}
            if not data['description']: data['description']=request.form.get('idea','').strip()
            if any(len(v)>10000 for v in data.values()) or len(data['title'])>250: abort(400)
            if action in ('save','submit') and u['role']!='student': abort(403)
            if pid: guide_record(db,u,pid,editable=True)
            if action=='submit' and (not data['title'] or not data['description'] or not data['category']):
                flash('Complete the required fields.','error')
            elif u['role']=='student' and data['title'] and db.execute('SELECT 1 FROM projects WHERE student_id=? AND lower(trim(title))=lower(trim(?)) AND id<>?',(u['id'],data['title'],pid or -1)).fetchone():
                flash('This student already has a project with the same title.','error')
            elif action in ('save','submit') and not data['title']:
                flash('Enter a project title to save the draft.','error')
            else:
                result=local_analysis(data,idea_matches(db,data,pid))
                previous=decode_analysis(record)
                if action in ('save','submit') and previous and previous.get('ai_text') and all(data[k]==(record[k] or '') for k in IDEA_FIELDS):
                    result.update(mode=previous.get('mode','local'),ai_text=previous['ai_text'])
                if action=='ai':
                    try:
                        result['ai_text']=external_analysis(data,u['language'])
                        result['mode']='ollama'
                    except Exception:
                        app.logger.warning('Local Ollama request failed',exc_info=False)
                        flash(translate('Ollama is unavailable. Start Ollama and make sure the llama3.2 model is installed. Showing local evidence-based guidance instead.',u['language']),'warning')
                # Only a student's explicitly saved or analyzed titled idea produces a draft.
                if u['role']=='student' and data['title']:
                    status='Pending' if action=='submit' else record['status'] if record else 'Draft'
                    encoded=json.dumps(result,ensure_ascii=False)
                    if record:
                        db.execute("""UPDATE projects SET title=?,description=?,problem=?,audience=?,solution=?,features=?,technology=?,category=?,idea_analysis=?,status=? WHERE id=?""",
                            (*[data[k] for k in IDEA_FIELDS],encoded,status,pid))
                    else:
                        cur=db.execute("""INSERT INTO projects(title,description,problem,audience,solution,features,technology,category,idea_analysis,status,created_at,student_id)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(*[data[k] for k in IDEA_FIELDS],encoded,status,date.today().isoformat(),u['id']))
                        pid=cur.lastrowid
                    if action=='submit':
                        if record and record['supervisor_id']:
                            db.execute('INSERT INTO notifications(user_id,message,created_at) VALUES(?,?,?)',(record['supervisor_id'],'An idea has been resubmitted for review.',now()))
                        flash('Project idea submitted.','success'); return redirect(url_for('ideas'))
                    flash('Idea saved.','success'); return redirect(url_for('assistant',project_id=pid))
        drafts=visible_projects(db,u,drafts=True) if u['role']=='student' else []
        notes=[]
        if record and (u['role']!='doctor' or record['supervisor_id']==u['id']):
            notes=db.execute('SELECT * FROM comments WHERE project_id=? AND deleted_at IS NULL ORDER BY id DESC',(pid,)).fetchall()
    return render_template('assistant.html',data=data,result=result,record=record,drafts=drafts,notes=notes,
        ai_available=ollama_available(),academic=academic_description(data,lambda v:translate(v,u['language'])),
        editable=not record or (u['role']=='student' and record['student_id']==u['id'] and record['status'] in ('Draft','Needs changes')))

@app.route('/assistant/<int:project_id>/report.pdf')
@login_required
def idea_report(project_id):
    from flask import send_file
    from idea_report import render_pdf
    u=current_user(); tr=lambda v:translate(v,u['language'])
    with get_db() as db:
        p=guide_record(db,u,project_id); data={k:p[k] or '' for k in IDEA_FIELDS}
        result=decode_analysis(p)
        if not result: result=local_analysis(data,idea_matches(db,data,project_id))
    sections=[(tr('Project Idea Report'),tr(data['title'])),(tr('Review status and feedback'),tr(p['status']))]
    for label,k in [('Project description','description'),('Problem statement','problem'),('Target users','audience'),
                    ('Proposed solution','solution'),('Core features','features'),('Proposed technologies','technology'),('Project type','category')]:
        sections.append((tr(label),tr(data[k]) or tr('Not provided')))
    labels={'title':'Project title','description':'Project description','problem':'Problem statement','audience':'Target users',
            'solution':'Proposed solution','features':'Core features','technology':'Proposed technologies','category':'Project type'}
    sections.append((tr('Evaluation criteria'),tr('Evidence checklist only; scores indicate field coverage, not academic quality.')+'\n'+'\n'.join(
        f"{tr(r['name'])}: {r['score']}% — {tr('Evidence present')}: {', '.join(tr(labels.get(x,x)) for x in r['present']) or '—'}; {tr('Missing or too brief')}: {', '.join(tr(labels.get(x,x)) for x in r['missing']) or '—'}" for r in result['rubric'])))
    for title,key in [('Strengths','strengths'),('Missing information','weaknesses')]:
        sections.append((tr(title),', '.join(tr(labels.get(x,x)) for x in result[key]) or '—'))
    for title,key in [('Recommendations','suggestions'),('Expected challenges','challenges')]:
        sections.append((tr(title),'\n'.join(tr(t) for t in result[key])))
    sections.append((tr('Closest project matches'),'\n'.join(f"{tr(m['title'])}: {m['score']}%" for m in result['matches']) or tr('No strong matches were found among the other projects.')))
    sections.append((tr('Academic description'),academic_description(data,tr)))
    if result.get('ai_text'): sections.append((tr('AI analysis'),result['ai_text']))
    return send_file(render_pdf(sections,u['language']),mimetype='application/pdf',as_attachment=True,download_name=f'project-idea-{project_id}.pdf')

def similarity_tokens(text):
    """Normalize Arabic/English text and create word + phrase features."""
    text=(text or '').lower()
    text=re.sub(r'[إأآا]','ا',text); text=re.sub(r'ى','ي',text); text=re.sub(r'ة','ه',text)
    tokens=re.findall(r'[a-z0-9]+|[\u0600-\u06ff]+',text)
    stop={'the','and','for','with','from','that','this','على','من','في','الى','إلى','عن','هو','هي','و','او','أو','مع','نظام','مشروع'}
    words=[w for w in tokens if len(w)>1 and w not in stop]
    features=Counter(words)
    features.update(' '.join(words[i:i+2]) for i in range(len(words)-1))
    return features


def cosine_tfidf(query_features, documents):
    """Small dependency-free TF-IDF cosine ranker, suitable for student-sized repositories."""
    n=len(documents); df=Counter()
    for doc in documents:
        df.update(doc.keys())
    vocab=set(query_features)
    for doc in documents: vocab.update(doc)
    def vector(features):
        return {term: (1+math.log(count)) * (math.log(1+(n+1)/(df.get(term,0)+1))) for term,count in features.items()}
    qv=vector(query_features); qnorm=math.sqrt(sum(v*v for v in qv.values())) or 1
    ranked=[]
    for idx,doc in enumerate(documents):
        dv=vector(doc); dnorm=math.sqrt(sum(v*v for v in dv.values())) or 1
        score=sum(qv.get(t,0)*v for t,v in dv.items())/(qnorm*dnorm)
        ranked.append((score,idx))
    return ranked


@app.route('/similarity',methods=['GET','POST'])
@login_required
def similarity():
    result=None
    selected_project_id=request.form.get('project_id','').strip()
    message=None
    with get_db() as db:
        # The selector exposes project names only; project descriptions remain private.
        available_projects=db.execute("SELECT id,title,category,description,technology,status FROM projects WHERE status NOT IN ('Rejected','Draft') ORDER BY id DESC").fetchall()
        if request.method == 'POST':
            try:
                selected_id=int(selected_project_id)
            except (TypeError, ValueError):
                selected_id=None
            selected=next((p for p in available_projects if p['id']==selected_id),None)
            if not selected:
                message='Please select a valid project to check.'
            else:
                comparison_projects=[p for p in available_projects if p['id'] != selected_id]
                query_features=similarity_tokens(' '.join([
                    selected['title'], selected['category'], selected['description'], selected['technology'] or ''
                ]))
                documents=[similarity_tokens(' '.join([
                    p['title'], p['category'], p['description'], p['technology'] or ''
                ])) for p in comparison_projects]
                ranked=cosine_tfidf(query_features,documents) if query_features and documents else []
                result=[{
                    'id':comparison_projects[i]['id'],
                    'title':comparison_projects[i]['title'],
                    'score':round(max(0,min(1,score))*100),
                    'status':comparison_projects[i]['status']
                } for score,i in sorted(ranked,key=lambda item:item[0],reverse=True)[:5] if score>=0.08]
                if not comparison_projects:
                    message='There are no other projects available to compare yet.'
                elif not result:
                    message='No strong matches were found among the other projects.'
    return render_template('similarity.html',result=result,projects=available_projects,
                           selected_project_id=selected_project_id,message=message)


@app.route('/data-entry', methods=['GET','POST'])
@roles('admin')
def data_entry():
    if request.method == 'POST':
        title=request.form.get('title','').strip()
        category=request.form.get('category','').strip()
        description=request.form.get('description','').strip()
        technology=request.form.get('technology','').strip()
        student_raw=request.form.get('student_id','').strip()
        student_name=request.form.get('student_name_manual','').strip()
        student_university_id=request.form.get('student_university_id_manual','').strip()
        supervisor_raw=request.form.get('supervisor_id','').strip()
        supervisor_name=request.form.get('supervisor_name_manual','').strip()
        academic_year=request.form.get('academic_year','').strip()
        status=request.form.get('status','Approved').strip()
        if status not in ('Pending','Under review','Approved','Needs changes','Rejected'): status='Pending'
        try:
            student_id=int(student_raw) if student_raw else None
            supervisor_id=int(supervisor_raw) if supervisor_raw else None
        except ValueError:
            flash('Choose a valid student or supervisor account.','error')
            return redirect(url_for('data_entry'))
        if not title or not category or not description:
            flash('Project title, category and description are required.','error')
            return redirect(url_for('data_entry'))
        if not student_id and len(student_name) < 2:
            flash('Select a registered student or enter the student name manually.','error')
            return redirect(url_for('data_entry'))
        with get_db() as db:
            student=db.execute("SELECT id,name,university_id FROM users WHERE id=? AND role='student'",(student_id,)).fetchone() if student_id else None
            supervisor=db.execute("SELECT id FROM users WHERE id=? AND role='doctor'",(supervisor_id,)).fetchone() if supervisor_id else None
            if (student_id and not student) or (supervisor_id and not supervisor):
                flash('The selected student or supervisor account could not be found.','error')
                return redirect(url_for('data_entry'))
            if student:
                student_name=student['name']
                student_university_id=student['university_id'] or student_university_id
            duplicate=db.execute("""SELECT id FROM projects WHERE status<>'Draft' AND lower(trim(title))=lower(trim(?))
                AND ((student_id IS NOT NULL AND student_id=?) OR
                     (student_id IS NULL AND lower(trim(student_name_manual))=lower(trim(?))))""",
                (title,student_id,student_name)).fetchone()
            if duplicate:
                flash('This student already has a project with the same title.','error')
                return redirect(url_for('data_entry'))
            cur=db.execute("""INSERT INTO projects(title,category,description,technology,status,created_at,student_id,supervisor_id,academic_year,student_name_manual,student_university_id_manual,supervisor_name_manual)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (title,category,description,technology,status,date.today().isoformat(),student_id,supervisor_id,academic_year,student_name,student_university_id,supervisor_name if not supervisor_id else ''))
            project_id=cur.lastrowid
            if student_id:
                db.execute("INSERT OR IGNORE INTO project_members(project_id,user_id,member_role) VALUES(?,?,'Team Lead')",(project_id,student_id))
            for raw_id in request.form.getlist('team_members'):
                if raw_id.isdigit() and (not student_id or int(raw_id)!=student_id):
                    exists=db.execute("SELECT id FROM users WHERE id=? AND role='student'",(int(raw_id),)).fetchone()
                    if exists: db.execute("INSERT OR IGNORE INTO project_members(project_id,user_id,member_role) VALUES(?,?,'Member')",(project_id,int(raw_id)))
            for line in request.form.get('team_members_manual','').splitlines():
                line=line.strip()
                if line:
                    parts=[x.strip() for x in line.split('|',1)]
                    db.execute("INSERT INTO project_team_entries(project_id,member_name,member_university_id) VALUES(?,?,?)",(project_id,parts[0],parts[1] if len(parts)>1 else ''))
        flash(f'Project #{project_id} added to the university archive.','success')
        return redirect(url_for('data_entry'))
    q=request.args.get('q','').strip()
    with get_db() as db:
        students=db.execute("SELECT id,name,email,university_id FROM users WHERE role='student' ORDER BY name COLLATE NOCASE").fetchall()
        doctors=db.execute("SELECT id,name,email FROM users WHERE role='doctor' ORDER BY name COLLATE NOCASE").fetchall()
        sql="""SELECT p.*,COALESCE(NULLIF(u.name,''),p.student_name_manual) AS student_name,
            u.email AS student_email,COALESCE(u.university_id,p.student_university_id_manual) AS university_id,
            COALESCE(NULLIF(d.name,''),p.supervisor_name_manual) AS supervisor_name,
            (SELECT GROUP_CONCAT(member_name, ', ') FROM project_team_entries te WHERE te.project_id=p.id) AS manual_team_names,
            (SELECT GROUP_CONCAT(mu.name, ', ') FROM project_members pm JOIN users mu ON mu.id=pm.user_id WHERE pm.project_id=p.id) AS account_team_names
            FROM projects p LEFT JOIN users u ON u.id=p.student_id LEFT JOIN users d ON d.id=p.supervisor_id WHERE p.status<>'Draft'"""
        params=[]
        if q:
            sql += ' AND (p.title LIKE ? OR u.name LIKE ? OR p.student_name_manual LIKE ? OR u.email LIKE ? OR u.university_id LIKE ? OR p.student_university_id_manual LIKE ? OR p.category LIKE ?)'
            params=[f'%{q}%']*7
        projects=db.execute(sql+' ORDER BY p.id DESC LIMIT 250',params).fetchall()
        # Merge account-linked and manually entered team names for the archive display.
        projects=[dict(r,team_names=', '.join(x for x in [r['account_team_names'],r['manual_team_names']] if x)) for r in projects]
        stats={'students':db.execute("SELECT COUNT(*) FROM users WHERE role='student'").fetchone()[0], 'projects':db.execute("SELECT COUNT(*) FROM projects WHERE status<>'Draft'").fetchone()[0], 'doctors':db.execute("SELECT COUNT(*) FROM users WHERE role='doctor'").fetchone()[0], 'years':db.execute("SELECT COUNT(DISTINCT academic_year) FROM projects WHERE status<>'Draft' AND academic_year IS NOT NULL AND academic_year<>''").fetchone()[0]}
    return render_template('data_entry.html',students=students,doctors=doctors,projects=projects,stats=stats,q=q)


@app.route('/students-projects')
@roles('admin')
def students_projects():
    """Dedicated admin view of student accounts and their existing projects."""
    q=request.args.get('q','').strip()
    selected_student=request.args.get('student_id',type=int)
    with get_db() as db:
        students=db.execute("""SELECT u.id,u.name,u.email,u.university_id,u.created_at,
            COUNT(DISTINCT p.id) AS project_count,
            GROUP_CONCAT(DISTINCT p.title) AS project_titles
            FROM users u
            LEFT JOIN projects p ON p.status<>'Draft' AND (p.student_id=u.id OR EXISTS(SELECT 1 FROM project_members pm WHERE pm.project_id=p.id AND pm.user_id=u.id))
            WHERE u.role='student' AND (u.name LIKE ? OR u.email LIKE ? OR COALESCE(u.university_id,'') LIKE ?)
            GROUP BY u.id ORDER BY u.name COLLATE NOCASE""", (f'%{q}%',f'%{q}%',f'%{q}%')).fetchall()
        projects=db.execute("""SELECT p.id,p.title,p.category,p.status,p.academic_year,
            COALESCE(NULLIF(u.name,''),p.student_name_manual,'—') AS student_name,
            COALESCE(NULLIF(d.name,''),p.supervisor_name_manual,'—') AS supervisor_name,
            COALESCE(u.university_id,p.student_university_id_manual,'') AS university_id,
            (SELECT GROUP_CONCAT(member_name, ', ') FROM project_team_entries te WHERE te.project_id=p.id) AS manual_team,
            (SELECT GROUP_CONCAT(mu.name, ', ') FROM project_members pm JOIN users mu ON mu.id=pm.user_id WHERE pm.project_id=p.id AND pm.user_id<>COALESCE(p.student_id,-1)) AS account_team
            FROM projects p LEFT JOIN users u ON u.id=p.student_id LEFT JOIN users d ON d.id=p.supervisor_id
            WHERE p.status<>'Draft' AND (p.title LIKE ? OR COALESCE(u.name,p.student_name_manual,'') LIKE ? OR p.category LIKE ?)
            ORDER BY p.id DESC""",(f'%{q}%',f'%{q}%',f'%{q}%')).fetchall()
        selected=None; selected_projects=[]
        if selected_student:
            selected=db.execute("SELECT id,name,email FROM users WHERE id=? AND role='student'",(selected_student,)).fetchone()
            if selected:
                selected_projects=db.execute("""SELECT p.id,p.title,p.description,p.status,p.category
                    FROM projects p WHERE p.student_id=? ORDER BY p.id DESC""",(selected_student,)).fetchall()
        stats={
            'students':db.execute("SELECT COUNT(*) FROM users WHERE role='student'").fetchone()[0],
            'projects':db.execute("SELECT COUNT(*) FROM projects WHERE status<>'Draft'").fetchone()[0],
            'linked':db.execute("SELECT COUNT(*) FROM projects WHERE student_id IS NOT NULL AND status<>'Draft'").fetchone()[0],
            'unlinked':db.execute("SELECT COUNT(*) FROM projects WHERE student_id IS NULL AND status<>'Draft'").fetchone()[0]
        }
    return render_template('students_projects.html', students=students, projects=projects, stats=stats, q=q,
                           selected_student=selected, selected_projects=selected_projects)


@app.route('/data-entry/<int:project_id>/link-student', methods=['POST'])
@roles('admin')
def data_entry_link_student(project_id):
    student_raw=request.form.get('student_id','').strip()
    if not student_raw.isdigit():
        flash('Choose a registered student account first.','error')
        return redirect(url_for('data_entry'))
    with get_db() as db:
        student=db.execute("SELECT id FROM users WHERE id=? AND role='student'",(int(student_raw),)).fetchone()
        project=db.execute("SELECT id,student_id FROM projects WHERE id=? AND status<>'Draft'",(project_id,)).fetchone()
        if not student or not project:
            flash('The student account or project could not be found.','error')
        elif project['student_id']:
            flash('This project is already linked to a student account.','error')
        else:
            db.execute("UPDATE projects SET student_id=? WHERE id=?",(student['id'],project_id))
            db.execute("INSERT OR IGNORE INTO project_members(project_id,user_id,member_role) VALUES(?,?,'Team Lead')",(project_id,student['id']))
            flash('Student account linked successfully. The manual name is kept as an archive record.','success')
    return redirect(url_for('data_entry'))


@app.route('/data-entry/students', methods=['POST'])
@roles('admin')
def data_entry_add_student():
    name=request.form.get('name','').strip(); email=request.form.get('email','').strip().lower()
    university_id=request.form.get('university_id','').strip() or None; password=request.form.get('password','')
    if len(name)<2 or not email or len(password)<8:
        flash('Enter a student name, email and password of at least 8 characters.','error')
        return redirect(url_for('data_entry'))
    try:
        with get_db() as db:
            db.execute("INSERT INTO users(name,email,password,role,created_at,language,university_id) VALUES(?,?,?,'student',?,?,?)",(name,email,generate_password_hash(password),date.today().isoformat(),session.get('language','en'),university_id))
        flash('Student account created. The student can now be linked to a project.','success')
    except sqlite3.IntegrityError: flash('That email or university ID is already registered.','error')
    return redirect(url_for('data_entry'))


@app.route('/data-entry/import', methods=['POST'])
@roles('admin')
def data_entry_import():
    upload=request.files.get('csv_file')
    if not upload or not upload.filename.lower().endswith('.csv'):
        flash('Choose a CSV file to import.','error'); return redirect(url_for('data_entry'))
    try:
        reader=csv.DictReader(io.StringIO(upload.stream.read().decode('utf-8-sig')))
        required={'student_email','title','category','description'}
        headers={h.strip().lower() for h in (reader.fieldnames or [])}
        if not required.issubset(headers):
            flash('CSV requires: student_email, title, category, description.','error'); return redirect(url_for('data_entry'))
        added=0; skipped=[]
        with get_db() as db:
            for line,row in enumerate(reader,start=2):
                row={str(k).strip().lower():(v or '').strip() for k,v in row.items() if k}
                student=db.execute("SELECT id FROM users WHERE email=? AND role='student'",(row.get('student_email','').lower(),)).fetchone()
                if not student or not row.get('title') or not row.get('category') or not row.get('description'):
                    skipped.append(line); continue
                supervisor_id=None
                if row.get('supervisor_email'):
                    sup=db.execute("SELECT id FROM users WHERE email=? AND role='doctor'",(row['supervisor_email'].lower(),)).fetchone()
                    if not sup: skipped.append(line); continue
                    supervisor_id=sup['id']
                duplicate=db.execute("SELECT id FROM projects WHERE status<>'Draft' AND student_id=? AND lower(trim(title))=lower(trim(?))",(student['id'],row['title'])).fetchone()
                if duplicate:
                    skipped.append(line); continue
                status=row.get('status') or 'Approved'
                if status not in ('Pending','Under review','Approved','Needs changes','Rejected'): status='Pending'
                cur=db.execute("INSERT INTO projects(title,category,description,technology,status,created_at,student_id,supervisor_id,academic_year) VALUES(?,?,?,?,?,?,?,?,?)",(row['title'],row['category'],row['description'],row.get('technology',''),status,date.today().isoformat(),student['id'],supervisor_id,row.get('academic_year','')))
                db.execute("INSERT OR IGNORE INTO project_members(project_id,user_id,member_role) VALUES(?,?,'Team Lead')",(cur.lastrowid,student['id']))
                for email in [x.strip().lower() for x in row.get('team_emails','').split(';') if x.strip()]:
                    member=db.execute("SELECT id FROM users WHERE email=? AND role='student'",(email,)).fetchone()
                    if member: db.execute("INSERT OR IGNORE INTO project_members(project_id,user_id,member_role) VALUES(?,?,'Member')",(cur.lastrowid,member['id']))
                added+=1
        message=f'Import complete: {added} project(s) added.'
        if skipped: message+=f" Skipped CSV rows: {', '.join(map(str,skipped[:20]))}."
        flash(message,'success' if added else 'error')
    except (UnicodeDecodeError,csv.Error): flash('Could not read this CSV. Save it as UTF-8 CSV and try again.','error')
    return redirect(url_for('data_entry'))


@app.route('/data-entry/template')
@roles('admin')
def data_entry_template():
    from flask import Response
    output=io.StringIO(); writer=csv.writer(output)
    writer.writerow(['student_email','title','category','description','technology','academic_year','supervisor_email','team_emails','status'])
    writer.writerow(['student@university.edu','Example Graduation Project','Web Application','Short project description','Python; Flask; SQLite','2026/2027','doctor@university.edu','member1@university.edu;member2@university.edu','Approved'])
    return Response('\ufeff'+output.getvalue(),mimetype='text/csv',headers={'Content-Disposition':'attachment; filename=project_import_template.csv'})


@app.route('/data-entry/export')
@roles('admin')
def data_entry_export():
    from flask import Response
    output=io.StringIO(); writer=csv.writer(output)
    writer.writerow(['project_id','title','category','description','technology','status','academic_year','student_name','student_email','university_id','supervisor_name','team_members','created_at'])
    with get_db() as db:
        rows=db.execute("SELECT p.*,COALESCE(NULLIF(u.name,''),p.student_name_manual) student_name,u.email student_email,COALESCE(u.university_id,p.student_university_id_manual) university_id,COALESCE(NULLIF(d.name,''),p.supervisor_name_manual) supervisor_name,(SELECT GROUP_CONCAT(member_name, '; ') FROM project_team_entries te WHERE te.project_id=p.id) manual_team,(SELECT GROUP_CONCAT(mu.name, '; ') FROM project_members pm JOIN users mu ON mu.id=pm.user_id WHERE pm.project_id=p.id) account_team FROM projects p LEFT JOIN users u ON u.id=p.student_id LEFT JOIN users d ON d.id=p.supervisor_id WHERE p.status<>'Draft' ORDER BY p.id").fetchall()
        for r in rows: writer.writerow([r['id'],r['title'],r['category'],r['description'],r['technology'],r['status'],r['academic_year'],r['student_name'],r['student_email'],r['university_id'],r['supervisor_name'], '; '.join(x for x in [r['account_team'],r['manual_team']] if x),r['created_at']])
    return Response('\ufeff'+output.getvalue(),mimetype='text/csv',headers={'Content-Disposition':'attachment; filename=graduation_projects_export.csv'})


@app.errorhandler(403)
def forbidden(e): return render_template('error.html',code=403,message='You do not have permission to access this page.'),403
@app.errorhandler(404)
def missing(e): return render_template('error.html',code=404,message='The requested page or record was not found.'),404

@app.errorhandler(413)
def too_large(e): return render_template('error.html',code=413,message='The uploaded file exceeds the 25 MB limit.'),413

@app.errorhandler(400)
def invalid_request(e): return render_template('error.html',code=400,message='Invalid request. Please check the entered information.'),400

@app.errorhandler(500)
def server_error(e):
    app.logger.exception('Unhandled server error')
    return render_template('error.html',code=500,message='Something went wrong. Please try again or contact the administrator.'),500

if __name__=='__main__':
    init_db(); app.run(debug=os.environ.get('FLASK_DEBUG') == '1')
