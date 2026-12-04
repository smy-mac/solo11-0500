"""可按罐启用的双检放行、独立复核与更正处置。

每个用例都在临时 SQLite 台账上通过公开 CLI/服务入口重放，
覆盖题目给出的分歧阈值、共用分析仪、撤回差异与部分交水叙事。
"""
import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from reclaimplant import service
from reclaimplant.quality import decision, independent_pairs
from reclaimplant.store import Store, clock

FIXTURE = Path(__file__).resolve().parents[1]/'fixtures'/'reuse-dual.json'
T = 'dualcheck/tank'


class DualCheckTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name)/'dual.sqlite'
        self.db = Store(self.db_path)
        self.steps = json.loads((FIXTURE).read_text(encoding='utf-8'))

    def replay(self, stop=None, mutate=None):
        for i, step in enumerate(self.steps[:stop]):
            payload = mutate(step['payload']) if mutate else step['payload']
            result = service.execute(self.db, step['group'], step['action'], payload)
            self.assertEqual((result['status'], result['code']), tuple(step['expect']), (i, step, result))
        return self.db

    def tank(self):
        return self.db.get('tank', T)

    def test_independent_pair_requires_both_lab_and_analyzer_distinct(self):
        rows = [
            {'id': 'x', 'laboratory': 'L1', 'analyzer': 'A1'},
            {'id': 'y', 'laboratory': 'L2', 'analyzer': 'A1'},  # 与 x 共用分析仪
            {'id': 'z', 'laboratory': 'L1', 'analyzer': 'A2'},  # 与 x 共用实验室
        ]
        # y、z 之间实验室和分析仪都不同，仍是独立对；x 与谁都不成对。
        self.assertEqual(independent_pairs(rows), [['y', 'z']])
        # 三份全部共用同一分析仪时，不存在任何独立对。
        shared = [dict(r, analyzer='A1') for r in rows]
        self.assertEqual(independent_pairs(shared), [])
        rows.append({'id': 'w', 'laboratory': 'L2', 'analyzer': 'A2'})
        # w 与 y 共用实验室 L2，故只与 x 独立；y、z 仍独立。
        self.assertEqual(independent_pairs(rows), [['w', 'x'], ['y', 'z']])

    def test_dual_sample_requires_laboratory_and_analyzer_identity(self):
        self.replay(stop=8)  # 罐、接触就绪，尚未登记双检样本
        base = self.steps[8]['payload']
        missing = dict(base, id='dualcheck/no-identity', command_id='缺身份', laboratory='')
        result = service.execute(self.db, 'reuse', 'sample', missing)
        self.assertEqual(result['code'], 'MISSING_EVIDENCE')

    def test_conflicting_latest_reports_block_use_without_cherry_picking(self):
        # 登记 A=3、B=5：道路阈值 4 应判分歧停用；冷却阈值 6 仍需独立成对。
        self.replay(stop=8)
        a = dict(self.steps[8]['payload'], values={'B': 3, 'I': 2, 'D': 2})
        b = dict(self.steps[9]['payload'], values={'B': 5, 'I': 2, 'D': 2})
        service.execute(self.db, 'reuse', 'sample', a)
        service.execute(self.db, 'reuse', 'sample', b)
        tank = self.tank()
        at = clock('2026-02-01T01:02:00+00:00')
        self.assertEqual(decision(self.db, tank, 'road', at)['code'], 'CONFLICTING_SAMPLES')
        cooling = decision(self.db, tank, 'cooling', at)
        self.assertEqual(cooling['code'], 'QUALIFIED')
        self.assertEqual(cooling['independent_pairs'], [['dualcheck/A', 'dualcheck/B']])

    def test_shared_analyzer_loses_independent_review(self):
        self.replay(stop=8)
        a = dict(self.steps[8]['payload'], values={'B': 3, 'I': 2, 'D': 2})
        b = dict(self.steps[9]['payload'], analyzer='分析仪一', values={'B': 3, 'I': 2, 'D': 2})
        service.execute(self.db, 'reuse', 'sample', a)
        service.execute(self.db, 'reuse', 'sample', b)
        tank = self.tank()
        at = clock('2026-02-01T01:02:00+00:00')
        self.assertEqual(decision(self.db, tank, 'cooling', at)['code'], 'INDEPENDENT_REVIEW_MISSING')

    def test_full_credential_survives_single_withdrawal_but_correction_opens_cases(self):
        self.replay()  # 完整叙事
        takes = {t['id']: t for t in self.db.rows('take')}
        # 第一笔道路交水冻结了 A、B、C 三份报告与三对独立关系。
        first = takes['dualcheck/road-take-1']
        self.assertEqual([c['sample'] for c in first['reports']], ['dualcheck/A', 'dualcheck/B', 'dualcheck/C'])
        self.assertEqual(len(first['independent_pairs']), 3)
        # 第二笔道路交水在 A 撤回后，只冻结现存的 B、C。
        second = takes['dualcheck/road-take-2']
        self.assertEqual([c['sample'] for c in second['reports']], ['dualcheck/B', 'dualcheck/C'])
        cases = {c['id']: c for c in self.db.rows('case')}
        # C 更正为 B=5 超过道路阈值 4，两笔道路交水都失去独立支撑，各开一单。
        self.assertEqual(set(cases), {'dualcheck/road-take-1', 'dualcheck/road-take-2'})
        self.assertTrue(all(c['status'] == 'open' for c in cases.values()))
        # 实取水量与来源份额仍按原回执保留。
        for take in (first, second):
            self.assertEqual(sum(Fraction(v['water']) for v in take['parts'].values()), Fraction(take['water']))
        # 冷却交水在 C=5（阈值 6）下仍由 B、C 独立支撑，不开处置单。
        self.assertNotIn('dualcheck/cool-take-1', cases)
        cool = takes['dualcheck/cool-take-1']
        self.assertEqual([c['sample'] for c in cool['reports']], ['dualcheck/B', 'dualcheck/correct-C'])

    def test_withdrawal_alone_does_not_open_case_when_pair_remains(self):
        # 只走到撤回 A：第一笔交水凭据内 B、C 仍独立，不应开单。
        self.replay(stop=15)
        self.assertEqual(self.db.rows('case'), [])
        reassessment = next(r for r in self.db.rows('reassessment'))
        self.assertTrue(reassessment['qualified'])
        self.assertEqual(reassessment['surviving_pairs'], [['dualcheck/B', 'dualcheck/C']])

    def test_per_use_reservation_voiding_and_remaining_commitment_lock(self):
        self.replay()
        reservations = {r['id']: r for r in self.db.rows('reservation')}
        road = reservations['dualcheck/road-res']
        self.assertEqual(road['status'], 'void')
        self.assertEqual(road['reason'], 'QUALITY_CORRECTION')
        self.assertEqual(road['remaining'], '10')  # 余量锁住，不能再取
        # 冷却预留不受道路更正影响并已兑现。
        self.assertEqual(reservations['dualcheck/cool-res']['status'], 'fulfilled')
        # 新一轮合格样可支持新的道路预留，但旧预留不恢复。
        self.assertEqual(reservations['dualcheck/new-road-res']['status'], 'reserved')

    def test_correction_replay_does_not_duplicate_cases(self):
        self.replay()
        before = sorted((c['kind'], c['id'], c['version']) for c in self.db.rows('case'))
        for step in self.steps:
            if step['action'] == 'correct':
                service.execute(self.db, 'reuse', 'correct', step['payload'])
        after = sorted((c['kind'], c['id'], c['version']) for c in self.db.rows('case'))
        self.assertEqual(before, after)
        reassessments = [r['id'] for r in self.db.rows('reassessment')]
        self.assertEqual(len(reassessments), len(set(reassessments)))

    def test_credential_cannot_be_backfilled_by_later_report(self):
        # 撤回 A 之后再读旧交水：凭据快照只含当时冻结的报告，不被后入账报告补写。
        path = Path(self.temp.name)/'backfill.sqlite'
        db = Store(path)
        for i, step in enumerate(self.steps[:15]):
            result = service.execute(db, step['group'], step['action'], step['payload'])
            self.assertEqual((result['status'], result['code']), tuple(step['expect']))
        take = next(t for t in db.rows('take') if t['id'] == 'dualcheck/road-take-1')
        self.assertEqual([c['sample'] for c in take['reports']], ['dualcheck/A', 'dualcheck/B', 'dualcheck/C'])
        db.close()
        fresh = Store(path)
        reloaded = next(t for t in fresh.rows('take') if t['id'] == 'dualcheck/road-take-1')
        self.assertEqual(reloaded['reports'], take['reports'])
        fresh.close()

    def test_dual_check_is_per_tank_and_single_check_flow_unchanged(self):
        # 未启用双检的罐：样本不要求实验室/分析仪，裁决沿用单份样本路径。
        single = Store(Path(self.temp.name)/'single.sqlite')
        self.addCleanup(single.close)
        for step in json.loads((FIXTURE.parent/'reuse-normal.json').read_text(encoding='utf-8')):
            result = service.execute(single, step['group'], step['action'], step['payload'])
            self.assertEqual((result['status'], result['code']), tuple(step['expect']), step)
        tank = single.get('tank', 'reuse-normal/tank')
        self.assertFalse(tank.get('dual_check'))  # 未启用双检的罐保持关闭
        decision_row = decision(single, tank, 'road', clock('2026-01-01T01:36:00+00:00'))
        self.assertEqual(decision_row['code'], 'QUALIFIED')
        self.assertIn('sample', decision_row)  # 单检仍返回单一样本依据
        self.assertNotIn('independent_pairs', decision_row)


if __name__ == '__main__':
    unittest.main()
