import json
import os
import subprocess

import pytest
from dotenv import dotenv_values

from scripts.manage_clinics import create_clinic, clinic_path, compose_command
from app.core.config import settings
from app.core.errors import ConfigurationError
from app.services.factory import get_ai_service


def create(root, slug='clinic-one', port=8101):
    return create_clinic(root, slug, 'Клиника №1', 'admin@clinic.kz', 'Test#pass$123"', port)


def test_isolated_credentials_network_volumes_and_no_inherited_keys(tmp_path, monkeypatch):
    monkeypatch.setenv('OYLAN_API_KEY', 'must-not-copy')
    a = create(tmp_path)
    b = create(tmp_path, 'clinic-two', 8102)
    env_a, env_b = dotenv_values(a / '.env'), dotenv_values(b / '.env')
    assert env_a['POSTGRES_PASSWORD'] != env_b['POSTGRES_PASSWORD']
    assert env_a['SECRET_KEY'] != env_b['SECRET_KEY']
    assert env_a['BOOTSTRAP_ADMIN_PASSWORD'] == 'Test#pass$123"'
    assert env_a['LLM_PROVIDER'] == 'disabled'
    assert env_a['OYLAN_API_KEY'] == ''
    assert (a / '.env').stat().st_mode & 0o777 == 0o600
    assert a.stat().st_mode & 0o777 == 0o700
    config = json.loads((a / 'compose.json').read_text())
    assert config['name'] != json.loads((b / 'compose.json').read_text())['name']
    assert 'ports' not in config['services']['db']
    assert config['services']['app']['ports'] == ['127.0.0.1:8101:8000']
    assert 'DATABASE_URL' in config['services']['app']['environment']
    assert config['services']['app']['env_file'] == '.env'
    assert 'POSTGRES_PASSWORD' not in json.loads((a / 'clinic.json').read_text())


def test_existing_clinic_and_duplicate_port_cannot_be_overwritten(tmp_path):
    a = create(tmp_path)
    original = (a / '.env').read_bytes()
    with pytest.raises(ValueError, match='уже существует'):
        create(tmp_path)
    with pytest.raises(ValueError, match='зарезервирован'):
        create(tmp_path, 'clinic-two')
    assert (a / '.env').read_bytes() == original
    assert not (tmp_path / 'clinic-two').exists()


@pytest.mark.parametrize('slug', ['../outside', 'UPPER', '-bad', 'a/b', 'a', 'a;touch'])
def test_invalid_slug(tmp_path, slug):
    with pytest.raises(ValueError):
        clinic_path(tmp_path, slug)


def test_invalid_env_input_and_ports(tmp_path):
    for password in ('short', "bad'password123", 'bad\npassword123', 'bad\\password123'):
        with pytest.raises(ValueError):
            create_clinic(tmp_path, 'clinic-one', 'Клиника', 'a@b.kz', password, 8101)
    for port in (-1, 80, 65536):
        with pytest.raises(ValueError):
            create(tmp_path, port=port)
    assert not (tmp_path / 'clinic-one').exists()


def test_compose_does_not_take_main_database_password(tmp_path, monkeypatch):
    target = create(tmp_path)
    monkeypatch.setenv('POSTGRES_PASSWORD', 'main-secret')
    monkeypatch.setenv('COMPOSE_PROJECT_NAME', 'aqylmed')
    monkeypatch.setenv('DATABASE_URL', 'main-db')
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: calls.append((a, kw)))
    compose_command(target, 'start')
    args, kwargs = calls[0]
    assert '--wait' in args[0]
    assert args[0][args[0].index('--project-name') + 1] == 'aqylmed-clinic-clinic-one'
    assert not {'POSTGRES_PASSWORD', 'DATABASE_URL', 'COMPOSE_PROJECT_NAME'} & kwargs['env'].keys()
    assert kwargs['check']


def test_disabled_ai_never_constructs_client_even_with_key(monkeypatch):
    monkeypatch.setattr(settings, 'llm_provider', 'disabled')
    monkeypatch.setattr(settings, 'oylan_api_key', 'never-use')
    monkeypatch.setattr(settings, 'gemini_api_key', 'never-use')
    get_ai_service.cache_clear()
    try:
        with pytest.raises(ConfigurationError, match='ИИ отключён'):
            get_ai_service()
        assert not settings.llm_key_configured
        assert settings.llm_model == 'ИИ отключён'
    finally:
        get_ai_service.cache_clear()


def test_clinic_with_username(tmp_path):
    target = create_clinic(tmp_path, 'adam-clinic', 'Adam Clinic', 'Adam_Admin', 'Testpass1234', 8101)
    assert dotenv_values(target / '.env')['BOOTSTRAP_ADMIN_EMAIL'] == 'adam_admin'
