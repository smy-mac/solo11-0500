from datetime import datetime, timedelta
from itertools import groupby
from .material import total
from .reservoir import tank_gate
from .store import clock, number, require

USES = ('road','cooling')
INDICATORS = ('B','I','D')


def rule_at(store,use,at):
    require(use in USES,'UNKNOWN_USE')
    rules = [r for r in store.rows('rule') if r['use']==use and r['effective']<=at]
    return max(rules,key=lambda r:r['effective'],default=None)


def concentrations(p):
    require(set(p)==set(INDICATORS),'INCOMPLETE_SAMPLE')
    return {k:number(v) for k,v in p.items()}


def sample(store,p):
    tank = store.get('tank',p['tank'])
    store.expect(tank,p['expected_version'])
    dual = bool(tank.get('dual_check'))
    if dual:
        require(bool(p.get('laboratory')) and bool(p.get('analyzer')),'MISSING_EVIDENCE')
    contact = store.get('contact',p['contact'])
    sampled = clock(p['sampled'])
    original_at = store.at
    try:
        store.at = sampled
        contents = store.get('tank',tank['id'],True)
    finally:
        store.at = original_at
    require(contents and contact['tank']==tank['id'] and contact['generation']==p['generation']==contents['generation'] and contact['end']<=sampled<=p['received_at'] and total(contents['parts'].values())['water']>0,'SAMPLE_SCOPE')
    require(bool(p['method']) and bool(p['sampler']),'MISSING_EVIDENCE')
    rules = p['rules']
    require(bool(rules) and len(set(rules))==len(rules),'RULE_SCOPE')
    for rule in rules:
        store.get('rule',rule)
    body = dict(tank=tank['id'],generation=p['generation'],contact=contact['id'],sampled=sampled,received=p['received_at'],method=p['method'],sampler=p['sampler'],rules=rules,values=concentrations(p['values']),root=p['id'],parent=None,withdrawn=False)
    if dual:
        body.update(laboratory=p['laboratory'],analyzer=p['analyzer'])
    store.put('sample',p['id'],body,new=True,evidence=True)


def meets(sample,rule):
    return all(number(sample['values'][k])<=number(rule['limits'][k]) for k in INDICATORS)


def independent_pairs(reports):
    """两份报告实验室与分析仪均不同才构成独立复核对。"""
    pairs = []
    ordered = sorted(reports,key=lambda r:r['id'])
    for i,left in enumerate(ordered):
        for right in ordered[i+1:]:
            if left['laboratory']!=right['laboratory'] and left['analyzer']!=right['analyzer']:
                pairs.append([left['id'],right['id']])
    return sorted(pairs)


def report_credential(row):
    """冻结进凭据的报告快照，足以离线复核独立性与采信结论。"""
    return {'sample':row['id'],'laboratory':row['laboratory'],'analyzer':row['analyzer'],'sampled':row['sampled'],'contact':row['contact'],'rules':list(row['rules']),'values':dict(row['values'])}


def minutes(start,end):
    delta = datetime.fromisoformat(end)-datetime.fromisoformat(start)
    micros = delta//timedelta(microseconds=1)
    from fractions import Fraction
    return Fraction(micros,60_000_000)


def dual_decision(store,tank,use,at,ignore_hold=False):
    """双检放行：只看最新采样时点的现存有效报告，不回退更老一轮。"""
    rule = rule_at(store,use,at)
    if not rule:
        return {'code':'RULE_NOT_CONFIGURED'}
    scope = {'rule':rule['id'],'rule_version':rule['version'],'generation':tank['generation'],'dual_check':True}
    gate = tank_gate(store,tank)
    if gate:
        return dict(scope,code=gate)
    if tank.get('isolation') or (tank.get('quality_hold') and not ignore_hold):
        return dict(scope,code='ISOLATED')
    if not total(tank['parts'].values())['water']:
        return dict(scope,code='EMPTY_TANK')
    rows = [r for r in store.rows('sample') if r['tank']==tank['id'] and r['generation']==tank['generation']]
    parents = {r['parent'] for r in rows}
    candidates = [r for r in rows if r['id'] not in parents and r['sampled']<=at]
    if not candidates:
        return dict(scope,code='MISSING_EVIDENCE')
    latest = max(r['sampled'] for r in candidates)
    group = [r for r in candidates if r['sampled']==latest]
    matching = [r for r in group if rule['id'] in r['rules']]
    if not matching:
        return dict(scope,code='RULE_SAMPLE_MISMATCH')
    active = [r for r in matching if not r['withdrawn']]
    if not active:
        return dict(scope,code='SAMPLE_WITHDRAWN')
    eligible = []
    for r in active:
        contact = store.get('contact',r['contact'],True)
        if not contact or minutes(contact['start'],contact['end'])<number(rule['contact']):
            continue
        if minutes(r['sampled'],at)>number(rule['valid']):
            continue
        eligible.append(r)
    if not eligible:
        if any(minutes(r['sampled'],at)>number(rule['valid']) for r in active):
            return dict(scope,code='SAMPLE_EXPIRED',sampled=latest)
        return dict(scope,code='CONTACT_TOO_SHORT')
    passing = [r for r in eligible if meets(r,rule)]
    failing = [r for r in eligible if not meets(r,rule)]
    if failing:
        # 有效报告对该用途的达标结论有分歧（或一致不合格）：停用，不得挑报告绕过。
        return dict(scope,code='CONFLICTING_SAMPLES' if passing else 'QUALITY_LIMIT',sampled=latest)
    pairs = independent_pairs(passing)
    if not pairs:
        return dict(scope,code='INDEPENDENT_REVIEW_MISSING',sampled=latest)
    reports = [report_credential(r) for r in sorted(passing,key=lambda r:r['id'])]
    return dict(scope,code='QUALIFIED',sampled=latest,reports=reports,independent_pairs=pairs)


def decision(store,tank,use,at,ignore_hold=False):
    if tank.get('dual_check'):
        return dual_decision(store,tank,use,at,ignore_hold)
    rule = rule_at(store,use,at)
    if not rule:
        return {'code':'RULE_NOT_CONFIGURED'}
    scope = {'rule':rule['id'],'rule_version':rule['version'],'generation':tank['generation']}
    gate = tank_gate(store,tank)
    if gate:
        return dict(scope,code=gate)
    if tank.get('isolation') or (tank.get('quality_hold') and not ignore_hold):
        return dict(scope,code='ISOLATED')
    if not total(tank['parts'].values())['water']:
        return dict(scope,code='EMPTY_TANK')
    rows = [r for r in store.rows('sample') if r['tank']==tank['id'] and r['generation']==tank['generation']]
    parents = {r['parent'] for r in rows}
    candidates = [r for r in rows if r['id'] not in parents and r['sampled']<=at]
    candidates.sort(key=lambda r:r['sampled'],reverse=True)
    for _,group in groupby(candidates,key=lambda r:r['sampled']):
        group = list(group)
        matching = [r for r in group if rule['id'] in r['rules']]
        if not matching:
            return dict(scope,code='RULE_SAMPLE_MISMATCH')
        active = [r for r in matching if not r['withdrawn']]
        if not active:
            return dict(scope,code='SAMPLE_WITHDRAWN')
        profiles = {tuple(number(r['values'][k]) for k in INDICATORS) for r in active}
        if len(profiles)>1:
            return dict(scope,code='CONFLICTING_SAMPLES')
        evidence = []
        for r in active:
            contact = store.get('contact',r['contact'],True)
            if contact and minutes(contact['start'],contact['end'])>=number(rule['contact']):
                evidence.append(r)
        if not evidence:
            return dict(scope,code='CONTACT_TOO_SHORT')
        latest = min(evidence,key=lambda r:r['id'])
        if minutes(latest['sampled'],at)>number(rule['valid']):
            return dict(scope,code='SAMPLE_EXPIRED',sample=latest['id'])
        return dict(scope,code='QUALIFIED' if meets(latest,rule) else 'QUALITY_LIMIT',sample=latest['id'])
    return dict(scope,code='MISSING_EVIDENCE')


def current_leaves(store):
    rows = store.rows('sample')
    parents = {r['parent'] for r in rows}
    return {r['root']:r for r in rows if r['id'] not in parents}


def recheck_dual_take(store,take,leaves):
    """只沿签发凭据内的报告根链核对；后来入账的同轮报告不得补入凭据。"""
    rule = store.get('rule',take['rule'])
    supporting = []
    per_report = []
    for cred in take['reports']:
        leaf = leaves.get(cred['sample'])
        # 凭据外的更正（如根被其他链替换）也按失联处理：只能沿自己的链。
        ok = bool(leaf) and not leaf['withdrawn'] and meets(leaf,rule)
        per_report.append(dict(sample=cred['sample'],laboratory=cred['laboratory'],analyzer=cred['analyzer'],root=cred['sample'],leaf=(leaf['id'] if leaf else None),qualified=ok))
        if ok:
            supporting.append(leaf)
    pairs = independent_pairs(supporting)
    return dict(pairs=pairs,supported=bool(pairs),reports=per_report)


def correct(store,p):
    from .delivery import invalidate
    old = store.get('sample',p['sample'])
    store.expect(old,p['expected_version'])
    require(not any(r['parent']==old['id'] for r in store.rows('sample')),'NOT_CURRENT_LEAF')
    require(p['tank']==old['tank'] and p['generation']==old['generation'] and clock(p['sampled'])==old['sampled'] and p['received_at']>=old['received'],'SAMPLE_SCOPE')
    tank = store.get('tank',old['tank'])
    before = {use:decision(store,tank,use,p['at'],True) for use in USES}
    revoked = bool(p.get('reason'))
    require(revoked != ('values' in p),'INVALID_CORRECTION')
    revised = dict(old,received=p['received_at'],parent=old['id'],withdrawn=revoked,reason=p.get('reason'),values=old['values'] if revoked else concentrations(p['values']),operator=p['actor'])
    store.put('sample',p['id'],revised,new=True,evidence=True)
    leaves = current_leaves(store)
    for take in store.rows('take'):
        if take['tank']!=tank['id']:
            continue
        if take.get('dual_check'):
            if not any(c['sample']==old['root'] for c in take['reports']):
                continue  # 报告不在该笔交水冻结的凭据内，不能补写成当时依据
            check = recheck_dual_take(store,take,leaves)
            ident = p['id']+'/'+take['id']
            store.put('reassessment',ident,dict(take=take['id'],correction=p['id'],rule=take['rule'],use=take['use'],dual_check=True,qualified=check['supported'],surviving_pairs=check['pairs'],reports=check['reports']),new=True)
            if not check['supported'] and not store.get('case',take['id'],True):
                credential = {'rule':take['rule'],'rule_version':take['rule_version'],'sampled':take['sampled'],'reports':take['reports'],'independent_pairs':take['independent_pairs']}
                store.put('case',take['id'],dict(take=take['id'],user=take['user'],use=take['use'],water=take['water'],parts=take['parts'],rule=take['rule'],correction=p['id'],credential=credential,status='open'),new=True)
            continue
        cited = store.get('sample',take['sample'])
        if cited['root']!=old['root']:
            continue
        rule = store.get('rule',take['rule'])
        good = not revoked and meets(revised,rule)
        ident = p['id']+'/'+take['id']
        store.put('reassessment',ident,dict(take=take['id'],correction=p['id'],rule=rule['id'],use=take['use'],qualified=good),new=True)
        if not good and not store.get('case',take['id'],True):
            store.put('case',take['id'],dict(take=take['id'],user=take['user'],use=take['use'],water=take['water'],parts=take['parts'],original_sample=take['sample'],rule=take['rule'],correction=p['id'],status='open'),new=True)
    after = {use:decision(store,tank,use,p['at'],True) for use in USES}
    if tank.get('dual_check'):
        # 双检罐：按用途分别裁决，只作废放行结论翻负的用途；冷却等仍合格用途的承诺保留。
        for use in USES:
            if before[use]['code']=='QUALIFIED' and after[use]['code']!='QUALIFIED':
                invalidate(store,tank['id'],'QUALITY_CORRECTION',use=use)
    elif any(before[u]['code']=='QUALIFIED' and after[u]['code']!='QUALIFIED' and before[u].get('sample')==old['id'] for u in USES):
        store.put('tank',tank['id'],dict(tank,quality_hold=p['id'],hold_received=p['received_at']))
        invalidate(store,tank['id'],'QUALITY_CORRECTION')
    return {'decisions':after}


def retest(store,p):
    tank = store.get('tank',p['tank'])
    require(bool(tank.get('quality_hold')) and clock(p['sampled'])>tank['hold_received'],'RETEST_SCOPE')
    sample(store,p)
    results = {u:decision(store,tank,u,p['at'],True) for u in USES}
    if not tank.get('isolation') and any(r['code']=='QUALIFIED' and r.get('sample')==p['id'] for r in results.values()):
        store.put('tank',tank['id'],dict(tank,quality_hold=None))
    return {'decisions':results}
