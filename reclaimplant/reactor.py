from . import intake
from .material import split, total
from .store import number, require


def age(pool):
    previous = pool.get('previous')
    if not previous or not number(previous['M']):
        return None
    loss = number(previous['W'])+number(previous['L'])
    return number(previous['M'])/loss if loss else 'infinite'


def gate(pool, recovery=False):
    m = number(pool['M'])
    a = age(pool)
    if a is None or not m:
        return 'AGE_UNKNOWN'
    if a!='infinite' and a<number(pool['A']):
        return 'AGE_TOO_LOW'
    if m<number(pool['min_M']) and not recovery:
        return 'BIOMASS_TOO_LOW'
    return None


def reasons(pool, load, recovery):
    codes = []
    if pool['paused'] and not recovery:
        codes.append('PRODUCTION_PAUSED')
    blocked = gate(pool,recovery)
    if blocked:
        codes.append(blocked)
    if load['water']>number(pool['V']):
        codes.append('WATER_LIMIT')
    if 1000*load['I']>number(pool['max_I'])*load['water']:
        codes.append('INHIBITOR_LIMIT')
    if load['B']*number(pool['f'])>min(number(pool['O'])/number(pool['q']),number(pool['k'])*number(pool['M'])):
        codes.append('REACTION_LIMIT')
    return codes


def plan(store,p):
    tank = store.get('equalizer',p['tank'])
    store.expect(tank,p['expected_version'])
    store.current_at(tank,p['at'])
    amount = number(p['water'])
    require(amount>0,'EMPTY_TRANSFER')
    cycle = p['cycle']
    require(type(cycle) is int and cycle>=1,'INVALID_CYCLE')
    candidates = sorted(set(p['candidates']))
    require(candidates and len(candidates)==len(p['candidates']),'INVALID_CANDIDATES')
    active = [r for r in store.rows('plan') if r['status']=='planned']
    locked = sum(number(r['water']) for r in active if r['tank']==tank['id'])
    require(amount+locked<=total(tank['parts'].values())['water'],'INSUFFICIENT_AVAILABLE')
    name = p.get('recovery')
    require(name is None or isinstance(name,str) and bool(name.strip()),'RECOVERY_NAME_REQUIRED')
    recovery = name is not None
    pools = {i:store.get('pool',i,True) for i in candidates}

    def evaluate(ident, size):
        pool = pools[ident]
        if not pool:
            return ['NOT_CONFIGURED_OR_UNKNOWN']
        store.current_at(pool,p['at'])
        if any(r['cycle']==cycle and ident in r['branches'] for r in active):
            return ['CYCLE_OCCUPIED']
        if cycle<=pool.get('cycle',0) or pool.get('unsettled'):
            return ['CYCLE_NOT_AVAILABLE']
        if recovery and not pool['paused']:
            return ['RECOVERY_NOT_REQUIRED']
        taken,_ = split(tank['parts'],size)
        return reasons(pool,total(taken.values()),recovery)

    blocked = {i:evaluate(i,amount) for i in candidates}
    selected = next(([i] for i in candidates if not blocked[i]),[])
    half = {}
    if not selected and len(candidates)==2:
        half = {i:evaluate(i,amount/2) for i in candidates}
        if not any(half.values()):
            selected = candidates
    branches = {}
    if selected:
        share = amount/len(selected)
        parts,_ = split(tank['parts'],share)
        material = total(parts.values())
        for ident in selected:
            pool = pools[ident]
            branches[ident] = dict(water=share,config=pool,parts=parts,material=material,target=material['B']*number(pool['f']),maximum_removal=min(number(pool['O'])/number(pool['q']),number(pool['k'])*number(pool['M'])),sludge_age=age(pool))
    status = 'planned' if selected else 'held'
    store.put('plan',p['id'],dict(tank=tank['id'],tank_version=tank['version'],snapshot=tank['parts'],cycle=cycle,water=amount,branches=branches,status=status,recovery=p.get('recovery'),blocked=blocked,half=half),new=True)
    return {'code':{'planned':'SPLIT' if len(selected)==2 else 'SINGLE','held':'HELD'}[status],'branches':list(branches),'blocked':blocked,'half':half}


def react(store,p):
    plan = store.get('plan',p['plan'])
    store.expect(plan,p['expected_version'])
    require(plan['status']=='planned','PLAN_RECHECK')
    tank = store.get('equalizer',plan['tank'])
    require(tank['version']==plan['tank_version'],'PLAN_RECHECK')
    require(p['branches'].keys()==plan['branches'].keys(),'BRANCH_MISMATCH')
    used = 0
    for ident, actual in sorted(p['branches'].items()):
        pool = store.get('pool',ident)
        frozen = plan['branches'][ident]['config']
        water, oxygen, removal = (number(actual[k]) for k in ('water','oxygen','R'))
        require(0<water<=number(plan['branches'][ident]['water']),'COMMITMENT_EXCEEDED')
        require(not pool.get('unsettled') and plan['cycle']>pool.get('cycle',0),'CYCLE_NOT_AVAILABLE')
        parts,_ = split(plan['snapshot'],water)
        load = total(parts.values())
        require(not reasons(pool,load,bool(plan['recovery'])),'CURRENT_GATE')
        require(oxygen<=min(number(frozen['O']),number(pool['O'])) and removal<=min(load['B'],number(frozen['k'])*number(pool['M']),number(pool['k'])*number(pool['M']),oxygen/number(frozen['q']),oxygen/number(pool['q'])),'REACTION_LIMIT')
        reaction = actual['id']
        target = load['B']*number(frozen['f'])
        output = dict(load,B=load['B']-removal)
        residual = 1-removal/load['B'] if load['B'] else 1
        output_parts = {source:dict(part,B=part['B']*residual) for source,part in parts.items()}
        store.put('reaction',reaction,dict(plan=plan['id'],tank=tank['id'],pool=ident,cycle=plan['cycle'],parts=parts,output=output,output_parts=output_parts,M=pool['M'],generated=number(frozen['y'])*removal,R=removal,oxygen=oxygen,target=target,shortfall=max(0,target-removal),recovery=plan['recovery'],config=frozen),new=True)
        store.put('pool',ident,dict(pool,unsettled=reaction,cycle=plan['cycle']))
        used += water
    _,left = split(tank['parts'],used)
    store.put('equalizer',tank['id'],dict(tank,parts=left))
    store.put('plan',plan['id'],dict(plan,status='executed',actual_water=used,actual=p['id']))
    intake.invalidate(store,tank['id'],plan['id'])
