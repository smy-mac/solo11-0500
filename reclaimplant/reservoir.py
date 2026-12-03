from .material import merge, split, total, vector
from .store import clock, number, require


def source_gate(store, product):
    if product['abnormal']:
        return 'ABNORMAL_SOURCE'
    pool = store.get('pool',product['source_pool'],True)
    if (pool and pool['paused']) or not product['released']:
        return 'PRODUCTION_PAUSED'
    return None


def tank_gate(store,tank):
    for ident,part in tank['parts'].items():
        if number(part['water']):
            code = source_gate(store,store.get('product',ident))
            if code:
                return code
    return None


def fill(store,p):
    from .delivery import invalidate
    tank = store.get('tank',p['tank'])
    store.expect(tank,p['expected_version'])
    product = store.get('product',p['product'])
    code = source_gate(store,product)
    require(not code,code)
    require(product['location']=='buffer' and not tank.get('isolation') and not tank.get('quality_hold') and not tank_gate(store,tank),'ISOLATED')
    amount = number(p.get('water',product['remaining']['water']))
    require(amount>0,'EMPTY_TRANSFER')
    incoming,left = split({product['id']:product['remaining']},amount)
    parts = merge(tank['parts'],product['id'],incoming[product['id']])
    require(total(parts.values())['water']<=number(tank['capacity']),'CAPACITY_EXCEEDED')
    generation = tank['generation']+1
    store.put('product',product['id'],dict(product,remaining=left[product['id']]))
    store.put('tank',tank['id'],dict(tank,parts=parts,generation=generation,last_fill=p['at']))
    store.put('fill',p['id'],dict(tank=tank['id'],product=product['id'],generation=generation,material=incoming[product['id']],snapshot=parts),new=True)
    invalidate(store,tank['id'],'GENERATION_CHANGED')


def contact(store,p):
    tank = store.get('tank',p['tank'])
    store.expect(tank,p['expected_version'])
    start,end = clock(p['start']),clock(p['end'])
    require(total(tank['parts'].values())['water']>0 and p['generation']==tank['generation'] and tank['last_fill']<=start<=end<=p['at'] and bool(p['witness']),'CONTACT_SCOPE')
    store.put('contact',p['id'],dict(tank=tank['id'],generation=tank['generation'],start=start,end=end,witness=p['witness']),new=True)


def isolate(store,p):
    from .delivery import invalidate
    kind = p['source_kind']
    require(kind in ('tank','product') and bool(p['destination']) and bool(p['custodian']) and bool(p['witness']),'INVALID_ISOLATION')
    source = store.get(kind,p['source'])
    store.expect(source,p['expected_version'])
    if kind=='tank':
        require(not source.get('isolation'),'ALREADY_ISOLATED')
        parts = source['parts']
        store.put(kind,source['id'],dict(source,parts={},isolation=p['id']))
        invalidate(store,source['id'],'ISOLATED')
    else:
        require(source['location']=='buffer','ALREADY_ISOLATED')
        parts = {source['id']:source['remaining']}
        store.put(kind,source['id'],dict(source,remaining=vector({}),location=p['destination'],isolation=p['id']))
    require(total(parts.values())['water']>0 or total(parts.values())['D']>0,'EMPTY_TRANSFER')
    store.put('isolation',p['id'],dict(source=source['id'],source_kind=kind,parts=parts,location=p['destination'],custodian=p['custodian'],witness=p['witness']),new=True)
