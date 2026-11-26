"""Import the pinned Russian ICD-10 catalog, preserving local translations."""
import argparse
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.core.database import SessionLocal
from app.models.medical_catalog import Icd10Code
from app.schemas.api import Icd10EntryInput


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    rows = json.loads((ROOT/'data/icd10/catalog.json').read_text())
    checked = [Icd10EntryInput.model_validate(row) for row in rows]
    assert len({r.code for r in checked}) == len(rows), 'Duplicate codes'
    assert all(isinstance(r['is_active'], bool) for r in rows)
    print(f'Validated {len(rows)} codes; active {sum(r["is_active"] for r in rows)}')
    if not args.apply:
        return
    with SessionLocal() as db:
        existing = {r.code:r for r in db.query(Icd10Code).all()}
        # A catalog-only snapshot avoids copying medical records into a backup.
        from datetime import datetime, timezone
        backup = ROOT/'storage/catalog-backups'
        backup.mkdir(parents=True, exist_ok=True)
        snapshot = backup/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.json')
        snapshot.write_text(json.dumps([dict(code=r.code,name_ru=r.name_ru,name_kk=r.name_kk,
            name_en=r.name_en,is_active=r.is_active) for r in existing.values()],ensure_ascii=False,indent=2))
        for row in rows:
            item=existing.get(row['code'])
            if item is None:
                item=Icd10Code(code=row['code'],name_kk='',name_en='')
                db.add(item)
            item.name_ru=row['name_ru']
            item.is_active=row['is_active']
        db.commit()
        print('Imported; previous catalog snapshot:',snapshot)

if __name__ == '__main__':
    main()
