"""Provision isolated clinic stacks. Standard library only; never reads the main .env."""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
SLUG = re.compile(r"[a-z][a-z0-9-]{1,39}\Z")


def clinic_path(root, slug):
    if not SLUG.fullmatch(slug):
        raise ValueError("Код клиники: 2–40 латинских букв, цифр и дефисов; первый символ — буква")
    return root / slug


def compose_config(slug, port, source):
    # Distinct project names isolate databases, networks and audio volumes.
    return {
        "name": "aqylmed-clinic-" + slug,
        "services": {
            "db": {
                "image": "postgres:16", "restart": "unless-stopped",
                "environment": {"POSTGRES_USER": "aqylmed", "POSTGRES_DB": "clinic",
                                "POSTGRES_PASSWORD": "${POSTGRES_PASSWORD:?required}"},
                "volumes": ["pgdata:/var/lib/postgresql/data"],
                "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U aqylmed -d clinic"],
                                "interval": "5s", "timeout": "5s", "retries": 20},
            },
            "app": {
                "build": {"context": str(source)}, "restart": "unless-stopped",
                "env_file": ".env",
                "environment": {
                    "DATABASE_URL": "postgresql://aqylmed:${POSTGRES_PASSWORD:?required}@db:5432/clinic",
                    "ENVIRONMENT": "production", "UPLOAD_DIR": "/srv/storage/audio",
                },
                "depends_on": {"db": {"condition": "service_healthy"}},
                "ports": [f"127.0.0.1:{port}:8000"],
                "volumes": ["audio:/srv/storage", "hfcache:/home/aqyl/.cache/huggingface"],
                "healthcheck": {
                    "test": ["CMD", "python", "-c", "import json,urllib.request; "
                             "d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=4)); "
                             "assert d.get('status')=='ok' and d.get('database') is True"],
                    "interval": "10s", "timeout": "5s", "start_period": "60s", "retries": 12,
                },
            },
        },
        "volumes": {"pgdata": {}, "audio": {}, "hfcache": {}},
    }


def private_write(path, content):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        handle.write(content)


def create_clinic(root, slug, name, email, password, port, source=PROJECT):
    target = clinic_path(root, slug)
    if not 1024 <= port <= 65535:
        raise ValueError("Порт должен быть от 1024 до 65535")
    if not name.strip() or len(name) > 200:
        raise ValueError("Укажите название клиники (до 200 символов)")
    email = email.strip().lower()
    username_ok = re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,63}", email)
    email_ok = re.fullmatch(r"[a-z0-9.!#%&*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", email)
    if len(email) > 254 or not (username_ok or email_ok):
        raise ValueError("Укажите email или логин администратора (3–64 латинских буквы, цифры, точки, дефисы, подчёркивания)")
    # dotenv single quotes safely preserve $, # and double quotes in passwords.
    if len(password) < 10 or not re.search(r"[a-zA-Zа-яА-Я]", password) or not re.search(r"\d", password):
        raise ValueError("Пароль: не менее 10 символов, буквы и цифры")
    if any(c in password for c in "'\\\r\n\x00"):
        raise ValueError("Пароль не должен содержать апостроф, обратный слеш и управляющие символы")
    source = source.resolve()
    if not (source / "Dockerfile").is_file():
        raise ValueError("Не найден Dockerfile приложения")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialize provisioning to prevent two clinics reserving the same port.
    import fcntl
    with open(root / ".provision.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists():
            raise ValueError("Клиника уже существует; её конфигурация не изменена")
        for manifest in root.glob("*/clinic.json"):
            if json.loads(manifest.read_text())["port"] == port:
                raise ValueError("Этот порт уже зарезервирован другой клиникой")
        target.mkdir(mode=0o700)
        try:
            env = {
                "POSTGRES_PASSWORD": secrets.token_hex(32), "SECRET_KEY": secrets.token_hex(48),
                "BOOTSTRAP_ADMIN_EMAIL": email, "BOOTSTRAP_ADMIN_PASSWORD": password,
                "LLM_PROVIDER": "disabled", "OYLAN_API_KEY": "", "GEMINI_API_KEY": "",
                "GROQ_API_KEY": "", "OPENAI_API_KEY": "", "HF_TOKEN": "",
                "DIARIZATION_ENABLED": "false", "STT_PROVIDER": "groq",
                "EMAIL_VERIFICATION_REQUIRED": "false", "EMAIL_NOTIFICATIONS_ENABLED": "false",
                "TWO_FACTOR_ENABLED": "false",
            }
            private_write(target / ".env", "".join(f"{k}='{v}'\n" for k, v in env.items()))
            private_write(target / "compose.json", json.dumps(compose_config(slug, port, source), indent=2) + "\n")
            private_write(target / "clinic.json", json.dumps({"slug": slug, "name": name,
                          "port": port, "admin_email": email}, ensure_ascii=False, indent=2) + "\n")
        except Exception:
            shutil.rmtree(target)
            raise
    return target


def compose_command(target, action):
    # Ignore caller environment, especially DATABASE_URL, COMPOSE_PROJECT_NAME and
    # POSTGRES_PASSWORD; only the clinic's own file may supply credentials.
    env = {k: v for k, v in os.environ.items()
           if k in {"PATH", "HOME", "USER", "LANG", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
                    "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR"}}
    command = ["docker", "compose", "--project-name", "aqylmed-clinic-" + target.name,
               "--env-file", str(target / ".env"), "-f", str(target / "compose.json")]
    command += ["up", "-d", "--build", "--wait", "--wait-timeout", "240"] if action == "start" else ["ps"]
    subprocess.run(command, cwd=target, env=env, check=True, timeout=900)


def main():
    parser = argparse.ArgumentParser(description="Отдельная PostgreSQL и AqylMed для каждой клиники")
    parser.add_argument("--root", type=Path, default=PROJECT / "clinics")
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("create")
    create.add_argument("slug")
    create.add_argument("--name", required=True)
    create.add_argument("--admin-email", required=True)
    create.add_argument("--port", type=int, required=True)
    create.add_argument("--start", action="store_true", help="Сразу собрать и запустить Docker")
    commands.add_parser("list")
    for action in ("start", "status"):
        commands.add_parser(action).add_argument("slug")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.action == "list":
            for file in sorted(root.glob("*/clinic.json")):
                data = json.loads(file.read_text())
                print(f"{data['slug']} | {data['name']} | 127.0.0.1:{data['port']}")
            return
        target = clinic_path(root, args.slug)
        if args.action == "create":
            password = getpass.getpass("Пароль нового администратора (ввод скрыт): ")
            if password != getpass.getpass("Повторите пароль: "):
                raise ValueError("Пароли не совпадают")
            target = create_clinic(root, args.slug, args.name, args.admin_email, password, args.port)
            print(f"Конфигурация создана: {target}. ИИ отключён; ключи других клиник не копируются.")
            if not args.start:
                print("База ещё не создана: выполните команду start для этой клиники.")
                return
        elif not (target / "clinic.json").is_file():
            raise ValueError("Клиника не найдена")
        compose_command(target, "start" if args.action == "create" else args.action)
        if args.action in {"create", "start"}:
            port = json.loads((target / "clinic.json").read_text())["port"]
            print(f"Клиника запущена: http://127.0.0.1:{port}/#/login. Для внешнего доступа настройте HTTPS-прокси.")
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        # No database URLs, passwords or inherited command environment in errors.
        print(str(exc) if isinstance(exc, ValueError) else
              "Операция не завершена. Проверьте Docker, доступность порта и status клиники; конфигурация сохранена.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
