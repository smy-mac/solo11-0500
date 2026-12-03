"""SQLite 事务、业务身份和双时间实体账。"""
import json
import sqlite3
from datetime import datetime, timezone
from fractions import Fraction


class Refusal(Exception):
    def __init__(self, code, **details):
        self.code, self.details = code, details


def require(condition, code, **details):
    if not condition:
        raise Refusal(code, **details)


def clock(value):
    parsed = datetime.fromisoformat(value)
    require(parsed.tzinfo is not None, 'TIME_ZONE_REQUIRED')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=lambda x: str(x))


def number(value):
    require(isinstance(value, (int, str, Fraction)) and not isinstance(value, bool), 'INVALID_NUMBER')
    result = Fraction(value)
    require(result >= 0, 'NEGATIVE_NUMBER')
    return result


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=2, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.migrate()
        self.at = self.cut = None
        self.changed = []

    def migrate(self):
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version == 2:
            return
        if version > 2:
            self.db.close()
            raise Refusal('UNSUPPORTED_SCHEMA')
        self.db.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS migration(version INTEGER PRIMARY KEY);
        INSERT OR IGNORE INTO migration VALUES(1),(2);
        CREATE TABLE IF NOT EXISTS request(
          seq INTEGER PRIMARY KEY, command_id TEXT UNIQUE NOT NULL, action TEXT NOT NULL,
          identity TEXT NOT NULL, payload TEXT NOT NULL, business_at TEXT NOT NULL,
          received_at TEXT NOT NULL, receipt TEXT);
        CREATE TABLE IF NOT EXISTS request_alias(
          command_id TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES request);
        CREATE TABLE IF NOT EXISTS actual(
          action TEXT, identity TEXT, seq INTEGER NOT NULL REFERENCES request,
          PRIMARY KEY(action,identity));
        CREATE TABLE IF NOT EXISTS entity(
          kind TEXT, id TEXT, version INTEGER, seq INTEGER NOT NULL REFERENCES request,
          at TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(kind,id,version));
        CREATE INDEX IF NOT EXISTS entity_cut ON entity(kind,id,at,seq);
        PRAGMA user_version=2;
        COMMIT;
        ''')

    def close(self):
        self.db.close()

    def rows(self, kind=None):
        rows = self.db.execute('''SELECT kind,id,version,body FROM entity e
            WHERE (? IS NULL OR kind=?) AND version=(SELECT max(version) FROM entity
            WHERE kind=e.kind AND id=e.id AND (? IS NULL OR at<=?) AND (? IS NULL OR seq<=?))
            ORDER BY kind,id''', (kind,kind,self.at,self.at,self.cut,self.cut))
        return [dict(json.loads(r['body']), id=r['id'], version=r['version'], kind=r['kind']) for r in rows]

    def get(self, kind, ident, optional=False):
        result = next((row for row in self.rows(kind) if row['id']==ident), None)
        require(result is not None or optional, 'NOT_CONFIGURED_OR_UNKNOWN', entity=ident, kind=kind)
        return result

    def put(self, kind, ident, body, *, new=False, evidence=False):
        require(isinstance(ident,str) and bool(ident), 'INVALID_ID')
        old = self.db.execute('SELECT version,at FROM entity WHERE kind=? AND id=? ORDER BY version DESC LIMIT 1', (kind,ident)).fetchone()
        require(not new or old is None, 'IDENTITY_CONFLICT', entity=ident)
        require(evidence or old is None or old['at'] <= self.event_at, 'TIME_BACKWARD', entity=ident)
        version = 1 if old is None else old['version']+1
        body = {k:v for k,v in body.items() if k not in ('kind','id','version')}
        self.db.execute('INSERT INTO entity VALUES(?,?,?,?,?,?)', (kind,ident,version,self.seq,(body.get('sampled',self.event_at) if evidence else self.event_at),dump(body)))
        self.changed.append({'kind':kind,'id':ident,'version':version})
        return version

    def identity(self, ident, origin):
        self.put('material_identity', ident, {'origin':origin}, new=True)

    def current_at(self, row, at):
        latest = self.db.execute('SELECT at FROM entity WHERE kind=? AND id=? AND version=?', (row['kind'],row['id'],row['version'])).fetchone()
        require(latest['at']<=at,'TIME_BACKWARD',entity=row['id'])

    def expect(self, row, expected):
        require(type(expected) is int and row['version']==expected, 'STALE_VERSION', entity=row['id'], current=row['version'])

    def run(self, action, data, handler, fault=None):
        try:
            ident, key, actor = (data[k] for k in ('id','command_id','actor'))
            require(all(isinstance(v,str) and v for v in (ident,key,actor)), 'INVALID_ID')
            at = clock(data['at'])
            received = clock(data.get('received_at',data['at']))
            expected = data['expected_version']
            require(type(expected) is int and expected >= 0, 'INVALID_VERSION')
            require(at<=received, 'RECEIPT_BEFORE_ACTION')
            payload = {k:v for k,v in data.items() if k!='command_id'}
            payload.update(at=at,received_at=received)
            canonical = dump(payload)
            actual_id = f'{ident}:{expected}' if action.endswith('.configure') else ident
            self.db.execute('BEGIN IMMEDIATE')
            prior = self.db.execute('SELECT * FROM request WHERE command_id=?',(key,)).fetchone()
            if prior is None:
                prior = self.db.execute('SELECT r.* FROM request_alias a JOIN request r USING(seq) WHERE a.command_id=?',(key,)).fetchone()
            if prior is None:
                prior = self.db.execute('SELECT r.* FROM actual a JOIN request r USING(seq) WHERE a.action=? AND a.identity=?',(action,actual_id)).fetchone()
            if prior is not None:
                require(prior['action']==action and prior['payload']==canonical, 'IDENTITY_CONFLICT')
                if key!=prior['command_id']:
                    self.db.execute('INSERT OR IGNORE INTO request_alias VALUES(?,?)',(key,prior['seq']))
                self.db.commit()
                return json.loads(prior['receipt'])
            self.seq = self.db.execute('INSERT INTO request(command_id,action,identity,payload,business_at,received_at) VALUES(?,?,?,?,?,?)', (key,action,ident,canonical,at,received)).lastrowid
            self.event_at, self.received, self.changed = at, received, []
            self.at = self.cut = None
            self.db.execute('SAVEPOINT work')
            try:
                result = handler(self,payload)
                if fault:
                    fault(action)
                self.db.execute('INSERT INTO actual VALUES(?,?,?)',(action,actual_id,self.seq))
                receipt = dict(result or {}, status='accepted', code=(result or {}).get('code','OK'))
            except (Refusal, KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
                self.db.execute('ROLLBACK TO work')
                self.changed.clear()
                receipt = dict(status='refused', code=exc.code if isinstance(exc,Refusal) else 'INVALID_FIELDS', details=exc.details if isinstance(exc,Refusal) else {})
            self.db.execute('RELEASE work')
            receipt.update(id=ident, seq=self.seq, adopted_version=expected, updates=self.changed)
            self.db.execute('UPDATE request SET receipt=? WHERE seq=?',(dump(receipt),self.seq))
            self.db.commit()
            return json.loads(dump(receipt))
        except sqlite3.OperationalError as exc:
            self.db.rollback()
            if 'locked' in str(exc) or 'busy' in str(exc):
                return {'status':'retry','code':'LOCK_BUSY'}
            raise
        except (Refusal, KeyError, ValueError, TypeError) as exc:
            self.db.rollback()
            return {'status':'refused','code':exc.code if isinstance(exc,Refusal) else 'INVALID_FIELDS'}
        except BaseException:
            self.db.rollback()
            raise

    def read(self, kinds=None, at=None, seq=None):
        self.at, self.cut = clock(at) if at else None, seq
        try:
            return [r for r in self.rows() if kinds is None or r['kind'] in kinds]
        finally:
            self.at = self.cut = None
