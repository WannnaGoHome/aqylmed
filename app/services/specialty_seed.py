"""Add public baseline specialties without overwriting clinic customizations."""
import json
from pathlib import Path
from app.models.medical_catalog import MedicalSpecialty


def seed_specialties(db):
    path = Path(__file__).resolve().parents[2] / 'data/specialties/catalog.json'
    entries = json.loads(path.read_text())
    existing = {s.name_ru.casefold() for s in db.query(MedicalSpecialty)}
    added = 0
    for entry in entries:
        if entry['name_ru'].casefold() not in existing:
            db.add(MedicalSpecialty(**entry))
            existing.add(entry['name_ru'].casefold()); added += 1
    db.commit()
    return added
