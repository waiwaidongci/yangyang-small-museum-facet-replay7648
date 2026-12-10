"""课堂选柜的有状态柜务：柜册登记、抽样记录、排课单与门口回读。

柜号 key 与库存指纹保持稳定，柜牌 label 可换；推荐只看库存与需求，不看目录排序，
所以"换柜牌也认得出哪柜更合适"。试排（classroom.trial_*）是纯函数不走这里，
排课单落地后才能在门口凭课单号放行与回读。
"""
from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import classroom
from .classroom import (DEFERRED, EARLY, cabinet_input, class_input,
                        probability_view, rank_cabinets, remaining_stock, success_probability)
from .editions import identifier, integer
import json


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS classroom_cabinet(
        key TEXT PRIMARY KEY, label TEXT NOT NULL, initial_stock TEXT NOT NULL,
        stock TEXT NOT NULL, fingerprint TEXT NOT NULL,
        catalog_rank INTEGER, registered_at INTEGER NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS classroom_draw(
        draw_id TEXT PRIMARY KEY, cabinet TEXT NOT NULL REFERENCES classroom_cabinet(key),
        schedule TEXT REFERENCES classroom_schedule(schedule_id),
        drawn TEXT NOT NULL, draw_count INTEGER NOT NULL, at INTEGER NOT NULL,
        received INTEGER NOT NULL, record_hash TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS classroom_schedule(
        schedule_id TEXT PRIMARY KEY, mode TEXT NOT NULL, first_class TEXT NOT NULL,
        second_class TEXT NOT NULL, first_cabinet TEXT NOT NULL REFERENCES classroom_cabinet(key),
        second_cabinet TEXT, plan TEXT NOT NULL, first_draw TEXT REFERENCES classroom_draw(draw_id),
        second_released_at INTEGER, created_at INTEGER NOT NULL
    )''')


def _cabinet_row(db, key, required=True):
    row = db.execute('SELECT * FROM classroom_cabinet WHERE key=?', (key,)).fetchone()
    if row is None and required:
        raise ServiceError(404, 'unknown_cabinet', 'Register the cabinet before classroom use')
    return row


def register_cabinet(db, data):
    cabinet = cabinet_input(data)
    label = data.get('label', cabinet['key'])
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 120:
        raise ValueError('label must contain 1–120 characters')
    label = label.strip()
    at = integer(data['at'], 'at')
    catalog_rank = integer(data['catalog_rank'], 'catalog_rank', 1) if 'catalog_rank' in data else None
    stock = cabinet['stock']
    fingerprint = payload_hash({'stock': stock})
    existing = db.execute('SELECT * FROM classroom_cabinet WHERE key=?', (cabinet['key'],)).fetchone()
    if existing is not None:
        if existing['fingerprint'] != fingerprint:
            raise ServiceError(409, 'cabinet_stock_changed',
                               'Re-register inventory changes through the relabel/count workflow')
        if existing['label'] != label or existing['catalog_rank'] != catalog_rank:
            db.execute('UPDATE classroom_cabinet SET label=?, catalog_rank=? WHERE key=?',
                       (label, catalog_rank, cabinet['key']))
            changed = True
        else:
            changed = False
        return {'key': cabinet['key'], 'label': label, 'stock': stock,
                'fingerprint': fingerprint, 'registered': False, 'changed': changed}
    # 两个柜可以有完全相同的库存（题目中两柜各一件橡木、一件胡桃木）；
    # 库存指纹只作内容识别，柜的身份只由 key 决定。
    raw = encode(stock)
    db.execute('''INSERT INTO classroom_cabinet(key,label,initial_stock,stock,fingerprint,
                 catalog_rank,registered_at) VALUES(?,?,?,?,?,?,?)''',
               (cabinet['key'], label, raw, raw, fingerprint, catalog_rank, at))
    return {'key': cabinet['key'], 'label': label, 'stock': stock,
            'fingerprint': fingerprint, 'registered': True, 'changed': True}


def relabel_cabinet(db, data):
    key = identifier(data['key'], 'key')
    row = _cabinet_row(db, key)
    label = data.get('label', row['label'])
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 120:
        raise ValueError('label must contain 1–120 characters')
    label = label.strip()
    catalog_rank = row['catalog_rank']
    if 'catalog_rank' in data:
        catalog_rank = integer(data['catalog_rank'], 'catalog_rank', 1)
    if 'stock' in data or 'inventory' in data:
        refreshed = cabinet_input({'key': key, 'stock': data.get('stock', data.get('inventory'))})
        stock = refreshed['stock']
        fingerprint = payload_hash({'stock': stock})
        db.execute('UPDATE classroom_cabinet SET stock=?, fingerprint=? WHERE key=?',
                   (encode(stock), fingerprint, key))
    else:
        stock = json.loads(row['stock'])
        fingerprint = row['fingerprint']
    db.execute('UPDATE classroom_cabinet SET label=?, catalog_rank=? WHERE key=?',
               (label, catalog_rank, key))
    current = _cabinet_row(db, key)
    return {'key': key, 'label': label, 'stock': stock, 'fingerprint': fingerprint,
            'initial_stock': json.loads(current['initial_stock'])}


def _load_cabinets(db, records):
    result = []
    for record in records:
        row = _cabinet_row(db, identifier(record['key'], 'key'))
        result.append({'key': row['key'], 'stock': json.loads(row['stock'])})
    return result


def trial_room(db, data):
    """单班试排（不占样件）：柜册取当前库存，概率与 classroom.plan_classroom 同口径。"""
    spec = class_input(data.get('class', data))
    if 'cabinets' in data:
        cabinets = _load_cabinets(db, data['cabinets'])
    else:
        cabinets = [{'key': row['key'], 'stock': json.loads(row['stock'])}
                    for row in db.execute('SELECT * FROM classroom_cabinet ORDER BY key')]
    ranked = rank_cabinets(cabinets, spec)
    return {'class': spec, 'recommended': ranked[0]['key'] if ranked and ranked[0]['probability'] else None,
            'cabinets': ranked, 'sample_consumption': 0}


def trial_arrangement(db, data):
    """两班连排试排（不占样件）：返回提前领牌与等报回两种排法的最大联合机会。"""
    schedule_id = identifier(data['schedule_id'], 'schedule_id')
    if db.execute('SELECT 1 FROM classroom_schedule WHERE schedule_id=?', (schedule_id,)).fetchone():
        raise ServiceError(409, 'schedule_exists', 'Pick a new schedule_id for a new arrangement')
    mode = identifier(data.get('mode', DEFERRED), 'mode')
    if mode not in (EARLY, DEFERRED):
        raise ValueError("mode must be 'early' or 'deferred'")
    if 'cabinets' in data:
        cabinets = _load_cabinets(db, data['cabinets'])
    else:
        cabinets = [{'key': row['key'], 'stock': json.loads(row['stock'])}
                    for row in db.execute('SELECT * FROM classroom_cabinet ORDER BY key')]
    plan = classroom.arrange_classes({**data, 'cabinets': cabinets})
    at = integer(data['at'], 'at')
    first, second = plan['classes']
    if mode == EARLY:
        chosen = plan['early_release']
        second_cabinet = chosen['second_class_cabinet']
        second_released_at = at
    else:
        chosen = plan['deferred_release']
        second_cabinet = None
        second_released_at = None
    db.execute('''INSERT INTO classroom_schedule(schedule_id,mode,first_class,second_class,
                 first_cabinet,second_cabinet,plan,created_at)
                 VALUES(?,?,?,?,?,?,?,?)''',
               (schedule_id, mode, encode(first), encode(second), chosen['first_class_cabinet'],
                second_cabinet, encode(plan), at))
    return {'schedule_id': schedule_id, 'mode': mode, 'plan': plan,
            'second_class_release': ('before_departure' if mode == EARLY
                                     else 'after first-class draw record arrives')}


def record_draw(db, data):
    """头班报回抽走的材质：扣减柜内库存；若有等报回的排课单则据此放后班柜牌。"""
    draw_id = identifier(data['draw_id'], 'draw_id')
    cabinet_key = identifier(data['cabinet'], 'cabinet')
    row = _cabinet_row(db, cabinet_key)
    stock = json.loads(row['stock'])
    at = integer(data['at'], 'at')
    received = integer(data['received'], 'received')
    if received < at:
        raise ValueError('received must not precede at')
    drawn_raw = data['drawn']
    if not isinstance(drawn_raw, dict) or not 1 <= len(drawn_raw) <= 30:
        raise ValueError('drawn needs 1–30 material counters')
    drawn = {}
    for name, count in drawn_raw.items():
        name = identifier(name, 'material')
        count = integer(count, f'drawn.{name}', 0, 10_000)
        if count:
            if name not in stock:
                raise ServiceError(422, 'unknown_material', f'Cabinet {cabinet_key} never held {name}')
            if count > stock[name]:
                raise ServiceError(409, 'insufficient_stock',
                                   f'Only {stock[name]} of {name} remain in {cabinet_key}')
            drawn[name] = count
    draw_count = sum(drawn.values())
    if not 1 <= draw_count <= classroom.MAX_DRAWS:
        raise ValueError(f'draw total must be between 1 and {classroom.MAX_DRAWS}')
    signature = payload_hash({'cabinet': cabinet_key, 'drawn': drawn, 'at': at})
    previous = db.execute('SELECT * FROM classroom_draw WHERE draw_id=?', (draw_id,)).fetchone()
    if previous is not None:
        if previous['record_hash'] != signature:
            raise ServiceError(409, 'draw_clash', 'draw_id was already used for a different record')
        return {'draw_id': draw_id, 'recorded': False, 'cabinet': cabinet_key, 'drawn': drawn}
    schedule_row = None
    if 'schedule_id' in data and data['schedule_id'] is not None:
        schedule_id = identifier(data['schedule_id'], 'schedule_id')
        schedule_row = db.execute('SELECT * FROM classroom_schedule WHERE schedule_id=?',
                                  (schedule_id,)).fetchone()
        if schedule_row is None:
            raise ServiceError(404, 'unknown_schedule', 'Schedule the classes before reporting a draw')
        if schedule_row['first_cabinet'] != cabinet_key:
            raise ServiceError(409, 'cabinet_mismatch',
                               'The first class was ticketed for a different cabinet')
        if schedule_row['first_draw'] is not None:
            raise ServiceError(409, 'draw_already_reported', 'This schedule already has a first draw')
    new_stock = remaining_stock(stock, drawn)
    db.execute('UPDATE classroom_cabinet SET stock=? WHERE key=?', (encode(new_stock), cabinet_key))
    db.execute('''INSERT INTO classroom_draw(draw_id,cabinet,schedule,drawn,draw_count,
                 at,received,record_hash) VALUES(?,?,?,?,?,?,?,?)''',
               (draw_id, cabinet_key, schedule_row['schedule_id'] if schedule_row else None,
                encode(drawn), draw_count, at, received, signature))
    released = None
    if schedule_row is not None and schedule_row['mode'] == DEFERRED:
        plan = json.loads(schedule_row['plan'])
        second_spec = json.loads(schedule_row['second_class'])
        branch = _matching_branch(plan['deferred_release']['branches'], drawn)
        second_cabinet = branch['second_class_cabinet']
        db.execute('''UPDATE classroom_schedule SET first_draw=?, second_cabinet=?,
                     second_released_at=? WHERE schedule_id=?''',
                   (draw_id, second_cabinet, received, schedule_row['schedule_id']))
        target = _cabinet_row(db, second_cabinet)
        target_stock = json.loads(target['stock'])
        released = {'schedule_id': schedule_row['schedule_id'], 'second_class_cabinet': second_cabinet,
                    'released_at': received,
                    'second_class_chance': probability_view(success_probability(target_stock, second_spec)),
                    'branch': branch}
    elif schedule_row is not None:
        db.execute('UPDATE classroom_schedule SET first_draw=? WHERE schedule_id=?',
                   (draw_id, schedule_row['schedule_id']))
    return {'draw_id': draw_id, 'recorded': True, 'cabinet': cabinet_key, 'drawn': drawn,
            'remaining_stock': new_stock, 'released_ticket': released}


def _matching_branch(branches, drawn):
    for branch in branches:
        if branch['drawn'] == drawn:
            return branch
    raise ServiceError(409, 'unplanned_outcome', 'The reported draw was not enumerated in the plan')


def read_schedule(db, data):
    """门口凭课单号回读：当初答应的领牌时间、机会，以及现在还能去的柜与剩余样件机会。"""
    schedule_id = identifier(data['schedule_id'], 'schedule_id')
    row = db.execute('SELECT * FROM classroom_schedule WHERE schedule_id=?', (schedule_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_schedule', 'No classroom schedule carries this ticket number')
    plan = json.loads(row['plan'])
    second_spec = json.loads(row['second_class'])
    first_spec = json.loads(row['first_class'])
    if row['mode'] == EARLY:
        promised = {
            'release_timing': 'before_departure',
            'released_at': row['created_at'],
            'first_class_cabinet': row['first_cabinet'],
            'second_class_cabinet': row['second_cabinet'],
            'joint_chance': {key: plan['early_release'][key]
                             for key in ('probability', 'percent', 'basis_points')},
            'ticket_binding': 'original_cabinet',
        }
    else:
        promised = {
            'release_timing': 'after_first_class_report',
            'first_class_cabinet': row['first_cabinet'],
            'second_class_cabinet': row['second_cabinet'],
            'joint_chance': {key: plan['deferred_release'][key]
                             for key in ('probability', 'percent', 'basis_points')},
            'ticket_binding': 'recommended_after_report',
            'released_at': row['second_released_at'],
            'available': row['second_released_at'] is not None,
        }
    # 门口按"现在"的余下样件重新计算后班可去的柜（晚到记录到馆后同样适用）。
    current_cabinets = [{'key': cabinet['key'], 'stock': json.loads(cabinet['stock'])}
                        for cabinet in db.execute(
                            'SELECT * FROM classroom_cabinet ORDER BY key')]
    live = rank_cabinets(current_cabinets, second_spec)
    return {'schedule_id': schedule_id, 'mode': row['mode'],
            'first_class': first_spec, 'second_class': second_spec,
            'promised': promised,
            'first_draw': json.loads(db.execute('SELECT drawn FROM classroom_draw WHERE draw_id=?',
                                                (row['first_draw'],)).fetchone()['drawn'])
            if row['first_draw'] else None,
            'current_options': live}
