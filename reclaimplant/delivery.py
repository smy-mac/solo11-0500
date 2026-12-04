from .material import split, total
from .quality import decision
from .store import clock, number, require


def invalidate(store,tank,reason,use=None):
    for row in store.rows('reservation'):
        if row['tank']==tank and row['status']=='reserved' and (use is None or row['use']==use):
            store.put('reservation',row['id'],dict(row,status='void',reason=reason))


def effective(row,at):
    return row['status']=='reserved' and at<=row['end']


def reserve(store,p):
    tank = store.get('tank',p['tank'])
    store.expect(tank,p['expected_version'])
    store.current_at(tank,p['at'])
    start,end = clock(p['start']),clock(p['end'])
    require(start<=end and p['at']<=end and bool(p['user']),'INVALID_WINDOW')
    result = decision(store,tank,p['use'],p['at'])
    require(result['code']=='QUALIFIED',result['code'])
    amount = number(p['water'])
    locked = sum(number(r['remaining']) for r in store.rows('reservation') if r['tank']==tank['id'] and effective(r,p['at']))
    require(0<amount<=total(tank['parts'].values())['water']-locked,'INSUFFICIENT_AVAILABLE')
    store.put('reservation',p['id'],dict(tank=tank['id'],generation=tank['generation'],use=p['use'],user=p['user'],start=start,end=end,water=amount,remaining=amount,status='reserved',basis=result),new=True)


def take(store,p):
    reservation = store.get('reservation',p['reservation'])
    store.expect(reservation,p['expected_version'])
    require(effective(reservation,p['at']) and reservation['start']<=p['at'],'RESERVATION_INACTIVE',reason=reservation.get('reason'))
    require(p['use']==reservation['use'] and p['user']==reservation['user'],'RESERVATION_SCOPE')
    tank = store.get('tank',reservation['tank'])
    require(reservation['generation']==tank['generation'],'GENERATION_CHANGED')
    store.current_at(tank,p['at'])
    result = decision(store,tank,p['use'],p['at'])
    require(result['code']=='QUALIFIED',result['code'])
    amount = number(p['water'])
    require(0<amount<=number(reservation['remaining']),'COMMITMENT_EXCEEDED')
    taken,left = split(tank['parts'],amount)
    remaining = number(reservation['remaining'])-amount
    store.put('tank',tank['id'],dict(tank,parts=left))
    store.put('reservation',reservation['id'],dict(reservation,remaining=remaining,status='reserved' if remaining else 'fulfilled'))
    store.put('take',p['id'],dict(result,tank=tank['id'],reservation=reservation['id'],user=p['user'],use=p['use'],water=amount,parts=taken,material=total(taken.values()),at=p['at']),new=True)
    return {'basis':result}


def expire(store,p):
    row = store.get('reservation',p['reservation'])
    store.expect(row,p['expected_version'])
    require(row['status']=='reserved','RESERVATION_INACTIVE')
    require(p['at']>row['end'] or bool(p.get('reason')),'WINDOW_OPEN')
    store.put('reservation',row['id'],dict(row,status='void',reason=p.get('reason') or 'WINDOW_EXPIRED'))


def resolve(store,p):
    case = store.get('case',p['case'])
    store.expect(case,p['expected_version'])
    require(case['status']=='open' and bool(p['acknowledgement']) and bool(p['outcome']),'DISPOSITION_EVIDENCE')
    store.put('case',case['id'],dict(case,status='closed',acknowledgement=p['acknowledgement'],outcome=p['outcome'],operator=p['actor']))
