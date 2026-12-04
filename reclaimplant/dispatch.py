from fractions import Fraction
from .store import number, require


CAPACITY_STATES = {'booked','loaded','arrived','accepted'}
INFLIGHT_STATES = {'booked','loaded','arrived'}


def occupied(store,site,day,exclude=None):
    return sum(number(r['D']) for r in store.rows('shipment') if r['site']==site['id'] and r['day']==day and r['status'] in CAPACITY_STATES and r['id']!=exclude)


def capacity(store,site,category,day,amount=0):
    require(category in site['categories'],'CATEGORY_BLOCKED')
    require(occupied(store,site,day)+amount<=number(site['limit']),'RECEIVER_CAPACITY')


def packages_of(store,cake):
    return [r for r in store.rows('package') if r['cake']==cake['id']]


def shipments(store,states,**criteria):
    return [r for r in store.rows('shipment') if r['status'] in states and all(r.get(k)==v for k,v in criteria.items())]


def booking_day(p):
    day = p['day']
    from datetime import date
    require(date.fromisoformat(day).isoformat()==day,'INVALID_DAY')
    return day


def select_seals(candidates,available):
    # 稳定默认做法：先让可交接的干固体最多，其次签收件数最多，再按封签字典序取定。
    ordered = sorted(candidates,key=lambda r:(-number(r['material']['D']),r['id']))
    suffix = [Fraction(0)]*(len(ordered)+1)
    for index in range(len(ordered)-1,-1,-1):
        suffix[index] = suffix[index+1]+number(ordered[index]['material']['D'])
    best = [Fraction(0),()]

    def walk(index,dry,picked):
        if dry>available or dry+suffix[index]<best[0]:
            return
        if index==len(ordered):
            chosen = tuple(sorted(picked))
            if (dry,len(chosen))>(best[0],len(best[1])) or (dry,len(chosen))==(best[0],len(best[1])) and chosen<best[1]:
                best[0],best[1] = dry,chosen
            return
        walk(index+1,dry,picked)
        walk(index+1,dry+number(ordered[index]['material']['D']),picked+(ordered[index]['id'],))

    walk(0,Fraction(0),())
    return best[1]


def book(store,p):
    seal = p.get('package')
    require((p.get('cake') is None)!=(seal is None),'INVALID_FIELDS')
    if seal is None:
        cake = store.get('cake',p['cake'])
        store.expect(cake,p['expected_version'])
        site = store.get('receiver',p['site'])
        require(cake['location'] in ('plant','plant_isolation','station_isolation'),'CUSTODY_STATE')
        require(not shipments(store,CAPACITY_STATES,cake=cake['id']),'ALREADY_BOOKED')
        day = booking_day(p)
        if cake.get('packages') is not None:
            for part in packages_of(store,cake):
                require(part['location']==cake['location'] and part['custodian']==cake['custodian'],'CUSTODY_STATE')
        dry = number(cake['material']['D'])
        capacity(store,site,cake['category'],day,dry)
        store.put('shipment',p['id'],dict(cake=cake['id'],site=site['id'],config=site,day=day,D=dry,status='booked'),new=True)
        return
    unit = store.get('package',seal)
    store.expect(unit,p['expected_version'])
    site = store.get('receiver',p['site'])
    require(unit['location'] in ('plant_isolation','station_isolation'),'CUSTODY_STATE')
    require(not shipments(store,INFLIGHT_STATES,package=seal),'ALREADY_BOOKED')
    require(not [r for r in shipments(store,INFLIGHT_STATES,cake=unit['cake']) if r.get('package') is None],'ALREADY_BOOKED')
    day = booking_day(p)
    dry = number(unit['material']['D'])
    capacity(store,site,unit['category'],day,dry)
    store.put('shipment',p['id'],dict(cake=unit['cake'],package=seal,site=site['id'],config=site,day=day,D=dry,status='booked'),new=True)


def accept_sealed(store,p,order,site,cake,packages):
    submitted = p.get('seals')
    require(isinstance(submitted,list) and submitted and all(isinstance(s,str) and s for s in submitted),'MISSING_SEALS')
    carrier = order.get('carrier')
    require(all(part['location']=='inspection' and part['custodian']==carrier for part in packages),'CUSTODY_STATE')
    available = number(site['limit'])-occupied(store,site,order['day'],exclude=order['id'])
    candidates = [part for part in packages if part['category'] in site['categories']]
    chosen = select_seals(candidates,available)
    require(bool(chosen) and set(submitted)==set(chosen),'SEAL_SELECTION')
    for part in packages:
        if part['id'] in chosen:
            store.put('package',part['id'],dict(part,location='received',custodian=site['id'],site=site['id']))
        else:
            store.put('package',part['id'],dict(part,location='station_isolation',custodian=carrier,site=site['id']))
    store.put('cake',cake['id'],dict(cake,location='distributed',custodian=None,site=site['id']))
    signed = sum(number(part['material']['D']) for part in packages if part['id'] in chosen)
    store.put('shipment',order['id'],dict(order,status='accepted',D=signed,seals=list(chosen)))
    store.put('transport',p['id'],dict(shipment=order['id'],action='accept',from_location=cake['location'],from_custodian=cake['custodian'],location='received',custodian=site['id'],witness=p['witness'],reason=None,seals=list(chosen)),new=True)
    return {'seals':list(chosen)}


def move(store,p,action):
    order = store.get('shipment',p['shipment'])
    store.expect(order,p['expected_version'])
    site = store.get('receiver',order['site'])
    old = order['status']
    require(bool(p['witness']),'MISSING_EVIDENCE')
    seal = order.get('package')
    cake = store.get('cake',order['cake']) if seal is None else None
    unit = cake if seal is None else store.get('package',seal)
    followers = packages_of(store,cake) if cake is not None and cake.get('packages') is not None else []
    if action=='load':
        require(old=='booked' and unit['location'] in ('plant','plant_isolation') and unit['custodian']=='plant','CUSTODY_STATE')
        require(p['at'][:10]==order['day'],'SHIPMENT_DAY')
        capacity(store,site,unit['category'],order['day'])
        require(bool(p['carrier']),'MISSING_CARRIER')
        updates = dict(status='loaded',carrier=p['carrier'])
        location,custodian = 'transit',p['carrier']
    else:
        require(unit['custodian']==order.get('carrier'),'CUSTODY_STATE')
        if action=='arrive':
            require(old=='loaded' and unit['location']=='transit','CUSTODY_STATE')
            updates = dict(status='arrived')
            location,custodian = 'inspection',order['carrier']
        else:
            require(old=='arrived' and unit['location']=='inspection','CUSTODY_STATE')
            if action=='accept':
                require(p['at'][:10]==order['day'],'SHIPMENT_DAY')
                if seal is None and cake.get('packages') is not None:
                    return accept_sealed(store,p,order,site,cake,followers)
                require(p.get('seals') is None,'SEAL_SELECTION')
                capacity(store,site,unit['category'],order['day'])
                updates = dict(status='accepted')
                location,custodian = 'received',site['id']
            else:
                require(bool(p['reason']),'MISSING_REASON')
                updates = dict(status='rejected',reason=p['reason'])
                location,custodian = 'station_isolation',order['carrier']
    store.put('cake' if seal is None else 'package',unit['id'],dict(unit,location=location,custodian=custodian,site=site['id']))
    for part in followers:
        store.put('package',part['id'],dict(part,location=location,custodian=custodian,site=site['id']))
    store.put('shipment',order['id'],dict(order,**updates))
    record = dict(shipment=order['id'],action=action,from_location=unit['location'],from_custodian=unit['custodian'],location=location,custodian=custodian,witness=p['witness'],reason=p.get('reason'))
    if seal is not None:
        record['package'] = seal
    store.put('transport',p['id'],record,new=True)


def relocate(store,p):
    seal = p.get('package')
    require((p.get('cake') is None)!=(seal is None),'INVALID_FIELDS')
    if seal is not None:
        unit = store.get('package',seal)
        store.expect(unit,p['expected_version'])
        require(unit['location']=='station_isolation' and bool(p['witness']),'CUSTODY_STATE')
        destination = p['destination']
        if destination=='plant_isolation':
            location,custodian = destination,'plant'
        else:
            order = store.get('shipment',destination)
            require(order.get('package')==seal and order['status']=='booked' and p['at'][:10]==order['day'],'CUSTODY_STATE')
            capacity(store,store.get('receiver',order['site']),unit['category'],order['day'])
            location,custodian = 'transit',p['carrier']
            require(bool(custodian),'MISSING_CARRIER')
            store.put('shipment',order['id'],dict(order,status='loaded',carrier=custodian))
        store.put('package',unit['id'],dict(unit,location=location,custodian=custodian))
        store.put('transport',p['id'],dict(cake=unit['cake'],package=seal,action='relocate',destination=destination,from_custodian=unit['custodian'],location=location,custodian=custodian,witness=p['witness']),new=True)
        return
    cake = store.get('cake',p['cake'])
    store.expect(cake,p['expected_version'])
    require(cake['location']=='station_isolation' and bool(p['witness']),'CUSTODY_STATE')
    followers = packages_of(store,cake) if cake.get('packages') is not None else []
    for part in followers:
        require(part['location']==cake['location'] and part['custodian']==cake['custodian'],'CUSTODY_STATE')
    destination = p['destination']
    if destination=='plant_isolation':
        location,custodian = destination,'plant'
    else:
        order = store.get('shipment',destination)
        require(order['cake']==cake['id'] and order.get('package') is None and order['status']=='booked' and p['at'][:10]==order['day'],'CUSTODY_STATE')
        capacity(store,store.get('receiver',order['site']),cake['category'],order['day'])
        location,custodian = 'transit',p['carrier']
        require(bool(custodian),'MISSING_CARRIER')
        store.put('shipment',order['id'],dict(order,status='loaded',carrier=custodian))
    store.put('cake',cake['id'],dict(cake,location=location,custodian=custodian))
    for part in followers:
        store.put('package',part['id'],dict(part,location=location,custodian=custodian))
    store.put('transport',p['id'],dict(cake=cake['id'],action='relocate',destination=destination,from_custodian=cake['custodian'],location=location,custodian=custodian,witness=p['witness']),new=True)
