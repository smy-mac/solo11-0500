from .store import number, require


CAPACITY_STATES = {'booked','loaded','arrived','accepted'}


def capacity(store,site,cake,day,amount=0):
    require(cake['category'] in site['categories'],'CATEGORY_BLOCKED')
    used = sum(number(r['D']) for r in store.rows('shipment') if r['site']==site['id'] and r['day']==day and r['status'] in CAPACITY_STATES)
    require(used+amount<=number(site['limit']),'RECEIVER_CAPACITY')


def book(store,p):
    cake = store.get('cake',p['cake'])
    store.expect(cake,p['expected_version'])
    site = store.get('receiver',p['site'])
    require(cake['location'] in ('plant','plant_isolation','station_isolation'),'CUSTODY_STATE')
    require(not any(r['cake']==cake['id'] and r['status'] in CAPACITY_STATES for r in store.rows('shipment')),'ALREADY_BOOKED')
    day = p['day']
    from datetime import date
    require(date.fromisoformat(day).isoformat()==day,'INVALID_DAY')
    dry = number(cake['material']['D'])
    capacity(store,site,cake,day,dry)
    store.put('shipment',p['id'],dict(cake=cake['id'],site=site['id'],config=site,day=day,D=dry,status='booked'),new=True)


def move(store,p,action):
    order = store.get('shipment',p['shipment'])
    store.expect(order,p['expected_version'])
    cake = store.get('cake',order['cake'])
    site = store.get('receiver',order['site'])
    old = order['status']
    require(bool(p['witness']),'MISSING_EVIDENCE')
    if action=='load':
        require(old=='booked' and cake['location'] in ('plant','plant_isolation') and cake['custodian']=='plant','CUSTODY_STATE')
        require(p['at'][:10]==order['day'],'SHIPMENT_DAY')
        capacity(store,site,cake,order['day'])
        require(bool(p['carrier']),'MISSING_CARRIER')
        updates = dict(status='loaded',carrier=p['carrier'])
        location,custodian = 'transit',p['carrier']
    else:
        require(cake['custodian']==order.get('carrier'),'CUSTODY_STATE')
        if action=='arrive':
            require(old=='loaded' and cake['location']=='transit','CUSTODY_STATE')
            updates = dict(status='arrived')
            location,custodian = 'inspection',order['carrier']
        else:
            require(old=='arrived' and cake['location']=='inspection','CUSTODY_STATE')
            if action=='accept':
                capacity(store,site,cake,order['day'])
                require(p['at'][:10]==order['day'],'SHIPMENT_DAY')
                updates = dict(status='accepted')
                location,custodian = 'received',site['id']
            else:
                require(bool(p['reason']),'MISSING_REASON')
                updates = dict(status='rejected',reason=p['reason'])
                location,custodian = 'station_isolation',order['carrier']
    store.put('cake',cake['id'],dict(cake,location=location,custodian=custodian,site=site['id']))
    store.put('shipment',order['id'],dict(order,**updates))
    store.put('transport',p['id'],dict(shipment=order['id'],action=action,from_location=cake['location'],from_custodian=cake['custodian'],location=location,custodian=custodian,witness=p['witness'],reason=p.get('reason')),new=True)


def relocate(store,p):
    cake = store.get('cake',p['cake'])
    store.expect(cake,p['expected_version'])
    require(cake['location']=='station_isolation' and bool(p['witness']),'CUSTODY_STATE')
    destination = p['destination']
    if destination=='plant_isolation':
        location,custodian = destination,'plant'
    else:
        order = store.get('shipment',destination)
        require(order['cake']==cake['id'] and order['status']=='booked' and p['at'][:10]==order['day'],'CUSTODY_STATE')
        capacity(store,store.get('receiver',order['site']),cake,order['day'])
        location,custodian = 'transit',p['carrier']
        require(bool(custodian),'MISSING_CARRIER')
        store.put('shipment',order['id'],dict(order,status='loaded',carrier=custodian))
    store.put('cake',cake['id'],dict(cake,location=location,custodian=custodian))
    store.put('transport',p['id'],dict(cake=cake['id'],action='relocate',destination=destination,from_custodian=cake['custodian'],location=location,custodian=custodian,witness=p['witness']),new=True)
