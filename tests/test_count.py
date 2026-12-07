"""盘点见证核量（sludge count）与盘点后实做承诺的离线回归用例。

全部用例使用 tempfile 下的临时 SQLite 台账，不访问网络。场景与需求叙述
一一对应：

* 三台机器 甲(0/3t@3kg/t)、乙(0/2t@2kg/t)、丙(0/2t@2kg/t)，盘到 9kg，
  精确优化必须留下乙+丙共 4t，而不是“先留最长一张”的甲 3t；
* 公用浮动余量（默认 shared 策略）同一份台账的完整脚本：A 盘点前已确认
  第一吨、盘到 9kg 后 A/B 各留 2t，B 的 1t@3kg 可入账，关库重开后
  A 的 1t@3kg 因扣完只剩 3kg、剩余承诺需要 4kg 而退回，改报 2kg 成功；
* 退回不动药量/原泥/工单余额，不产生第二套产物；盘点前 A 的段、泥饼、
  滤液可追溯，重送成功回执返回原结果；
* 运行单与暂停单都参与核量与扣后保底核对；留零工单原授权失效；
* 新开单为既有留做量留足药；结单释放保障；复工换新高率核对全部承诺；
* 已盘点药剂的 configure 不能直接盖库存；未盘点旧药剂走原流程；
* 实做确认与盘点竞争同一旧药剂版本时，迟到盘点被版本核对退回，
  已确认实耗与产物继续有效。
"""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from io import StringIO
from pathlib import Path

from reclaimplant import dewater, service
from reclaimplant.__main__ import main
from reclaimplant.material import scale, wet as wet_material
from reclaimplant.store import Store

ROOT = Path(__file__).resolve().parents[1]
EPOCH = datetime(2026, 1, 2, tzinfo=timezone.utc)
TON = 1_000_000      # 1 吨湿泥 = 1,000,000 克
KG = 1_000            # 1 千克药 = 1,000 克


class CountLedgerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / 'plant.sqlite'
        self._tick = 0

    # ---------- 台账与请求辅助 ----------

    def now(self):
        self._tick += 1
        return (EPOCH + timedelta(seconds=self._tick)).isoformat(timespec='seconds')

    def req(self, ident, **fields):
        """构造带公共信封的写请求；expected_version 是主资源版本。"""
        payload = {
            'id': ident,
            'command_id': f'cmd-{ident}-{self._tick}',
            'actor': '值班盘点班',
            'at': self.now(),
            'expected_version': fields.pop('expected_version', 0),
        }
        payload.update(fields)
        return payload

    def cli(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = main(['--db', str(self.db_path), *map(str, args)])
        self.assertIn(code, (0, 1, 2))
        return json.loads(out.getvalue())

    def put(self, group, action, payload):
        path = self.root / 'request.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return self.cli(group, action, '--file', path)

    def put_subprocess(self, action, payload, group='sludge'):
        """以全新进程跑 CLI，模拟关库重开后的真实入口。"""
        path = self.root / 'sub-request.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        proc = subprocess.run(
            [sys.executable, '-B', '-m', 'reclaimplant', '--db', str(self.db_path),
             group, action, '--file', str(path)],
            cwd=ROOT, text=True, capture_output=True, timeout=30)
        line = proc.stdout.strip().splitlines()[-1]
        try:
            receipt = json.loads(line)
        except (json.JSONDecodeError, IndexError):
            raise AssertionError(f'CLI 输出无法解析 rc={proc.returncode}\n'
                                 f'stdout={proc.stdout}\nstderr={proc.stderr}')
        return proc.returncode, receipt

    def call(self, action, payload, group='sludge', db=None):
        own = db is None
        db = db or Store(self.db_path)
        try:
            return service.execute(db, group, action, payload)
        finally:
            if own:
                db.close()

    def row(self, kind, ident):
        db = Store(self.db_path)
        try:
            return db.get(kind, ident)
        finally:
            db.close()

    def rows_of(self, kind):
        db = Store(self.db_path)
        try:
            return [r for r in db.rows(kind)]
        finally:
            db.close()

    def version(self, kind, ident):
        return self.row(kind, ident)['version']

    # ---------- 业务构造辅助 ----------

    def configure_machine(self, mid, min_dose, max_dose, expected_version=0,
                          max_wet=10_000_000, categories=('普通',)):
        return self.put('sludge', 'configure', self.req(
            mid, kind='machine', expected_version=expected_version,
            config={'max_wet': max_wet, 'min_dose': min_dose, 'max_dose': max_dose,
                    'categories': list(categories)}))

    def configure_drug(self, did, stock, expected_version=0):
        return self.put('sludge', 'configure', self.req(
            did, kind='drug', expected_version=expected_version, config={'stock': stock}))

    def open_raw(self, rid, water=6000, D=1, category='普通'):
        return self.put('sludge', 'opening', self.req(
            rid, expected_version=0,
            material={'water': water, 'D': D, 'B': 20, 'I': 4},
            source_pool='外部排泥池', proof='原泥期初见证', category=category))

    def start_job(self, jid, raw, machine, drug, wet, allowance, raw_version=1):
        return self.put('sludge', 'start', self.req(
            jid, expected_version=raw_version, raw=raw, machine=machine,
            drug=drug, wet=wet, allowance=allowance))

    def pause_job(self, jid, job_version):
        return self.put('sludge', 'pause', self.req(jid + '/pause', expected_version=job_version, job=jid))

    def close_job(self, jid, job_version, cid=None):
        return self.put('sludge', 'close', self.req(cid or (jid + '/close'),
                                                    expected_version=job_version, job=jid))

    def count(self, cid, drug, drug_version, stock, cuts, witness='盘点见证：双人复盘与封条核对', **extra):
        return self.put('sludge', 'count', self.req(
            cid, expected_version=drug_version, drug=drug, witness=witness,
            stock=stock, cuts=cuts, **extra))

    def segment_payload(self, sid, job_id, authorization, wet, dose, job_version,
                        cake_id, filtrate_id, raw_id='case/raw', reason='冲洗损失'):
        """按当前原泥余量构造满足四分量守恒的蛋糕/滤液/损失回执。"""
        db = Store(self.db_path)
        try:
            raw = db.get('raw', raw_id)
            incoming = scale(raw['remaining'], Fraction(wet) / wet_material(raw['remaining']))
            loss_water = incoming['water'] / 10
            cake = {'water': str(incoming['water'] / 2), 'D': str(incoming['D'])}
            filtrate = {'water': str(incoming['water'] - incoming['water'] / 2 - loss_water),
                        'B': str(incoming['B']), 'I': str(incoming['I'])}
            loss = {'water': str(loss_water)}
        finally:
            db.close()
        return self.req(sid, expected_version=job_version, job=job_id,
                        authorization=authorization, wet=wet, dose=dose,
                        cake=cake, filtrate=filtrate, loss=loss,
                        loss_reason=reason, cake_id=cake_id, filtrate_id=filtrate_id)

    def sludge_entities(self):
        return { (r['kind'], r['id']): r for r in self.cli('sludge', 'list')['entities'] }

    def assert_audit_clean(self):
        audit = self.cli('audit')
        self.assertEqual(audit['imbalances'], [], audit['imbalances'])
        return audit

    # ---------- 优化器单元行为 ----------

    def test_optimizer_picks_max_wet_not_longest_first(self):
        zero = dict(keep=Fraction(0), cost=Fraction(0), feasible=True)
        groups = [
            [zero, dict(keep=Fraction(3 * TON), cost=Fraction(9 * KG), feasible=True)],   # 甲 3t@3
            [zero, dict(keep=Fraction(2 * TON), cost=Fraction(4 * KG), feasible=True)],   # 乙 2t@2
            [zero, dict(keep=Fraction(2 * TON), cost=Fraction(4 * KG), feasible=True)],   # 丙 2t@2
        ]
        picks = dewater.optimize_retained(groups, Fraction(9 * KG))
        self.assertEqual(picks, (0, 1, 1))  # 甲留零，乙丙各留切点

        # 题目点名的错误贪心：先留最长的甲，9kg 恰好用完，只保住 3t。
        candidates = [(3 * TON, 9 * KG, 0), (2 * TON, 4 * KG, 1), (2 * TON, 4 * KG, 2)]
        cap = 9 * KG
        greedy_wet = 0
        for value, cost, _ in sorted(candidates, reverse=True):
            if cost <= cap:
                cap -= cost
                greedy_wet += value
        self.assertEqual(greedy_wet, 3 * TON)
        self.assertGreater(2 * 2 * TON, greedy_wet)

    # ---------- 题给三台机器示例 ----------

    def test_three_machine_count_keeps_b_and_c(self):
        self.assertEqual(self.configure_machine('ex/m-a', 3, 6)['code'], 'OK')
        self.assertEqual(self.configure_machine('ex/m-b', 2, 4)['code'], 'OK')
        self.assertEqual(self.configure_machine('ex/m-c', 2, 4)['code'], 'OK')
        self.assertEqual(self.configure_drug('ex/drug', 20 * KG)['code'], 'OK')
        self.assertEqual(self.open_raw('ex/raw', water=7000, D=1)['code'], 'OK')
        self.assertEqual(self.start_job('ex/job-a', 'ex/raw', 'ex/m-a', 'ex/drug',
                                       3 * TON, 9 * KG)['code'], 'OK')
        self.assertEqual(self.start_job('ex/job-b', 'ex/raw', 'ex/m-b', 'ex/drug',
                                       2 * TON, 4 * KG)['code'], 'OK')
        self.assertEqual(self.start_job('ex/job-c', 'ex/raw', 'ex/m-c', 'ex/drug',
                                       2 * TON, 4 * KG)['code'], 'OK')

        receipt = self.count('ex/count-1', 'ex/drug', self.version('drug', 'ex/drug'),
                             9 * KG, [
                                 {'job': 'ex/job-a', 'keep': 3 * TON},
                                 {'job': 'ex/job-b', 'keep': 2 * TON},
                                 {'job': 'ex/job-c', 'keep': 2 * TON},
                             ])
        self.assertEqual([receipt['status'], receipt['code']], ['accepted', 'OK'], receipt)
        by_job = {a['job']: a for a in receipt['allocations']}
        self.assertEqual((by_job['ex/job-a']['decision'], by_job['ex/job-a']['kept'],
                          by_job['ex/job-a']['cancelled'], by_job['ex/job-a']['drug_cost'],
                          by_job['ex/job-a']['cut_drug_cost']),
                         ('cancelled', '0', str(3 * TON), '0', str(9 * KG)))
        self.assertEqual((by_job['ex/job-b']['decision'], by_job['ex/job-b']['kept'],
                          by_job['ex/job-b']['cancelled'], by_job['ex/job-b']['drug_cost'],
                          by_job['ex/job-b']['cut_drug_cost']),
                         ('kept', str(2 * TON), '0', str(4 * KG), str(4 * KG)))
        self.assertEqual((by_job['ex/job-c']['decision'], by_job['ex/job-c']['kept'],
                          by_job['ex/job-c']['drug_cost']),
                         ('kept', str(2 * TON), str(4 * KG)))
        self.assertEqual((receipt['total_kept'], receipt['total_drug'], receipt['floating'],
                          receipt['stock']),
                         (str(4 * TON), str(8 * KG), str(1 * KG), str(9 * KG)))

        drug = self.row('drug', 'ex/drug')
        self.assertEqual(drug['stock'], str(9 * KG))
        self.assertTrue(drug['count_managed'])
        job_a, job_b, job_c = (self.row('job', j) for j in
                               ('ex/job-a', 'ex/job-b', 'ex/job-c'))
        self.assertEqual((job_a['status'], Fraction(job_a['wet_left']), job_a['count_cancelled']),
                         ('closed', Fraction(0), True))
        self.assertEqual(job_a['released_wet'], str(3 * TON))
        self.assertEqual((job_b['status'], job_b['wet_left']), ('running', str(2 * TON)))
        self.assertEqual((job_c['status'], job_c['wet_left']), ('running', str(2 * TON)))
        self.assertIn('ex/count-1', {r['id'] for r in self.rows_of('count')})

        # 留零的甲单不能再凭原授权报实做，且不得产生段/泥饼。
        before_segments = {r['id'] for r in self.rows_of('segment')}
        blocked = self.put('sludge', 'confirm', self.segment_payload(
            'ex/a-after-count', 'ex/job-a', 'ex/job-a', 1 * TON, 3 * KG,
            self.version('job', 'ex/job-a'), 'ex/a-blocked-cake', 'ex/a-blocked-filter',
            raw_id='ex/raw'))
        self.assertEqual([blocked['status'], blocked['code']],
                         ['refused', 'AUTHORIZATION_INACTIVE'], blocked)
        self.assertEqual({r['id'] for r in self.rows_of('segment')}, before_segments)
        self.assertNotIn('ex/a-blocked-cake', {r['id'] for r in self.rows_of('cake')})
        self.assertEqual(self.row('job', 'ex/job-a')['version'], job_a['version'])
        self.assert_audit_clean()

    # ---------- 见证与版本过期 ----------

    def test_count_requires_witness_and_fresh_version(self):
        self.configure_machine('cv/m', 2, 4)
        self.configure_drug('cv/d', 100 * KG)
        self.open_raw('cv/raw', water=100, D=20000)
        self.start_job('cv/j', 'cv/raw', 'cv/m', 'cv/d', 120000, 300)

        no_witness = self.req('cv/count-no-witness', expected_version=1, drug='cv/d',
                              stock=500, cuts=[{'job': 'cv/j', 'keep': 120000}])
        no_witness.pop('witness', None)
        reply = self.put('sludge', 'count', no_witness)
        self.assertEqual(reply['code'], 'MISSING_EVIDENCE', reply)

        stale = self.count('cv/count-stale', 'cv/d', 99, 500,
                           [{'job': 'cv/j', 'keep': 120000}], witness='见证')
        self.assertEqual([stale['status'], stale['code']], ['refused', 'STALE_VERSION'], stale)
        self.assertEqual(self.rows_of('count'), [])
        self.assertEqual((self.row('drug', 'cv/d')['version'], self.row('drug', 'cv/d')['stock']),
                         (1, '100000'))

        ok = self.count('cv/count-ok', 'cv/d', 1, 500,
                        [{'job': 'cv/j', 'keep': 120000}], witness='双人见证')
        self.assertEqual(ok['code'], 'OK', ok)
        self.assertEqual(self.row('drug', 'cv/d')['stock'], '500')

        # 兼容动作名 stocktake 走同一处理器。
        alias = self.put('sludge', 'stocktake', self.req(
            'cv/count-alias', expected_version=2, drug='cv/d', witness='见证',
            stock=400, cuts=[{'job': 'cv/j', 'keep': 120000}]))
        self.assertEqual(alias['code'], 'OK', alias)

    def test_count_accepts_compact_cut_forms_and_drug_version(self):
        self.configure_machine('ccf/m', 2, 4)
        self.configure_drug('ccf/d', 100 * KG)
        self.open_raw('ccf/raw', water=100, D=20000)
        self.start_job('ccf/j', 'ccf/raw', 'ccf/m', 'ccf/d', 120000, 300)
        drug_v = self.version('drug', 'ccf/d')
        # cuts 为 {工单: 留做量} 字典，版本走显式 drug_version。
        payload = self.req('ccf/count-dict', expected_version=0, drug='ccf/d',
                          drug_version=drug_v, witness='见证', stock=500,
                          cuts={'ccf/j': 120000})
        reply = self.call('count', payload)
        self.assertEqual(reply['code'], 'OK', reply)
        self.assertEqual(self.row('job', 'ccf/j')['wet_left'], '120000')

    # ---------- 公用浮动余量默认策略：同一份台账的完整脚本 ----------

    def test_shared_float_default_script(self):
        self.configure_machine('sf/m-a', 2, 4)
        self.configure_machine('sf/m-b', 2, 4)
        self.configure_drug('sf/drug', 100 * KG)
        self.open_raw('sf/raw', water=6000, D=1)
        self.assertEqual(self.start_job('sf/job-a', 'sf/raw', 'sf/m-a', 'sf/drug',
                                         3 * TON, 6 * KG)['code'], 'OK')
        self.assertEqual(self.start_job('sf/job-b', 'sf/raw', 'sf/m-b', 'sf/drug',
                                         2 * TON, 4 * KG)['code'], 'OK')

        # 盘点前：A 已按 2kg 确认第一吨（最低率），泥饼滤液随段入账。
        a0 = self.segment_payload('sf/a-seg0', 'sf/job-a', 'sf/job-a', 1 * TON, 2 * KG,
                                   job_version=1, cake_id='sf/a-cake0',
                                   filtrate_id='sf/a-filter0', raw_id='sf/raw')
        r_a0 = self.put('sludge', 'confirm', a0)
        self.assertEqual([r_a0['status'], r_a0['code']], ['accepted', 'OK'], r_a0)
        self.assertEqual(self.row('drug', 'sf/drug')['stock'], str(98 * KG))
        self.assertEqual((self.row('job', 'sf/job-a')['wet_left'],
                          self.row('job', 'sf/job-a')['drug_left']),
                         (str(2 * TON), str(4 * KG)))

        # 盘到 9kg：A 剩 2t、B 剩 2t，最低承诺各 4kg，两单都保留，浮动 1kg 公用。
        count = self.count('sf/count-1', 'sf/drug',
                           self.version('drug', 'sf/drug'), 9 * KG,
                           [{'job': 'sf/job-a', 'keep': 2 * TON},
                            {'job': 'sf/job-b', 'keep': 2 * TON}])
        self.assertEqual(count['code'], 'OK', count)
        self.assertEqual(count['floating'], str(1 * KG))
        self.assertEqual({a['job']: a['decision'] for a in count['allocations']},
                         {'sf/job-a': 'kept', 'sf/job-b': 'kept'})
        drug_v_after_count = self.version('drug', 'sf/drug')
        a_v_after_count = self.version('job', 'sf/job-a')
        b_v_after_count = self.version('job', 'sf/job-b')
        self.assertEqual(self.row('drug', 'sf/drug')['stock'], str(9 * KG))

        # 共用 1kg 时，B 先送来的 1t@3kg（率 3，在 [2,4] 内）可以入账：
        # 扣后库存 6kg，A 2t 保底 4kg + B 余 1t 保底 2kg = 6kg。
        b1 = self.segment_payload('sf/b-seg1', 'sf/job-b', 'sf/job-b', 1 * TON, 3 * KG,
                                   job_version=b_v_after_count, cake_id='sf/b-cake1',
                                   filtrate_id='sf/b-filter1', raw_id='sf/raw')
        rc, r_b1 = self.put_subprocess('confirm', b1)
        self.assertEqual(rc, 0, r_b1)
        self.assertEqual([r_b1['status'], r_b1['code']], ['accepted', 'OK'], r_b1)
        self.assertEqual(self.row('drug', 'sf/drug')['stock'], str(6 * KG))
        self.assertEqual((self.row('job', 'sf/job-b')['wet_left'],
                          self.row('job', 'sf/job-b')['drug_left']),
                         (str(1 * TON), str(1 * KG)))

        # 关库重开：新连接与 sludge list 都能读到已入账状态。
        db = Store(self.db_path)
        try:
            self.assertEqual(db.get('drug', 'sf/drug')['stock'], str(6 * KG))
        finally:
            db.close()
        entities = self.sludge_entities()
        self.assertIn(('count', 'sf/count-1'), entities)

        raw_before = self.row('raw', 'sf/raw')
        drug_before = self.row('drug', 'sf/drug')
        a_before = self.row('job', 'sf/job-a')
        b_before = self.row('job', 'sf/job-b')
        segments_before = {r['id'] for r in self.rows_of('segment')}
        cakes_before = {r['id'] for r in self.rows_of('cake')}
        filters_before = {r['id'] for r in self.rows_of('influent')}

        # 另一单 A 报 1t@3kg：扣完只剩 3kg，而 A 余 2t 承诺需 4kg、
        # 加上 B 余 1t 需 2kg，保底不足 -> 退回。
        a3 = self.segment_payload('sf/a-seg1-3', 'sf/job-a', 'sf/job-a', 1 * TON, 3 * KG,
                                  job_version=a_v_after_count, cake_id='sf/a-cake3',
                                  filtrate_id='sf/a-filter3', raw_id='sf/raw')
        rc, r_a3 = self.put_subprocess('confirm', a3)
        self.assertEqual(rc, 1, r_a3)
        self.assertEqual([r_a3['status'], r_a3['code']],
                         ['refused', 'COMMITMENT_SHORTAGE'], r_a3)
        self.assertEqual(r_a3['details']['stock'], str(3 * KG))
        self.assertEqual(r_a3['details']['required'], str(4 * KG))

        # 退回后药量、原泥、工单余额均未扣减，也没有第二套产物。
        self.assertEqual(self.row('drug', 'sf/drug'), drug_before)
        self.assertEqual(self.row('raw', 'sf/raw'), raw_before)
        self.assertEqual(self.row('job', 'sf/job-a'), a_before)
        self.assertEqual(self.row('job', 'sf/job-b'), b_before)
        self.assertEqual({r['id'] for r in self.rows_of('segment')}, segments_before)
        self.assertEqual({r['id'] for r in self.rows_of('cake')}, cakes_before)
        self.assertEqual({r['id'] for r in self.rows_of('influent')}, filters_before)
        entities = self.sludge_entities()
        self.assertNotIn(('segment', 'sf/a-seg1-3'), entities)
        self.assertNotIn(('cake', 'sf/a-cake3'), entities)
        self.assertNotIn(('influent', 'sf/a-filter3'), entities)

        # 改用新回执报 1t@2kg：扣后 4kg 恰好覆盖两张单各 1t 的保底，成功。
        a2 = self.segment_payload('sf/a-seg1-ok', 'sf/job-a', 'sf/job-a', 1 * TON, 2 * KG,
                                  job_version=a_v_after_count, cake_id='sf/a-cake-ok',
                                  filtrate_id='sf/a-filter-ok', raw_id='sf/raw')
        r_a2 = self.put('sludge', 'confirm', a2)
        self.assertEqual([r_a2['status'], r_a2['code']], ['accepted', 'OK'], r_a2)
        self.assertEqual(self.row('drug', 'sf/drug')['stock'], str(4 * KG))
        self.assertEqual((self.row('job', 'sf/job-a')['wet_left'],
                          self.row('job', 'sf/job-a')['drug_left']),
                         (str(1 * TON), str(2 * KG)))

        # 盘点前 A 的第一段及其泥饼、滤液仍可追溯且分量守恒。
        seg0 = self.row('segment', 'sf/a-seg0')
        self.assertEqual((seg0['cake'], seg0['filtrate'], seg0['wet'], seg0['dose']),
                         ('sf/a-cake0', 'sf/a-filter0', str(1 * TON), str(2 * KG)))
        cake0 = self.row('cake', 'sf/a-cake0')
        filter0 = self.row('influent', 'sf/a-filter0')
        self.assertEqual(cake0['location'], 'plant')
        self.assertEqual(filter0['segment'], 'sf/a-seg0')
        self.assertEqual(filter0['status'], 'pending')
        self.assert_audit_clean()

        # 重送已成功的第一段回执（换新 command_id）只返回原结果，不产生第二套。
        resend = dict(a0, command_id='sf/resend-a-seg0')
        r_resend = self.put('sludge', 'confirm', resend)
        self.assertEqual(r_resend, r_a0)
        self.assertEqual(len([r for r in self.rows_of('segment') if r['job'] == 'sf/job-a']), 2)
        self.assertEqual(len([r for r in self.rows_of('cake') if r['id'].startswith('sf/a-cake')]), 2)

    # ---------- 暂停单参与保底；结单释放保障 ----------

    def test_paused_commitment_protects_running_and_close_releases(self):
        self.configure_machine('pr/m-a', 2, 4)
        self.configure_machine('pr/m-p', 2, 4)
        self.configure_drug('pr/d', 20 * KG)
        self.open_raw('pr/raw-a', water=6000, D=1)
        self.open_raw('pr/raw-p', water=6000, D=1)
        self.start_job('pr/job-a', 'pr/raw-a', 'pr/m-a', 'pr/d', 2 * TON, 4 * KG)
        self.start_job('pr/job-p', 'pr/raw-p', 'pr/m-p', 'pr/d', 2 * TON, 4 * KG)
        self.assertEqual(self.pause_job('pr/job-p', 1)['code'], 'OK')

        count = self.count('pr/count-1', 'pr/d', self.version('drug', 'pr/d'), 9 * KG,
                           [{'job': 'pr/job-a', 'keep': 2 * TON},
                            {'job': 'pr/job-p', 'keep': 2 * TON}])
        self.assertEqual(count['code'], 'OK', count)
        self.assertEqual(self.row('job', 'pr/job-p')['status'], 'paused')
        a_v = self.version('job', 'pr/job-a')
        p_v = self.version('job', 'pr/job-p')

        # A 报 1t@4kg（最高率）：扣后库存 5kg，A 余 1t 保底 2kg + 暂停 P 余 2t
        # 保底 4kg = 6kg，暂停单的最低用量同样挡住这笔加药。
        too_much = self.segment_payload('pr/a-max-reject', 'pr/job-a', 'pr/job-a',
                                        1 * TON, 4 * KG, a_v, 'pr/a-cake-r',
                                        'pr/a-filter-r', raw_id='pr/raw-a')
        reply = self.put('sludge', 'confirm', too_much)
        self.assertEqual(reply['code'], 'COMMITMENT_SHORTAGE', reply)
        self.assertEqual(self.row('drug', 'pr/d')['stock'], str(9 * KG))
        self.assertEqual(self.version('job', 'pr/job-a'), a_v)

        # 结掉暂停的 P：释放尚未使用的保障（其 2t 最低承诺移出核对）。
        closed = self.close_job('pr/job-p', p_v)
        self.assertEqual(closed['code'], 'OK', closed)
        p_row = self.row('job', 'pr/job-p')
        self.assertEqual((p_row['status'], p_row['released_wet'], p_row['released_drug']),
                         ('closed', str(2 * TON), str(4 * KG)))

        ok = self.segment_payload('pr/a-max-ok', 'pr/job-a', 'pr/job-a',
                                  1 * TON, 4 * KG, a_v, 'pr/a-cake-ok',
                                  'pr/a-filter-ok', raw_id='pr/raw-a')
        reply = self.put('sludge', 'confirm', ok)
        self.assertEqual([reply['status'], reply['code']], ['accepted', 'OK'], reply)
        self.assertEqual(self.row('drug', 'pr/d')['stock'], str(5 * KG))
        self.assert_audit_clean()

    # ---------- 新开单为既有留做量留足药 ----------

    def test_new_start_reserves_retained_floors(self):
        self.configure_machine('ns/m-a', 2, 4)
        self.configure_machine('ns/m-b', 2, 4)
        self.configure_drug('ns/d', 20 * KG)
        self.open_raw('ns/raw-a', water=6000, D=1)
        self.open_raw('ns/raw-b', water=6000, D=1)
        self.start_job('ns/job-a', 'ns/raw-a', 'ns/m-a', 'ns/d', 2 * TON, 4 * KG)
        self.start_job('ns/job-b', 'ns/raw-b', 'ns/m-b', 'ns/d', 2 * TON, 4 * KG)
        self.count('ns/count-1', 'ns/d', self.version('drug', 'ns/d'), 9 * KG,
                   [{'job': 'ns/job-a', 'keep': 2 * TON},
                    {'job': 'ns/job-b', 'keep': 2 * TON}])

        # 第三台机新单 1t、最低率 2kg/t：新增保底 2kg + 既有 8kg = 10kg > 9kg。
        self.configure_machine('ns/m-c', 2, 4)
        self.open_raw('ns/raw-c', water=6000, D=1)
        refused_start = self.start_job('ns/job-c', 'ns/raw-c', 'ns/m-c', 'ns/d',
                                       1 * TON, 2 * KG)
        self.assertEqual([refused_start['status'], refused_start['code']],
                         ['refused', 'INSUFFICIENT_DRUG'], refused_start)
        self.assertIsNone(self.row_optional('job', 'ns/job-c'))

        # 新机台最低率 1kg/t：1t 只需 1kg，1+8=9 恰好留足，开单成功。
        self.configure_machine('ns/m-c-low', 1, 2)
        ok_start = self.start_job('ns/job-d', 'ns/raw-c', 'ns/m-c-low', 'ns/d',
                                   1 * TON, 1 * KG)
        self.assertEqual([ok_start['status'], ok_start['code']], ['accepted', 'OK'], ok_start)
        self.assert_audit_clean()

    def row_optional(self, kind, ident):
        db = Store(self.db_path)
        try:
            return db.get(kind, ident, optional=True)
        finally:
            db.close()

    # ---------- 复工换新机台配置：新最低率核对全部承诺 ----------

    def test_resume_with_new_machine_rate_rechecks_all(self):
        self.configure_machine('rs/m1', 2, 8)
        self.configure_machine('rs/m2', 2, 4)
        self.configure_drug('rs/d', 20 * KG)
        self.open_raw('rs/raw1', water=6000, D=1)
        self.open_raw('rs/raw2', water=6000, D=1)
        # J1 额度按新率上限场景给足，避免单内额度干扰本用例。
        self.start_job('rs/j1', 'rs/raw1', 'rs/m1', 'rs/d', 2 * TON, 16 * KG)
        self.start_job('rs/j2', 'rs/raw2', 'rs/m2', 'rs/d', 2 * TON, 4 * KG)
        self.assertEqual(self.pause_job('rs/j1', 1)['code'], 'OK')

        c1 = self.count('rs/count-1', 'rs/d', self.version('drug', 'rs/d'), 9 * KG,
                        [{'job': 'rs/j1', 'keep': 2 * TON},
                         {'job': 'rs/j2', 'keep': 2 * TON}])
        self.assertEqual(c1['code'], 'OK', c1)
        drug_v = self.version('drug', 'rs/d')
        j1_v = self.version('job', 'rs/j1')

        # 暂停期间机台改用新配置：最低率 2 -> 5 kg/t。
        reconf = self.put('sludge', 'configure', self.req(
            'rs/m1', kind='machine', expected_version=1,
            config={'max_wet': 10_000_000, 'min_dose': 5, 'max_dose': 8,
                    'categories': ['普通']}))
        self.assertEqual(reconf['code'], 'OK', reconf)

        resume_blocked = self.put('sludge', 'resume', self.req(
            'rs/resume-blocked', expected_version=j1_v, job='rs/j1',
            repair='检修通过', machine_version=2, drug_version=drug_v))
        self.assertEqual([resume_blocked['status'], resume_blocked['code']],
                         ['refused', 'RESUME_GATE'], resume_blocked)
        self.assertEqual(resume_blocked['details'].get('reason'), 'DRUG_COMMITMENT_SHORTAGE')
        self.assertEqual(self.row('job', 'rs/j1')['status'], 'paused')
        self.assertEqual(self.version('job', 'rs/j1'), j1_v)  # 拒绝整笔回滚

        # 重新盘点把实存核到 20kg（盘点仍按工单当前授权的旧率折算）。
        c2 = self.count('rs/count-2', 'rs/d', self.version('drug', 'rs/d'), 20 * KG,
                        [{'job': 'rs/j1', 'keep': 2 * TON},
                         {'job': 'rs/j2', 'keep': 2 * TON}])
        self.assertEqual(c2['code'], 'OK', c2)
        drug_v2 = self.version('drug', 'rs/d')
        j1_v2 = self.version('job', 'rs/j1')

        resume_ok = self.put('sludge', 'resume', self.req(
            'rs/resume-ok', expected_version=j1_v2, job='rs/j1',
            repair='检修通过', machine_version=2, drug_version=drug_v2))
        self.assertEqual([resume_ok['status'], resume_ok['code']],
                         ['accepted', 'OK'], resume_ok)
        j1 = self.row('job', 'rs/j1')
        self.assertEqual((j1['status'], j1['authorization'], j1['config']['min_dose'],
                          j1['config']['version']),
                         ('running', 'rs/resume-ok', '5', 2))
        j1_v3 = self.version('job', 'rs/j1')

        # 新率下低于最低用量的回执仍被 DOSE_LIMIT 退回。
        below = self.segment_payload('rs/j1-below', 'rs/j1', 'rs/resume-ok',
                                     1 * TON, 4 * KG, j1_v3, 'rs/j1-below-cake',
                                     'rs/j1-below-filter', raw_id='rs/raw1')
        reply = self.put('sludge', 'confirm', below)
        self.assertEqual(reply['code'], 'DOSE_LIMIT', reply)

        # 按新最低率 5kg/t 报 1t@5kg 可入账；扣后保底 5+4=9kg <= 15kg。
        ok_seg = self.segment_payload('rs/j1-ok', 'rs/j1', 'rs/resume-ok',
                                      1 * TON, 5 * KG, j1_v3, 'rs/j1-ok-cake',
                                      'rs/j1-ok-filter', raw_id='rs/raw1')
        reply = self.put('sludge', 'confirm', ok_seg)
        self.assertEqual([reply['status'], reply['code']], ['accepted', 'OK'], reply)
        self.assertEqual(self.row('drug', 'rs/d')['stock'], str(15 * KG))
        self.assert_audit_clean()

    # ---------- 单内额度上限在盘点优化中的作用 ----------

    def test_count_excludes_cut_beyond_order_quota(self):
        self.configure_machine('cq/m', 2, 4)
        self.configure_drug('cq/d', 100 * KG)
        self.open_raw('cq/raw', water=6000, D=1)
        self.start_job('cq/j', 'cq/raw', 'cq/m', 'cq/d', 2 * TON, 4 * KG)
        # 盘点前按最高率把第一吨用掉 4kg，单内余额归零、余 1t 的最低需 2kg。
        seg = self.segment_payload('cq/seg-high', 'cq/j', 'cq/j', 1 * TON, 4 * KG,
                                   job_version=1, cake_id='cq/cake-high',
                                   filtrate_id='cq/filter-high', raw_id='cq/raw')
        self.assertEqual(self.put('sludge', 'confirm', seg)['code'], 'OK')
        self.assertEqual((self.row('job', 'cq/j')['wet_left'],
                          self.row('job', 'cq/j')['drug_left']),
                         (str(1 * TON), '0'))

        reply = self.count('cq/count-1', 'cq/d', self.version('drug', 'cq/d'), 9 * KG,
                           [{'job': 'cq/j', 'keep': 1 * TON}])
        self.assertEqual(reply['code'], 'OK', reply)
        alloc = reply['allocations'][0]
        self.assertEqual((alloc['decision'], alloc['kept'], alloc['cancelled'],
                          alloc['cut_feasible']), ('cancelled', '0', str(1 * TON), False))
        self.assertEqual(self.row('job', 'cq/j')['status'], 'closed')
        self.assert_audit_clean()

    # ---------- 盘点后 confirm 的旧有校验继续有效 ----------

    def test_post_count_confirm_keeps_rate_quota_and_balance_guards(self):
        self.configure_machine('gd/m', 2, 4)
        self.configure_drug('gd/d', 100 * KG)
        self.open_raw('gd/raw', water=6000, D=1)
        self.start_job('gd/j', 'gd/raw', 'gd/m', 'gd/d', 2 * TON, 4 * KG)
        self.count('gd/c1', 'gd/d', self.version('drug', 'gd/d'), 9 * KG,
                   [{'job': 'gd/j', 'keep': 2 * TON}])
        jv = self.version('job', 'gd/j')

        # 超过装置最高投药率：DOSE_LIMIT，整笔退回。
        over_max = self.segment_payload('gd/seg-overmax', 'gd/j', 'gd/j', 1 * TON, 5 * KG,
                                        jv, 'gd/cake-overmax', 'gd/filter-overmax', raw_id='gd/raw')
        reply = self.put('sludge', 'confirm', over_max)
        self.assertEqual(reply['code'], 'DOSE_LIMIT', reply)
        self.assertEqual(self.row('drug', 'gd/d')['stock'], str(9 * KG))
        self.assertEqual(self.version('job', 'gd/j'), jv)

        # 先按最低率成功做掉第一吨：单内余额降到 2kg、库存 7kg、余 1t。
        ok_min = self.segment_payload('gd/seg-min', 'gd/j', 'gd/j', 1 * TON, 2 * KG,
                                      jv, 'gd/cake-min', 'gd/filter-min', raw_id='gd/raw')
        self.assertEqual(self.put('sludge', 'confirm', ok_min)['code'], 'OK')
        jv3 = self.version('job', 'gd/j')
        self.assertEqual((self.row('drug', 'gd/d')['stock'],
                          self.row('job', 'gd/j')['wet_left'],
                          self.row('job', 'gd/j')['drug_left']),
                         (str(7 * KG), str(1 * TON), str(2 * KG)))

        # 本段 3kg 虽在装置率带内，但超过本单未用额度 2kg：DOSE_LIMIT。
        over_quota = self.segment_payload('gd/seg-quota', 'gd/j', 'gd/j', 1 * TON, 3 * KG,
                                         jv3, 'gd/cake-quota', 'gd/filter-quota', raw_id='gd/raw')
        reply = self.put('sludge', 'confirm', over_quota)
        self.assertEqual(reply['code'], 'DOSE_LIMIT', reply)

        # 四分量不守恒：MATERIAL_BALANCE，且同样不扣账、不产物。
        bad_balance = self.segment_payload('gd/seg-bad', 'gd/j', 'gd/j', 1 * TON, 2 * KG,
                                           jv3, 'gd/cake-bad', 'gd/filter-bad', raw_id='gd/raw')
        bad_balance['loss'] = {'water': '0'}
        reply = self.put('sludge', 'confirm', bad_balance)
        self.assertEqual(reply['code'], 'MATERIAL_BALANCE', reply)

        self.assertEqual((self.row('drug', 'gd/d')['stock'],
                          self.row('job', 'gd/j')['wet_left'],
                          self.row('job', 'gd/j')['drug_left']),
                         (str(7 * KG), str(1 * TON), str(2 * KG)))
        self.assertEqual({r['id'] for r in self.rows_of('segment')}, {'gd/seg-min'})
        self.assert_audit_clean()

    # ---------- 盘点管理后 configure 不得盖库存；旧药剂照旧 ----------

    def test_configure_blocked_after_count_but_legacy_drug_open(self):
        self.configure_machine('cm/m', 2, 4)
        self.configure_drug('cm/d', 100 * KG)
        self.open_raw('cm/raw', water=100, D=20000)
        self.start_job('cm/j', 'cm/raw', 'cm/m', 'cm/d', 120000, 300)
        self.count('cm/count-1', 'cm/d', self.version('drug', 'cm/d'), 80 * KG,
                   [{'job': 'cm/j', 'keep': 120000}])
        current = self.version('drug', 'cm/d')

        blocked = self.put('sludge', 'configure', self.req(
            'cm/d', command_id='cm/d-config-blocked', kind='drug',
            expected_version=current, config={'stock': 1}))
        self.assertEqual([blocked['status'], blocked['code']],
                         ['refused', 'DRUG_COUNT_MANAGED'], blocked)
        self.assertEqual(self.row('drug', 'cm/d')['stock'], str(80 * KG))

        stale = self.put('sludge', 'configure', self.req(
            'cm/d', command_id='cm/d-config-stale', kind='drug',
            expected_version=current + 5, config={'stock': 1}))
        self.assertEqual(stale['code'], 'STALE_VERSION', stale)

        # 未盘点过的旧药剂仍可由 configure 改实存，按原流程办理。
        self.configure_drug('cm/old-d', 500)
        reconf = self.configure_drug('cm/old-d', 600, expected_version=1)
        self.assertEqual(reconf['code'], 'OK', reconf)
        self.assertEqual(self.row('drug', 'cm/old-d')['stock'], '600')

    # ---------- 实做确认与盘点竞争同一旧药剂版本 ----------

    def test_late_count_on_old_drug_version_cannot_overwrite_confirm(self):
        self.configure_machine('rc/m', 2, 4)
        self.configure_drug('rc/d', 100 * KG)
        self.open_raw('rc/raw', water=6000, D=1)
        self.start_job('rc/j', 'rc/raw', 'rc/m', 'rc/d', 3 * TON, 6 * KG)

        confirm = self.segment_payload('rc/confirm-1', 'rc/j', 'rc/j', 1 * TON, 2 * KG,
                                       job_version=1, cake_id='rc/cake1',
                                       filtrate_id='rc/filter1', raw_id='rc/raw')
        late_count = self.req('rc/count-late', expected_version=1, drug='rc/d',
                              witness='盘点见证', stock=9 * KG,
                              cuts=[{'job': 'rc/j', 'keep': 2 * TON}])

        # 确认先提交：药剂版本与实存都已推进。
        r_conf = self.call('confirm', confirm)
        self.assertEqual(r_conf['code'], 'OK', r_conf)
        self.assertEqual((self.row('drug', 'rc/d')['version'],
                          self.row('drug', 'rc/d')['stock']), (2, str(98 * KG)))

        # 持旧版本的迟到盘点必须退回，且绝不能用盘到值覆盖已扣药库存。
        r_count = self.call('count', late_count)
        self.assertEqual([r_count['status'], r_count['code']],
                         ['refused', 'STALE_VERSION'], r_count)
        self.assertEqual(self.row('drug', 'rc/d')['stock'], str(98 * KG))
        self.assertFalse(self.row('drug', 'rc/d').get('count_managed'))
        self.assertNotIn('rc/count-late', {r['id'] for r in self.rows_of('count')})
        self.assertIn('rc/confirm-1', {r['id'] for r in self.rows_of('segment')})
        self.assertIn('rc/cake1', {r['id'] for r in self.rows_of('cake')})
        self.assert_audit_clean()

        # 过期盘点退回后用当前版本重新核量；已确认实耗与产物继续有效。
        fresh_count = self.count('rc/count-fresh', 'rc/d', 2, 97 * KG,
                                 [{'job': 'rc/j', 'keep': 2 * TON}])
        self.assertEqual(fresh_count['code'], 'OK', fresh_count)
        self.assertEqual(self.row('drug', 'rc/d')['stock'], str(97 * KG))
        seg = self.row('segment', 'rc/confirm-1')
        self.assertEqual((seg['dose'], seg['cake'], seg['filtrate']),
                         (str(2 * KG), 'rc/cake1', 'rc/filter1'))
        self.assert_audit_clean()

    def test_concurrent_confirm_and_count_keep_ledger_consistent(self):
        self.configure_machine('cc/m', 2, 4)
        self.configure_drug('cc/d', 100 * KG)
        self.open_raw('cc/raw', water=6000, D=1)
        self.start_job('cc/j', 'cc/raw', 'cc/m', 'cc/d', 3 * TON, 6 * KG)

        confirm = self.segment_payload('cc/confirm-1', 'cc/j', 'cc/j', 1 * TON, 2 * KG,
                                       job_version=1, cake_id='cc/cake1',
                                       filtrate_id='cc/filter1', raw_id='cc/raw')
        count_payload = self.req('cc/count-1', expected_version=1, drug='cc/d',
                                 witness='盘点见证', stock=9 * KG,
                                 cuts=[{'job': 'cc/j', 'keep': 2 * TON}])
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []

        def worker(action, payload):
            db = Store(self.db_path)
            try:
                barrier.wait(timeout=10)
                outcomes.append((action, service.execute(db, 'sludge', action, payload)))
            except BaseException as exc:  # 线程内异常也要带回主线程断言
                errors.append((action, repr(exc)))
            finally:
                db.close()

        threads = [threading.Thread(target=worker, args=('confirm', confirm)),
                   threading.Thread(target=worker, args=('count', count_payload))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        accepted = [(a, r) for a, r in outcomes if r.get('status') == 'accepted']
        self.assertEqual(len(accepted), 1, outcomes)
        winner = accepted[0][0]

        audit_db = Store(self.db_path)
        try:
            self.assertEqual(service.audit(audit_db)['imbalances'], [])
        finally:
            audit_db.close()

        drug = self.row('drug', 'cc/d')
        has_count = 'cc/count-1' in {r['id'] for r in self.rows_of('count')}
        has_segment = 'cc/confirm-1' in {r['id'] for r in self.rows_of('segment')}
        if winner == 'count':
            # 盘点先入账：库存以盘到值为准，竞争回执因工单版本推进而退回。
            self.assertEqual(drug['stock'], str(9 * KG))
            self.assertTrue(has_count)
            self.assertFalse(has_segment)
        else:
            # 实做先入账：迟到盘点不得覆盖扣药后的库存。
            self.assertEqual(drug['stock'], str(98 * KG))
            self.assertTrue(has_segment)
            self.assertFalse(has_count)


if __name__ == '__main__':
    unittest.main(verbosity=2)
