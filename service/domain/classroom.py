"""课堂选柜：不放回抽样的凑材概率、单班推荐与两班排课试排。

计算全部基于精确分数（fractions.Fraction），对外再转成小数与百分比，
保证"误差在一个百分点以内"。试排动作是纯函数：不打开数据库事务、不写审计，
因此两名老师并发各查 24 次也不会相互阻塞或占用样件。
"""
from fractions import Fraction

from .editions import identifier, integer

# 抽 k 件后判定"上成课"的两种口径：
# all = 指定材质每种至少抽到一件；any = 抽到指定材质中的任意一种即可。
SUCCESS_MODES = ('all', 'any')
EARLY = 'early'        # 出发前两班都领牌，牌认原柜
DEFERRED = 'deferred'  # 后班等头班报回抽走的材质后再领牌
MAX_DRAWS = 3          # 题目规定每班在一个柜里抽一到三件
MAX_CABINETS = 40


def material(value, label='material'):
    return identifier(value, label)


def cabinet_input(record, label='cabinet'):
    if not isinstance(record, dict):
        raise ValueError(f'{label} must be an object')
    key = identifier(record['key'], 'key')
    stock_raw = record.get('stock', record.get('inventory'))
    if not isinstance(stock_raw, dict) or not 1 <= len(stock_raw) <= 30:
        raise ValueError(f'{label} stock needs 1–30 material counters')
    stock = {}
    for name, count in stock_raw.items():
        name = material(name)
        count = integer(count, f'{label}.{name}', 0, 10_000)
        if name in stock:
            raise ValueError(f'{label} lists {name} twice')
        stock[name] = count
    if not any(stock.values()):
        raise ValueError(f'{label} must hold at least one sample')
    return {'key': key, 'stock': stock}


def class_input(record, label='class'):
    if not isinstance(record, dict):
        raise ValueError(f'{label} must be an object')
    wanted = record.get('wanted', record.get('materials'))
    if not isinstance(wanted, list) or not 1 <= len(wanted) <= 30:
        raise ValueError(f'{label}.wanted must list 1–30 materials')
    wanted = [material(value, 'wanted') for value in wanted]
    if len(set(wanted)) != len(wanted):
        raise ValueError(f'{label}.wanted requires unique materials')
    draws = integer(record.get('draws', record.get('count', 1)), f'{label}.draws', 1, MAX_DRAWS)
    mode = record.get('mode', 'all')
    if mode not in SUCCESS_MODES:
        raise ValueError(f'{label}.mode must be one of {SUCCESS_MODES}')
    return {'draws': draws, 'wanted': wanted, 'mode': mode}


def choose(n, k):
    if k < 0 or k > n:
        return 0
    result = 1
    for i in range(k):
        result = result * (n - i) // (i + 1)
    return result


def outcome_probability(stock, drawn):
    """给定每种材质被抽走的件数 drawn，计算该抽取结果的超几何概率。"""
    total = sum(stock.values())
    k = sum(drawn.values())
    if k > total or any(drawn.get(m, 0) > stock.get(m, 0) for m in drawn):
        return Fraction(0)
    numerator = 1
    for name, count in drawn.items():
        numerator *= choose(stock.get(name, 0), count)
    return Fraction(numerator, choose(total, k))


def enumerate_outcomes(stock, draws):
    """枚举抽 draws 件时所有可能的材质组合及其精确概率。"""
    total = sum(stock.values())
    if draws > total:
        return []
    names = list(stock)
    results = []

    def recurse(index, left, terms):
        if index == len(names) - 1:
            name = names[index]
            if 0 <= left <= stock[name]:
                outcome = dict(terms + [(name, left)])
                results.append((outcome, outcome_probability(stock, outcome)))
            return
        name = names[index]
        for count in range(0, min(left, stock[name]) + 1):
            recurse(index + 1, left - count, terms + [(name, count)])

    recurse(0, draws, [])
    return results


def class_succeeds(outcome, spec):
    present = {name for name, count in outcome.items() if count > 0}
    if spec['mode'] == 'all':
        return all(name in present for name in spec['wanted'])
    return any(name in present for name in spec['wanted'])


def success_probability(stock, spec):
    """在某柜当前库存下，该班按 spec 抽样上成课的精确概率。"""
    if spec['draws'] > sum(stock.values()):
        return Fraction(0)
    total = sum(probability for outcome, probability in enumerate_outcomes(stock, spec['draws'])
                if class_succeeds(outcome, spec))
    return total


def remaining_stock(stock, drawn):
    return {name: stock[name] - drawn.get(name, 0) for name in stock}


def probability_view(exact):
    return {'probability': round(float(exact), 6),
            'percent': round(100 * float(exact), 2),
            'basis_points': round(10_000 * float(exact))}


def rank_cabinets(cabinets, spec):
    """按凑齐指定材质的机会从大到小排序；同分按柜号给出确定性次序。

    目录的同分排序不参与决策——重排目录或换柜牌后，只要库存与需求不变，
    选出的仍是同一柜。
    """
    if not isinstance(cabinets, list) or not 1 <= len(cabinets) <= MAX_CABINETS:
        raise ValueError(f'cabinets must contain 1–{MAX_CABINETS} objects')
    normalized = [cabinet_input(record) for record in cabinets]
    keys = [row['key'] for row in normalized]
    if len(set(keys)) != len(keys):
        raise ValueError('cabinet keys must be unique')
    rows = []
    for row in normalized:
        exact = success_probability(row['stock'], spec)
        rows.append({'key': row['key'], 'stock': row['stock'], 'exact': exact,
                     **probability_view(exact)})
    rows.sort(key=lambda item: (-item['exact'], item['key']))
    for position, row in enumerate(rows):
        del row['exact']
        row['rank'] = position + 1
    return rows


def plan_classroom(data):
    """单班试排：返回推荐柜与全部候选柜的机会排序。"""
    spec = class_input(data.get('class', data))
    ranked = rank_cabinets(data['cabinets'], spec)
    return {'class': spec, 'recommended': ranked[0]['key'] if ranked and ranked[0]['probability'] else None,
            'cabinets': ranked}


def early_joint(cabinets, first, second):
    """提前领牌：两班的柜在出发前都定死，枚举 (头班柜, 后班柜) 取最大联合机会。"""
    options = []
    for first_cabinet in cabinets:
        for second_cabinet in cabinets:
            same = first_cabinet['key'] == second_cabinet['key']
            joint = Fraction(0)
            for outcome, probability in enumerate_outcomes(first_cabinet['stock'], first['draws']):
                if not class_succeeds(outcome, first):
                    continue
                if same:
                    stock = remaining_stock(first_cabinet['stock'], outcome)
                    joint += probability * success_probability(stock, second)
                else:
                    joint += probability * success_probability(second_cabinet['stock'], second)
            options.append({'first': first_cabinet['key'], 'second': second_cabinet['key'],
                            'exact': joint})
    best = max(options, key=lambda row: (row['exact'], row['second'], row['first']))
    return best, options


def deferred_joint(cabinets, first, second):
    """等头班报回：头班柜先定，后班等真实抽走材质到馆后再选机会最大的柜。"""
    options = []
    for first_cabinet in cabinets:
        joint = Fraction(0)
        branches = []
        for outcome, probability in enumerate_outcomes(first_cabinet['stock'], first['draws']):
            first_ok = class_succeeds(outcome, first)
            choices = []
            for second_cabinet in cabinets:
                if second_cabinet['key'] == first_cabinet['key']:
                    # 同班两柜相同时，后班只能用头班抽剩的样件。
                    stock = remaining_stock(first_cabinet['stock'], outcome)
                else:
                    # 不同柜互不影响：读该柜自己的完整库存。
                    stock = dict(second_cabinet['stock'])
                exact = success_probability(stock, second) if first_ok else Fraction(0)
                choices.append({'key': second_cabinet['key'], 'exact': exact,
                                'stock': stock})
            choice = max(choices, key=lambda row: (row['exact'], row['key']))
            joint += probability * choice['exact']
            branches.append({'drawn': {name: count for name, count in outcome.items() if count},
                             'outcome_probability': probability_view(probability),
                             'first_class_ok': first_ok,
                             'second_class_cabinet': choice['key'],
                             'second_class_chance': probability_view(choice['exact'])})
        options.append({'first': first_cabinet['key'], 'exact': joint, 'branches': branches})
    best = max(options, key=lambda row: (row['exact'], row['first']))
    return best, options


def arrange_classes(data):
    """两班连排试排：同时给出提前领牌与等头班报回两种排法的最大联合机会。"""
    cabinets_raw = data['cabinets']
    if not isinstance(cabinets_raw, list) or not 1 <= len(cabinets_raw) <= MAX_CABINETS:
        raise ValueError(f'cabinets must contain 1–{MAX_CABINETS} objects')
    cabinets = [cabinet_input(record) for record in cabinets_raw]
    keys = [row['key'] for row in cabinets]
    if len(set(keys)) != len(keys):
        raise ValueError('cabinet keys must be unique')
    classes = data['classes']
    if not isinstance(classes, list) or len(classes) != 2:
        raise ValueError('classes must contain exactly two class objects')
    first, second = class_input(classes[0], 'first_class'), class_input(classes[1], 'second_class')

    early_best, early_options = early_joint(cabinets, first, second)
    deferred_best, deferred_options = deferred_joint(cabinets, first, second)
    early_view = [
        {'first_class_cabinet': row['first'], 'second_class_cabinet': row['second'],
         **probability_view(row['exact'])}
        for row in sorted(early_options, key=lambda row: (-row['exact'], row['first'], row['second']))
    ]
    deferred_view = []
    for row in sorted(deferred_options, key=lambda row: (-row['exact'], row['first'])):
        deferred_view.append({'first_class_cabinet': row['first'], **probability_view(row['exact']),
                              'branches': row['branches']})
    chosen_deferred = next(row for row in deferred_view
                           if row['first_class_cabinet'] == deferred_best['first'])
    return {
        'classes': [first, second],
        'early_release': {
            'release_timing': 'before_departure',
            'first_class_cabinet': early_best['first'],
            'second_class_cabinet': early_best['second'],
            **probability_view(early_best['exact']),
            'options': early_view,
        },
        'deferred_release': {
            'release_timing': 'after_first_class_report',
            'first_class_cabinet': deferred_best['first'],
            'second_class_release': 'after first-class draw record arrives',
            **probability_view(deferred_best['exact']),
            'branches': chosen_deferred['branches'],
            'options': deferred_view,
        },
    }
