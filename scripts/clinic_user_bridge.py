"""Fixed program executed inside a selected clinic; input only JSON on stdin.
No database URL, code, commands or credentials are accepted from the caller.
"""
import json
import sys


def run(body):
    from fastapi import HTTPException
    from starlette.requests import Request
    from pydantic import ValidationError
    from sqlalchemy.exc import IntegrityError
    from app.api.admin import create_user, update_user
    from app.schemas.api import UserCreate, UserOut, UserUpdate
    from app.models.user import User
    from app.models.medical_catalog import MedicalSpecialty
    from app.core.database import SessionLocal
    from app.services.audit_service import AuditService

    try:
        operation = body.get("operation", "create")
        if operation not in ("create", "list", "update"):
            return {"status": 422, "detail": "Неизвестная операция"}
        payload = UserCreate.model_validate(body) if operation == "create" else None
        request = Request({'type': 'http', 'method': 'POST', 'path': '/internal/platform-user',
                           'headers': [], 'client': None})
        with SessionLocal() as db:
            if operation == 'list':
                return {'status': 200, 'users': [UserOut.model_validate(u).model_dump(mode='json')
                    for u in db.query(User).order_by(User.id)], 'specialties': [
                    {'id': s.id, 'name_ru': s.name_ru, 'name_kk': s.name_kk, 'name_en': s.name_en}
                    for s in db.query(MedicalSpecialty).filter_by(is_active=True)]}
            if operation == 'update':
                user = update_user(int(body['user_id']), UserUpdate.model_validate(body['changes']), request, admin=None, db=db)
                AuditService(db).log('platform.user.update', entity_type='user', entity_id=user.id)
                return {'status': 200, 'user': UserOut.model_validate(user).model_dump(mode='json')}
            # Same password, specialty, role and email-verification rules as the clinic UI.
            # No impersonation of a local administrator: central owner audit is recorded separately.
            user = create_user(payload, request, admin=None, db=db)
            AuditService(db).log('platform.user.create', entity_type='user', entity_id=user.id,
                                 details={'role': user.role})
            return {'status': 201, 'user': UserOut.model_validate(user).model_dump(mode='json')}
    except HTTPException as exc:
        return {'status': exc.status_code, 'detail': exc.detail}
    except IntegrityError:
        return {'status': 409, 'detail': 'Пользователь с таким email уже есть в клинике'}
    except ValidationError:
        return {'status': 422, 'detail': 'Проверьте поля пользователя'}
    except Exception:
        return {'status': 503, 'detail': 'Не удалось создать пользователя в выбранной клинике'}


if __name__ == '__main__':
    print(json.dumps(run(json.loads(sys.stdin.read())), ensure_ascii=False))
