from contextlib import redirect_stdout
from io import StringIO
import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from reclaimplant.__main__ import main

ROOT = Path(__file__).resolve().parents[1]
SEALS = ('pkg/seal-A','pkg/seal-B','pkg/seal-C')


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root/'plant.sqlite'
        self.clock = 0

    def cli(self,*args):
        out = StringIO()
        with redirect_stdout(out):
            code = main(['--db',str(self.db),*map(str,args)])
        self.assertIn(code,(0,1,2))
        return json.loads(out.getvalue())

    def at(self):
        self.clock += 1
        return f'2026-01-01T00:{self.clock:02d}:00+00:00'

    def send(self,group,action,payload):
        path = self.root/'request.json'
        path.write_text(json.dumps(payload),encoding='utf-8')
        return self.cli(group,action,'--file',path)

    def put(self,group,action,**payload):
        payload.setdefault('id',f'pkg/{action}-{self.clock+1}')
        payload.setdefault('command_id',f'pkg/{self.clock+1}:{action}')
        payload.setdefault('actor','值班甲')
        payload.setdefault('at',self.at())
        return self.send(group,action,payload)

    def rows(self):
        return {(r['kind'],r['id']):r for r in self.cli('sludge','list')['entities']}

    def version(self,kind,ident):
        return self.rows()[kind,ident]['version']

    def test_sealed_partial_accept_and_leftover_reship(self):
        put = self.put
        # 配置与期初
        self.assertEqual(put('sludge','configure',id='pkg/machine',expected_version=0,kind='machine',config={'max_wet':120000,'min_dose':1,'max_dose':2,'categories':['普通']})['code'],'OK')
        self.assertEqual(put('sludge','configure',id='pkg/drug',expected_version=0,kind='drug',config={'stock':300})['code'],'OK')
        self.assertEqual(put('sludge','configure',id='pkg/receiver1',expected_version=0,kind='receiver',config={'limit':30,'categories':['普通']})['code'],'OK')
        self.assertEqual(put('sludge','configure',id='pkg/receiver2',expected_version=0,kind='receiver',config={'limit':3,'categories':['普通']})['code'],'OK')
        self.assertEqual(put('sludge','opening',id='pkg/raw',expected_version=0,material={'water':100,'D':28,'B':20,'I':4},source_pool='pkg/external',proof='原泥期初证',category='普通')['code'],'OK')
        self.assertEqual(put('sludge','start',id='pkg/job',expected_version=1,raw='pkg/raw',machine='pkg/machine',drug='pkg/drug',wet=100028,allowance=200)['code'],'OK')

        # 封包清单随脱水实做确认提交；总湿重相同但把水错报成干固体须整体拒绝
        before = self.cli('sludge','list')['entities']
        base = dict(job='pkg/job',authorization='pkg/job',wet=50014,dose=60,
                    cake={'water':10,'D':14,'B':6,'I':1},filtrate={'water':39,'B':4,'I':1},loss={'water':1},loss_reason='冲洗损失')
        misreport = [dict(seal='pkg/bad-A',material={'water':4,'D':1008,'B':3,'I':'1/2'}),
                     dict(seal='pkg/bad-B',material={'water':3,'D':3,'B':2,'I':'1/4'}),
                     dict(seal='pkg/bad-C',material={'water':2,'D':3,'B':1,'I':'1/4'})]
        self.assertEqual(sum(1000*Fraction(str(e['material'].get('water',0)))+Fraction(str(e['material'].get('D',0))) for e in misreport),1000*10+14)
        refused = put('sludge','confirm',id='pkg/bad-wet',expected_version=1,cake_id='pkg/bad-wetcake',filtrate_id='pkg/bad-wetfilter',packages=misreport,**base)
        self.assertEqual(refused['code'],'MATERIAL_BALANCE')
        # 包内干固体须为正
        zero = [dict(seal='pkg/zero-A',material={'water':5,'D':11,'B':3,'I':'1/2'}),
                dict(seal='pkg/zero-B',material={'water':3,'D':3,'B':2,'I':'1/4'}),
                dict(seal='pkg/zero-C',material={'water':2,'D':0,'B':1,'I':'1/4'})]
        self.assertEqual(put('sludge','confirm',id='pkg/bad-zero',expected_version=1,cake_id='pkg/bad-zerocake',filtrate_id='pkg/bad-zerofilter',packages=zero,**base)['code'],'INVALID_PACKAGE')
        # 封签须独立
        dup = [dict(seal='pkg/dup',material={'water':5,'D':8,'B':3,'I':'1/2'}),
               dict(seal='pkg/dup',material={'water':5,'D':6,'B':3,'I':'1/2'})]
        self.assertEqual(put('sludge','confirm',id='pkg/bad-dup',expected_version=1,cake_id='pkg/bad-dupcake',filtrate_id='pkg/bad-dupfilter',packages=dup,**base)['code'],'IDENTITY_CONFLICT')
        # 原泥余量、药剂库存和工单余额均保持原样
        self.assertEqual(self.cli('sludge','list')['entities'],before)

        # 合格清单确认成功；重送同一确认只得到原回执
        packages = [dict(seal='pkg/seal-A',material={'water':5,'D':8,'B':3,'I':'1/2'}),
                    dict(seal='pkg/seal-B',material={'water':3,'D':3,'B':2,'I':'1/4'}),
                    dict(seal='pkg/seal-C',material={'water':2,'D':3,'B':1,'I':'1/4'})]
        seg1 = dict(id='pkg/seg1',command_id='pkg/seg1',actor='值班甲',at=self.at(),expected_version=1,
                    cake_id='pkg/cake1',filtrate_id='pkg/filtrate1',packages=packages,**base)
        first = self.send('sludge','confirm',seg1)
        self.assertEqual(first['code'],'OK')
        self.assertEqual(self.send('sludge','confirm',dict(seg1,command_id='pkg/重传seg1')),first)
        # 第二段为无清单旧泥饼，干固体 14，用于占用首站额度
        self.assertEqual(put('sludge','confirm',id='pkg/seg2',expected_version=2,cake_id='pkg/cake2',filtrate_id='pkg/filtrate2',
                             job='pkg/job',authorization='pkg/job',wet=50014,dose=60,
                             cake={'water':1,'D':14},filtrate={'water':48,'B':10,'I':2},loss={'water':1},loss_reason='冲洗损失')['code'],'OK')
        self.assertEqual(put('sludge','close',id='pkg/close',expected_version=3,job='pkg/job')['code'],'OK')

        # 整批仍按原运输流程预订、装运
        self.assertEqual(put('sludge','book',id='pkg/ship1',expected_version=1,cake='pkg/cake1',site='pkg/receiver1',day='2026-01-01')['code'],'OK')
        self.assertEqual(put('sludge','book',id='pkg/ship2',expected_version=1,cake='pkg/cake2',site='pkg/receiver1',day='2026-01-01')['code'],'OK')
        self.assertEqual(put('sludge','load',id='pkg/load1',expected_version=1,shipment='pkg/ship1',witness='交接见证',carrier='运输甲')['code'],'OK')
        # 装运后站方调低当天额度：本单可用余额 22-14=8；类别一度不再合格
        self.assertEqual(put('sludge','configure',id='pkg/receiver1',expected_version=1,kind='receiver',config={'limit':22,'categories':['普通']})['code'],'OK')
        self.assertEqual(put('sludge','configure',id='pkg/receiver1',expected_version=2,kind='receiver',config={'limit':22,'categories':['受控']})['code'],'OK')
        self.assertEqual(put('sludge','arrive',id='pkg/arrive1',expected_version=2,shipment='pkg/ship1',witness='交接见证')['code'],'OK')
        self.assertEqual(put('sludge','accept',id='pkg/accept-blocked',expected_version=3,shipment='pkg/ship1',witness='签认见证',seals=['pkg/seal-A'])['code'],'SEAL_SELECTION')
        self.assertEqual(put('sludge','configure',id='pkg/receiver1',expected_version=3,kind='receiver',config={'limit':22,'categories':['普通']})['code'],'OK')
        # 可行且极大但不符合默认目标（应优先交干泥选 A），以及超出余额的组合，均退回重核
        self.assertEqual(put('sludge','accept',id='pkg/accept-bc',expected_version=3,shipment='pkg/ship1',witness='签认见证',seals=['pkg/seal-B','pkg/seal-C'])['code'],'SEAL_SELECTION')
        self.assertEqual(put('sludge','accept',id='pkg/accept-ab',expected_version=3,shipment='pkg/ship1',witness='签认见证',seals=['pkg/seal-A','pkg/seal-B'])['code'],'SEAL_SELECTION')
        rows = self.rows()
        self.assertEqual((rows['shipment','pkg/ship1']['status'],rows['shipment','pkg/ship1']['version']),('arrived',3))
        for seal in SEALS:
            self.assertEqual(rows['package',seal]['location'],'inspection')

        # 按默认目标签收 A：占用 8，B、C 交承运人隔离
        accept_payload = dict(id='pkg/accept1',command_id='pkg/accept1',actor='值班甲',at=self.at(),expected_version=3,
                              shipment='pkg/ship1',witness='签认见证',seals=['pkg/seal-A'])
        accepted = self.send('sludge','accept',accept_payload)
        self.assertEqual(accepted['code'],'OK')
        self.assertEqual(accepted['seals'],['pkg/seal-A'])
        # 重送首次签认只应得到原回执
        self.assertEqual(self.send('sludge','accept',dict(accept_payload,command_id='pkg/重传签认')),accepted)
        rows = self.rows()
        self.assertEqual(rows['shipment','pkg/ship1']['D'],'8')
        self.assertEqual(rows['shipment','pkg/ship1']['seals'],['pkg/seal-A'])
        self.assertEqual((rows['package','pkg/seal-A']['location'],rows['package','pkg/seal-A']['custodian']),('received','pkg/receiver1'))
        for seal in ('pkg/seal-B','pkg/seal-C'):
            self.assertEqual((rows['package',seal]['location'],rows['package',seal]['custodian']),('station_isolation','运输甲'))
        self.assertEqual(rows['cake','pkg/cake1']['location'],'distributed')

        # 已签收封包、原运输单和整批泥饼都不能再次出运；首站余额也放不下任何余包
        self.assertEqual(put('sludge','book',id='pkg/book-A',expected_version=4,package='pkg/seal-A',site='pkg/receiver2',day='2026-01-01')['code'],'CUSTODY_STATE')
        self.assertEqual(put('sludge','book',id='pkg/book-cake1',expected_version=4,cake='pkg/cake1',site='pkg/receiver2',day='2026-01-01')['code'],'CUSTODY_STATE')
        self.assertEqual(put('sludge','load',id='pkg/reload1',expected_version=4,shipment='pkg/ship1',witness='交接见证',carrier='运输甲')['code'],'CUSTODY_STATE')
        self.assertEqual(put('sludge','book',id='pkg/book-B1',expected_version=4,package='pkg/seal-B',site='pkg/receiver1',day='2026-01-01')['code'],'RECEIVER_CAPACITY')

        # 重开台账（每条命令均独立打开 SQLite），为余包 B 在只剩 3 单位额度的合格站点预订并凭搬运见证改位
        self.assertEqual(put('sludge','book',id='pkg/ship-B',expected_version=4,package='pkg/seal-B',site='pkg/receiver2',day='2026-01-01')['code'],'OK')
        self.assertEqual(put('sludge','relocate',id='pkg/move-B',expected_version=4,package='pkg/seal-B',destination='pkg/ship-B',witness='搬运见证',carrier='运输乙')['code'],'OK')
        rows = self.rows()
        self.assertEqual((rows['package','pkg/seal-B']['location'],rows['package','pkg/seal-B']['custodian']),('transit','运输乙'))
        self.assertEqual(rows['shipment','pkg/ship-B']['status'],'loaded')
        # 另一余包 C 在该站已放不下
        self.assertEqual(put('sludge','book',id='pkg/ship-C',expected_version=4,package='pkg/seal-C',site='pkg/receiver2',day='2026-01-01')['code'],'RECEIVER_CAPACITY')
        # 余包 B 到站在新站整包签收
        self.assertEqual(put('sludge','arrive',id='pkg/arrive-B',expected_version=2,shipment='pkg/ship-B',witness='交接见证')['code'],'OK')
        self.assertEqual(put('sludge','accept',id='pkg/accept-B',expected_version=3,shipment='pkg/ship-B',witness='签认见证')['code'],'OK')

        # 无清单旧泥饼仍按原方式整批签收，且不接受封签
        self.assertEqual(put('sludge','load',id='pkg/load2',expected_version=1,shipment='pkg/ship2',witness='交接见证',carrier='运输丙')['code'],'OK')
        self.assertEqual(put('sludge','arrive',id='pkg/arrive2',expected_version=2,shipment='pkg/ship2',witness='交接见证')['code'],'OK')
        self.assertEqual(put('sludge','accept',id='pkg/accept2-seals',expected_version=3,shipment='pkg/ship2',witness='签认见证',seals=['pkg/seal-A'])['code'],'SEAL_SELECTION')
        self.assertEqual(put('sludge','accept',id='pkg/accept2',expected_version=3,shipment='pkg/ship2',witness='签认见证')['code'],'OK')

        # 沿链审计：原实做段的泥饼、滤液和损失继续对平
        snapshot = self.cli('audit')
        self.assertEqual(snapshot['imbalances'],[])
        entities = {(r['kind'],r['id']):r for r in snapshot['entities']}
        segment,cake1,filtrate1 = entities['segment','pkg/seg1'],entities['cake','pkg/cake1'],entities['influent','pkg/filtrate1']
        for key in ('water','D','B','I'):
            self.assertEqual(Fraction(segment['input'][key]),Fraction(cake1['material'][key])+Fraction(filtrate1['original'][key])+Fraction(segment['loss'][key]))
        # 每只封包的四项实物只归入一个当前去向，能够追溯回原实做段
        inventory = {e['id']:e for e in snapshot['inventory']}
        spots = {seal:(inventory[seal]['location'],inventory[seal]['custodian']) for seal in SEALS}
        self.assertEqual(spots,{'pkg/seal-A':('received','pkg/receiver1'),'pkg/seal-B':('received','pkg/receiver2'),'pkg/seal-C':('station_isolation','运输甲')})
        for seal in SEALS:
            self.assertEqual(entities['package',seal]['segment'],'pkg/seg1')
            self.assertEqual(entities['package',seal]['cake'],'pkg/cake1')
        for key in ('water','D','B','I'):
            self.assertEqual(sum(Fraction(entities['package',seal]['material'][key]) for seal in SEALS),Fraction(cake1['material'][key]))
        # 整批泥饼不再单独入账，旧泥饼照常入账
        self.assertNotIn('pkg/cake1',inventory)
        self.assertEqual((inventory['pkg/cake2']['location'],inventory['pkg/cake2']['custodian']),('received','pkg/receiver1'))
        # 原泥、药剂与工单承诺对平
        self.assertEqual(entities['raw','pkg/raw']['remaining'],{'water':'0','D':'0','B':'0','I':'0'})
        self.assertEqual(entities['drug','pkg/drug']['stock'],'180')
        self.assertEqual((entities['job','pkg/job']['wet_left'],entities['job','pkg/job']['drug_left']),(0,0))
        self.assertEqual(entities['job','pkg/job']['released_drug'],'80')
    def test_sealed_reject_return_and_full_accept(self):
        put = self.put
        self.assertEqual(put('sludge','configure',id='pkg2/machine',expected_version=0,kind='machine',config={'max_wet':120000,'min_dose':1,'max_dose':2,'categories':['普通']})['code'],'OK')
        self.assertEqual(put('sludge','configure',id='pkg2/drug',expected_version=0,kind='drug',config={'stock':300})['code'],'OK')
        self.assertEqual(put('sludge','configure',id='pkg2/receiver',expected_version=0,kind='receiver',config={'limit':20,'categories':['普通']})['code'],'OK')
        self.assertEqual(put('sludge','opening',id='pkg2/raw',expected_version=0,material={'water':60,'D':10,'B':6,'I':2},source_pool='pkg2/external',proof='原泥期初证',category='普通')['code'],'OK')
        self.assertEqual(put('sludge','start',id='pkg2/job',expected_version=1,raw='pkg2/raw',machine='pkg2/machine',drug='pkg2/drug',wet=60010,allowance=100)['code'],'OK')
        packages = [dict(seal='pkg2/seal-P',material={'water':5,'D':6,'B':2,'I':'1/2'}),
                    dict(seal='pkg2/seal-Q',material={'water':3,'D':4,'B':2,'I':'1/2'})]
        self.assertEqual(put('sludge','confirm',id='pkg2/seg',expected_version=1,job='pkg2/job',authorization='pkg2/job',wet=60010,dose=61,
                             cake={'water':8,'D':10,'B':4,'I':1},filtrate={'water':51,'B':2,'I':1},loss={'water':1},loss_reason='冲洗损失',
                             cake_id='pkg2/cake',filtrate_id='pkg2/filter',packages=packages)['code'],'OK')
        # 整批预订、装运、到站后整批拒收：封包随批交承运人隔离
        self.assertEqual(put('sludge','book',id='pkg2/ship',expected_version=1,cake='pkg2/cake',site='pkg2/receiver',day='2026-01-01')['code'],'OK')
        self.assertEqual(put('sludge','load',id='pkg2/load',expected_version=1,shipment='pkg2/ship',witness='交接见证',carrier='运输甲')['code'],'OK')
        self.assertEqual(put('sludge','arrive',id='pkg2/arrive',expected_version=2,shipment='pkg2/ship',witness='交接见证')['code'],'OK')
        self.assertEqual(put('sludge','reject',id='pkg2/reject',expected_version=3,shipment='pkg2/ship',witness='交接见证',reason='站点拒收')['code'],'OK')
        rows = self.rows()
        self.assertEqual((rows['cake','pkg2/cake']['location'],rows['cake','pkg2/cake']['custodian']),('station_isolation','运输甲'))
        for seal in ('pkg2/seal-P','pkg2/seal-Q'):
            self.assertEqual((rows['package',seal]['location'],rows['package',seal]['custodian']),('station_isolation','运输甲'))
        # 凭见证整批搬回厂内隔离，封包随行
        self.assertEqual(put('sludge','relocate',id='pkg2/back',expected_version=4,cake='pkg2/cake',destination='plant_isolation',witness='隔离签收')['code'],'OK')
        rows = self.rows()
        for seal in ('pkg2/seal-P','pkg2/seal-Q'):
            self.assertEqual((rows['package',seal]['location'],rows['package',seal]['custodian']),('plant_isolation','plant'))
        # 重新整批出运并全量签收
        self.assertEqual(put('sludge','book',id='pkg2/ship2',expected_version=5,cake='pkg2/cake',site='pkg2/receiver',day='2026-01-01')['code'],'OK')
        self.assertEqual(put('sludge','load',id='pkg2/load2',expected_version=1,shipment='pkg2/ship2',witness='交接见证',carrier='运输乙')['code'],'OK')
        self.assertEqual(put('sludge','arrive',id='pkg2/arrive2',expected_version=2,shipment='pkg2/ship2',witness='交接见证')['code'],'OK')
        accepted = put('sludge','accept',id='pkg2/accept2',expected_version=3,shipment='pkg2/ship2',witness='签认见证',seals=['pkg2/seal-Q','pkg2/seal-P'])
        self.assertEqual(accepted['code'],'OK')
        self.assertEqual(accepted['seals'],['pkg2/seal-P','pkg2/seal-Q'])
        rows = self.rows()
        self.assertEqual(rows['shipment','pkg2/ship2']['D'],'10')
        for seal in ('pkg2/seal-P','pkg2/seal-Q'):
            self.assertEqual((rows['package',seal]['location'],rows['package',seal]['custodian']),('received','pkg2/receiver'))
        self.assertEqual(self.cli('audit')['imbalances'],[])


if __name__=='__main__':
    unittest.main()
