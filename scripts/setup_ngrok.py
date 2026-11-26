"""Attach this local application to the user's ngrok account without echoing secrets."""
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]

def main():
    token = getpass.getpass('Вставь Authtoken из аккаунта ngrok (ввод скрыт): ').strip()
    if not token or any(c.isspace() for c in token):
        raise SystemExit('Нужен только Authtoken, без команды и пробелов.')
    directory = ROOT / 'storage/tunnel'
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / 'ngrok.yml'
    fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write('version: "2"\nauthtoken: ' + json.dumps(token) + '\nweb_addr: 127.0.0.1:4040\n')
    del token
    checked = subprocess.run([str(ROOT/'storage/bin/ngrok'), 'config', 'check', '--config', str(config)], capture_output=True)
    if checked.returncode:
        raise SystemExit('ngrok отклонил конфигурацию. Ключ сохранён локально; проверь его в аккаунте.')
    units = Path.home()/'.config/systemd/user'
    units.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT/'ops/aqylmed-ngrok.service', units/'aqylmed-ngrok.service')
    subprocess.run(['systemctl','--user','daemon-reload'], check=True)
    subprocess.run(['systemctl','--user','enable','aqylmed-ngrok'], check=True)
    subprocess.run(['systemctl','--user','restart','aqylmed-ngrok'], check=True)
    for _ in range(30):
        try:
            with urllib.request.urlopen('http://127.0.0.1:4040/api/tunnels', timeout=2) as response:
                tunnels = json.load(response)['tunnels']
            for tunnel in tunnels:
                url = tunnel.get('public_url','')
                if url.startswith('https://'):
                    print('Ссылка:',url+'/#/login')
                    print('Автозапуск включён. Компьютер должен оставаться включённым и онлайн.')
                    return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(1)
    raise SystemExit('Адрес пока не получен. Сообщи об этом в чате; старый Cloudflare-туннель оставлен работающим.')

if __name__ == '__main__':
    main()
