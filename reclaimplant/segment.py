"""分段二沉的读数约束求解。

见证人提交的 H、U、W、L 或 H-U 都可以是闭区间（单点区间即确数）。
所有已收见证与恒等式 H=U+W+L、非负、H<=反应后菌量 构成一个线性约束
系统。这里用精确有理数上的 Fourier-Motzkin 消元求各变量在**联合可行集**
上的投影区间——逐列分别取交集会丢失 H-U 这类跨变量约束（例如
W=3 且 H-U=4 时 L 被联合锁定为 1）。
"""
from fractions import Fraction

from .store import Refusal, number, require

VARIABLES = ('H', 'U', 'W', 'L')
# 每个可报读数对应的线性式系数（顺序与 VARIABLES 一致）。
EXPRESSIONS = {
    'H': (1, 0, 0, 0),
    'U': (0, 1, 0, 0),
    'W': (0, 0, 1, 0),
    'L': (0, 0, 0, 1),
    'HU': (1, -1, 0, 0),  # H - U
}
READING_KEYS = ('H', 'U', 'W', 'L', 'HU')


class Unsolvable(Exception):
    """全部见证合并后没有同时成立的读数。"""


def parse_span(value, key):
    """把一个读数槽解析成闭区间 (lo, hi) Fraction。

    标量（int/str/Fraction）视为单点区间；两元素列表/元组为闭区间。
    """
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise Refusal('INVALID_INTERVAL', reading=key, value=value)
        lo, hi = number(value[0]), number(value[1])
    else:
        point = number(value)
        lo = hi = point
    require(lo <= hi, 'INVALID_INTERVAL', reading=key, lo=str(lo), hi=str(hi))
    return lo, hi


def collect_spans(p):
    """从写请求中收集全部读数区间；至少要有一项。"""
    spans = []
    for key in READING_KEYS:
        if key in p and p[key] is not None:
            lo, hi = parse_span(p[key], key)
            spans.append((key, lo, hi))
    require(spans, 'MISSING_EVIDENCE')
    return spans


def span_rows(key, lo, hi):
    """闭区间 lo <= expr <= hi 转成两条 <= 不等式。"""
    coeff = EXPRESSIONS[key]
    return [
        (coeff, hi),
        (tuple(-c for c in coeff), -lo),
    ]


def base_rows(biomass):
    """非负、物料守恒恒等式（双向）、H 不超过反应后菌量。"""
    b = number(biomass)
    rows = [
        ((-1, 0, 0, 0), Fraction(0)),  # H >= 0
        ((0, -1, 0, 0), Fraction(0)),  # U >= 0
        ((0, 0, -1, 0), Fraction(0)),  # W >= 0
        ((0, 0, 0, -1), Fraction(0)),  # L >= 0
        ((1, -1, -1, -1), Fraction(0)),   # H - U - W - L <= 0
        ((-1, 1, 1, 1), Fraction(0)),     # 即 H = U + W + L
        ((1, 0, 0, 0), b),                # H <= 反应后菌量
    ]
    return rows


def _eliminate(rows, var):
    positive = [r for r in rows if r[0][var] > 0]
    negative = [r for r in rows if r[0][var] < 0]
    result = [r for r in rows if r[0][var] == 0]
    for (ca, ra) in positive:
        for (cb, rb) in negative:
            coeff = tuple((-cb[var]) * ca[i] + ca[var] * cb[i] for i in range(4))
            rhs = (-cb[var]) * ra + ca[var] * rb
            result.append((coeff, rhs))
    deduped, seen = [], set()
    for coeff, rhs in result:
        if all(c == 0 for c in coeff):
            if rhs < 0:
                raise Unsolvable('contradictory constant constraint')
            continue  # 恒真的 0 <= rhs
        key = (coeff, rhs)
        if key not in seen:
            seen.add(key)
            deduped.append((coeff, rhs))
    return deduped


def project(rows, keep):
    """把除 keep 外的变量消去，返回 keep 在联合可行集上的 (下界, 上界)。"""
    current = rows
    for var in range(4):
        if var != keep:
            current = _eliminate(current, var)
    lo = hi = None
    for coeff, rhs in current:
        c = coeff[keep]
        if c > 0:
            bound = rhs / c
            hi = bound if hi is None else min(hi, bound)
        elif c < 0:
            bound = rhs / c  # c*x <= rhs 且 c<0 => x >= rhs/c
            lo = bound if lo is None else max(lo, bound)
    if lo is not None and hi is not None and lo > hi:
        raise Unsolvable('empty projection')
    return lo, hi


def evaluate(spans, biomass):
    """合并全部见证区间，返回 H/U/W/L 的联合投影区间字典。

    系统无解时抛 Unsolvable。
    """
    rows = base_rows(biomass)
    for key, lo, hi in spans:
        rows.extend(span_rows(key, lo, hi))
    return {key: project(rows, i) for i, key in enumerate(VARIABLES)}


def spans_from_evidence(evidence):
    """把台账中保存的见证日志还原成 evaluate 所需的 spans。

    日志中每项为 [key, lo, hi]（端点为 JSON 安全字符串）。
    """
    spans = []
    for entry in evidence or []:
        for key, lo, hi in entry.get('spans', []):
            spans.append((key, number(lo), number(hi)))
    return spans


def ranges_json(ranges):
    return {key: [str(lo) if lo is not None else None,
                  str(hi) if hi is not None else None]
            for key, (lo, hi) in ranges.items()}


def gate_summary(ranges, config):
    """两个出口的提前交接条件。"""
    h_lo, h_hi = ranges['H']
    w_lo, w_hi = ranges['W']
    l_lo, l_hi = ranges['L']
    area = number(config['area'])
    duration = number(config['duration'])
    max_flux = number(config['max_flux'])
    max_loss = number(config['max_loss'])
    flux_cap = max_flux * area * duration  # H <= max_flux * A * t
    w_unique = w_lo == w_hi
    l_unique = l_lo == l_hi
    flux_ok = h_hi is not None and h_hi <= flux_cap
    loss_ok = l_unique and l_lo <= max_loss
    return {
        'flux_cap': str(flux_cap),
        'max_H': str(h_hi),
        'flux_ok': bool(flux_ok),
        'max_loss': str(max_loss),
        'W': {
            'range': [str(w_lo), str(w_hi)],
            'unique': w_unique,
            'value': str(w_lo) if w_unique else None,
            # 所有仍可能读数给出同一个正 W 时才可登记原泥
            'ready': bool(w_unique and w_lo > 0),
        },
        'L': {
            'range': [str(l_lo), str(l_hi)],
            'unique': l_unique,
            'value': str(l_lo) if l_unique else None,
            # L 唯一、所有可能 H 都满足通量上限、该 L 满足流失上限
            'ready': bool(l_unique and flux_ok and loss_ok),
        },
    }


def recommend(batch, gates):
    """给出一项默认复测建议（建议不是测量结果，也不限制操作员提交哪项证据）。

    策略：两股物料都还不能交接时，默认先争取排泥 W 的复称——W 是原泥
    登记与脱水工单的唯一待定读数，且没有额外的配置上限门；W 一旦被
    锁定为同一正值即可交接脱水。W 已交接而产水未交接时，建议复测 L。
    两股都已具备交接条件后，建议直接结账。
    """
    if batch.get('status') == 'closed':
        return {'target': None, 'kind': 'close', 'code': 'BATCH_CLOSED',
                'message': '该工次已结账。'}
    if not batch.get('raw_released'):
        return {'target': 'W', 'kind': 'reweigh', 'code': 'SLUDGE_FIRST',
                'message': '默认先复称排泥固体 W：所有可能读数给出同一正 W 后即可按冻结排泥水量登记原泥并办理脱水。'}
    if not batch.get('product_released'):
        return {'target': 'L', 'kind': 'retest', 'code': 'EFFLUENT_LOSS_NEXT',
                'message': '原泥已交接；默认复测流失量 L，并核对全部可能 H 的通量上限。'}
    return {'target': None, 'kind': 'close', 'code': 'READY_TO_CLOSE',
            'message': '两股物料均已提前交接，可补交终核读数并整次结账。'}
