"""课堂选柜的概率口径与两班排课试排（纯计算，无数据库副作用）。"""
import unittest

from service.domain import classroom
from service.errors import ServiceError


def cabinet(key, **stock):
    return {'key': key, 'stock': stock}


def cls(draws, wanted, mode='all'):
    return {'draws': draws, 'wanted': wanted, 'mode': mode}


class SingleClassTests(unittest.TestCase):
    def test_two_draw_collect_both_materials_matches_catalog_story(self):
        # 目录同分，但 3+3 柜有 40% 抽到同材，1+1 柜必然凑齐。
        result = classroom.plan_classroom({
            'cabinets': [cabinet('cab-a', oak=3, walnut=3),
                         cabinet('cab-b', oak=1, walnut=1)],
            'class': cls(2, ['oak', 'walnut'])})
        self.assertEqual([row['key'] for row in result['cabinets']], ['cab-b', 'cab-a'])
        self.assertEqual(result['recommended'], 'cab-b')
        by_key = {row['key']: row for row in result['cabinets']}
        self.assertEqual(by_key['cab-a']['percent'], 60.0)
        self.assertEqual(by_key['cab-b']['percent'], 100.0)
        self.assertEqual(by_key['cab-a']['basis_points'], 6000)

    def test_catalog_order_and_labels_do_not_change_recommendation(self):
        reordered = classroom.plan_classroom({
            'cabinets': [cabinet('cab-b', oak=1, walnut=1),
                         cabinet('cab-a', oak=3, walnut=3)],
            'class': cls(2, ['oak', 'walnut'])})
        self.assertEqual(reordered['recommended'], 'cab-b')
        renamed = classroom.plan_classroom({
            'cabinets': [{'key': 'cab-x', 'label': '新牌A', 'stock': {'oak': 3, 'walnut': 3}},
                         {'key': 'cab-y', 'label': '新牌B', 'stock': {'oak': 1, 'walnut': 1}}],
            'class': cls(2, ['oak', 'walnut'])})
        self.assertEqual(renamed['recommended'], 'cab-y')

    def test_any_mode_and_draws_larger_than_stock(self):
        result = classroom.plan_classroom({
            'cabinets': [cabinet('small', oak=1, walnut=0)],
            'class': cls(2, ['oak'], 'all')})
        self.assertIsNone(result['recommended'])
        self.assertEqual(result['cabinets'][0]['probability'], 0.0)
        any_mode = classroom.plan_classroom({
            'cabinets': [cabinet('c', oak=1, walnut=1)],
            'class': cls(1, ['oak', 'walnut'], 'any')})
        self.assertEqual(any_mode['cabinets'][0]['percent'], 100.0)

    def test_three_draw_hypergeometric_probability(self):
        # 3 橡 2 胡桃抽 3 件，两种都有的概率 = 1 - (全橡 C(3,3)/C(5,3)) = 0.9
        result = classroom.plan_classroom({
            'cabinets': [cabinet('c', oak=3, walnut=2)],
            'class': cls(3, ['oak', 'walnut'])})
        self.assertEqual(result['cabinets'][0]['percent'], 90.0)

    def test_input_validation(self):
        with self.assertRaises(ValueError):
            classroom.plan_classroom({'cabinets': [], 'class': cls(1, ['oak'])})
        with self.assertRaises(ValueError):
            classroom.plan_classroom({'cabinets': [cabinet('c', oak=1)],
                                      'class': cls(4, ['oak'])})
        with self.assertRaises(ValueError):
            classroom.plan_classroom({'cabinets': [cabinet('c', oak=1)],
                                      'class': cls(1, ['oak'], mode='weird')})
        with self.assertRaises(ValueError):
            classroom.plan_classroom({'cabinets': [cabinet('c', oak=1), cabinet('c', oak=1)],
                                      'class': cls(1, ['oak'])})


class TwoClassArrangementTests(unittest.TestCase):
    def setUp(self):
        self.cabinets = [cabinet('cab-north', oak=1, walnut=1),
                         cabinet('cab-south', oak=1, walnut=1)]
        self.data = {
            'cabinets': self.cabinets,
            'classes': [cls(1, ['oak', 'walnut'], 'any'),   # 头班抽一件练辨认
                        cls(1, ['oak'], 'all')]}            # 后班抽一件找橡木

    def test_early_release_maxes_at_fifty_percent(self):
        result = classroom.arrange_classes(self.data)
        early = result['early_release']
        self.assertEqual(early['release_timing'], 'before_departure')
        self.assertEqual(early['percent'], 50.0)
        self.assertEqual(early['basis_points'], 5000)
        # 四种柜组合都列出，且按机会降序。
        self.assertEqual(len(early['options']), 4)
        self.assertTrue(all(a['probability'] >= b['probability']
                            for a, b in zip(early['options'], early['options'][1:])))

    def test_deferred_release_maxes_at_seventy_five_percent(self):
        result = classroom.arrange_classes(self.data)
        deferred = result['deferred_release']
        self.assertEqual(deferred['release_timing'], 'after_first_class_report')
        self.assertEqual(deferred['percent'], 75.0)
        # 头班抽胡桃 -> 本柜剩橡木，后班留本柜，机会 100%
        # 头班抽橡木 -> 本柜没橡木，换另一柜，机会 50%；联合 = 0.5*1 + 0.5*0.5 = 0.75
        branches = {tuple(sorted(branch['drawn'])): branch for branch in deferred['branches']}
        walnut_branch = branches[('walnut',)]
        oak_branch = branches[('oak',)]
        self.assertEqual(walnut_branch['second_class_chance']['percent'], 100.0)
        self.assertEqual(oak_branch['second_class_chance']['percent'], 50.0)
        self.assertNotEqual(walnut_branch['second_class_cabinet'],
                            oak_branch['second_class_cabinet'])

    def test_deferred_never_worse_than_early(self):
        result = classroom.arrange_classes(self.data)
        self.assertGreaterEqual(result['deferred_release']['probability'],
                                result['early_release']['probability'])

    def test_separate_cabinets_are_independent_in_deferred_branch(self):
        # 头班柜抽走橡木不应影响另一柜的后班机会。
        data = {
            'cabinets': [cabinet('a', oak=2, walnut=1), cabinet('b', oak=2, walnut=1)],
            'classes': [cls(1, ['oak'], 'all'), cls(1, ['oak'], 'all')]}
        result = classroom.arrange_classes(data)
        for option in result['deferred_release']['options']:
            for branch in option['branches']:
                if branch['drawn'] == {'oak': 1} and \
                        branch['second_class_cabinet'] != option['first_class_cabinet']:
                    self.assertEqual(branch['second_class_chance']['percent'],
                                     round(100 * 2 / 3, 2))

    def test_requires_exactly_two_classes(self):
        with self.assertRaises(ValueError):
            classroom.arrange_classes({'cabinets': self.cabinets,
                                       'classes': [cls(1, ['oak'])]})


if __name__ == '__main__':
    unittest.main()
