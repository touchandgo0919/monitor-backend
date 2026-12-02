#!/usr/bin/env python3
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from http.cookies import SimpleCookie
from socketserver import ThreadingMixIn
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parent
SIBLING_STATIC = ROOT.parent / 'monitor-frontend' / 'static'
STATIC_DIR = Path(os.environ.get('VPS_MONITOR_STATIC_DIR', SIBLING_STATIC if SIBLING_STATIC.is_dir() else ROOT / 'static'))
CONFIG = json.loads(Path(os.environ.get('VPS_MONITOR_CONFIG', '/etc/vps-monitor/config.json')).read_text())
DB = os.environ.get('VPS_MONITOR_DB', '/var/lib/vps-monitor/metrics.db')
NODES = {n['id']: n for n in CONFIG['nodes']}
SESSIONS = {}
ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'), '/app.css': ('app.css', 'text/css; charset=utf-8'), '/app.js': ('app.js', 'application/javascript; charset=utf-8'), '/world.svg': ('world.svg', 'image/svg+xml')}

class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

def db():
    con = sqlite3.connect(DB, timeout=5)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('CREATE TABLE IF NOT EXISTS metrics (node TEXT PRIMARY KEY, received REAL NOT NULL, data TEXT NOT NULL)')
    con.execute('CREATE TABLE IF NOT EXISTS tasks (node TEXT PRIMARY KEY, received REAL NOT NULL, collected REAL NOT NULL, data TEXT NOT NULL)')
    return con

def session_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()

def home_admin(token):
    request = Request('http://127.0.0.1:8084/api/auth/session', headers={'Authorization': 'Bearer ' + token})
    try:
        with urlopen(request, timeout=5) as response:
            return 'ok' if json.load(response).get('role') in ('admin', 'platform') else 'denied'
    except HTTPError as error:
        return 'denied' if error.code in (400, 401, 403, 404) else 'unavailable'
    except (URLError, ValueError, TimeoutError):
        return 'unavailable'

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print('%s %s' % (self.address_string(), fmt % args), flush=True)

    def reply(self, status, body, content_type='application/json; charset=utf-8', extra=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def signed_in(self):
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get('Cookie', ''))
            value = cookie['vps_session'].value
            if not value or len(value) > 100:
                return False
            key = session_hash(value)
            session = SESSIONS.get(key)
            if not session or session['expires'] <= time.time():
                SESSIONS.pop(key, None)
                return False
            if time.time() - session['checked'] >= 30:
                result = home_admin(session['home_token'])
                if result == 'denied' or (result == 'unavailable' and time.time() - session['last_ok'] >= 900):
                    SESSIONS.pop(key, None)
                    return False
                if result == 'ok':
                    session['last_ok'] = time.time()
                session['checked'] = time.time()
            return True
        except (KeyError, ValueError):
            return False

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/healthz':
            return self.reply(200, b'{"ok":true}')
        if path == '/api/me':
            authorized = self.signed_in()
            return self.reply(200 if authorized else 401, b'{"admin":true}' if authorized else b'{"error":"unauthorized"}')
        if path == '/api/nodes':
            if not self.signed_in():
                return self.reply(401, b'{"error":"unauthorized"}')
            con = db()
            try:
                rows = {r[0]: (r[1], json.loads(r[2])) for r in con.execute('SELECT node,received,data FROM metrics')}
            finally:
                con.close()
            now = time.time()
            out = []
            for node in CONFIG['nodes']:
                item = {k: v for k, v in node.items() if k != 'token'}
                if node['id'] in rows:
                    received, values = rows[node['id']]
                    item.update(values)
                    item['lastSeen'] = received
                    item['online'] = now - received < 45
                else:
                    item['online'] = False
                    item['lastSeen'] = None
                out.append(item)
            return self.reply(200, json.dumps({'nodes': out, 'time': now}, ensure_ascii=False).encode())
        if path == '/api/tasks':
            if not self.signed_in():
                return self.reply(401, b'{"error":"unauthorized"}')
            node_id = parse_qs(urlparse(self.path).query).get('node', [''])[0]
            if node_id not in NODES:
                return self.reply(404, b'{"error":"unknown node"}')
            con = db()
            try:
                row = con.execute('SELECT received,collected,data FROM tasks WHERE node=?', (node_id,)).fetchone()
            finally:
                con.close()
            if not row:
                return self.reply(200, b'{"tasks":[],"collectedAt":null,"receivedAt":null}')
            return self.reply(200, json.dumps({'tasks': json.loads(row[2]), 'collectedAt': row[1], 'receivedAt': row[0]}, ensure_ascii=False).encode())
        if path in ASSETS:
            filename, content_type = ASSETS[path]
            return self.reply(200, (STATIC_DIR / filename).read_bytes(), content_type)
        self.reply(404, b'{"error":"not found"}')

    def do_POST(self):
        path = urlparse(self.path).path
        if path == '/api/login':
            return self.login()
        if path == '/api/logout':
            return self.logout()
        if path != '/api/ingest':
            return self.reply(404, b'{"error":"not found"}')
        node_id = self.headers.get('X-Node-Id', '')
        node = NODES.get(node_id)
        token = self.headers.get('Authorization', '').removeprefix('Bearer ') if hasattr(str, 'removeprefix') else self.headers.get('Authorization', '')[7:]
        if not node or not hmac.compare_digest(token, node['token']):
            return self.reply(403, b'{"error":"forbidden"}')
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 2 or length > 65536:
                raise ValueError('size')
            raw = json.loads(self.rfile.read(length))
            keys = ('cpu', 'memory', 'memoryTotal', 'disk', 'diskTotal', 'upload', 'download', 'uptime', 'os', 'arch', 'cores')
            data = {k: raw[k] for k in keys}
            for k in ('cpu', 'memory', 'disk'):
                if not isinstance(data[k], (int, float)) or not 0 <= data[k] <= 100:
                    raise ValueError(k)
            for k in ('memoryTotal', 'diskTotal', 'upload', 'download', 'uptime', 'cores'):
                if not isinstance(data[k], (int, float)) or not 0 <= data[k] < 1e15:
                    raise ValueError(k)
            for k in ('os', 'arch'):
                if not isinstance(data[k], str) or len(data[k]) > 80:
                    raise ValueError(k)
            snapshot = raw.get('taskSnapshot')
            if snapshot is not None:
                if not isinstance(snapshot, dict) or not isinstance(snapshot.get('tasks'), list) or len(snapshot['tasks']) > 100:
                    raise ValueError('task snapshot')
                collected = snapshot.get('collectedAt')
                if not isinstance(collected, (int, float)) or not 0 < collected <= time.time() + 300:
                    raise ValueError('task snapshot time')
                allowed = ('id', 'name', 'kind', 'category', 'schedule', 'status', 'lastRun', 'nextRun', 'duration', 'exitCode', 'source', 'owner', 'detail')
                for task in snapshot['tasks']:
                    if not isinstance(task, dict) or set(task) not in (set(allowed), set(allowed) - {'detail'}):
                        raise ValueError('task fields')
                    for key in ('id', 'name', 'kind', 'category', 'schedule', 'status', 'source', 'owner'):
                        if not isinstance(task[key], str) or len(task[key]) > 160:
                            raise ValueError('task text')
                    if 'detail' in task and (not isinstance(task['detail'], str) or len(task['detail']) > 200):
                        raise ValueError('task detail')
                    if task['kind'] not in ('systemd', 'cron') or task['category'] not in ('system', 'custom') or task['status'] not in ('success', 'failed', 'running', 'never', 'inactive', 'triggered'):
                        raise ValueError('task enum')
                    for key in ('lastRun', 'nextRun', 'duration', 'exitCode'):
                        if task[key] is not None and (not isinstance(task[key], (int, float)) or not 0 <= task[key] < 1e15):
                            raise ValueError('task number')
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return self.reply(400, b'{"error":"invalid metrics"}')
        con = db()
        try:
            con.execute('INSERT OR REPLACE INTO metrics (node,received,data) VALUES (?,?,?)', (node_id, time.time(), json.dumps(data)))
            if snapshot is not None:
                con.execute('INSERT OR REPLACE INTO tasks (node,received,collected,data) VALUES (?,?,?,?)',
                            (node_id, time.time(), collected, json.dumps(snapshot['tasks'], ensure_ascii=False)))
            con.commit()
        finally:
            con.close()
        self.reply(200, b'{"ok":true}')

    def login(self):
        origin = self.headers.get('Origin', '')
        form = self.headers.get('Content-Type', '').startswith('application/x-www-form-urlencoded')
        if (form and origin not in ('', 'null', 'https://home.zhaoyouning.com')) or (not form and origin != 'https://vps.zhaoyouning.com'):
            self.log_message('rejected login origin=%r form=%s', origin, form)
            return self.reply(403, b'{"error":"invalid origin"}')
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= 2048:
                raise ValueError('size')
            body = self.rfile.read(length)
            token = parse_qs(body.decode()).get('token', [''])[0] if form else json.loads(body).get('token', '')
            if not isinstance(token, str) or not 1 <= len(token) <= 512 or not token.isascii():
                raise ValueError('token')
        except (ValueError, TypeError, AttributeError, UnicodeDecodeError, json.JSONDecodeError):
            return self.reply(400, b'{"error":"invalid token"}')
        result = home_admin(token)
        if result != 'ok':
            if form:
                return self.reply(303, b'', extra={'Location': '/?auth=' + result})
            return self.reply(403 if result == 'denied' else 503, b'{"error":"home admin ' + result.encode() + b'"}')
        value = secrets.token_urlsafe(32)
        expiry = time.time() + 30 * 86400
        SESSIONS[session_hash(value)] = {'home_token': token, 'expires': expiry, 'checked': time.time(), 'last_ok': time.time()}
        if len(SESSIONS) > 1000:
            for key, session in list(SESSIONS.items()):
                if session['expires'] <= time.time():
                    SESSIONS.pop(key, None)
        cookie = 'vps_session=' + value + '; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Strict'
        if form:
            return self.reply(303, b'', extra={'Location': '/', 'Set-Cookie': cookie})
        self.reply(200, b'{"admin":true}', extra={'Set-Cookie': cookie})

    def logout(self):
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get('Cookie', ''))
            value = cookie['vps_session'].value
            SESSIONS.pop(session_hash(value), None)
        except (KeyError, ValueError):
            pass
        self.reply(200, b'{"ok":true}', extra={'Set-Cookie': 'vps_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict'})

if __name__ == '__main__':
    server = ThreadingHTTPServer(('127.0.0.1', 18080), Handler)
    print('vps-monitor listening on 127.0.0.1:18080', flush=True)
    server.serve_forever()
