import argparse
import json
import sqlite3
from pathlib import Path
from .service import GROUPS, HANDLERS, audit, execute, list_rows
from .store import Refusal, Store, dump


def cut(parser):
    parser.add_argument('--at',help='带时区的业务时点')
    parser.add_argument('--seq',type=int,help='已知提交序号上限')


def main(argv=None):
    parser = argparse.ArgumentParser(description='市政污水生化、排泥与再生水供用台账')
    parser.add_argument('--db',required=True,help='SQLite 数据库路径')
    sub = parser.add_subparsers(dest='group',required=True)
    sub.add_parser('init',help='初始化或重开台账')
    demo = sub.add_parser('demo',help='执行离线交班场景')
    demo.add_argument('--fixture',type=Path)
    cut(sub.add_parser('audit',help='盘点物料、来源与责任'))
    for group,help_text in zip(GROUPS,('生化与二沉','污泥脱水与去向','再生水供用')):
        actions = sub.add_parser(group,help=help_text).add_subparsers(dest='action',required=True)
        cut(actions.add_parser('list',help='查询持久台账'))
        for action in HANDLERS[group]:
            actions.add_parser(action).add_argument('--file',required=True,type=Path,help='UTF-8 JSON 写请求')
    args = parser.parse_args(argv)
    store = None
    try:
        store = Store(args.db)
        if args.group=='init':
            result = {'status':'accepted','code':'OK','schema':2}
        elif args.group=='demo':
            from .demo import replay
            result = replay(store,args.fixture)
        elif args.group=='audit':
            result = audit(store,args.at,args.seq)
        elif args.action=='list':
            result = {'entities':list_rows(store,args.group,args.at,args.seq)}
        else:
            result = execute(store,args.group,args.action,json.loads(args.file.read_text(encoding='utf-8')))
    except (OSError, ValueError, Refusal) as exc:
        result = {'status':'refused','code':exc.code if isinstance(exc,Refusal) else 'INVALID_INPUT'}
    except sqlite3.OperationalError as exc:
        if 'locked' not in str(exc) and 'busy' not in str(exc):
            raise
        result = {'status':'retry','code':'LOCK_BUSY'}
    finally:
        if store is not None:
            store.close()
    print(dump(result))
    return {'refused':1,'retry':2}.get(result.get('status'),0)


if __name__=='__main__':
    raise SystemExit(main())
