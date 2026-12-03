"""四个独立物料分量，采用有理数。"""
from .store import number, require

FIELDS = ('water','D','B','I')


def vector(body):
    require(isinstance(body,dict) and not (body.keys()-set(FIELDS)), 'INVALID_MATERIAL')
    return {key:number(body.get(key,0)) for key in FIELDS}


def scale(body, ratio):
    return {k:v*ratio for k,v in vector(body).items()}


def total(parts):
    result = vector({})
    for part in parts:
        for key,value in vector(part).items():
            result[key] += value
    return result


def merge(parts, source, body):
    return dict(parts, **{source:total([parts.get(source,{}),body])})


def split(parts, amount):
    water = total(parts.values())['water']
    require(water>0 and 0<=amount<=water,'INSUFFICIENT_STOCK')
    ratio = amount/water
    return ({k:scale(v,ratio) for k,v in parts.items()}, {k:scale(v,1-ratio) for k,v in parts.items()})


def wet(body):
    m = vector(body)
    return 1000*m['water']+m['D']


def moisture(body):
    return 1000*vector(body)['water']/wet(body) if wet(body) else None
