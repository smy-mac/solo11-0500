from fractions import Fraction
from math import lcm

from .material import moisture, scale, total, vector, wet
from .store import number, require


def active_jobs(store, drug_id):
    """同一药剂上仍在运行或暂停的工单（开单承诺与盘点核量都要算上暂停单）。"""
    return [r for r in store.rows('job')
            if r['status'] in ('running', 'paused') and r['drug'] == drug_id]


def minimum_need(job, wet_amount=None):
    """留做湿泥按该单已授权最低投药率折算的最低药量（克）。"""
    if wet_amount is None:
        wet_amount = number(job['wet_left'])
    return number(wet_amount) / 1000 * number(job['config']['min_dose'])


def require_minimum_coverage(store, drug_id, stock_after, changed_job=None, wet_deduction=0):
    """扣药以后，每张未结工单剩下的湿泥所需最低药量之和不得超过当前实存。

    本次回执自己达到最低投药率只约束本单；跨工单的保底承诺由这里统一核对，
    运行单和暂停单都计入。返回逐单明细，便于回执说明退回原因。
    """
    required = Fraction(0)
    commitments = []
    for row in active_jobs(store, drug_id):
        wet_after = number(row['wet_left'])
        if changed_job is not None and row['id'] == changed_job['id']:
            wet_after -= wet_deduction
        need = wet_after / 1000 * number(row['config']['min_dose'])
        required += need
        commitments.append(dict(job=row['id'], status=row['status'],
                                wet_left=str(wet_after),
                                min_dose=str(row['config']['min_dose']),
                                need=str(need)))
    require(number(stock_after) >= required, 'COMMITMENT_SHORTAGE',
            stock=str(number(stock_after)), required=str(required), commitments=commitments)
    return required


def optimize_retained(groups, capacity):
    """在班组给出的每单切点组合中，精确求保住湿泥最多的选择。

    每个分组对应一张工单，choices 为互斥的留做选项（始终含留零）；
    选项的代价是按该单已授权最低投药率折算的药量。问题是精确 0/1（分组）
    背包：以所有有理代价的公分母放大为整数重量做动态规划，值用 Fraction
    精确比较。并列时取耗药更少的组合。返回每分组选中的选项下标。
    """
    capacity = number(capacity)
    scale = 1
    for choice_group in groups:
        for choice in choice_group:
            scale = lcm(scale, choice['cost'].denominator)
    scale = lcm(scale, capacity.denominator)
    limit = int(capacity * scale)
    # dp: 放大后的代价 -> (保住的湿泥总量, 各分组选择下标元组)
    dp = {0: (Fraction(0), ())}
    for gi, choices in enumerate(groups):
        nxt = {}
        for cost_scaled, (value, picks) in dp.items():
            for ci, choice in enumerate(choices):
                if not choice['feasible']:
                    continue
                weight = int(choice['cost'] * scale)
                new_cost = cost_scaled + weight
                if new_cost > limit:
                    continue
                new_value = value + choice['keep']
                new_picks = picks + (ci,)
                old = nxt.get(new_cost)
                if old is None or new_value > old[0]:
                    nxt[new_cost] = (new_value, new_picks)
        dp = nxt
    require(dp, 'COUNT_NO_FEASIBLE_COMBINATION')
    best_cost = max(dp, key=lambda c: (dp[c][0], -c))
    return dp[best_cost][1]


def _pick(payload, *keys, default=None):
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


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
    same_drug = [r for r in active if r['drug']==drug['id']]
    if drug.get('count_managed'):
        # 已纳入盘点管理的药剂按“最低投药率保底”核量：新开单的最低用量
        # 加上既有留做工单的最低承诺，必须仍在盘到的实存之内。
        floor = amount/1000*number(machine['min_dose']) + sum(minimum_need(r) for r in same_drug)
        require(floor<=number(drug['stock']),'INSUFFICIENT_DRUG',
                stock=str(number(drug['stock'])), required=str(floor))
    else:
        require(allowance+sum(number(r['drug_left']) for r in same_drug)<=number(drug['stock']),'INSUFFICIENT_DRUG')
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
    if drug.get('count_managed'):
        # 盘点后的实做：本单最低率达标只约束本段；扣减后必须仍能覆盖
        # 每张未结工单（含暂停单）剩余湿泥的最低药量，否则整笔退回。
        require_minimum_coverage(store, drug['id'], number(drug['stock'])-dose, job, amount)
    remaining = scale(raw['remaining'],1-ratio)
    store.put('raw',raw['id'],dict(raw,remaining=remaining,moisture=moisture(remaining)))
    store.put('drug',drug['id'],dict(drug,stock=number(drug['stock'])-dose))
    store.put('job',job['id'],dict(job,wet_left=number(job['wet_left'])-amount,drug_left=number(job['drug_left'])-dose))
    store.identity(p['cake_id'],'segment')
    store.put('cake',p['cake_id'],dict(segment=p['id'],category=raw['category'],material=cake,location='plant',custodian='plant'),new=True)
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
        basic_gate = (bool(p['repair'])
                      and 0<number(job['wet_left'])<=min(wet(raw['remaining']),number(machine['max_wet']))
                      and raw['category'] in machine['categories'])
        if drug.get('count_managed'):
            # 盘点管理后，单内额度是逐段加药的上限；复工闸门改用新机台
            # 最低率核对全部剩余承诺（含本单新配置），药不够就保持暂停。
            require(basic_gate,'RESUME_GATE')
            required = number(job['wet_left'])/1000*number(machine['min_dose'])
            for other in active_jobs(store,drug['id']):
                if other['id']!=job['id']:
                    required += minimum_need(other)
            require(required<=number(drug['stock']),'RESUME_GATE',
                    reason='DRUG_COMMITMENT_SHORTAGE', stock=str(number(drug['stock'])), required=str(required))
        else:
            require(basic_gate and number(job['drug_left'])<=number(drug['stock']),'RESUME_GATE')
        job.update(config=machine,authorization=p['id'],repair=p['repair'],drug_version=drug['version'])
    if action=='close':
        job.update(released_wet=job['wet_left'],released_drug=job['drug_left'],wet_left=0,drug_left=0)
    store.put('job',job['id'],dict(job,status={'pause':'paused','resume':'running','close':'closed'}[action]))


def count(store,p):
    """有盘点见证的药剂实存与在手工单重新核量，整笔原子入账。

    请求关键字段：
      drug            被盘点的药剂实体 id（当前药剂版本）
      expected_version 现场读到的药剂版本（乐观锁，过期盘点退回重核）
      witness         盘点见证（必填）
      stock           盘到的实存药量（克）
      cuts            每张受影响未结工单的切点组合：[{"job": 工单id, "keep": 可留做湿泥克数}]
                      每张单的可选组合恒为 {留零, keep}；keep 为班组按可停机位置
                      给出的切点留做量，不得超过该单尚未实做的 wet_left。
    系统按各单已授权最低投药率把留做量折算为保底药量，在单内未用额度与
    盘到实存的双重约束下求保住湿泥最多的组合，并把新实存、各单保留量和
    撤销量一起入账。默认浮动余量策略为 shared：最低承诺之外的余量公用，
    由先收到合格实做回执的工单按 confirm 的全局保底核对使用。
    """
    drug_id = _pick(p,'drug','drug_id')
    require(isinstance(drug_id,str) and bool(drug_id),'INVALID_FIELDS',field='drug')
    drug = store.get('drug',drug_id)
    version = p.get('drug_version')
    if version is None:
        version = p['expected_version']
    store.expect(drug,version)
    witness = _pick(p,'witness','count_witness','proof','witnessed_by','evidence')
    require(isinstance(witness,str) and bool(witness.strip()),'MISSING_EVIDENCE',field='witness')
    stock = number(_pick(p,'stock','actual_stock','counted_stock','actual','counted'))
    require(stock>=0,'NEGATIVE_NUMBER',field='stock')
    raw_cuts = _pick(p,'cuts','cut','items','reports','counts','jobs','allocations',default=[])
    if isinstance(raw_cuts,dict):
        # 紧凑形态：{工单id: 切点留做量}
        raw_cuts = [dict(job=job_id,keep=amount) for job_id,amount in raw_cuts.items()]
    require(isinstance(raw_cuts,list) and raw_cuts,'INVALID_FIELDS',field='cuts')

    entries = []
    seen = set()
    for index,cut in enumerate(raw_cuts):
        if isinstance(cut,(list,tuple)) and len(cut)==2:
            cut = dict(job=cut[0],keep=cut[1])
        require(isinstance(cut,dict),'INVALID_FIELDS',field=f'cuts[{index}]')
        job_id = _pick(cut,'job','job_id','order')
        require(isinstance(job_id,str) and bool(job_id),'INVALID_FIELDS',field=f'cuts[{index}].job')
        require(job_id not in seen,'COUNT_DUPLICATE_JOB',job=job_id)
        seen.add(job_id)
        job = store.get('job',job_id)
        require(job['status'] in ('running','paused'),'COUNT_JOB_NOT_OPEN',job=job_id,status=job['status'])
        require(job['drug']==drug_id,'COUNT_DRUG_MISMATCH',job=job_id,drug=job['drug'],job_drug=job['drug'])
        wet_left = number(job['wet_left'])
        rate = number(job['config']['min_dose'])
        cap = number(job['drug_left'])

        candidate_amounts = []
        extra = _pick(cut,'options','amounts','choices')
        if isinstance(extra,list) and extra:
            candidate_amounts = [number(v) for v in extra]
        else:
            keep = _pick(cut,'keep','keep_wet','retain','retained','retained_wet','wet','amount','cut','wet_left')
            require(keep is not None,'INVALID_FIELDS',field=f'cuts[{index}].keep')
            candidate_amounts = [number(keep)]
        choices = [dict(keep=Fraction(0),cost=Fraction(0),feasible=True,kind='zero')]
        reported = []
        for amount in candidate_amounts:
            require(0<=amount<=wet_left,'COUNT_CUT_EXCEEDED',job=job_id,keep=str(amount),wet_left=str(wet_left))
            cost = amount/1000*rate
            feasible = cost<=cap
            choices.append(dict(keep=amount,cost=cost,feasible=feasible,kind='cut'))
            reported.append(str(amount))
        entries.append(dict(job=job,job_id=job_id,wet_left=wet_left,rate=rate,cap=cap,
                            choices=choices,reported=reported))

    # 未在本次切点清单中的同药剂未结工单保持原剩余量，其最低承诺固定占用实存。
    fixed = sum(minimum_need(r) for r in active_jobs(store,drug_id) if r['id'] not in seen)
    capacity = stock-fixed
    require(capacity>=0,'COUNT_COMMITMENT_EXCEEDED',stock=str(stock),fixed=str(fixed),
            hint='存在未报切点的在手工单，其最低承诺已超过盘到实存')
    picks = optimize_retained([e['choices'] for e in entries],capacity)

    allocations = []
    total_kept = total_cost = total_cancelled = Fraction(0)
    for entry,choice_index in zip(entries,picks):
        choice = entry['choices'][choice_index]
        job = entry['job']
        old_wet = entry['wet_left']
        kept = choice['keep']
        cost = choice['cost']
        cancelled = old_wet-kept
        total_kept += kept
        total_cost += cost
        total_cancelled += cancelled
        decision = 'kept' if kept>0 else 'cancelled'
        allocation = dict(job=entry['job_id'],status=job['status'],reported=entry['reported'],
                          kept=str(kept),cancelled=str(cancelled),min_dose=str(entry['rate']),
                          drug_cost=str(cost),cut_drug_cost=str(entry['choices'][1]['cost']),
                          order_drug_cap=str(entry['cap']),
                          feasible=choice['feasible'],
                          cut_feasible=bool(entry['choices'][1]['feasible']),
                          decision=decision)
        if kept==0:
            # 留零：整单未做实做的湿泥全部撤销量入账，工单关闭，原授权失效。
            store.put('job',entry['job_id'],dict(job,wet_left=0,drug_left=job['drug_left'],
                status='closed',count_id=p['id'],count_witness=witness,count_cancelled=True,
                released_wet=old_wet,released_drug=number(job['drug_left']),close_reason='count_cancelled'))
        else:
            store.put('job',entry['job_id'],dict(job,wet_left=kept,count_id=p['id'],
                count_witness=witness,count_kept=kept,count_cancelled_wet=cancelled))
        allocations.append(allocation)

    stock_before = number(drug['stock'])
    store.put('drug',drug_id,dict(drug,stock=stock,count_managed=True,count_id=p['id'],
                                  count_witness=witness,last_count_at=p['at']))
    floating = stock-total_cost-fixed
    store.put('count',p['id'],dict(
        drug=drug_id,drug_version=drug['version'],witness=witness,
        stock_before=str(stock_before),stock=str(stock),
        float_policy='shared',fixed_other_drug=str(fixed),
        cuts=[dict(job=e['job_id'],reported=e['reported'],min_dose=str(e['rate'])) for e in entries],
        allocations=allocations,total_kept=str(total_kept),total_drug=str(total_cost),
        total_cancelled=str(total_cancelled),floating=str(floating),
        optimization='exact-group-knapsack'),new=True)
    return dict(code='OK',count=p['id'],drug=drug_id,stock=str(stock),
                stock_before=str(stock_before),total_kept=str(total_kept),
                total_drug=str(total_cost),total_cancelled=str(total_cancelled),
                fixed_other_drug=str(fixed),floating=str(floating),allocations=allocations)
