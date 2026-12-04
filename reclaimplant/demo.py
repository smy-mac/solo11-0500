"""从仓内 JSON 逐步重放独立或联合交班。"""
import json
from pathlib import Path
from .service import audit, execute

FIXTURES = Path(__file__).resolve().parent.parent/'fixtures'
DEFAULTS = ('process-normal','process-failure','sludge-normal','sludge-failure','reuse-normal','reuse-failure','reuse-dual','plant-normal','plant-failure')


def replay(store, fixture=None):
    paths = [fixture] if fixture else [FIXTURES/f'{name}.json' for name in DEFAULTS]
    stages = []
    for path in paths:
        for item in json.loads(path.read_text(encoding='utf-8')):
            receipt = execute(store,item['group'],item['action'],item['payload'])
            facts = []
            for change in receipt.get('updates',[]):
                params = tuple(change[k] for k in ('kind','id','version'))
                row = store.db.execute('SELECT body FROM entity WHERE kind=? AND id=? AND version=?',params).fetchone()
                facts.append(dict(json.loads(row['body']),**change))
            stages.append(dict(fixture=path.stem,action=item['action'],receipt=receipt,facts=facts))
            if (receipt['status'],receipt['code'])!=tuple(item['expect']):
                return dict(status='refused',code='FIXTURE_MISMATCH',stages=stages,expected=item['expect'])
    return dict(status='accepted',code='OK',stages=stages,**audit(store))
