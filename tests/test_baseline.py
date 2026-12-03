from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from reclaimplant import dewater, reactor, service
from reclaimplant.__main__ import main
from reclaimplant.demo import FIXTURES
from reclaimplant.store import Store

ROOT = Path(__file__).resolve().parents[1]


class PlantTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for module in (service,reactor,dewater):
            print(module.__file__,flush=True)
            if not Path(module.__file__).resolve().is_relative_to(ROOT/'reclaimplant'):
                raise AssertionError('导入的业务模块不在当前仓库')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root/'plant.sqlite'

    def args(self,*args):
        return [sys.executable or shutil.which('python3') or os.readlink('/proc/self/exe'),'-B','-m','reclaimplant','--db',str(self.db),*map(str,args)]

    def cli(self,*args):
        out = StringIO()
        with redirect_stdout(out):
            code = main(self.args(*args)[4:])
        self.assertIn(code,(0,1,2))
        return json.loads(out.getvalue())

    def put(self,group,action,payload):
        path = self.root/'request.json'
        path.write_text(json.dumps(payload),encoding='utf-8')
        return self.cli(group,action,'--file',path)

    def fixture_steps(self,name):
        return json.loads((FIXTURES/f'{name}.json').read_text(encoding='utf-8'))

    def fixture(self,name):
        # Invoke every action through its normal CLI entry, then reopen before reading.
        for step in self.fixture_steps(name):
            receipt = self.put(step['group'],step['action'],step['payload'])
            self.assertEqual([receipt['status'],receipt['code']],step['expect'],receipt)
        snapshot = self.cli('audit')
        self.assertEqual(snapshot['imbalances'],[])
        return {(r['kind'],r['id'].split('/')[-1]):r for r in snapshot['entities']}

    def api_prefix(self,name,last):
        db = Store(self.db)
        for step in self.fixture_steps(name)[:last]:
            result = service.execute(db,step['group'],step['action'],step['payload'])
            self.assertEqual((result['status'],result['code']),tuple(step['expect']))
        return db

    def test_process_independent(self):
        rows = self.fixture('process-normal')
        branches = [rows['reaction','actual'+i] for i in ('a','b')]
        for k, expected in [('water',25),('B',5),('I',1)]:
            self.assertEqual(sum(Fraction(p[k]) for r in branches for p in r['parts'].values()),expected)
        self.assertEqual(rows['reaction','actuala']['shortfall'],'1/2')
        tank = rows['equalizer','eq']
        self.assertEqual(tank['parts']['process-normal/first']['water'],'45')
        self.assertEqual(tank['parts']['process-normal/second']['I'],'3/4')
        self.assertEqual(rows['product','a-setwater']['original']['D'],'1')

    def test_process_capacity_and_missing_evidence(self):
        rows = self.fixture('process-failure')
        self.assertEqual(rows['influent','extra']['remaining']['water'],'1')
        self.assertEqual(rows['influent','missing']['status'],'pending')
        self.assertEqual(rows['plan','held']['status'],'held')
        self.assertEqual(rows['plan','held']['half']['process-failure/a'],['WATER_LIMIT'])

    def test_sludge_independent(self):
        rows = self.fixture('sludge-normal')
        self.assertEqual(rows['drug','drug']['stock'],'180')
        self.assertEqual(rows['raw','raw']['remaining']['D'],'0')
        self.assertEqual(rows['cake','firstcake']['location'],'received')
        self.assertEqual(rows['cake','firstcake']['custodian'],'sludge-normal/receiver')
        self.assertEqual(rows['influent','firstfilter']['status'],'pending')

    def test_sludge_interruption_and_filter_load(self):
        rows = self.fixture('sludge-failure')
        self.assertEqual(rows['plan','before-filter']['status'],'recheck')
        self.assertEqual(rows['plan','after-filter']['blocked']['sludge-failure/small'],['REACTION_LIMIT'])
        self.assertEqual(rows['reaction','shift-actualnew-shift']['R'],'22')
        self.assertEqual(rows['job','job']['authorization'],'sludge-failure/resume')
        self.assertEqual(rows['shipment','ship']['status'],'rejected')
        self.assertEqual(rows['shipment','new-ship']['status'],'accepted')
        self.assertEqual(rows['drug','drug']['stock'],'180')
        snapshot = self.cli('sludge','list','--at','2026-01-01T00:03:00+00:00')
        original = next(r for r in snapshot['entities'] if r['kind']=='raw' and r['id'].endswith('/raw'))
        self.assertEqual(original['remaining'],dict(water='50',D='10000',B='10',I='2'))

    def test_reuse_normal_cross_rule(self):
        rows = self.fixture('reuse-normal')
        self.assertEqual(rows['take','cool-take']['rule'],'用途规则/cooling')
        self.assertEqual(rows['take','after-version']['rule'],'用途规则/cooling-v2')
        self.assertEqual(rows['reservation','old-res']['reason'],'GENERATION_CHANGED')

    def test_late_correction_and_dual_cutoff(self):
        rows = self.fixture('reuse-failure')
        for name in ('road-take','cool-take'):
            take = rows['take',name]
            self.assertEqual([m['water'] for m in take['parts'].values()],['8','12'])
        self.assertEqual(rows['case','cool-take']['status'],'closed')
        self.assertNotIn(('case','road-take'),rows)
        self.assertEqual(rows['reservation','unfulfilled']['reason'],'QUALITY_CORRECTION')
        self.assertEqual(rows['take','other-take']['water'],'20')
        with closing(sqlite3.connect(self.db)) as db:
            correction = db.execute("SELECT seq FROM request WHERE identity='reuse-failure/correction'").fetchone()[0]
        at = '2026-01-01T01:38:00+00:00'
        before = self.cli('reuse','list','--at',at,'--seq',correction-1)
        after = self.cli('reuse','list','--at',at,'--seq',correction)
        for snapshot,code in [(before,'QUALIFIED'),(after,'QUALITY_LIMIT')]:
            tank = next(r for r in snapshot['entities'] if r['id']=='reuse-failure/tank')
            self.assertEqual(tank['qualification']['cooling']['code'],code)
            self.assertEqual(sum(Fraction(p['water']) for p in tank['parts'].values()),60)

    def test_production_normal_and_flux_failure(self):
        rows = self.fixture('plant-normal')
        self.assertEqual(rows['settlement','s1']['end_M'],'100')
        self.assertEqual(rows['settlement','next-s']['flags'],['FLUX_LIMIT'])
        self.assertEqual(rows['settlement','next-s']['L'],'0')
        self.assertIn(('take','initial-take'),rows)

    def test_production_pause_and_recovery(self):
        rows = self.fixture('plant-failure')
        self.assertEqual(rows['settlement','s1']['end_M'],'55')
        self.assertEqual(rows['settlement','s1']['L'],'45')
        self.assertIn('BIOMASS_TOO_LOW',rows['plan','next-plan']['blocked']['plant-failure/main'])
        self.assertEqual(rows['settlement','recovered']['end_M'],'61')
        self.assertFalse(rows['pool','main']['paused'])
        self.assertEqual(rows['reservation','prior-res']['reason'],'PRODUCTION_PAUSED')
        self.assertIn(('take','unaffected-take'),rows)
        self.assertEqual(rows['isolation','isolate']['parts']['plant-failure/s1water']['D'],'45')

    def test_atomic_failure_then_reopen_and_retry(self):
        steps = self.fixture_steps('sludge-normal')
        index = next(i for i,s in enumerate(steps) if s['action']=='confirm')
        step = steps[index]
        db = self.api_prefix('sludge-normal',index)
        before = db.rows()
        request_count = db.db.execute('SELECT count(*) FROM request').fetchone()[0]

        def fault(action):
            self.assertEqual(action,'sludge.confirm')
            self.assertTrue(db.get('influent','sludge-normal/firstfilter'))
            raise sqlite3.OperationalError('injected failure after cross-group write')

        with self.assertRaises(sqlite3.OperationalError):
            service.execute(db,'sludge','confirm',step['payload'],fault)
        db.close()
        db = Store(self.db)
        try:
            self.assertEqual(db.rows(),before)
            self.assertEqual(db.db.execute('SELECT count(*) FROM request').fetchone()[0],request_count)
        finally:
            db.close()
        original = self.put('sludge','confirm',step['payload'])
        self.assertEqual(original['code'],'OK')
        same = dict(step['payload'],command_id='重传')
        self.assertEqual(self.put('sludge','confirm',same),original)
        self.assertEqual(self.put('sludge','confirm',dict(same,id='其他段'))['code'],'IDENTITY_CONFLICT')
        self.assertEqual(self.put('sludge','confirm',dict(same,command_id='异文',dose=61))['code'],'IDENTITY_CONFLICT')
        self.assertEqual(self.put('sludge','confirm',dict(same,command_id='非法',id='非法',unknown=1))['code'],'INVALID_FIELDS')

    def test_two_independent_take_processes(self):
        name = 'reuse-normal'
        steps = self.fixture_steps(name)
        index = next(i for i,s in enumerate(steps) if s['payload']['id'].endswith('/road-take'))
        self.api_prefix(name,index).close()
        paths = [self.root/'take-a.json',self.root/'take-b.json']
        for path in paths:
            p = dict(steps[index]['payload'],id=path.stem,command_id=path.stem)
            path.write_text(json.dumps(p),encoding='utf-8')
        procs = [subprocess.Popen(self.args('reuse','take','--file',p),cwd=ROOT,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for p in paths]
        answers = [json.loads(proc.communicate(timeout=15)[0]) for proc in procs]
        self.assertEqual(sorted(r['code'] for r in answers),['OK','STALE_VERSION'])
        rows = self.cli('audit')['entities']
        self.assertEqual([r['water'] for r in rows if r['kind']=='take'],['20'])
        tank = next(r for r in rows if r['id']=='reuse-normal/tank')
        self.assertEqual(sum(Fraction(p['water']) for p in tank['parts'].values()),80)

    def test_demo_replay(self):
        self.assertEqual(self.cli('init')['schema'],2)
        first = self.cli('demo')
        self.assertEqual(first['status'],'accepted')
        self.assertEqual(first['imbalances'],[])
        self.assertEqual(self.cli('demo'),first)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM migration').fetchone()[0],2)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_return_capacity_rejects_whole_settlement(self):
        steps = self.fixture_steps('process-normal')
        index = next(i for i,s in enumerate(steps) if s['action']=='settle')
        db = self.api_prefix('process-normal',index)
        try:
            step = steps[index]['payload']
            now = step['at']
            config = dict(id='process-normal/eq',command_id='降低余容',actor='值班甲',at=now,expected_version=4,kind='equalizer',config={'capacity':75})
            self.assertEqual(service.execute(db,'process','configure',config)['code'],'OK')
            before = db.rows()
            returned = dict(step,command_id='回流失败',effluent=12,return_water='1/2')
            refused = service.execute(db,'process','settle',returned)
            self.assertEqual(refused['code'],'CAPACITY_EXCEEDED')
            self.assertEqual(db.rows(),before)
            self.assertEqual(service.execute(db,'process','settle',step)['code'],'OK')
            self.assertEqual(service.audit(db)['imbalances'],[])
        finally:
            db.close()

    def test_quality_limits_equalities_conflict_and_expiry(self):
        steps = self.fixture_steps('reuse-normal')
        index = next(i for i,s in enumerate(steps) if s['payload']['id'].endswith('/main'))
        db = self.api_prefix('reuse-normal',index)
        try:
            payload = steps[index]['payload']
            boundary = dict(payload,values=dict(B=100,I=30,D=30))
            self.assertEqual(service.execute(db,'reuse','sample',boundary)['code'],'OK')
            tank = db.get('tank',payload['tank'])
            from reclaimplant.quality import decision
            from reclaimplant.store import clock
            at = clock(payload['at'])
            self.assertEqual(decision(db,tank,'cooling',at)['code'],'QUALIFIED')
            self.assertEqual(decision(db,tank,'road',clock('2026-01-01T03:33:00Z'))['code'],'QUALIFIED')
            self.assertEqual(decision(db,tank,'road',clock('2026-01-01T03:33:00.000001Z'))['code'],'SAMPLE_EXPIRED')
            conflicting = dict(boundary,id='另一样本',command_id='同时间不同值',values=dict(B=100,I='301/10',D=30))
            self.assertEqual(service.execute(db,'reuse','sample',conflicting)['code'],'OK')
            self.assertEqual(decision(db,tank,'cooling',at)['code'],'CONFLICTING_SAMPLES')
        finally:
            db.close()
