from . import intake, reactor, segment
from .material import moisture, scale, vector
from .store import Refusal, number, require


def settle(store, p):
    reaction = store.get('reaction', p['reaction'])
    require(bool(p['witness']), 'MISSING_EVIDENCE')
    # 尚未结账的分段工次不能绕开见证读数另走一次普通 settle。
    open_batch = next((b for b in store.rows('settle_batch')
                       if b['reaction'] == reaction['id'] and b['status'] == 'open'), None)
    require(open_batch is None, 'SETTLEMENT_SEGMENT_OPEN')
    pool = store.get('pool', reaction['pool'])
    store.expect(pool, p['expected_version'])
    require(pool.get('unsettled') == reaction['id'], 'REACTION_ALREADY_SETTLED')
    config = store.get('separator', p['separator'])
    store.expect(config, p['separator_version'])
    h, u, w = (number(p[k]) for k in ('H', 'U', 'W'))
    waters = {k: number(p[k]) for k in ('effluent', 'return_water', 'sludge_water')}
    return book_settlement(
        store, sid=p['id'], witness=p['witness'], reaction=reaction, pool=pool,
        config=config, h=h, u=u, w=w, waters=waters,
        product_id=p['product'], raw_id=p.get('raw'), category=p['category'])


def book_settlement(store, *, sid, witness, reaction, pool, config, h, u, w,
                    waters, product_id, raw_id, category, batch_id=None,
                    raw_exists=False, product_exists=False):
    """按最后核实的数据登记二沉出口、回流、末菌量并处理异常暂停。

    普通一次交齐与分段流程的最终结账共用这一套入账规则，保证两条路径
    产生的 settlement / portions / pool 状态完全一致。
    """
    biomass = number(reaction['M']) + number(reaction['generated'])
    require(u + w <= h <= biomass, 'SOLIDS_BALANCE')
    loss = h - u - w
    flux = h / (number(config['area']) * number(config['duration']))
    output = vector(reaction['output'])
    require(sum(waters.values()) == output['water'], 'WATER_BALANCE')
    portions = {k: dict(scale(output, v / output['water']), D=d)
                for (k, v), d in zip(waters.items(), (loss, u, w))}
    require(w > 0 or not waters['sludge_water'], 'SLUDGE_WITHOUT_SOLIDS')
    source_water = {out: {source: scale(part, amount / output['water'])
                          for source, part in reaction['output_parts'].items()}
                    for out, amount in waters.items()}
    codes = []
    if flux > number(config['max_flux']):
        codes.append('FLUX_LIMIT')
    if loss > number(config['max_loss']):
        codes.append('SOLIDS_LOSS_LIMIT')
    end = biomass - w - loss
    settlement_body = dict(
        reaction=reaction['id'], pool=pool['id'], config=config, witness=witness,
        H=h, U=u, W=w, L=loss, flux=flux, end_M=end, flags=codes,
        portions=portions, source_water=source_water,
        product=product_id, raw=raw_id)
    if batch_id:
        settlement_body['batch'] = batch_id
    store.put('settlement', sid, settlement_body, new=True)
    if waters['return_water']:
        intake.add(store, store.get('equalizer', reaction['tank']), sid,
                   dict(portions['return_water'], D=0))
    store.put('return', sid, dict(pool=pool['id'], tank=reaction['tank'],
                                  material=portions['return_water']), new=True)
    if w:
        body = portions['sludge_water']
        if raw_exists:
            # 分段流程已在 W 唯一时提前登记原泥；结账只能核对，不能补发。
            raw = store.get('raw', raw_id)
            require(vector(raw['original']) == body, 'SETTLEMENT_DATA_MISMATCH',
                    entity=raw_id)
        else:
            store.identity(raw_id, 'settlement')
            store.put('raw', raw_id, dict(
                source_pool=pool['id'], settlement=sid, category=category,
                original=body, remaining=body, moisture=moisture(body)), new=True)
        store.put('waste', sid, dict(raw=raw_id, material=body), new=True)
    effluent_body = portions['effluent']
    if product_exists:
        # 产水已在 L 唯一且通量/流失门满足时提前登记为正常产水。
        product = store.get('product', product_id)
        require(vector(product['original']) == effluent_body,
                'SETTLEMENT_DATA_MISMATCH', entity=product_id)
    else:
        store.identity(product_id, 'settlement')
        store.put('product', product_id, dict(
            source_pool=pool['id'], settlement=sid,
            original=effluent_body, remaining=effluent_body,
            abnormal=bool(codes), recovery=bool(reaction['recovery']),
            released=not reaction['recovery'], location='buffer'), new=True)
    store.put('pool', pool['id'], dict(
        pool, M=end, previous=dict(M=end, W=w, L=loss), unsettled=None,
        paused=pool['paused'] or bool(codes), last_settlement=sid,
        pause_basis=sid if codes else pool.get('pause_basis')))
    if codes:
        from .delivery import invalidate
        for tank in store.rows('tank'):
            if any(number(m['water']) > 0 and
                   store.get('product', i)['source_pool'] == pool['id']
                   for i, m in tank['parts'].items()):
                invalidate(store, tank['id'], 'PRODUCTION_PAUSED')
    return {'code': codes[0] if codes else 'OK', 'flags': codes,
            'flux': flux, 'loss': loss, 'end_M': end}


def _load_batch_context(store, p, *, expect_version=True):
    batch = store.get('settle_batch', p['batch'])
    if expect_version:
        store.expect(batch, p['expected_version'])
    reaction = store.get('reaction', batch['reaction'])
    pool = store.get('pool', batch['pool'])
    return batch, reaction, pool


def _evaluation(batch, extra_spans=()):
    spans = segment.spans_from_evidence(batch.get('evidence')) + list(extra_spans)
    biomass = number(batch['biomass'])
    try:
        ranges = segment.evaluate(spans, biomass)
    except segment.Unsolvable as exc:
        raise Refusal('WITNESS_CONFLICT', reason=str(exc))
    gates = segment.gate_summary(ranges, batch['config'])
    return spans, ranges, gates


def _release_raw(store, batch, pool, ranges, gates):
    """W 联合唯一且为正时，按冻结排泥水量与 W 登记原泥（仅一次）。"""
    if batch.get('raw_released') or not gates['W']['ready']:
        return False
    w = ranges['W'][0]
    output = vector(store.get('reaction', batch['reaction'])['output'])
    sludge_water = number(batch['waters']['sludge_water'])
    body = dict(scale(output, sludge_water / output['water']), D=w)
    raw_id = batch['raw']
    store.identity(raw_id, 'settlement')
    store.put('raw', raw_id, dict(
        source_pool=pool['id'], settlement=batch['id'], batch=batch['id'],
        category=batch['category'], original=body, remaining=body,
        moisture=moisture(body), early_released=True), new=True)
    batch['raw_released'] = True
    batch['raw_W'] = str(w)
    return True


def _release_product(store, batch, pool, reaction, ranges, gates):
    """L 唯一且全部可能 H 满足通量上限、L 满足流失上限时，提前登记正常产水。"""
    if batch.get('product_released') or not gates['L']['ready']:
        return False
    l = ranges['L'][0]
    output = vector(reaction['output'])
    effluent_water = number(batch['waters']['effluent'])
    body = dict(scale(output, effluent_water / output['water']), D=l)
    product_id = batch['product']
    store.identity(product_id, 'settlement')
    store.put('product', product_id, dict(
        source_pool=pool['id'], settlement=batch['id'], batch=batch['id'],
        original=body, remaining=body, abnormal=False,
        recovery=bool(reaction['recovery']),
        released=not reaction['recovery'], location='buffer',
        early_released=True), new=True)
    batch['product_released'] = True
    batch['product_L'] = str(l)
    return True


def _state_receipt(batch, ranges, gates):
    return {'ranges': segment.ranges_json(ranges), 'gates': gates,
            'advice': segment.recommend(batch, gates)}


def settle_open(store, p):
    """初次登记分段二沉：锁定工次/配置版/水量/类别/预定身份，并收下首份区间见证。"""
    reaction = store.get('reaction', p['reaction'])
    require(bool(p['witness']), 'MISSING_EVIDENCE')
    pool = store.get('pool', reaction['pool'])
    store.expect(pool, p['expected_version'])
    require(pool.get('unsettled') == reaction['id'], 'REACTION_ALREADY_SETTLED')
    config = store.get('separator', p['separator'])
    store.expect(config, p['separator_version'])
    require(not any(b['reaction'] == reaction['id']
                    for b in store.rows('settle_batch')), 'SETTLE_BATCH_EXISTS')
    waters = {k: number(p[k]) for k in ('effluent', 'return_water', 'sludge_water')}
    output = vector(reaction['output'])
    require(sum(waters.values()) == output['water'], 'WATER_BALANCE')
    spans = segment.collect_spans(p)
    biomass = number(reaction['M']) + number(reaction['generated'])
    try:
        ranges = segment.evaluate(spans, biomass)
    except segment.Unsolvable as exc:
        raise Refusal('WITNESS_CONFLICT', reason=str(exc))
    gates = segment.gate_summary(ranges, config)
    evidence_entry = {
        'id': p['id'], 'witness': p['witness'], 'at': p['at'],
        'spans': [[key, str(lo), str(hi)] for key, lo, hi in spans],
    }
    batch = {
        'id': p['id'],
        'reaction': reaction['id'], 'pool': pool['id'],
        'config_id': config['id'], 'config_version': config['version'],
        'config': config,
        'waters': {k: str(v) for k, v in waters.items()},
        'category': p['category'], 'product': p['product'], 'raw': p.get('raw'),
        'recovery': bool(reaction['recovery']),
        'biomass': str(biomass), 'witness': p['witness'],
        'evidence': [evidence_entry], 'status': 'open',
        'raw_released': False, 'product_released': False,
        'settlement': None, 'opened_at': p['at'],
    }
    store.put('settle_batch', p['id'], batch, new=True)
    store.put('settle_witness', f'{p["id"]}/w0', dict(
        batch=p['id'], witness=p['witness'], at=p['at'],
        spans=evidence_entry['spans'], initial=True), new=True)
    # 初报本身若已使某股物料确定，也按同一规则立即交接。
    released_raw = _release_raw(store, batch, pool, ranges, gates)
    released_product = _release_product(store, batch, pool, reaction, ranges, gates)
    if released_raw or released_product:
        store.put('settle_batch', p['id'], dict(batch))
    receipt = {'code': 'OK', 'batch': p['id'],
               'releases': {'raw': released_raw, 'product': released_product}}
    receipt.update(_state_receipt(batch, ranges, gates))
    return receipt


def settle_witness(store, p):
    """向同一未结账工次补交一份见证；只允许收紧可行读数，矛盾则整笔拒绝。"""
    batch, reaction, pool = _load_batch_context(store, p)
    require(batch['status'] == 'open', 'SETTLE_BATCH_CLOSED', batch=batch['id'])
    require(bool(p['witness']), 'MISSING_EVIDENCE')
    extra = segment.collect_spans(p)
    _, ranges, gates = _evaluation(batch, extra)
    # 先完成全部可行性与门判断，再写任何实体；矛盾时 savepoint 回滚本笔。
    witness_id = p['id']
    store.put('settle_witness', witness_id, dict(
        batch=batch['id'], witness=p['witness'], at=p['at'],
        spans=[[key, str(lo), str(hi)] for key, lo, hi in extra]), new=True)
    released_raw = _release_raw(store, batch, pool, ranges, gates)
    released_product = _release_product(store, batch, pool, reaction, ranges, gates)
    batch['evidence'].append({
        'id': witness_id, 'witness': p['witness'], 'at': p['at'],
        'spans': [[key, str(lo), str(hi)] for key, lo, hi in extra],
    })
    store.put('settle_batch', batch['id'], dict(batch))
    receipt = {'code': 'OK', 'batch': batch['id'],
               'releases': {'raw': released_raw, 'product': released_product}}
    receipt.update(_state_receipt(batch, ranges, gates))
    return receipt


def settle_close(store, p):
    """全部读数齐备后按最后核实数据整次结账；不补发已提前交接的原泥/产水。"""
    batch, reaction, pool = _load_batch_context(store, p)
    require(batch['status'] == 'open', 'SETTLE_BATCH_CLOSED', batch=batch['id'])
    require(bool(p['witness']), 'MISSING_EVIDENCE')
    extra = segment.collect_spans(p) if any(k in p and p[k] is not None
                                             for k in segment.READING_KEYS) else []
    spans, ranges, gates = _evaluation(batch, extra)
    # 结账要求 H/U/W/L 在全部见证下联合唯一；终核请求自带的确数同样入约束。
    point = {}
    for key in segment.VARIABLES:
        lo, hi = ranges[key]
        require(lo == hi, 'READINGS_NOT_UNIQUE', reading=key,
                range=[str(lo), str(hi)])
        point[key] = lo
    h, u, w, l = (point[k] for k in ('H', 'U', 'W', 'L'))
    waters = {k: number(batch['waters'][k])
              for k in ('effluent', 'return_water', 'sludge_water')}
    result = book_settlement(
        store, sid=p['id'], witness=p['witness'], reaction=reaction, pool=pool,
        config=batch['config'], h=h, u=u, w=w, waters=waters,
        product_id=batch['product'], raw_id=batch.get('raw'),
        category=batch['category'], batch_id=batch['id'],
        raw_exists=bool(batch.get('raw_released')),
        product_exists=bool(batch.get('product_released')))
    batch['evidence'].append({
        'id': p['id'], 'witness': p['witness'], 'at': p['at'], 'close': True,
        'spans': [[key, str(lo), str(hi)] for key, lo, hi in extra],
    })
    batch.update(status='closed', settlement=p['id'], closed_at=p['at'])
    store.put('settle_batch', batch['id'], dict(batch))
    result.update({'batch': batch['id'], 'settlement': p['id'],
                   'ranges': segment.ranges_json(ranges), 'gates': gates,
                   'advice': segment.recommend(batch, gates)})
    return result


def advice(store, p):
    """只读返回当前可行读数、交接门状态与一项默认复测建议（不写入证据）。"""
    batch = store.get('settle_batch', p['batch'])
    if 'expected_version' in p and p['expected_version'] is not None:
        store.expect(batch, p['expected_version'])
    _, ranges, gates = _evaluation(batch)
    return {'code': 'OK', 'batch': batch['id'], 'status': batch['status'],
            'ranges': segment.ranges_json(ranges), 'gates': gates,
            'advice': segment.recommend(batch, gates)}


def review(store, p):
    pool = store.get('pool', p['pool'])
    store.expect(pool, p['expected_version'])
    report = store.get('settlement', p['settlement'])
    require(pool['paused'] and pool['last_settlement'] == report['id'] and not report['flags'] and report['id'] != pool.get('pause_basis'), 'RECOVERY_EVIDENCE_REQUIRED')
    require(reactor.gate(pool) is None, 'RECOVERY_GATE')
    product = store.get('product', report['product'])
    store.put('product', product['id'], dict(product, released=True))
    store.put('pool', pool['id'], dict(pool, paused=False, review=p['id']))
    store.put('review', p['id'], dict(pool=pool['id'], settlement=report['id']), new=True)
