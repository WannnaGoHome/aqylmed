"""Restricted host-side clinic provisioning. No public listener or arbitrary commands.
Run with systemd; mount ONLY the Unix socket directory into the owner application.
"""
import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import subprocess
import threading
import urllib.request

try:
    from .manage_clinics import create_clinic, clinic_path, compose_command
except ImportError:
    from manage_clinics import create_clinic, clinic_path, compose_command


class Manager:
    def __init__(self, root, source):
        self.root, self.source = root, source
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.busy = False
        for path in root.glob('*/operation.json'):
            data = json.loads(path.read_text())
            if data['status'] in ('queued', 'starting'):
                self.save_status(path.parent, 'error', 'Запуск прерван перезагрузкой. Нажмите «Запустить».')

    def save_status(self, path, status, message=''):
        temp = path / 'operation.tmp'
        temp.write_text(json.dumps({'status': status, 'message': message,
            'updated_at': datetime.now(timezone.utc).isoformat()}, ensure_ascii=False))
        os.chmod(temp, 0o600)
        temp.replace(path / 'operation.json')

    def list(self):
        result = []
        for file in sorted(self.root.glob('*/clinic.json')):
            data = json.loads(file.read_text())
            status_file = file.parent / 'operation.json'
            status = json.loads(status_file.read_text()) if status_file.exists() else {'status': 'configured', 'message': ''}
            if status['status'] == 'ready':
                connection = HTTPConnection('127.0.0.1', int(data['port']), timeout=0.5)
                try:
                    connection.request('GET', '/api/health')
                    response = connection.getresponse()
                    if response.status != 200 or json.loads(response.read(2048)).get('database') is not True:
                        raise ValueError('Unhealthy')
                except Exception:
                    status = status | {'status': 'unavailable', 'message': 'Приложение не отвечает. Нажмите «Повторить запуск».'}
                finally:
                    connection.close()
            # Explicit allowlist: never send compose environment or .env to the browser.
            result.append({k: data.get(k, '') for k in ('slug', 'name', 'port', 'admin_email', 'domain')} | status)
        return {'clinics': result, 'busy': self.busy}

    def create(self, body):
        if set(body) - {'slug', 'name', 'admin_email', 'password', 'port', 'domain'}:
            raise ValueError('Неизвестная настройка')
        with self.lock:
            if self.busy:
                raise ValueError('Дождитесь завершения текущего запуска')
            if len(list(self.root.glob('*/clinic.json'))) >= 20:
                raise ValueError('Достигнуто максимальное число клиник на этом сервере (20)')
            domain = str(body.get('domain', '')).strip().lower()
            if domain and not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+', domain):
                raise ValueError('Укажите домен без https:// и пути')
            reserved = [json.loads(f.read_text()) for f in self.root.glob('*/clinic.json')]
            if domain and any(c.get('domain') == domain for c in reserved):
                raise ValueError('Этот домен уже используется клиникой')
            port = body.get('port')
            if port is not None and (type(port) is not int or not 8101 <= port <= 8199):
                raise ValueError('Порт должен быть от 8101 до 8199')
            ports = [port] if port else range(8101, 8200)
            available = None
            for candidate in ports:
                if any(c['port'] == candidate for c in reserved):
                    continue
                with socket.socket() as probe:
                    try: probe.bind(('127.0.0.1', candidate))
                    except OSError: continue
                available = candidate
                break
            if available is None:
                raise ValueError('Нет свободного порта в выбранном диапазоне')
            target = create_clinic(self.root, body['slug'], body['name'], body['admin_email'],
                                   body['password'], available, self.source)
            info = json.loads((target/'clinic.json').read_text())
            info['domain'] = domain
            (target/'clinic.json').write_text(json.dumps(info, ensure_ascii=False))
            self.launch(target)
            return {'slug': target.name, 'status': 'queued'}

    def create_user(self, slug, body):
        path = clinic_path(self.root, slug)
        if not (path/'clinic.json').is_file():
            return 404, {'detail': 'Клиника не найдена'}
        if set(body) - {'email', 'full_name', 'password', 'role', 'specialty_id'}:
            return 422, {'detail': 'Неизвестное поле пользователя'}
        if body.get('role', 'doctor') not in ('doctor', 'admin'):
            return 422, {'detail': 'Недопустимая роль'}
        return self.user_operation(slug, body)

    def update(self, slug, body):
        if set(body) != {'name'} or not isinstance(body['name'], str) or not 1 <= len(body['name'].strip()) <= 200:
            raise ValueError('Укажите название клиники')
        with self.lock:
            if self.busy: raise ValueError('Дождитесь завершения запуска')
            path = clinic_path(self.root, slug) / 'clinic.json'
            info = json.loads(path.read_text())
            info['name'] = body['name'].strip()
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(info, ensure_ascii=False)); temporary.chmod(0o600)
            temporary.replace(path)
            return {'slug': slug, 'name': info['name']}

    def user_operation(self, slug, body):
        path = clinic_path(self.root, slug)
        if not (path/'clinic.json').is_file():
            return 404, {'detail': 'Клиника не найдена'}
        with self.lock:
            if self.busy:
                return 409, {'detail': 'Дождитесь завершения запуска клиники'}
            program = (self.source/'scripts/clinic_user_bridge.py').read_text()
            # Explicit project and container label: never accept an arbitrary container from the browser.
            lookup = subprocess.run(['docker', 'ps', '--filter', 'label=com.docker.compose.project=aqylmed-clinic-'+slug,
                '--filter', 'label=com.docker.compose.service=app', '--format', '{{.ID}}'],
                check=True, capture_output=True, text=True, timeout=5)
            containers = lookup.stdout.split()
            if len(containers) != 1:
                return 503, {'detail': 'Клиника не запущена. Сначала запустите её во вкладке «Клиники».'}
            response = subprocess.run(['docker', 'exec', '-i', containers[0], 'python', '-c', program],
                input=json.dumps(body), capture_output=True, text=True, timeout=10)
            if response.returncode:
                return 503, {'detail': 'Не удалось подключиться к базе выбранной клиники'}
            data = json.loads(response.stdout)
            status = data.pop('status')
            if status == 200 and body.get('operation') == 'update' and body.get('user_id') == 1 and 'email' in body.get('changes', {}):
                info = json.loads((path/'clinic.json').read_text())
                info['admin_email'] = data['user']['email']
                (path/'clinic.json').write_text(json.dumps(info, ensure_ascii=False))
            if status == 201:
                info = json.loads((path/'clinic.json').read_text())
                data['clinic'] = {'slug': slug, 'name': info['name']}
                data['login_url'] = 'https://'+info['domain']+'/#/login' if info.get('domain') else None
            return status, data

    def start(self, slug):
        with self.lock:
            if self.busy:
                raise ValueError('Дождитесь завершения текущего запуска')
            path = clinic_path(self.root, slug)
            if not (path/'clinic.json').is_file():
                raise ValueError('Клиника не найдена')
            self.launch(path)
            return {'slug': slug, 'status': 'queued'}

    def launch(self, path):
        self.save_status(path, 'queued', 'Создание БД и запуск приложения')
        self.busy = True
        threading.Thread(target=self.run, args=(path,), daemon=True).start()

    def run(self, path):
        try:
            self.save_status(path, 'starting', 'Создание таблиц и запуск приложения; это может занять несколько минут')
            compose_command(path, 'start')
            info = json.loads((path/'clinic.json').read_text())
            if info.get('domain'):
                try:
                    self.publish(path, info)
                except Exception:
                    self.save_status(path, 'domain_error', 'Приложение запущено. HTTPS не настроен: проверьте DNS домена и повторите запуск.')
                    return
            self.save_status(path, 'ready', 'Работает' if info.get('domain') else 'Работает локально. Публичный домен не задан.')
        except Exception:
            self.save_status(path, 'error', 'Не удалось завершить запуск. Конфигурация сохранена; повторите запуск или проверьте журнал службы на сервере.')
        finally:
            with self.lock:
                self.busy = False

    def publish(self, path, info):
        """Only a new owned vhost; never edit the existing main site or another vhost."""
        domain = info['domain']
        public_ip = os.environ.get('CLINIC_PUBLIC_IP', '')
        if not public_ip or set(socket.gethostbyname_ex(domain)[2]) != {public_ip}:
            raise ValueError('DNS is not pointing to this server')
        filename = 'aqylmed-clinic-' + path.name
        sites = Path('/etc/nginx/sites-enabled')
        for existing in sites.iterdir():
            if existing.name != filename and re.search(r'(?<![\w.-])'+re.escape(domain)+r'(?![\w.-])', existing.read_text()):
                raise ValueError('Domain already configured')
        config = sites / filename
        marker = '# Managed AqylMed clinic: ' + path.name
        if config.exists() and not config.read_text().startswith(marker):
            raise ValueError('Vhost not owned')
        webroot = Path('/var/www/aqylmed-clinics'); webroot.mkdir(parents=True, exist_ok=True)
        webroot.chmod(0o755)
        for directory in (webroot/'.well-known', webroot/'.well-known/acme-challenge'):
            directory.mkdir(exist_ok=True); directory.chmod(0o755)
        basic = f'''{marker}
server {{
    listen 80;
    server_name {domain};
    location /.well-known/acme-challenge/ {{ root {webroot}; }}
    location / {{ return 301 https://$host$request_uri; }}
}}
'''
        cert = Path('/etc/letsencrypt/live') / domain
        old = config.read_text() if config.exists() else None
        def install(content):
            config.write_text(content)
            try:
                subprocess.run(['nginx','-t'], check=True, capture_output=True, timeout=30)
                subprocess.run(['systemctl','reload','nginx'], check=True, timeout=30)
            except Exception:
                if old is None: config.unlink(missing_ok=True)
                else: config.write_text(old)
                raise
        if not (cert/'fullchain.pem').exists():
            install(basic)
            subprocess.run(['certbot','certonly','--webroot','-w',str(webroot),'-d',domain,
                            '--non-interactive','--agree-tos',
                            *(['--email', info['admin_email']] if '@' in info['admin_email']
                              else ['--register-unsafely-without-email'])],
                           check=True, timeout=180, capture_output=True)
        install(basic + f'''
server {{
    listen 443 ssl;
    server_name {domain};
    ssl_certificate {cert}/fullchain.pem;
    ssl_certificate_key {cert}/privkey.pem;
    client_max_body_size 105m;
    location / {{
        proxy_pass http://127.0.0.1:{info['port']};
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_read_timeout 1200s;
    }}
}}
''')
        # Certbot renewal also needs to reload nginx when certificates change.
        hook = Path('/etc/letsencrypt/renewal-hooks/deploy/aqylmed-clinics-nginx')
        if not hook.exists():
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text('#!/bin/sh\nnginx -t && systemctl reload nginx\n'); hook.chmod(0o755)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def respond(self, status, data):
        data=json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path == '/clinics':
            with self.server.manager.lock:
                data = self.server.manager.list()
            self.respond(200, data)
        elif re.fullmatch(r'/clinics/[a-z][a-z0-9-]{1,39}/users', self.path):
            try:
                status, result = self.server.manager.user_operation(self.path.split('/')[2], {'operation': 'list'})
                self.respond(status, result)
            except Exception: self.respond(503, {'detail': 'Клиника недоступна'})
        else: self.respond(404, {'detail': 'Не найдено'})
    def do_PATCH(self):
        self.do_POST()
    def do_POST(self):
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0 < size <= 8192: raise ValueError('Недопустимый размер запроса')
            self.connection.settimeout(10)
            body=json.loads(self.rfile.read(size))
            if not isinstance(body, dict): raise ValueError('Ожидается объект настроек')
            if self.command == 'PATCH':
                if re.fullmatch(r'/clinics/[a-z][a-z0-9-]{1,39}', self.path):
                    self.respond(200, self.server.manager.update(self.path.split('/')[2], body)); return
                if re.fullmatch(r'/clinics/[a-z][a-z0-9-]{1,39}/users/[1-9][0-9]*', self.path):
                    if set(body) - {'email', 'full_name', 'role', 'password', 'is_active', 'specialty_id'}:
                        raise ValueError('Неизвестное поле')
                    status, result = self.server.manager.user_operation(self.path.split('/')[2],
                        {'operation': 'update', 'user_id': int(self.path.split('/')[4]), 'changes': body})
                    self.respond(status, result); return
                self.respond(404, {'detail': 'Не найдено'}); return
            if re.fullmatch(r'/clinics/[a-z][a-z0-9-]{1,39}/users', self.path):
                status, result = self.server.manager.create_user(self.path.split('/')[2], body)
                self.respond(status, result); return
            if self.path == '/clinics': result=self.server.manager.create(body)
            elif re.fullmatch(r'/clinics/[a-z][a-z0-9-]{1,39}/start', self.path): result=self.server.manager.start(self.path.split('/')[2])
            else:
                self.respond(404, {'detail': 'Не найдено'}); return
            self.respond(202,result)
        except (ValueError, KeyError, TypeError):
            self.respond(422, {'detail': 'Проверьте настройки: код и домен должны быть уникальны, порт свободен, пароль — от 10 символов с буквами и цифрами. Дождитесь завершения текущего запуска.'})
        except Exception:
            self.respond(503, {'detail': 'Не удалось выполнить операцию. Проверьте службу управления.'})


class UnixServer(socketserver.ThreadingMixIn, HTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = 'localhost', 0


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--source',type=Path,default=Path('/opt/aqylmed'))
    parser.add_argument('--socket',type=Path,default=Path('/run/aqylmed-clinic-manager/control.sock'))
    args=parser.parse_args()
    args.socket.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
    args.socket.unlink(missing_ok=True)
    server=UnixServer(str(args.socket),Handler)
    os.chown(args.socket,10001,10001); os.chmod(args.socket,0o600)
    server.manager=Manager(args.source/'clinics',args.source)
    server.serve_forever()


if __name__ == '__main__': main()
