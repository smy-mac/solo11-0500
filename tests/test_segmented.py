"""分段二沉确认流程的离线回归。

用临时 SQLite 台账走完题面核对链路：
- 同一份初报（H[8,10]、U[2,5]、W[2,5]，菌量 12、A*T=1、通量上限 10、
  流失上限 2，出水 1、排泥水 0.1、无回流）下，默认建议先复称 W；
- 分支一：复称 W=3 -> 原泥提前登记并完成一段实做脱水；补交 H-U=4 后
  联合约束把 L 锁定为 1 -> 产水入罐；重开台账后假 L=2 整笔拒绝；
  终核 H=9、U=5 结账，末菌量 8，原泥历史湿重 103，余额为脱水后余额，
  罐中只有先前那次入罐；回执幂等，不补发第二笔原泥/产水；
- 分支二：复测 L=1 -> 产水可在正常来源条件下入罐，原泥仍不能开工单；
- 原有一次交齐确数的 process settle 仍可直接办理并衔接脱水。
"""
import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from reclaimplant import service, segment
from reclaimplant.material import vector, wet
from reclaimplant.store import Store, number

ROOT = Path(__file__).resolve().parents[1]

AT0 = '2026-01-01T07:00:00+00:00'
AT_FEED = '2026-01-01T07:01:00+00:00'
AT_PLAN = '2026-01-01T07:05:00+00:00'
AT_REACT = '2026-01-01T07:06:00+00:00'
AT_OPEN = '2026-01-01T08:00:00+00:00'
AT_W3 = '2026-01-01T08:20:00+00:00'
AT_JOB = '2026-01-01T08:30:00+00:00'
AT_CONFIRM = '2026-01-01T08:40:00+00:00'
AT_HU = '2026-01-01T08:50:00+00:00'
AT_FILL = '2026-01-01T09:00:00+00:00'
AT_BADL = '2026-01-01T09:05:00+00:00'
AT_CLOSE = '2026-01-01T09:10:00+00:00'


def req(business_id, command_id, at, expected_version, actor='值班员', **fields):
    payload = {
        'id': business_id, 'command_id': command_id, 'actor': actor,
        'at': at, 'expected_version': expected_version,
    }
    payload.update(fields)
    return payload


def build_world(db):
    """配置普通工次所需全部资源，并完成来水、调节、计划与反应。"""
    def call(group, action, payload):
        receipt = service.execute(db, group, action, payload)
        assert receipt['status'] == 'accepted', (group, action, receipt)
        return receipt

    call('process', 'configure', req('seg-eq', 'seg/0-eq', AT0, 0,
        kind='equalizer', config={'capacity': 1000}))
    call('process', 'configure', req('seg-pool', 'seg/1-pool', AT0, 0,
        kind='pool', config={
            'V': 1000, 'O': 100, 'M': 12, 'k': '1/2', 'q': 1, 'f': 1,
            'A': 1, 'max_I': 1000, 'min_M': 0, 'y': 0,
            'previous': {'M': 12, 'W': 0, 'L': 0}}))
    call('process', 'configure', req('seg-sep', 'seg/2-sep', AT0, 0,
        kind='separator', config={
            'area': 1, 'duration': 1, 'max_flux': 10, 'max_loss': 2}))
    call('sludge', 'configure', req('seg-machine', 'seg/3-machine', AT0, 0,
        kind='machine', config={
            'max_wet': 100000, 'min_dose': 1, 'max_dose': 2,
            'categories': ['普通']}))
    call('sludge', 'configure', req('seg-drug', 'seg/4-drug', AT0, 0,
        kind='drug', config={'stock': 300}))
    call('reuse', 'configure', req('seg-tank', 'seg/5-tank', AT0, 0,
        kind='tank', config={'capacity': 100}))
    call('process', 'receive', req('seg-feed', 'seg/6-feed', AT_FEED, 0,
        actor='值班甲', source='厂外来水口', start=AT_FEED, end=AT_FEED,
        material={'water': '11/10', 'B': 0, 'I': 0},
        sample={'id': 'seg-feedlab', 'lab': '化验台', 'influent': 'seg-feed',
                'start': AT_FEED, 'end': AT_FEED, 'at': AT_FEED}))
    eq_version = db.get('equalizer', 'seg-eq')['version']
    call('process', 'blend', req('seg-blend', 'seg/7-blend', AT_FEED,
        eq_version, actor='值班甲', tank='seg-eq', influent='seg-feed'))
    eq_version = db.get('equalizer', 'seg-eq')['version']
    call('process', 'plan', req('seg-plan', 'seg/8-plan', AT_PLAN,
        eq_version, tank='seg-eq', water='11/10', cycle=1,
        candidates=['seg-pool']))
    plan_version = db.get('plan', 'seg-plan')['version']
    call('process', 'react', req('seg-react-cmd', 'seg/9-react', AT_REACT,
        plan_version, plan='seg-plan', branches={
            'seg-pool': {'id': 'seg-rx', 'water': '11/10',
                         'oxygen': 0, 'R': 0}}))
    return {
        'reaction': 'seg-rx', 'pool': 'seg-pool', 'separator': 'seg-sep',
        'tank': 'seg-tank', 'machine': 'seg-machine', 'drug': 'seg-drug',
        'pool_version': db.get('pool', 'seg-pool')['version'],
        'tank_version': db.get('tank', 'seg-tank')['version'],
    }


def initial_open_payload(ctx):
    return req('seg-batch', 'seg/10-open', AT_OPEN, ctx['pool_version'],
        actor='值班员', reaction=ctx['reaction'], separator=ctx['separator'],
        separator_version=1, witness='初报：H/U/W 范围见证',
        H=[8, 10], U=[2, 5], W=[2, 5],
        effluent=1, return_water=0, sludge_water='1/10',
        product='seg-water', raw='seg-raw', category='普通')


class SegmentedScenarioTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'segmented.sqlite'
        self.db = Store(self.db_path)

    def tearDown(self):
        self.db.close()

    def call(self, group, action, payload):
        return service.execute(self.db, group, action, payload)

    def test_solver_keeps_joint_constraints(self):
        biomass = 12
        initial = segment.evaluate(
            [('H', Fraction(8), Fraction(10)),
             ('U', Fraction(2), Fraction(5)),
             ('W', Fraction(2), Fraction(5))], biomass)
        self.assertEqual(initial['H'], (Fraction(8), Fraction(10)))
        self.assertEqual(initial['U'], (Fraction(2), Fraction(5)))
        self.assertEqual(initial['W'], (Fraction(2), Fraction(5)))
        self.assertEqual(initial['L'], (Fraction(0), Fraction(6)))

        w3 = segment.evaluate(
            [('H', Fraction(8), Fraction(10)),
             ('U', Fraction(2), Fraction(5)),
             ('W', Fraction(2), Fraction(5)),
             ('W', Fraction(3), Fraction(3))], biomass)
        self.assertEqual(w3['W'], (Fraction(3), Fraction(3)))
        self.assertNotEqual(w3['L'][0], w3['L'][1])  # L 仍未锁定

        # 关键：W=3 且 H-U=4 的联合约束把 L 锁定为 1；逐列交集做不到。
        coupled = segment.evaluate(
            [('H', Fraction(8), Fraction(10)),
             ('U', Fraction(2), Fraction(5)),
             ('W', Fraction(2), Fraction(5)),
             ('W', Fraction(3), Fraction(3)),
             ('HU', Fraction(4), Fraction(4))], biomass)
        self.assertEqual(coupled['L'], (Fraction(1), Fraction(1)))
        self.assertEqual(coupled['H'], (Fraction(8), Fraction(9)))
        self.assertEqual(coupled['U'], (Fraction(4), Fraction(5)))

        l1 = segment.evaluate(
            [('H', Fraction(8), Fraction(10)),
             ('U', Fraction(2), Fraction(5)),
             ('W', Fraction(2), Fraction(5)),
             ('L', Fraction(1), Fraction(1))], biomass)
        self.assertEqual(l1['L'], (Fraction(1), Fraction(1)))
        self.assertEqual(l1['H'][1], Fraction(10))  # 恰好等于通量上限

        with self.assertRaises(segment.Unsolvable):
            segment.evaluate(
                [('H', Fraction(8), Fraction(10)),
                 ('U', Fraction(2), Fraction(5)),
                 ('W', Fraction(2), Fraction(5)),
                 ('W', Fraction(3), Fraction(3)),
                 ('HU', Fraction(4), Fraction(4)),
                 ('L', Fraction(2), Fraction(2))], biomass)

        lo, hi = segment.parse_span([2, 5], 'W')
        self.assertEqual((lo, hi), (Fraction(2), Fraction(5)))
        self.assertEqual(segment.parse_span('3', 'W'), (Fraction(3), Fraction(3)))
        with self.assertRaises(Exception):
            segment.parse_span([5, 2], 'W')

    def test_w_branch_dewater_fill_late_evidence_and_close(self):
        ctx = build_world(self.db)

        # 同一份初报：工作台默认建议先复称 W（排泥先交接）。
        opened = self.call('process', 'settle_open', initial_open_payload(ctx))
        self.assertEqual((opened['status'], opened['code']), ('accepted', 'OK'), opened)
        self.assertEqual(opened['advice']['target'], 'W')
        self.assertEqual(opened['advice']['code'], 'SLUDGE_FIRST')
        self.assertEqual(opened['ranges']['W'], ['2', '5'])
        self.assertEqual(opened['releases'], {'raw': False, 'product': False})

        advice = self.call('process', 'settle_advice', req(
            'seg-advice', 'seg/10b-advice', AT_OPEN, 1, batch='seg-batch'))
        self.assertEqual(advice['advice']['target'], 'W')
        self.assertFalse(advice['gates']['W']['ready'])
        self.assertFalse(advice['gates']['L']['ready'])

        # 未结账工次不能绕开分段读数另走普通 settle。
        bypass = self.call('process', 'settle', req(
            'seg-bypass', 'seg/11-bypass', AT_OPEN, ctx['pool_version'],
            reaction=ctx['reaction'], separator=ctx['separator'],
            separator_version=1, witness='绕开分段',
            H=9, U=5, W=3, effluent=1, return_water=0, sludge_water='1/10',
            product='seg-bypass-water', raw='seg-bypass-raw', category='普通'))
        self.assertEqual((bypass['status'], bypass['code']),
                         ('refused', 'SETTLEMENT_SEGMENT_OPEN'), bypass)

        # 两股都未证明可交接时，用预定身份申请脱水/入罐都不能成功。
        early_job = self.call('sludge', 'start', req(
            'seg-early-job', 'seg/12-early-job', AT_OPEN, 1,
            raw='seg-raw', machine=ctx['machine'], drug=ctx['drug'],
            wet=103, allowance=1))
        self.assertEqual((early_job['status'], early_job['code']),
                         ('refused', 'NOT_CONFIGURED_OR_UNKNOWN'), early_job)
        early_fill = self.call('reuse', 'fill', req(
            'seg-early-fill', 'seg/13-early-fill', AT_OPEN, ctx['tank_version'],
            tank=ctx['tank'], product='seg-water'))
        self.assertEqual((early_fill['status'], early_fill['code']),
                         ('refused', 'NOT_CONFIGURED_OR_UNKNOWN'), early_fill)

        # 交班前唯一一次补做：复称 W=3（确数见证）。
        w3 = self.call('process', 'settle_witness', req(
            'seg-w-w3', 'seg/14-w3', AT_W3, 1, actor='化验员',
            batch='seg-batch', witness='复称 W=3', W=3))
        self.assertEqual((w3['status'], w3['code']), ('accepted', 'OK'), w3)
        self.assertTrue(w3['releases']['raw'])
        self.assertFalse(w3['releases']['product'])
        self.assertEqual(w3['gates']['W']['value'], '3')
        self.assertEqual(w3['advice']['target'], 'L')

        raw = self.db.get('raw', 'seg-raw')
        self.assertEqual(raw['category'], '普通')
        # 题面核对点：冻结排泥水 0.1 + 确定 W=3 -> 历史入账湿重 103。
        self.assertEqual(wet(vector(raw['original'])), Fraction(103))
        self.assertIsNone(self.db.get('product', 'seg-water', optional=True))

        # 原泥现在可以实际开脱水工单，并确认一段实做脱水（消耗一半湿重）。
        job = self.call('sludge', 'start', req(
            'seg-job', 'seg/15-job', AT_JOB, raw['version'],
            raw='seg-raw', machine=ctx['machine'], drug=ctx['drug'],
            wet='103/2', allowance=1))
        self.assertEqual((job['status'], job['code']), ('accepted', 'OK'), job)
        job_row = self.db.get('job', 'seg-job')
        confirm_payload = req(
            'seg-segment', 'seg/16-confirm', AT_CONFIRM, job_row['version'],
            actor='脱水班', job='seg-job', authorization='seg-job',
            wet='103/2', dose='1/16',
            cake={'water': '1/40', 'D': '3/2'},
            filtrate={'water': '1/40'},
            loss={}, loss_reason='清洗',
            cake_id='seg-cake', filtrate_id='seg-filter')
        confirm_receipt = self.call('sludge', 'confirm', confirm_payload)
        self.assertEqual((confirm_receipt['status'], confirm_receipt['code']),
                         ('accepted', 'OK'), confirm_receipt)
        raw = self.db.get('raw', 'seg-raw')
        self.assertEqual(wet(vector(raw['original'])), Fraction(103))
        self.assertEqual(wet(vector(raw['remaining'])), Fraction(103, 2))

        # 补交 H-U=4：H、U 各自仍不确定，但联合约束下 L 只能是 1。
        hu = self.call('process', 'settle_witness', req(
            'seg-w-hu4', 'seg/17-hu4', AT_HU, 2, actor='化验员',
            batch='seg-batch', witness='补交 H-U=4', HU=[4, 4]))
        self.assertEqual((hu['status'], hu['code']), ('accepted', 'OK'), hu)
        self.assertFalse(hu['releases']['raw'])
        self.assertTrue(hu['releases']['product'])
        self.assertEqual(hu['ranges']['L'], ['1', '1'])
        self.assertEqual(hu['gates']['L']['ready'], True)
        self.assertEqual(hu['gates']['flux_ok'], True)
        product = self.db.get('product', 'seg-water')
        self.assertFalse(product['abnormal'])
        self.assertTrue(product['released'])
        self.assertEqual(vector(product['original'])['water'], Fraction(1))
        self.assertEqual(vector(product['original'])['D'], Fraction(1))

        # 缓冲产水走原有 reuse fill 来源门禁入罐。
        fill = self.call('reuse', 'fill', req(
            'seg-fill', 'seg/18-fill', AT_FILL, ctx['tank_version'],
            actor='储罐班', tank=ctx['tank'], product='seg-water'))
        self.assertEqual((fill['status'], fill['code']), ('accepted', 'OK'), fill)

        # 关闭并重开台账（新连接），先前已提交的事实必须都在。
        self.db.close()
        self.db = Store(self.db_path)
        batch = self.db.get('settle_batch', 'seg-batch')
        self.assertEqual(batch['version'], 3)
        self.assertEqual(len(batch['evidence']), 3)
        tank = self.db.get('tank', 'seg-tank')
        self.assertEqual(list(tank['parts'].keys()), ['seg-water'])

        # 重开后补交一份声称 L=2 的见证：与全部已收见证矛盾，整笔拒绝。
        bad_l = self.call('process', 'settle_witness', req(
            'seg-w-l2', 'seg/19-bad-l', AT_BADL, batch['version'],
            actor='化验员', batch='seg-batch', witness='声称复测 L=2', L=2))
        self.assertEqual((bad_l['status'], bad_l['code']),
                         ('refused', 'WITNESS_CONFLICT'), bad_l)
        batch = self.db.get('settle_batch', 'seg-batch')
        self.assertEqual(batch['version'], 3)
        self.assertEqual(len(batch['evidence']), 3)
        self.assertIsNone(self.db.get('settle_witness', 'seg-w-l2', optional=True))
        tank = self.db.get('tank', 'seg-tank')
        self.assertEqual(list(tank['parts'].keys()), ['seg-water'])
        self.assertEqual(vector(tank['parts']['seg-water'])['water'], Fraction(1))

        # 终核 H=9、U=5 结账（W=3、L=1 已由见证锁定）。
        close_payload = req(
            'seg-final', 'seg/20-final', AT_CLOSE, batch['version'],
            actor='值班员', batch='seg-batch', witness='终核 H=9 U=5',
            H=9, U=5)
        close_receipt = self.call('process', 'settle_close', close_payload)
        self.assertEqual((close_receipt['status'], close_receipt['code']),
                         ('accepted', 'OK'), close_receipt)
        self.assertEqual(close_receipt['end_M'], '8')
        self.assertEqual(close_receipt['loss'], '1')
        self.assertEqual(close_receipt['flux'], '9')
        self.assertEqual(close_receipt['flags'], [])

        settlement = self.db.get('settlement', 'seg-final')
        self.assertEqual((settlement['H'], settlement['U'],
                          settlement['W'], settlement['L'],
                          settlement['end_M']), ('9', '5', '3', '1', '8'))
        pool = self.db.get('pool', 'seg-pool')
        self.assertEqual(number(pool['M']), 8)
        self.assertIsNone(pool['unsettled'])
        self.assertEqual(pool['last_settlement'], 'seg-final')
        self.assertFalse(pool['paused'])
        batch = self.db.get('settle_batch', 'seg-batch')
        self.assertEqual(batch['status'], 'closed')
        self.assertEqual(batch['settlement'], 'seg-final')

        audit = service.audit(self.db)
        self.assertEqual(audit['imbalances'], [], audit['imbalances'])
        entities = {(r['kind'], r['id']): r for r in audit['entities']}
        raw = entities[('raw', 'seg-raw')]
        self.assertEqual(wet(vector(raw['original'])), Fraction(103))
        self.assertEqual(wet(vector(raw['remaining'])), Fraction(103, 2))
        tank_row = entities[('tank', 'seg-tank')]
        self.assertEqual(list(tank_row['parts'].keys()), ['seg-water'])
        self.assertEqual(vector(tank_row['parts']['seg-water'])['water'], Fraction(1))
        self.assertEqual(len([r for r in audit['entities'] if r['kind'] == 'fill']), 1)

        # 结账不能补发第二笔原泥或产水：每种身份只有一条业务实体记录。
        self.assertEqual(self.db.db.execute(
            "SELECT count(*) FROM entity WHERE kind='settlement'").fetchone()[0], 1)
        self.assertEqual(self.db.db.execute(
            "SELECT count(*) FROM entity WHERE kind='raw' AND id='seg-raw'").fetchone()[0], 2)
        self.assertEqual(self.db.db.execute(
            "SELECT count(*) FROM entity WHERE kind='product' AND id='seg-water'").fetchone()[0], 2)
        self.assertEqual(self.db.db.execute(
            "SELECT count(*) FROM entity WHERE kind='material_identity' AND id IN ('seg-raw','seg-water')").fetchone()[0], 2)

        # 原确认与结账请求重送只返回各自原回执，不产生新写入。
        replay_confirm = self.call('sludge', 'confirm', confirm_payload)
        self.assertEqual(replay_confirm, confirm_receipt)
        replay_close = self.call('process', 'settle_close', close_payload)
        self.assertEqual(replay_close, close_receipt)
        self.assertEqual(self.db.db.execute(
            "SELECT count(*) FROM entity WHERE kind='settlement'").fetchone()[0], 1)
        self.assertEqual(len(self.db.rows('segment')), 1)
        self.assertEqual(len(self.db.rows('fill')), 1)

    def test_l_branch_unlocks_effluent_only(self):
        ctx = build_world(self.db)
        opened = self.call('process', 'settle_open', initial_open_payload(ctx))
        self.assertEqual(opened['advice']['target'], 'W')

        # 初报后两边都不能交接。
        self.assertEqual(self.call('sludge', 'start', req(
            'seg-l-early-job', 'seg/21-l-early-job', AT_OPEN, 1,
            raw='seg-raw', machine=ctx['machine'], drug=ctx['drug'],
            wet=103, allowance=1))['code'], 'NOT_CONFIGURED_OR_UNKNOWN')
        self.assertEqual(self.call('reuse', 'fill', req(
            'seg-l-early-fill', 'seg/22-l-early-fill', AT_OPEN,
            ctx['tank_version'], tank=ctx['tank'], product='seg-water'))['code'],
            'NOT_CONFIGURED_OR_UNKNOWN')

        # 第二次补做选择复测 L=1（与 W 分支是同一份初报、同一套规则）。
        l1 = self.call('process', 'settle_witness', req(
            'seg-w-l1', 'seg/23-l1', AT_W3, 1, actor='化验员',
            batch='seg-batch', witness='复测 L=1', L=1))
        self.assertEqual((l1['status'], l1['code']), ('accepted', 'OK'), l1)
        self.assertTrue(l1['releases']['product'])
        self.assertFalse(l1['releases']['raw'])
        self.assertEqual(l1['ranges']['L'], ['1', '1'])
        self.assertEqual(l1['ranges']['W'], ['2', '5'])
        # 所有仍可能 H 的最大值 10 恰等于通量上限，且 L=1 <= 流失上限 2。
        self.assertEqual(l1['gates']['max_H'], '10')
        self.assertTrue(l1['gates']['flux_ok'])

        product = self.db.get('product', 'seg-water')
        self.assertFalse(product['abnormal'])
        self.assertTrue(product['released'])
        self.assertIsNone(self.db.get('raw', 'seg-raw', optional=True))

        # 缓冲产水在正常来源条件下经原有 fill 门禁入罐。
        fill = self.call('reuse', 'fill', req(
            'seg-l-fill', 'seg/24-l-fill', AT_FILL, ctx['tank_version'],
            actor='储罐班', tank=ctx['tank'], product='seg-water'))
        self.assertEqual((fill['status'], fill['code']), ('accepted', 'OK'), fill)
        tank = self.db.get('tank', 'seg-tank')
        self.assertEqual(list(tank['parts'].keys()), ['seg-water'])
        self.assertEqual(vector(tank['parts']['seg-water'])['water'], Fraction(1))

        # 原泥仍未确定 W，用预定身份开脱水工单仍不能成功。
        blocked_job = self.call('sludge', 'start', req(
            'seg-l-job', 'seg/25-l-job', AT_JOB, 1,
            raw='seg-raw', machine=ctx['machine'], drug=ctx['drug'],
            wet=103, allowance=1))
        self.assertEqual((blocked_job['status'], blocked_job['code']),
                         ('refused', 'NOT_CONFIGURED_OR_UNKNOWN'), blocked_job)

        advice = self.call('process', 'settle_advice', req(
            'seg-l-advice', 'seg/26-l-advice', AT_HU, 2, batch='seg-batch'))
        self.assertEqual(advice['advice']['target'], 'W')
        self.assertEqual(service.audit(self.db)['imbalances'], [])

    def test_exact_one_shot_settle_still_directly_works(self):
        ctx = build_world(self.db)
        receipt = self.call('process', 'settle', req(
            'seg-once', 'seg/27-once', AT_OPEN, ctx['pool_version'],
            reaction=ctx['reaction'], separator=ctx['separator'],
            separator_version=1, witness='一次交齐确数',
            H=9, U=5, W=3, effluent=1, return_water=0, sludge_water='1/10',
            product='seg-once-water', raw='seg-once-raw', category='普通'))
        self.assertEqual((receipt['status'], receipt['code']),
                         ('accepted', 'OK'), receipt)
        self.assertEqual(receipt['end_M'], '8')
        self.assertEqual(receipt['flags'], [])
        self.assertEqual(service.audit(self.db)['imbalances'], [])

        raw = self.db.get('raw', 'seg-once-raw')
        self.assertEqual(wet(vector(raw['original'])), Fraction(103))
        # 一次交齐的原泥同样可以直接开脱水工单。
        job = self.call('sludge', 'start', req(
            'seg-once-job', 'seg/28-once-job', AT_JOB, raw['version'],
            raw='seg-once-raw', machine=ctx['machine'], drug=ctx['drug'],
            wet=103, allowance=1))
        self.assertEqual((job['status'], job['code']), ('accepted', 'OK'), job)
        # 一次交齐的产水也可直接入罐。
        fill = self.call('reuse', 'fill', req(
            'seg-once-fill', 'seg/29-once-fill', AT_FILL,
            ctx['tank_version'], tank=ctx['tank'], product='seg-once-water'))
        self.assertEqual((fill['status'], fill['code']), ('accepted', 'OK'), fill)
        self.assertEqual(service.audit(self.db)['imbalances'], [])

    def test_segmented_recovery_batch_waits_for_production_review(self):
        """恢复生产工次的提前产水登记后仍受 released/池暂停门禁，须等 review。"""
        ctx = build_world(self.db)

        # 第一周期用一次异常结账（通量超限）把池置为暂停，留下 pause_basis。
        bad = self.call('process', 'settle', req(
            'seg-bad-set', 'seg/40-bad', '2026-01-01T07:20:00+00:00',
            ctx['pool_version'], reaction=ctx['reaction'],
            separator=ctx['separator'], separator_version=1,
            witness='第一周期通量超限', H=12, U=12, W=0,
            effluent='11/10', return_water=0, sludge_water=0,
            product='seg-bad-water', raw='seg-bad-raw', category='普通'))
        self.assertEqual(bad['code'], 'FLUX_LIMIT', bad)
        pool = self.db.get('pool', 'seg-pool')
        self.assertTrue(pool['paused'])
        self.assertEqual(pool['pause_basis'], 'seg-bad-set')

        # 补来水并开恢复工次（plan 带 recovery 名）。
        self.call('process', 'receive', req(
            'seg-feed2', 'seg/41-feed2', '2026-01-01T07:25:00+00:00', 0,
            actor='值班甲', source='厂外来水口',
            start='2026-01-01T07:25:00+00:00', end='2026-01-01T07:25:00+00:00',
            material={'water': 1, 'B': 0, 'I': 0},
            sample={'id': 'seg-feed2lab', 'lab': '化验台', 'influent': 'seg-feed2',
                    'start': '2026-01-01T07:25:00+00:00',
                    'end': '2026-01-01T07:25:00+00:00',
                    'at': '2026-01-01T07:25:00+00:00'}))
        eq_version = self.db.get('equalizer', 'seg-eq')['version']
        self.call('process', 'blend', req(
            'seg-blend2', 'seg/42-blend2', '2026-01-01T07:25:00+00:00',
            eq_version, actor='值班甲', tank='seg-eq', influent='seg-feed2'))
        eq_version = self.db.get('equalizer', 'seg-eq')['version']
        plan = self.call('process', 'plan', req(
            'seg-rec-plan', 'seg/43-rec-plan', '2026-01-01T07:30:00+00:00',
            eq_version, tank='seg-eq', water=1, cycle=2,
            candidates=['seg-pool'], recovery='恢复二段'))
        self.assertEqual(plan['code'], 'SINGLE', plan)
        plan_version = self.db.get('plan', 'seg-rec-plan')['version']
        self.call('process', 'react', req(
            'seg-rec-react-cmd', 'seg/44-rec-react', '2026-01-01T07:31:00+00:00',
            plan_version, plan='seg-rec-plan', branches={
                'seg-pool': {'id': 'seg-rx2', 'water': 1, 'oxygen': 0, 'R': 0}}))
        pool_version = self.db.get('pool', 'seg-pool')['version']

        # 分段初次登记即交齐确数：两股都满足提前条件，但恢复工次产水不可直接入罐。
        opened = self.call('process', 'settle_open', req(
            'seg-rec-batch', 'seg/45-rec-open', '2026-01-01T07:40:00+00:00',
            pool_version, reaction='seg-rx2', separator='seg-sep',
            separator_version=1, witness='恢复工次确数初报',
            H=9, U=5, W=3,
            effluent='9/10', return_water=0, sludge_water='1/10',
            product='seg-rec-water', raw='seg-rec-raw', category='普通'))
        self.assertEqual((opened['status'], opened['code']), ('accepted', 'OK'), opened)
        self.assertTrue(opened['releases']['raw'])
        self.assertTrue(opened['releases']['product'])
        product = self.db.get('product', 'seg-rec-water')
        self.assertFalse(product['released'])  # recovery=True -> 等生产复核
        self.assertTrue(product['abnormal'] is False)

        blocked_fill = self.call('reuse', 'fill', req(
            'seg-rec-early-fill', 'seg/46-rec-early-fill',
            '2026-01-01T07:41:00+00:00', ctx['tank_version'],
            tank='seg-tank', product='seg-rec-water'))
        self.assertEqual((blocked_fill['status'], blocked_fill['code']),
                         ('refused', 'PRODUCTION_PAUSED'), blocked_fill)

        batch_version = self.db.get('settle_batch', 'seg-rec-batch')['version']
        close = self.call('process', 'settle_close', req(
            'seg-rec-final', 'seg/47-rec-close', '2026-01-01T07:50:00+00:00',
            batch_version, batch='seg-rec-batch', witness='恢复工次结账'))
        self.assertEqual((close['status'], close['code']), ('accepted', 'OK'), close)
        self.assertEqual(close['flags'], [])
        pool = self.db.get('pool', 'seg-pool')
        self.assertTrue(pool['paused'])  # 旧暂停 Basis 仍在，须 review 解除
        self.assertEqual(pool['pause_basis'], 'seg-bad-set')

        pool_version = self.db.get('pool', 'seg-pool')['version']
        review = self.call('process', 'review', req(
            'seg-rec-review', 'seg/48-rec-review', '2026-01-01T08:00:00+00:00',
            pool_version, pool='seg-pool', settlement='seg-rec-final'))
        self.assertEqual((review['status'], review['code']), ('accepted', 'OK'), review)
        self.assertFalse(self.db.get('pool', 'seg-pool')['paused'])
        self.assertTrue(self.db.get('product', 'seg-rec-water')['released'])

        fill = self.call('reuse', 'fill', req(
            'seg-rec-fill', 'seg/49-rec-fill', '2026-01-01T08:01:00+00:00',
            ctx['tank_version'], tank='seg-tank', product='seg-rec-water'))
        self.assertEqual((fill['status'], fill['code']), ('accepted', 'OK'), fill)
        self.assertEqual(service.audit(self.db)['imbalances'], [])


class SegmentedCLITest(unittest.TestCase):
    """通过命令行入口（与工作台同一 execute 路径）走一遍分段登记与建议。"""

    def setUp(self):
        from tests.test_baseline import PlantTest  # 复用临时台账与 CLI 辅助
        self._plant = PlantTest('test_demo_replay')
        self._plant.setUp()
        self.temp = self._plant.temp
        self.db_path = self._plant.db
        self.db = Store(self.db_path)
        self.ctx = build_world(self.db)
        self.db.close()

    def tearDown(self):
        self._plant.temp.cleanup()

    def put_cli(self, group, action, payload):
        path = Path(self._plant.temp.name) / 'request-cli.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return self._plant.cli(group, action, '--file', path)

    def test_cli_open_advice_and_witness(self):
        opened = self.put_cli('process', 'settle_open', initial_open_payload(self.ctx))
        self.assertEqual([opened['status'], opened['code']], ['accepted', 'OK'], opened)
        self.assertEqual(opened['advice']['target'], 'W')

        advice = self.put_cli('process', 'settle_advice', req(
            'seg-cli-advice', 'seg/30-cli-advice', AT_OPEN, 1, batch='seg-batch'))
        self.assertEqual([advice['status'], advice['code']], ['accepted', 'OK'], advice)
        self.assertEqual(advice['advice']['code'], 'SLUDGE_FIRST')

        w3 = self.put_cli('process', 'settle_witness', req(
            'seg-cli-w3', 'seg/31-cli-w3', AT_W3, 1, actor='化验员',
            batch='seg-batch', witness='复称 W=3', W=3))
        self.assertEqual([w3['status'], w3['code']], ['accepted', 'OK'], w3)
        self.assertTrue(w3['releases']['raw'])

        rows = self._plant.cli('process', 'list')
        kinds = {(r['kind'], r['id']) for r in rows['entities']}
        self.assertIn(('settle_batch', 'seg-batch'), kinds)
        self.assertIn(('settle_witness', 'seg-cli-w3'), kinds)
        sludge_rows = self._plant.cli('sludge', 'list')
        sludge_kinds = {(r['kind'], r['id']) for r in sludge_rows['entities']}
        self.assertIn(('raw', 'seg-raw'), sludge_kinds)


if __name__ == '__main__':
    unittest.main()
