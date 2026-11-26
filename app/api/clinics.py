"""Owner-only access to the host provisioning service over a private Unix socket."""
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.orm import Session

from app.api.deps import require_admin
from app.core.config import settings
from app.core.database import get_db
from app.models.user import User
from app.services.audit_service import AuditService

router = APIRouter(prefix="/api/admin/clinics", tags=["clinics"])


def can_manage_clinics(user):
    return bool(settings.clinic_manager_socket and user.role == "admin"
                and user.id in settings.clinic_owner_ids)


def require_owner(user: User = Depends(require_admin)):
    if not can_manage_clinics(user):
        raise HTTPException(403, "Управление клиниками доступно только владельцу системы")
    return user


class ClinicCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    name: str = Field(min_length=1, max_length=200)
    admin_email: str = Field(min_length=3, max_length=254)
    password: SecretStr
    port: int | None = Field(default=None, ge=8101, le=8199)
    domain: str = Field(default="", max_length=200)


def manager_request(method, path, payload=None):
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=settings.clinic_manager_socket),
                          base_url="http://clinic-manager", timeout=15) as client:
            response = client.request(method, path, json=payload)
        if response.status_code >= 400:
            detail = response.json().get("detail", "Не удалось выполнить операцию")
            raise HTTPException(response.status_code, detail)
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Служба управления клиниками недоступна. Повторите позже.") from exc


@router.get("/capabilities")
def capabilities(user: User = Depends(require_admin)):
    return {"enabled": can_manage_clinics(user)}


@router.get("")
def list_clinics(user: User = Depends(require_owner)):
    return manager_request("GET", "/clinics")


@router.post("", status_code=202)
def create_clinic(payload: ClinicCreate, request: Request, user: User = Depends(require_owner),
                  db: Session = Depends(get_db)):
    body = payload.model_dump(exclude={"password"})
    body["password"] = payload.password.get_secret_value()
    result = manager_request("POST", "/clinics", body)
    AuditService(db).log("clinic.create", user=user, entity_type="clinic",
                         details={"slug": payload.slug}, request=request)
    return result


@router.post("/{slug}/start", status_code=202)
def start_clinic(slug: str, request: Request, user: User = Depends(require_owner),
                 db: Session = Depends(get_db)):
    import re
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", slug):
        raise HTTPException(422, "Некорректный код клиники")
    result = manager_request("POST", f"/clinics/{slug}/start", {})
    AuditService(db).log("clinic.start", user=user, entity_type="clinic",
                         details={"slug": slug}, request=request)
    return result


class ClinicUserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=255)
    full_name: str = Field(min_length=2, max_length=255)
    password: SecretStr
    role: str = Field(default="doctor", pattern=r"^(doctor|admin)$")


@router.post("/{slug}/users", status_code=201)
def create_clinic_user(slug: str, payload: ClinicUserCreate, request: Request,
                       user: User = Depends(require_owner), db: Session = Depends(get_db)):
    import re
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", slug):
        raise HTTPException(422, "Некорректный код клиники")
    body = payload.model_dump(exclude={"password"})
    body['password'] = payload.password.get_secret_value()
    result = manager_request('POST', f'/clinics/{slug}/users', body)
    AuditService(db).log('clinic.user.create', user=user, entity_type='clinic',
                         details={'slug': slug, 'user_id': result['user']['id'], 'role': payload.role}, request=request)
    return result


class ClinicUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=200)


def checked_slug(slug):
    import re
    if not re.fullmatch(r'[a-z][a-z0-9-]{1,39}', slug):
        raise HTTPException(422, 'Некорректный код клиники')
    return slug


@router.patch('/{slug}')
def rename_clinic(slug: str, payload: ClinicUpdate, request: Request,
                  user: User = Depends(require_owner), db: Session = Depends(get_db)):
    result = manager_request('PATCH', f'/clinics/{checked_slug(slug)}', payload.model_dump())
    AuditService(db).log('clinic.update', user=user, details={'slug': slug, 'fields': ['name']}, request=request)
    return result


@router.get('/{slug}/users')
def clinic_users(slug: str, user: User = Depends(require_owner)):
    return manager_request('GET', f'/clinics/{checked_slug(slug)}/users')


from app.schemas.api import UserUpdate, UserCreate, UserOut


@router.patch('/{slug}/users/{user_id}')
def edit_clinic_user(slug: str, user_id: int, payload: UserUpdate, request: Request,
                     user: User = Depends(require_owner), db: Session = Depends(get_db)):
    if user_id < 1: raise HTTPException(422, 'Некорректный пользователь')
    result = manager_request('PATCH', f'/clinics/{checked_slug(slug)}/users/{user_id}', payload.model_dump(exclude_unset=True))
    AuditService(db).log('clinic.user.update', user=user, details={'slug': slug, 'user_id': user_id,
                        'fields': list(payload.model_fields_set)}, request=request)
    return result


class DoctorTransfer(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: str = Field(pattern=r'^(?:__local__|[a-z][a-z0-9-]{1,39})$')
    destination: str = Field(pattern=r'^(?:__local__|[a-z][a-z0-9-]{1,39})$')
    user_id: int = Field(ge=1)
    password: SecretStr


# Serialize transfers in the single-worker application; no consultations are copied.
import threading
_transfer_lock = threading.Lock()


@router.post('/transfer-doctor')
def transfer_doctor(payload: DoctorTransfer, request: Request,
                    user: User = Depends(require_owner), db: Session = Depends(get_db)):
    from app.api.admin import create_user, update_user
    from app.repositories.user_repository import UserRepository
    if payload.source == payload.destination:
        raise HTTPException(422, 'Выберите другую клинику')
    with _transfer_lock:
        def update(clinic, uid, changes):
            if clinic == '__local__':
                return update_user(uid, UserUpdate(**changes), request, user, db)
            return manager_request('PATCH', f'/clinics/{clinic}/users/{uid}', changes)
        if payload.source == '__local__':
            source_user = db.get(User, payload.user_id)
            source = UserOut.model_validate(source_user).model_dump() if source_user else None
        else:
            users = manager_request('GET', f'/clinics/{payload.source}/users')['users']
            source = next((u for u in users if u['id'] == payload.user_id), None)
        if not source: raise HTTPException(404, 'Врач не найден')
        if source['role'] != 'doctor' or not source['is_active']:
            raise HTTPException(422, 'Перевод доступен только для активного врача')
        body = {'email': source['email'], 'full_name': source['full_name'],
                'role': 'doctor', 'password': payload.password.get_secret_value()}
        # Disable source FIRST, so a failure cannot leave active accounts in both clinics.
        # On target failure keep the original inactive for explicit recovery; no data is deleted.
        UserCreate.model_validate(body)
        from app.core.security import validate_password_strength
        problem = validate_password_strength(body['password'])
        if problem: raise HTTPException(422, problem)
        update(payload.source, payload.user_id, {'is_active': False})
        try:
            if payload.destination == '__local__':
                target = create_user(UserCreate(**body), request, user, db)
                result = {'user': UserOut.model_validate(target).model_dump(mode='json'),
                          'login_url': str(request.base_url).rstrip('/') + '/#/login'}
            else:
                result = manager_request('POST', f'/clinics/{payload.destination}/users', body)
        except Exception:
            # Keep source disabled on ambiguous external failure: target may have been committed.
            AuditService(db).log('clinic.user.transfer_incomplete', user=user,
                details={'source': payload.source, 'destination': payload.destination, 'user_id': payload.user_id}, request=request)
            raise HTTPException(503, 'Перевод не завершён. Старый аккаунт отключён. Проверьте список пользователей обеих клиник перед повтором или включением аккаунта.') from None
        AuditService(db).log('clinic.user.transfer', user=user,
            details={'source': payload.source, 'destination': payload.destination, 'user_id': payload.user_id,
                     'new_user_id': result['user']['id']}, request=request)
        return result
