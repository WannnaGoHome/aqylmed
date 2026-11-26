import json
from unittest.mock import Mock

import pytest

from app.api import clinics
from app.core.config import settings
from scripts.clinic_manager import Manager
from tests.conftest import make_user, auth_headers


@pytest.fixture
def owner(client, admin, monkeypatch):
    user = client.get('/api/auth/me', headers=admin).json()
    monkeypatch.setattr(settings, 'clinic_owner_ids', [user['id']])
    monkeypatch.setattr(settings, 'clinic_manager_socket', '/tmp/test-manager.sock')
    return admin


def test_denied_without_owner_permission(client, doctor, admin, monkeypatch):
    request = Mock()
    monkeypatch.setattr(clinics, 'manager_request', request)
    assert client.get('/api/admin/clinics').status_code == 401
    assert client.get('/api/admin/clinics', headers=doctor).status_code == 403
    assert client.get('/api/admin/clinics', headers=admin).status_code == 403
    assert not client.get('/api/admin/clinics/capabilities', headers=admin).json()['enabled']
    request.assert_not_called()


def test_owner_create_is_audited_without_password(client, owner, monkeypatch):
    request = Mock(return_value={'status': 'queued', 'slug': 'clinic-one'})
    monkeypatch.setattr(clinics, 'manager_request', request)
    assert client.get('/api/admin/clinics/capabilities', headers=owner).json()['enabled']
    body = {'slug': 'clinic-one', 'name': 'Клиника', 'admin_email': 'a@example.kz', 'password': 'Test-clinic123'}
    response = client.post('/api/admin/clinics', json=body, headers=owner)
    assert response.status_code == 202
    assert 'password' not in response.text
    assert request.call_args.args[2]['password'] == body['password']
    audit = client.get('/api/admin/audit', headers=owner).text
    assert 'clinic.create' in audit and body['password'] not in audit
    request.reset_mock()
    assert client.post('/api/admin/clinics', json=body | {'slug': '../escape'}, headers=owner).status_code == 422
    assert client.post('/api/admin/clinics', json=body | {'port': 5432}, headers=owner).status_code == 422
    assert client.post('/api/admin/clinics', json=body | {'database_url': 'injection'}, headers=owner).status_code == 422
    request.assert_not_called()


def test_other_admin_cannot_take_over_owner(client, owner):
    user = client.get('/api/auth/me', headers=owner).json()
    make_user('other@example.kz', role='admin')
    other = auth_headers(client, 'other@example.kz')
    assert client.get('/api/admin/clinics', headers=other).status_code == 403
    response = client.patch(f"/api/admin/users/{user['id']}", json={'password': 'Newpass12345'}, headers=other)
    assert response.status_code == 403


def test_manager_unavailable_returns_safe_message(client, owner):
    response = client.get('/api/admin/clinics', headers=owner)
    assert response.status_code == 503 and 'sock' not in response.text


def manager(tmp_path, monkeypatch):
    m = Manager(tmp_path, __import__('pathlib').Path.cwd())
    monkeypatch.setattr(m, 'launch', lambda path: m.save_status(path, 'queued'))
    return m


def test_manager_auto_port_secrets_and_duplicates(tmp_path, monkeypatch):
    m = manager(tmp_path, monkeypatch)
    body = {'slug': 'clinic-one', 'name': 'Клиника', 'admin_email': 'a@example.kz', 'password': 'Test-clinic123'}
    m.create(body)
    m.create(body | {'slug': 'clinic-two'})
    clinics_list = m.list()['clinics']
    assert len(clinics_list) == 2
    assert clinics_list[0]['port'] != clinics_list[1]['port']
    assert body['password'] not in json.dumps(clinics_list)
    assert 'DATABASE_URL' not in json.dumps(clinics_list)
    with pytest.raises(ValueError):
        m.create(body)
    for change in ({'slug': '../bad'}, {'domain': 'host; rm -rf /'}, {'port': 5432}, {'command': 'anything'}):
        with pytest.raises(ValueError): m.create(body | change)


def test_manager_busy_failure_and_restart_are_recoverable(tmp_path, monkeypatch):
    m = manager(tmp_path, monkeypatch)
    m.create({'slug': 'clinic-one', 'name': 'Клиника', 'admin_email': 'a@example.kz', 'password': 'Test-clinic123'})
    m.busy = True
    with pytest.raises(ValueError): m.start('clinic-one')
    import scripts.clinic_manager as module
    monkeypatch.setattr(module, 'compose_command', Mock(side_effect=RuntimeError('secret internal command')))
    m.run(tmp_path / 'clinic-one')
    assert not m.busy
    item = m.list()['clinics'][0]
    assert item['status'] == 'error' and 'secret' not in item['message']
    m.save_status(tmp_path / 'clinic-one', 'starting')
    restored = Manager(tmp_path, __import__('pathlib').Path.cwd())
    assert restored.list()['clinics'][0]['status'] == 'error'


def test_publish_requires_dns_before_writing_nginx(tmp_path, monkeypatch):
    import scripts.clinic_manager as module
    m = manager(tmp_path, monkeypatch)
    monkeypatch.setenv('CLINIC_PUBLIC_IP', '185.174.255.58')
    monkeypatch.setattr(module.socket, 'gethostbyname_ex', lambda name: ('host', [], ['127.0.0.1']))
    run = Mock()
    monkeypatch.setattr(module.subprocess, 'run', run)
    with pytest.raises(ValueError):
        m.publish(tmp_path / 'clinic-one', {'domain': 'clinic.example.kz'})
    run.assert_not_called()


def test_list_detects_stopped_clinic_without_exposing_connection_error(tmp_path, monkeypatch):
    import scripts.clinic_manager as module
    m = manager(tmp_path, monkeypatch)
    m.create({'slug': 'clinic-one', 'name': 'Клиника', 'admin_email': 'a@example.kz', 'password': 'Test-clinic123'})
    m.save_status(tmp_path / 'clinic-one', 'ready')
    connection = Mock()
    connection.request.side_effect = OSError('private host error')
    monkeypatch.setattr(module, 'HTTPConnection', Mock(return_value=connection))
    result = m.list()['clinics'][0]
    assert result['status'] == 'unavailable'
    assert 'private host' not in result['message']
    connection.close.assert_called_once()
