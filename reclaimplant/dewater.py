from .material import moisture, scale, total, vector, wet
from .store import number, require


def start(store,p):
    raw = store.get('raw',p['raw'])
    store.expect(raw,p['expected_version'])
    machine = store.get('machine',p['machine'])
    drug = store.get('drug',p['drug'])
    active = [r for r in store.rows('job') if r['status'] in ('running','paused')]
    require(not any(r['machine']==machine['id'] for r in active),'MACHINE_BUSY')
    require(raw['category'] in machine['categories'],'CATEGORY_BLOCKED')
    amount, allowance = number(p['wet']),number(p['allowance'])
    require(0<amount<=number(machine['max_wet']),'MACHINE_LIMIT')
    require(amount+sum(number(r['wet_left']) for r in active if r['raw']==raw['id'])<=wet(raw['remaining']),'INSUFFICIENT_AVAILABLE')
    require(allowance+sum(number(r['drug_left']) for r in active if r['drug']==drug['id'])<=number(drug['stock']),'INSUFFICIENT_DRUG')
    require(allowance>=amount/1000*number(machine['min_dose']),'DOSE_LIMIT')
    store.put('job',p['id'],dict(raw=raw['id'],machine=machine['id'],drug=drug['id'],config=machine,drug_version=drug['version'],wet_left=amount,drug_left=allowance,status='running',authorization=p['id']),new=True)


def confirm(store,p):
    job = store.get('job',p['job'])
    store.expect(job,p['expected_version'])
    require(job['status']=='running' and job['authorization']==p['authorization'],'AUTHORIZATION_INACTIVE')
    machine = store.get('machine',job['machine'])
    require(machine['version']==job['config']['version'],'RESOURCE_VERSION_CHANGED')
    raw = store.get('raw',job['raw'])
    drug = store.get('drug',job['drug'])
    amount,dose = number(p['wet']),number(p['dose'])
    require(0<amount<=min(wet(raw['remaining']),number(job['wet_left'])),'COMMITMENT_EXCEEDED')
    require(amount/1000*number(machine['min_dose'])<=dose<=min(amount/1000*number(machine['max_dose']),number(job['drug_left']),number(drug['stock'])),'DOSE_LIMIT')
    ratio = amount/wet(raw['remaining'])
    incoming = scale(raw['remaining'],ratio)
    cake,filtrate,loss = (vector(p[k]) for k in ('cake','filtrate','loss'))
    require(incoming==total([cake,filtrate,loss]),'MATERIAL_BALANCE')
    require(filtrate['D']==0 and bool(p['loss_reason']),'INVALID_OUTPUT')
    sealed = None
    if p.get('packages') is not None:
        require(isinstance(p['packages'],list) and p['packages'],'INVALID_PACKAGE')
        sealed = []
        for entry in p['packages']:
            require(isinstance(entry,dict) and not (entry.keys()-{'seal','material'}),'INVALID_PACKAGE')
            require(isinstance(entry.get('seal'),str) and bool(entry['seal']),'INVALID_PACKAGE')
            material = vector(entry.get('material') or {})
            require(material['D']>0,'INVALID_PACKAGE')
            sealed.append((entry['seal'],material))
        require(total([material for _,material in sealed])==cake,'MATERIAL_BALANCE')
    remaining = scale(raw['remaining'],1-ratio)
    store.put('raw',raw['id'],dict(raw,remaining=remaining,moisture=moisture(remaining)))
    store.put('drug',drug['id'],dict(drug,stock=number(drug['stock'])-dose))
    store.put('job',job['id'],dict(job,wet_left=number(job['wet_left'])-amount,drug_left=number(job['drug_left'])-dose))
    store.identity(p['cake_id'],'segment')
    body = dict(segment=p['id'],category=raw['category'],material=cake,location='plant',custodian='plant')
    if sealed is not None:
        body['packages'] = [seal for seal,_ in sealed]
    store.put('cake',p['cake_id'],body,new=True)
    for seal,material in sealed or []:
        store.identity(seal,'segment')
        store.put('package',seal,dict(cake=p['cake_id'],segment=p['id'],category=raw['category'],material=material,location='plant',custodian='plant'),new=True)
    store.identity(p['filtrate_id'],'segment')
    store.put('influent',p['filtrate_id'],dict(source='filtrate',segment=p['id'],start=p['at'],end=p['at'],original=filtrate,remaining=filtrate,status='pending'),new=True)
    store.put('segment',p['id'],dict(job=job['id'],raw=raw['id'],authorization=job['authorization'],input=incoming,wet=amount,dose=dose,cake=p['cake_id'],filtrate=p['filtrate_id'],loss=loss,loss_reason=p['loss_reason']),new=True)


def change(store,p,action):
    job = store.get('job',p['job'])
    store.expect(job,p['expected_version'])
    allowed = {'pause':('running',),'resume':('paused',),'close':('running','paused')}
    require(job['status'] in allowed[action],'JOB_STATE')
    if action=='resume':
        machine = store.get('machine',job['machine'])
        drug = store.get('drug',job['drug'])
        raw = store.get('raw',job['raw'])
        store.expect(machine,p['machine_version'])
        store.expect(drug,p['drug_version'])
        require(bool(p['repair']) and 0<number(job['wet_left'])<=min(wet(raw['remaining']),number(machine['max_wet'])) and number(job['drug_left'])<=number(drug['stock']) and raw['category'] in machine['categories'],'RESUME_GATE')
        job.update(config=machine,authorization=p['id'],repair=p['repair'],drug_version=drug['version'])
    if action=='close':
        job.update(released_wet=job['wet_left'],released_drug=job['drug_left'],wet_left=0,drug_left=0)
    store.put('job',job['id'],dict(job,status={'pause':'paused','resume':'running','close':'closed'}[action]))
