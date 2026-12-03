from .material import merge, split, total, vector
from .store import clock, number, require


def invalidate(store, tank, except_id=None):
    for plan in store.rows('plan'):
        if plan['tank']==tank and plan['status']=='planned' and plan['id']!=except_id:
            store.put('plan', plan['id'], dict(plan,status='recheck'))


def receive(store, p):
    if 'segment' in p:
        segment = store.get('segment',p['segment'])
        record = store.get('influent',segment['filtrate'])
        require(p['id']==record['id'],'FILTER_ID_MISMATCH')
        return verify(store, record, p)
    require(p['expected_version']==0,'STALE_VERSION')
    start,end = clock(p['start']),clock(p['end'])
    require(start<=end<=p['at'],'INVALID_INTERVAL')
    m = vector(p['material'])
    require(m['water']>0 and m['D']==0,'INVALID_INFLUENT')
    store.identity(p['id'],'external')
    record = {'id':p['id'],'source':p['source'],'start':start,'end':end,'remaining':m,'original':m,'status':'pending'}
    return save_sample(store,record,p.get('sample'),new=True)


def save_sample(store, record, sample, new=False):
    valid = False
    if sample is not None:
        stamp = clock(sample['at'])
        require(bool(sample['lab']) and bool(sample['id']), 'INVALID_SAMPLE')
        valid = (sample['influent']==record['id'] and clock(sample['start'])<=record['start']<=record['end']<=clock(sample['end']) and clock(sample['start'])<=stamp<=clock(sample['end']) and stamp<=store.event_at)
        store.put('intake_sample',sample['id'],dict(sample,valid=valid),new=True)
    status = 'verified' if valid else 'pending'
    store.put('influent',record['id'],dict(record,status=status,sample=sample),new=new)
    return {'code':'OK' if valid else ('SAMPLE_SCOPE' if sample is not None else 'MISSING_EVIDENCE')}


def verify(store, record, p):
    store.expect(record,p['expected_version'])
    require(record['status']=='pending','ALREADY_VERIFIED')
    return save_sample(store,record,p['sample'])


def blend(store, p):
    tank = store.get('equalizer',p['tank'])
    store.expect(tank,p['expected_version'])
    record = store.get('influent',p['influent'])
    if record['status']=='pending' and p.get('sample') is not None:
        result = save_sample(store,record,p['sample'])
        require(result['code']=='OK',result['code'])
        record = store.get('influent',record['id'])
    require(record['status']=='verified','MISSING_EVIDENCE')
    amount = number(p.get('water',record['remaining']['water']))
    require(amount>0,'EMPTY_TRANSFER')
    incoming,remaining = split({record['id']:record['remaining']},amount)
    add(store,tank,record['id'],incoming[record['id']])
    store.put('influent',record['id'],dict(record,remaining=remaining[record['id']]))
    store.put('blend',p['id'],dict(tank=tank['id'],influent=record['id'],material=incoming[record['id']]),new=True)


def add(store,tank,source,body):
    parts = merge(tank['parts'],source,body)
    require(total(parts.values())['water']<=number(tank['capacity']),'CAPACITY_EXCEEDED')
    store.put('equalizer',tank['id'],dict(tank,parts=parts))
    invalidate(store,tank['id'])


def verify_pending(store,p):
    return verify(store,store.get('influent',p['influent']),p)
