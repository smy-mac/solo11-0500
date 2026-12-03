from . import intake, reactor
from .material import moisture, scale, vector
from .store import number, require


def settle(store,p):
    reaction = store.get('reaction',p['reaction'])
    require(bool(p['witness']),'MISSING_EVIDENCE')
    pool = store.get('pool',reaction['pool'])
    store.expect(pool,p['expected_version'])
    require(pool.get('unsettled')==reaction['id'],'REACTION_ALREADY_SETTLED')
    config = store.get('separator',p['separator'])
    store.expect(config,p['separator_version'])
    h,u,w = (number(p[k]) for k in ('H','U','W'))
    biomass = number(reaction['M'])+number(reaction['generated'])
    require(u+w<=h<=biomass,'SOLIDS_BALANCE')
    loss = h-u-w
    flux = h/(number(config['area'])*number(config['duration']))
    output = vector(reaction['output'])
    waters = {k:number(p[k]) for k in ('effluent','return_water','sludge_water')}
    require(sum(waters.values())==output['water'],'WATER_BALANCE')
    portions = {k:dict(scale(output,v/output['water']),D=d) for (k,v),d in zip(waters.items(),(loss,u,w))}
    require(w>0 or not waters['sludge_water'],'SLUDGE_WITHOUT_SOLIDS')
    source_water = {out:{source:scale(part,amount/output['water']) for source,part in reaction['output_parts'].items()} for out,amount in waters.items()}
    codes = []
    if flux>number(config['max_flux']):
        codes.append('FLUX_LIMIT')
    if loss>number(config['max_loss']):
        codes.append('SOLIDS_LOSS_LIMIT')
    end = biomass-w-loss
    store.put('settlement',p['id'],dict(reaction=reaction['id'],pool=pool['id'],config=config,witness=p['witness'],H=h,U=u,W=w,L=loss,flux=flux,end_M=end,flags=codes,portions=portions,source_water=source_water,product=p['product'],raw=p.get('raw')),new=True)
    if waters['return_water']:
        intake.add(store,store.get('equalizer',reaction['tank']),p['id'],dict(portions['return_water'],D=0))
    store.put('return',p['id'],dict(pool=pool['id'],tank=reaction['tank'],material=portions['return_water']),new=True)
    if w:
        raw = p['raw']
        body = portions['sludge_water']
        store.identity(raw,'settlement')
        store.put('raw',raw,dict(source_pool=pool['id'],settlement=p['id'],category=p['category'],original=body,remaining=body,moisture=moisture(body)),new=True)
        store.put('waste',p['id'],dict(raw=raw,material=body),new=True)
    product = p['product']
    store.identity(product,'settlement')
    store.put('product',product,dict(source_pool=pool['id'],settlement=p['id'],original=portions['effluent'],remaining=portions['effluent'],abnormal=bool(codes),recovery=bool(reaction['recovery']),released=not reaction['recovery'],location='buffer'),new=True)
    store.put('pool',pool['id'],dict(pool,M=end,previous=dict(M=end,W=w,L=loss),unsettled=None,paused=pool['paused'] or bool(codes),last_settlement=p['id'],pause_basis=p['id'] if codes else pool.get('pause_basis')))
    if codes:
        from .delivery import invalidate
        for tank in store.rows('tank'):
            if any(number(m['water'])>0 and store.get('product',i)['source_pool']==pool['id'] for i,m in tank['parts'].items()):
                invalidate(store,tank['id'],'PRODUCTION_PAUSED')
    return {'code':codes[0] if codes else 'OK','flags':codes,'flux':flux,'loss':loss}


def review(store,p):
    pool = store.get('pool',p['pool'])
    store.expect(pool,p['expected_version'])
    report = store.get('settlement',p['settlement'])
    require(pool['paused'] and pool['last_settlement']==report['id'] and not report['flags'] and report['id']!=pool.get('pause_basis'),'RECOVERY_EVIDENCE_REQUIRED')
    require(reactor.gate(pool) is None,'RECOVERY_GATE')
    product = store.get('product',report['product'])
    store.put('product',product['id'],dict(product,released=True))
    store.put('pool',pool['id'],dict(pool,paused=False,review=p['id']))
    store.put('review',p['id'],dict(pool=pool['id'],settlement=report['id']),new=True)
