"""Individual administrator and office logins for the transport application."""
import hashlib
import hmac
import os
import re
import secrets
import time
from contextlib import closing
from datetime import timedelta
from html import escape
from urllib.parse import urlsplit
from flask import request, session, g, redirect, render_template_string
from werkzeug.security import generate_password_hash, check_password_hash


def register_auth(app, db, query, query_one, execute, normalize_sql, postgres):
    app.config.setdefault('AUTH_ENABLED', os.environ.get('RENDER') == 'true' or os.environ.get('AUTH_ENABLED') == '1')
    execute('CREATE TABLE IF NOT EXISTS auth_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    execute('INSERT INTO auth_settings (key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING',('session_secret',secrets.token_hex(48)))
    app.secret_key=query_one('SELECT value FROM auth_settings WHERE key=?',('session_secret',))['value']
    app.config.update(SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('RENDER')=='true',PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
    execute('''CREATE TABLE IF NOT EXISTS auth_users (
        id TEXT PRIMARY KEY,username TEXT NOT NULL,username_key TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL DEFAULT '',role TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1)''')
    execute('''CREATE TABLE IF NOT EXISTS auth_sessions (
        digest TEXT PRIMARY KEY,user_id TEXT NOT NULL,expires_at BIGINT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS auth_invites (
        digest TEXT PRIMARY KEY,user_id TEXT NOT NULL,expires_at BIGINT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS auth_attempts (
        bucket TEXT PRIMARY KEY,attempts INTEGER NOT NULL,expires_at BIGINT NOT NULL)''')
    dummy_hash=generate_password_hash(secrets.token_hex(24))

    def digest(value):return hashlib.sha256(value.encode()).hexdigest()
    def csrf():
        if not session.get('csrf'):session['csrf']=secrets.token_urlsafe(32)
        return session['csrf']
    def run(conn,sql,args=()):
        cur=conn.cursor();cur.execute(normalize_sql(sql),args);return cur
    def safe_next(value):
        return value if value and value.startswith('/') and not value.startswith('//') and '\\' not in value and not any(ord(c)<32 for c in value) else '/'
    def form_error(message,code=400):return screen('Please check',f"<p role='alert'>{escape(message)}</p><a href='/login'>Back to login</a>"),code
    def screen(title,body):
        return render_template_string('''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{{title}} | Transport</title>
        <style>body{font:16px Arial;background:#f4f6f8;color:#222;margin:24px}.panel{max-width:560px;margin:40px auto;background:white;padding:28px;border-radius:14px}label{display:block;margin-top:18px}input,button{box-sizing:border-box;width:100%;padding:12px;margin:8px 0}a{color:#075bc0}li{margin:16px 0}small{display:block;overflow-wrap:anywhere}</style></head><body><main class="panel"><h1>{{title}}</h1>{{body|safe}}</main></body></html>''',title=title,body=body)
    def password(value):
        if not 12<=len(value)<=128:raise ValueError('Choose a password between 12 and 128 characters.')
        return generate_password_hash(value)
    def username(value):
        value=value.strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._@-]{1,63}',value):raise ValueError('Use a username from 2 to 64 letters, numbers, spaces, dots, underscores, @ or hyphens.')
        return value
    def start_login(user):
        session.clear();session.permanent=True
        token=secrets.token_urlsafe(40)
        execute('INSERT INTO auth_sessions (digest,user_id,expires_at) VALUES (?,?,?)',(digest(token),user['id'],int(time.time())+43200))
        session['login']=token;csrf()
    def rate_limit(key):
        now=int(time.time());bucket=digest(key)
        execute('''INSERT INTO auth_attempts(bucket,attempts,expires_at) VALUES (?,1,?)
            ON CONFLICT(bucket) DO UPDATE SET attempts=CASE WHEN auth_attempts.expires_at<? THEN 1 ELSE auth_attempts.attempts+1 END,
            expires_at=CASE WHEN auth_attempts.expires_at<? THEN excluded.expires_at ELSE auth_attempts.expires_at END''',(bucket,now+900,now,now))
        return query_one('SELECT attempts FROM auth_attempts WHERE bucket=?',(bucket,))['attempts']>10

    @app.before_request
    def require_login():
        if not app.config['AUTH_ENABLED']:return
        g.auth_user=None
        token=session.get('login','')
        if token:
            g.auth_user=query_one('''SELECT u.* FROM auth_users u JOIN auth_sessions s ON s.user_id=u.id
                WHERE s.digest=? AND s.expires_at>? AND u.active=1''',(digest(token),int(time.time())))
            if not g.auth_user:session.clear()
        public=request.endpoint in ('auth_login','auth_setup','auth_accept','auth_health')
        if not public and not g.auth_user:
            if request.method!='GET' or request.is_json:return {'error':'Please sign in again. Nothing was saved.','login_url':'/login'},401
            return redirect('/login?next='+request.full_path)
        if request.method not in ('GET','HEAD','OPTIONS'):
            supplied=request.headers.get('X-CSRF-Token') or request.form.get('_csrf','')
            if not supplied or not hmac.compare_digest(supplied,session.get('csrf','')):return form_error('This page expired. Refresh the page and try again.',403)
            origin=request.headers.get('Origin')
            # Embedded browsers may send an opaque origin; their session CSRF token is still required above.
            # Render can also forward an internal Host while retaining its public HTTPS origin.
            if origin and origin!='null':
                def origin_key(value):
                    parsed=urlsplit(value)
                    try:port=parsed.port or (443 if parsed.scheme=='https' else 80)
                    except ValueError:return None
                    return (parsed.scheme.lower(),(parsed.hostname or '').lower(),port)
                allowed={origin_key(request.host_url)}
                external=os.environ.get('RENDER_EXTERNAL_URL','')
                hostname=os.environ.get('RENDER_EXTERNAL_HOSTNAME','')
                if external:allowed.add(origin_key(external))
                if hostname:allowed.add(origin_key('https://'+hostname))
                if origin_key(origin) not in allowed:
                    app.logger.warning('Rejected form origin host=%s request_host=%s',urlsplit(origin).hostname,request.host)
                    return form_error('Please submit from this program.',403)
        if request.path.startswith('/users') and (not g.auth_user or g.auth_user['role']!='admin'):
            return form_error('Only the administrator can manage users.',403)

    @app.after_request
    def protect_response(response):
        if not app.config['AUTH_ENABLED']:return response
        response.headers['Cache-Control']='no-store, private'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['X-Frame-Options']='SAMEORIGIN'
        if response.mimetype=='text/html' and not response.direct_passthrough:
            token=csrf();html=response.get_data(as_text=True)
            hidden=f'<input type="hidden" name="_csrf" value="{token}">'
            html=re.sub(r'(<form\b[^>]*>)',lambda match:match[0]+(hidden if re.search(r'''method\s*=\s*['"]?post\b''',match[0],re.I) else ''),html,flags=re.I)
            # Attach the same token to the program's existing same-origin AJAX uploads.
            script='''<script>(()=>{const original=window.fetch;window.fetch=function(input,options={}){const url=new URL(input instanceof Request?input.url:input,location.href);const method=(options.method||(input instanceof Request?input.method:'GET')).toUpperCase();if(url.origin===location.origin&&!['GET','HEAD','OPTIONS'].includes(method)){options={...options};const headers=new Headers(options.headers||(input instanceof Request?input.headers:undefined));headers.set('X-CSRF-Token','TOKEN');options.headers=headers;}return original.call(this,input,options);};})();</script>'''.replace('TOKEN',token)
            html=html.replace('</head>',script+'</head>',1)
            user=getattr(g,'auth_user',None)
            if user:
                nav=f"<div style='padding:10px;background:#eef3ff'>Signed in as {escape(user['username'])} · <a href='/account/password'>Change password</a> "
                if user['role']=='admin':nav+="· <a href='/users'>Manage Users</a> "
                nav+=f"<form action='/logout' method='post' style='display:inline'>{hidden}<button style='width:auto'>Log Out</button></form></div>"
                html=html.replace('<body>','<body>'+nav,1)
            response.set_data(html)
        return response

    @app.get('/healthz',endpoint='auth_health')
    def health():return {'status':'ok'}

    @app.route('/login',methods=['GET','POST'],endpoint='auth_login')
    def login():
        if getattr(g,'auth_user',None):return redirect('/')
        message='';code=200
        if request.method=='POST':
            name=request.form.get('username','').strip()
            if rate_limit('login:'+name.casefold()):message='Too many attempts. Please try again in 15 minutes.';code=429
            else:
                user=query_one('SELECT * FROM auth_users WHERE username_key=?',(name.casefold(),))
                raw=request.form.get('password','')
                valid=check_password_hash(user['password_hash'] if user and user['password_hash'] else dummy_hash,raw[:129])
                if valid and len(raw)<=128 and user and user['active']:
                    start_login(user);execute('DELETE FROM auth_attempts WHERE bucket=?',(digest('login:'+name.casefold()),))
                    return redirect(safe_next(request.form.get('next')))
                message='Username or password is incorrect.';code=401
        return screen('Log In',f"""<p role='alert'>{escape(message)}</p><form method='post'>
          <input type='hidden' name='next' value='{escape(safe_next(request.values.get('next')),quote=True)}'>
          <label>Username<input name='username' autocomplete='username' required maxlength='64'></label>
          <label>Password<input name='password' type='password' autocomplete='current-password' required maxlength='128'></label><button>Log In</button></form><p>Need an account or a password reset? Ask your administrator.</p>"""),code

    @app.route('/setup',methods=['GET','POST'],endpoint='auth_setup')
    def setup():
        if query_one('SELECT id FROM auth_users WHERE role=?',('admin',)):return form_error('Administrator setup is already complete.',404)
        configured=os.environ.get('ADMIN_SETUP_TOKEN','')
        supplied=request.args.get('token','')
        if supplied and configured and hmac.compare_digest(supplied,configured):
            session['setup_allowed']=digest(configured);return redirect('/setup')
        if not configured or not hmac.compare_digest(session.get('setup_allowed',''),digest(configured)):
            return form_error('Administrator setup requires your private setup link.',403)
        message=''
        if request.method=='POST':
            try:
                if request.form.get('password')!=request.form.get('confirm'):raise ValueError('The two passwords do not match.')
                hashed=password(request.form.get('password',''))
                with closing(db()) as conn:
                    try:
                        if postgres:run(conn,'SELECT pg_advisory_xact_lock(73012602)')
                        else:conn.execute('BEGIN IMMEDIATE')
                        if run(conn,"SELECT id FROM auth_users WHERE role='admin'").fetchone():raise ValueError('Administrator setup is already complete.')
                        uid=secrets.token_hex(16)
                        run(conn,'INSERT INTO auth_users(id,username,username_key,password_hash,role) VALUES (?,?,?,?,?)',(uid,'Alexei','alexei',hashed,'admin'));conn.commit()
                    except Exception:conn.rollback();raise
                start_login(query_one('SELECT * FROM auth_users WHERE id=?',(uid,)));return redirect('/users')
            except ValueError as error:message=str(error)
        return screen('Set Up Administrator',f"""<p>Administrator username: <strong>Alexei</strong></p><p role='alert'>{escape(message)}</p><form method='post'><label>Choose password (12–128 characters)<input type='password' name='password' autocomplete='new-password' minlength='12' maxlength='128' required></label><label>Confirm password<input type='password' name='confirm' autocomplete='new-password' required></label><button>Create Administrator Account</button></form>""")

    @app.post('/logout')
    def logout():
        execute('DELETE FROM auth_sessions WHERE digest=?',(digest(session.get('login','')),));session.clear()
        response=redirect('/login');response.headers['Clear-Site-Data']='"storage"';return response

    def invite(conn,uid):
        token=secrets.token_urlsafe(40)
        run(conn,'DELETE FROM auth_invites WHERE user_id=?',(uid,))
        run(conn,'INSERT INTO auth_invites(digest,user_id,expires_at) VALUES (?,?,?)',(digest(token),uid,int(time.time())+86400))
        return request.host_url.rstrip('/')+'/accept-invite?token='+token

    @app.route('/users',methods=['GET','POST'])
    def users():
        message=''
        if request.method=='POST':
            try:
                name=username(request.form.get('username',''));uid=secrets.token_hex(16)
                if query_one('SELECT id FROM auth_users WHERE username_key=?',(name.casefold(),)):raise ValueError('That username already exists.')
                with closing(db()) as conn:
                    try:
                        run(conn,"INSERT INTO auth_users(id,username,username_key,role) VALUES (?,?,?,'office')",(uid,name,name.casefold()))
                        link=invite(conn,uid);conn.commit()
                    except Exception:conn.rollback();raise
                message=f"<p>Office account created for {escape(name)}. Send this private link to that person; it expires in 24 hours.</p><input aria-label='Private account setup link' readonly value='{escape(link,quote=True)}'>"
            except ValueError as error:message=f"<p role='alert'>{escape(str(error))}</p>"
        rows=''
        for user in query('SELECT * FROM auth_users ORDER BY username_key'):
            rows+=f"<li><strong>{escape(user['username'])}</strong> — {escape(user['role'])} · {'Active' if user['active'] else 'Disabled'}"
            if user['role']!='admin':
                rows+=f"<form method='post' action='/users/{user['id']}/access'><button name='action' value='{'disable' if user['active'] else 'enable'}'>{'Disable Access' if user['active'] else 'Enable Access'}</button><button name='action' value='reset'>Create Password Setup / Reset Link</button></form>"
            rows+='</li>'
        return screen('Manage Users',message+f"<p>Office users can use all business pages. Only Alexei can manage accounts.</p><form method='post'><label>New office username<input name='username' required maxlength='64'></label><button>Create Office Account</button></form><ul>{rows}</ul><a href='/'>Open Program</a>")

    @app.post('/users/<uid>/access')
    def access(uid):
        user=query_one('SELECT * FROM auth_users WHERE id=?',(uid,))
        if not user or user['role']=='admin':return form_error('The administrator account cannot be disabled here.',403)
        action=request.form.get('action');link=None
        if action not in ('enable','disable','reset'):return form_error('Choose an account action.')
        with closing(db()) as conn:
            try:
                run(conn,'DELETE FROM auth_sessions WHERE user_id=?',(uid,))
                run(conn,'DELETE FROM auth_invites WHERE user_id=?',(uid,))
                if action=='reset':
                    if not user['active']:return form_error('Enable this account before creating its reset link.')
                    link=invite(conn,uid)
                else:run(conn,'UPDATE auth_users SET active=? WHERE id=?',(int(action=='enable'),uid))
                conn.commit()
            except Exception:conn.rollback();raise
        if link:return screen('Password Setup / Reset Link',f"<p>Private link for {escape(user['username'])}. Expires in 24 hours; their old sessions have been signed out.</p><input aria-label='Private account setup link' readonly value='{escape(link,quote=True)}'><a href='/users'>Back to Users</a>")
        return redirect('/users')

    @app.route('/accept-invite',methods=['GET','POST'],endpoint='auth_accept')
    def accept():
        if request.args.get('token'):
            session['invite']=request.args['token'];return redirect('/accept-invite')
        token=session.get('invite','')
        record=query_one('''SELECT i.*,u.username,u.active FROM auth_invites i JOIN auth_users u ON u.id=i.user_id
            WHERE i.digest=? AND i.expires_at>? AND u.active=1''',(digest(token),int(time.time())))
        if not record:return form_error('This setup link expired or was already used. Ask Alexei for a new link.',404)
        message=''
        if request.method=='POST':
            try:
                if request.form.get('password')!=request.form.get('confirm'):raise ValueError('The two passwords do not match.')
                hashed=password(request.form.get('password',''))
                with closing(db()) as conn:
                    try:
                        if not postgres:conn.execute('BEGIN IMMEDIATE')
                        current=run(conn,'SELECT * FROM auth_invites WHERE digest=? AND expires_at>?'+(' FOR UPDATE' if postgres else ''),(digest(token),int(time.time()))).fetchone()
                        active=run(conn,'SELECT active FROM auth_users WHERE id=?',(record['user_id'],)).fetchone()
                        if not current or not active['active']:raise ValueError('This setup link is no longer valid.')
                        run(conn,'UPDATE auth_users SET password_hash=? WHERE id=?',(hashed,record['user_id']))
                        run(conn,'DELETE FROM auth_sessions WHERE user_id=?',(record['user_id'],));run(conn,'DELETE FROM auth_invites WHERE user_id=?',(record['user_id'],));conn.commit()
                    except Exception:conn.rollback();raise
                session.clear();return redirect('/login')
            except ValueError as error:message=str(error)
        return screen('Choose Your Password',f"<p>Username: <strong>{escape(record['username'])}</strong></p><p role='alert'>{escape(message)}</p><form method='post'><label>New password (12–128 characters)<input type='password' name='password' autocomplete='new-password' minlength='12' maxlength='128' required></label><label>Confirm password<input type='password' name='confirm' autocomplete='new-password' required></label><button>Save Password</button></form>")

    @app.route('/account/password',methods=['GET','POST'])
    def change_password():
        message=''
        if request.method=='POST':
            try:
                user=g.auth_user
                if rate_limit('password:'+user['id']):raise ValueError('Too many attempts. Please try again in 15 minutes.')
                if not check_password_hash(user['password_hash'],request.form.get('current','')[:129]):raise ValueError('Current password is incorrect.')
                if request.form.get('password')!=request.form.get('confirm'):raise ValueError('The two new passwords do not match.')
                hashed=password(request.form.get('password',''))
                with closing(db()) as conn:
                    try:
                        run(conn,'UPDATE auth_users SET password_hash=? WHERE id=?',(hashed,user['id']))
                        run(conn,'DELETE FROM auth_sessions WHERE user_id=?',(user['id'],));run(conn,'DELETE FROM auth_invites WHERE user_id=?',(user['id'],));conn.commit()
                    except Exception:conn.rollback();raise
                start_login(user);return redirect('/')
            except ValueError as error:message=str(error)
        return screen('Change Password',f"<p role='alert'>{escape(message)}</p><form method='post'><label>Current password<input type='password' name='current' autocomplete='current-password' required></label><label>New password<input type='password' name='password' autocomplete='new-password' minlength='12' maxlength='128' required></label><label>Confirm new password<input type='password' name='confirm' autocomplete='new-password' required></label><button>Change Password</button></form>")
