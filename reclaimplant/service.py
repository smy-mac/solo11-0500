"""公开业务入口。命令行和演示共享同一套事务处理器。"""
from functools import partial
from . import delivery, dispatch, dewater, intake, quality, reactor, reservoir, settler
from .material import moisture, total, vector, wet
from .store import Store, clock, number, require

GROUPS = {
    'process': {'equalizer','pool','separator','influent','intake_sample','blend','plan','reaction','settlement','settle_batch','settle_witness','return','waste','product','review'},
    'sludge': {'raw','machine','drug','job','segment','cake','receiver','shipment','transport'},
    'reuse': {'product','tank','rule','fill','contact','sample','reservation','take','reassessment','case','isolation'},
}
CONFIGS = {
    'process': {'equalizer':('capacity',), 'pool':('V','O','k','q','f','A','max_I','min_M','y'), 'separator':('area','duration','max_flux','max_loss')},
    'sludge': {'machine':('max_wet','min_dose','max_dose'), 'drug':('stock',), 'receiver':('limit',)},
    'reuse': {'tank':('capacity',), 'rule':('contact','valid')},
}


def configure(store,p,group):
    kind = p['kind']
    require(kind in CONFIGS[group],'INVALID_CONFIG_KIND')
    old = store.get(kind,p['id'],True)
    values = p['config']
    extra = {'pool':{'M','previous'},'machine':{'categories'},'receiver':{'categories'},'rule':{'use','effective','limits'}}
    require(not (values.keys()-set(CONFIGS[group][kind])-extra.get(kind,set())),'INVALID_FIELDS')
    cfg = {k:number(values[k]) for k in CONFIGS[group][kind]}
    if old:
        store.expect(old,p['expected_version'])
    else:
        require(p['expected_version']==0,'STALE_VERSION')
    if kind in ('equalizer','tank'):
        cfg = dict(old or dict(parts={}),**cfg)
        require(total(cfg['parts'].values())['water']<=cfg['capacity'],'CAPACITY_EXCEEDED')
        if kind=='tank' and not old:
            cfg.update(generation=0)
    elif kind=='pool':
        require(cfg['q']>0 and cfg['f']<=1,'INVALID_COEFFICIENT')
        if old:
            require('M' not in values and 'previous' not in values,'IMMUTABLE_BIOMASS')
            cfg = dict(old,**cfg)
        else:
            previous = values.get('previous')
            if previous is not None:
                previous = {k:number(previous[k]) for k in ('M','W','L')}
            cfg.update(M=number(values['M']),previous=previous,paused=False)
    elif kind=='separator':
        require(cfg['area']>0 and cfg['duration']>0,'INVALID_COEFFICIENT')
    elif kind in ('machine','receiver'):
        categories = values['categories']
        require(isinstance(categories,list) and categories and all(isinstance(c,str) and c for c in categories),'INVALID_CATEGORIES')
        cfg.update(categories=categories)
        if kind=='machine':
            require(cfg['min_dose']<=cfg['max_dose'],'INVALID_DOSE_RANGE')
    elif kind=='rule':
        effective = clock(values['effective'])
        use = values['use']
        require(use in quality.USES and not old and not any(r['use']==use and r['effective']==effective for r in store.rows('rule')),'RULE_IDENTITY_CONFLICT')
        cfg.update(use=use,effective=effective,limits=quality.concentrations(values['limits']))
    store.put(kind,p['id'],cfg,new=not old)


def opening(store,p,group):
    require(p['expected_version']==0,'STALE_VERSION')
    m = vector(p['material'])
    require(bool(p['source_pool']) and bool(p['proof']),'MISSING_EVIDENCE')
    if group=='sludge':
        kind = 'raw'
        require(wet(m)>0 and m['D']>0 and bool(p['category']),'INVALID_RAW')
        extra = dict(category=p['category'],moisture=moisture(m))
    else:
        kind = 'product'
        require(p['unpaused'] is True and m['water']>0,'PRODUCTION_PROOF_REQUIRED')
        pool = store.get('pool',p['source_pool'],True)
        require(not pool or not pool['paused'],'PRODUCTION_PAUSED')
        extra = dict(abnormal=False,recovery=False,released=True,location='buffer')
    store.identity(p['id'],'opening')
    store.put(kind,p['id'],dict(extra,original=m,remaining=m,source_pool=p['source_pool'],proof=p['proof']),new=True)


def qualify(store,p):
    tank = store.get('tank',p['tank'])
    store.expect(tank,p['expected_version'])
    try:
        store.at = p['at']
        historical = store.get('tank',p['tank'])
        result = quality.decision(store,historical,p['use'],p['at'])
    finally:
        store.at = None
    store.put('qualification',p['id'],dict(result,tank=tank['id'],use=p['use']),new=True)
    return result


HANDLERS = {
    'process': dict(receive=intake.receive,verify=intake.verify_pending,blend=intake.blend,plan=reactor.plan,react=reactor.react,settle=settler.settle,review=settler.review,
                    settle_open=settler.settle_open,settle_witness=settler.settle_witness,settle_close=settler.settle_close,settle_advice=settler.advice),
    'sludge': dict(start=dewater.start,confirm=dewater.confirm,book=dispatch.book,relocate=dispatch.relocate),
    'reuse': dict(fill=reservoir.fill,contact=reservoir.contact,sample=quality.sample,qualify=qualify,isolate=reservoir.isolate,reserve=delivery.reserve,take=delivery.take,correct=quality.correct,retest=quality.retest,expire=delivery.expire,resolve=delivery.resolve),
}
for action in ('pause','resume','close'):
    HANDLERS['sludge'][action] = partial(dewater.change,action=action)
for action in ('load','arrive','accept','reject'):
    HANDLERS['sludge'][action] = partial(dispatch.move,action=action)
for group in GROUPS:
    HANDLERS[group]['configure'] = partial(configure,group=group)
    if group!='process':
        HANDLERS[group]['opening'] = partial(opening,group=group)
GROUPS['reuse'].add('qualification')


def list_rows(store,group=None,at=None,seq=None):
    store.at,store.cut = clock(at) if at else None,seq
    store.db.execute('BEGIN')
    try:
        rows = store.rows()
        if at:
            for row in rows:
                if row['kind']=='reservation':
                    row['effective'] = delivery.effective(row,store.at)
                if row['kind']=='tank':
                    row['qualification'] = {use:quality.decision(store,row,use,store.at) for use in quality.USES}
        return [r for r in rows if group is None or r['kind'] in GROUPS[group]]
    finally:
        store.db.rollback()
        store.at = store.cut = None


# Command-specific envelopes keep accidental fields from changing the meaning of a receipt.
FIELDS = {
    'configure':'kind config', 'opening':'material source_pool proof category unpaused',
    'receive':'segment start end source material sample', 'verify':'influent sample',
    'blend':'tank influent water sample', 'plan':'tank water cycle candidates recovery',
    'react':'plan branches', 'settle':'reaction separator separator_version witness H U W effluent return_water sludge_water product raw category',
    'settle_open':'reaction separator separator_version witness H U W L HU effluent return_water sludge_water product raw category',
    'settle_witness':'batch witness H U W L HU',
    'settle_close':'batch witness H U W L',
    'settle_advice':'batch',
    'review':'pool settlement', 'start':'raw machine drug wet allowance',
    'confirm':'job authorization wet dose cake filtrate loss loss_reason cake_id filtrate_id',
    'pause':'job', 'resume':'job machine_version drug_version repair', 'close':'job',
    'book':'cake site day', 'load':'shipment witness carrier', 'arrive':'shipment witness',
    'accept':'shipment witness', 'reject':'shipment witness reason',
    'relocate':'cake destination witness carrier', 'fill':'tank product water',
    'contact':'tank generation start end witness', 'sample':'tank generation contact sampled method sampler rules values',
    'retest':'tank generation contact sampled method sampler rules values', 'qualify':'tank use',
    'isolate':'source_kind source destination custodian witness', 'reserve':'tank use user water start end',
    'take':'reservation use user water', 'expire':'reservation reason',
    'correct':'sample tank generation sampled reason values', 'resolve':'case acknowledgement outcome',
}
ENVELOPE = {'id','command_id','actor','at','received_at','expected_version'}


def execute(store,group,action,payload,fault=None):
    def handler(database,p):
        require(not (p.keys()-ENVELOPE-set(FIELDS[action].split())), 'INVALID_FIELDS')
        return HANDLERS[group][action](database,p)

    if not isinstance(payload,dict):
        return {'status':'refused','code':'INVALID_FIELDS'}
    return store.run(f'{group}.{action}',payload,handler,fault)


def audit(store,at=None,seq=None):
    rows = list_rows(store,at=at,seq=seq)
    entities = {(r['kind'],r['id']):r for r in rows}
    errors = []

    def check(row,ok,code):
        if not ok:
            errors.append(dict(id=row['id'],kind=row['kind'],code=code))

    def matching(kind,key,value):
        return [r for r in rows if r['kind']==kind and r.get(key)==value]

    for row in rows:
        ident = row['id']
        if row['kind']=='raw':
            used = matching('segment','raw',ident)
            check(row,vector(row['original'])==total([row['remaining'],*(r['input'] for r in used)]),'RAW_BALANCE')
        elif row['kind']=='segment':
            cake = entities.get(('cake',row['cake']))
            filtrate = entities.get(('influent',row['filtrate']))
            check(row,cake and filtrate and filtrate['segment']==ident and vector(row['input'])==total([cake['material'],filtrate['original'],row['loss']]),'SEGMENT_BALANCE')
        elif row['kind']=='influent':
            transfers = [r['material'] for r in matching('blend','influent',ident)]
            check(row,vector(row['original'])==total([row['remaining'],*transfers]),'INFLUENT_BALANCE')
        elif row['kind']=='equalizer':
            reactions = matching('reaction','tank',ident)
            transfers = {r['influent']:[] for r in matching('blend','tank',ident)}
            for blend in matching('blend','tank',ident):
                transfers[blend['influent']].append(blend['material'])
            for returned in matching('return','tank',ident):
                if number(returned['material']['water']):
                    transfers[returned['id']] = [dict(returned['material'],D=0)]
            for source,parts in transfers.items():
                withdrawn = [r['parts'].get(source,{}) for r in reactions]
                check(row,total(parts)==total([row['parts'].get(source,{}),*withdrawn]),'EQUALIZER_SOURCE_BALANCE')
        elif row['kind']=='reaction':
            incoming = total(row['parts'].values())
            incoming['B'] -= number(row['R'])
            check(row,incoming==vector(row['output'])==total(row['output_parts'].values()),'REACTION_BALANCE')
        elif row['kind']=='settlement':
            reaction = entities.get(('reaction',row['reaction']))
            check(row,number(row['H'])==sum(number(row[k]) for k in ('U','W','L')) and reaction and number(reaction['M'])+number(reaction['generated'])==sum(number(row[k]) for k in ('end_M','W','L')),'SOLIDS_BALANCE')
            if reaction:
                water = total(row['portions'].values())
                check(row,dict(water,D=0)==vector(reaction['output']) and water['D']==number(row['H']),'SEPARATION_BALANCE')
        elif row['kind']=='settle_batch':
            if row['status']=='closed':
                report = entities.get(('settlement',row['settlement']))
                check(row,report is not None and report['reaction']==row['reaction'],'BATCH_SETTLEMENT_MISSING')
            if row.get('raw_released'):
                check(row,entities.get(('raw',row['raw'])) is not None,'BATCH_RAW_MISSING')
            if row.get('product_released'):
                check(row,entities.get(('product',row['product'])) is not None,'BATCH_PRODUCT_MISSING')
        elif row['kind']=='take':
            check(row,total(row['parts'].values())==vector(row['material']) and number(row['water'])==number(row['material']['water']),'TAKE_BALANCE')
        elif row['kind']=='product':
            transfers = [r['material'] for r in matching('fill','product',ident)]
            transfers.extend(r['parts'][ident] for r in matching('isolation','source',ident) if r['source_kind']=='product')
            check(row,vector(row['original'])==total([row['remaining'],*transfers]),'PRODUCT_BALANCE')
        elif row['kind']=='tank':
            fills = matching('fill','tank',ident)
            takes = matching('take','tank',ident)
            isolated = [r for r in matching('isolation','source',ident) if r['source_kind']=='tank']
            sources = {r['product'] for r in fills}
            for source in sources:
                deposited = total(r['material'] for r in fills if r['product']==source)
                destinations = [r['parts'].get(source,{}) for r in [row,*takes,*isolated]]
                check(row,deposited==total(destinations),'TANK_SOURCE_BALANCE')
    inventory = []
    for row in rows:
        kind = row['kind']
        if kind in ('equalizer','tank','isolation'):
            material = total(row['parts'].values())
        elif kind in ('influent','product','raw'):
            material = vector(row['remaining'])
        elif kind=='cake':
            material = vector(row['material'])
        else:
            continue
        concentrations = {k:1000*material[k]/material['water'] if material['water'] else None for k in ('D','B','I')}
        defaults = {'influent':'influent_holding','equalizer':'equalizer','tank':'reuse_storage','raw':'raw_sludge_holding'}
        inventory.append(dict(kind=kind,id=row['id'],material=material,concentrations=concentrations,location=row.get('location',defaults.get(kind)),custodian=row.get('custodian')))
    return {'entities':rows,'inventory':inventory,'imbalances':errors,'at':at,'seq':seq}
