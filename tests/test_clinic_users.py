from unittest.mock import Mock
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import clinics
from app.core.config import settings
from app.core.database import Base
from app.models.user import User
from scripts.clinic_user_bridge import run
from scripts.clinic_manager import Manager


def test_remote_users_require_owner_and_do_not_accept_database_url(client, admin, doctor, monkeypatch):
    request = Mock(return_value={'user': {'id': 42, 'email': 'doc@example.kz'}, 'clinic': {'slug': 'one'}, 'login_url': None})
    monkeypatch.setattr(clinics, 'manager_request', request)
    body={'email':'doc@example.kz','full_name':'Тестовый врач','password':'Safe-password123','role':'doctor'}
    path='/api/admin/clinics/clinic-one/users'
    assert client.post(path,json=body,headers=doctor).status_code==403
    assert client.post(path,json=body,headers=admin).status_code==403
    request.assert_not_called()
    uid=client.get('/api/auth/me',headers=admin).json()['id']
    monkeypatch.setattr(settings,'clinic_owner_ids',[uid])
    monkeypatch.setattr(settings,'clinic_manager_socket','/tmp/test.sock')
    assert client.post(path,json=body|{'database_url':'other-db'},headers=admin).status_code==422
    assert client.post(path,json=body|{'role':'owner'},headers=admin).status_code==422
    r=client.post(path,json=body,headers=admin)
    assert r.status_code==201 and 'Safe-password123' not in r.text
    assert request.call_args.args[1]=='/clinics/clinic-one/users'
    assert 'Safe-password123' not in client.get('/api/admin/audit',headers=admin).text


def test_bridge_creates_user_only_in_selected_database_and_reuses_validation(tmp_path, monkeypatch):
    import app.core.database as database
    monkeypatch.setattr(settings,'email_verification_required',False)
    sessions=[]; engines=[]
    for name in ('one','two'):
        engine=create_engine(f'sqlite:///{tmp_path/name}.db')
        Base.metadata.create_all(engine)
        sessions.append(sessionmaker(bind=engine));engines.append(engine)
    body={'email':'doctor@example.kz','full_name':'Тестовый врач','password':'Safe-pass1234','role':'doctor'}
    try:
        monkeypatch.setattr(database,'SessionLocal',sessions[0])
        assert run(body)['status']==201
        assert run(body)['status']==409
        with sessions[1]() as db: assert db.query(User).count()==0
        monkeypatch.setattr(database,'SessionLocal',sessions[1])
        assert run(body|{'password':'123'})['status']==422
        assert run(body|{'role':'owner'})['status']==422
        assert run(body)['status']==201  # same email allowed in independent clinics
        with sessions[0]() as db: assert db.query(User).count()==1
        with sessions[1]() as db: assert db.query(User).count()==1
    finally:
        for engine in engines: engine.dispose()


def test_manager_never_falls_back_to_main_database(tmp_path, monkeypatch):
    from pathlib import Path
    import scripts.clinic_manager as module
    m=Manager(tmp_path,Path.cwd())
    run_mock=Mock()
    monkeypatch.setattr(module.subprocess,'run',run_mock)
    assert m.create_user('missing-clinic',{})[0]==404
    with pytest.raises(ValueError):m.create_user('../other',{})
    run_mock.assert_not_called()


def test_manager_selects_container_by_clinic_labels_and_sends_password_only_on_stdin(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    import scripts.clinic_manager as module
    m=Manager(tmp_path,Path.cwd())
    folder=tmp_path/'clinic-one';folder.mkdir()
    (folder/'clinic.json').write_text(json.dumps({'name':'Clinic One','domain':'one.example.kz'}))
    calls=[]
    def execute(args, **kwargs):
        calls.append((args,kwargs))
        if args[1]=='ps':return SimpleNamespace(stdout='abc123\n',returncode=0)
        return SimpleNamespace(stdout=json.dumps({'status':201,'user':{'id':2,'email':'doc@example.kz'}}),returncode=0)
    monkeypatch.setattr(module.subprocess,'run',execute)
    body={'email':'doc@example.kz','full_name':'Doctor','password':'Not-in-args123','role':'doctor'}
    status,result=m.create_user('clinic-one',body)
    assert status==201 and result['login_url']=='https://one.example.kz/#/login'
    assert 'label=com.docker.compose.project=aqylmed-clinic-clinic-one' in calls[0][0]
    assert calls[1][0][3]=='abc123'
    assert body['password'] not in str(calls[1][0])
    assert json.loads(calls[1][1]['input'])==body


def test_owner_can_edit_remote_user_and_rename_clinic(client, admin, doctor, monkeypatch):
    uid = client.get('/api/auth/me', headers=admin).json()['id']
    monkeypatch.setattr(settings, 'clinic_owner_ids', [uid])
    monkeypatch.setattr(settings, 'clinic_manager_socket', '/tmp/test.sock')
    call = Mock(return_value={'user': {'id': 2}})
    monkeypatch.setattr(clinics, 'manager_request', call)
    assert client.patch('/api/admin/clinics/clinic-one', headers=doctor, json={'name':'New'}).status_code == 403
    assert client.patch('/api/admin/clinics/clinic-one', headers=admin, json={'name':'New'}).status_code == 200
    assert client.patch('/api/admin/clinics/clinic-one', headers=admin, json={'name':'New','database_url':'bad'}).status_code == 422
    assert client.patch('/api/admin/clinics/clinic-one/users/2', headers=admin, json={'email':'new_login'}).status_code == 200
    assert call.call_args.args == ('PATCH', '/clinics/clinic-one/users/2', {'email':'new_login'})
    assert client.get('/api/admin/clinics/clinic-one/users', headers=doctor).status_code == 403


def test_transfer_disables_old_account_keeps_consultations(client, admin, doctor, monkeypatch):
    from tests.conftest import TEXT_PAYLOAD, PASSWORD
    uid = client.get('/api/auth/me', headers=admin).json()['id']
    doc = client.get('/api/auth/me', headers=doctor).json()
    consultation = client.post('/api/consultations/text', headers=doctor, json=TEXT_PAYLOAD).json()
    monkeypatch.setattr(settings, 'clinic_owner_ids', [uid])
    monkeypatch.setattr(settings, 'clinic_manager_socket', '/tmp/test.sock')
    call = Mock(return_value={'user': {'id':123,'email':doc['email']},'login_url':'https://clinic.example/#/login'})
    monkeypatch.setattr(clinics, 'manager_request', call)
    body = {'source':'__local__','destination':'clinic-one','user_id':doc['id'],'password':PASSWORD}
    assert client.post('/api/admin/clinics/transfer-doctor', headers=doctor,json=body).status_code == 403
    r = client.post('/api/admin/clinics/transfer-doctor', headers=admin,json=body)
    assert r.status_code == 200
    assert client.get('/api/auth/me', headers=doctor).status_code == 401
    assert client.get('/api/consultations/'+str(consultation['id']), headers=admin).status_code == 200
    sent = call.call_args.args[2]
    assert set(sent) == {'email','full_name','role','password'}
    assert PASSWORD not in client.get('/api/admin/audit',headers=admin).text


def test_transfer_failure_keeps_source_inactive_for_recovery(client, admin, doctor, monkeypatch):
    from fastapi import HTTPException
    from tests.conftest import PASSWORD
    uid=client.get('/api/auth/me',headers=admin).json()['id']
    doc=client.get('/api/auth/me',headers=doctor).json()
    monkeypatch.setattr(settings,'clinic_owner_ids',[uid]); monkeypatch.setattr(settings,'clinic_manager_socket','/tmp/test.sock')
    monkeypatch.setattr(clinics,'manager_request',Mock(side_effect=HTTPException(503,'Unavailable')))
    r=client.post('/api/admin/clinics/transfer-doctor',headers=admin,json={'source':'__local__','destination':'clinic-one','user_id':doc['id'],'password':PASSWORD})
    assert r.status_code==503 and 'Старый аккаунт отключён' in r.text
    assert client.get('/api/auth/me',headers=doctor).status_code==401
