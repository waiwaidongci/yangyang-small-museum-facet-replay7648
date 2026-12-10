"""课堂选柜柜务：登记、换牌、排课单、抽样报回、门口回读与并发性能。"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

from service.application import Application
from service.domain import classroom_store, workflow
from service.errors import ServiceError
from service.http_api import ApiServer


def cabinet(key, **stock):
    return {'key': key, 'stock': stock}


def cls(draws, wanted, mode='all'):
    return {'draws': draws, 'wanted': wanted, 'mode': mode}


class ClassroomStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'classroom.sqlite'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS, workflow.STATELESS_ACTIONS)

    def call(self, action, data, request_id=None):
        return self.app.submit(action, data, request_id)[0]

    def register_pair(self):
        self.call('register-classroom-cabinet',
                  {**cabinet('cab-north', oak=1, walnut=1), 'label': '北柜', 'catalog_rank': 1, 'at': 100})
        self.call('register-classroom-cabinet',
                  {**cabinet('cab-south', oak=1, walnut=1), 'label': '南柜', 'catalog_rank': 2, 'at': 100})

    def classes(self):
        return [cls(1, ['oak', 'walnut'], 'any'), cls(1, ['oak'], 'all')]

    def test_register_is_idempotent_and_relabel_keeps_identity(self):
        first = self.call('register-classroom-cabinet',
                          {**cabinet('cab-a', oak=3, walnut=3), 'label': '旧牌', 'at': 10})
        again = self.call('register-classroom-cabinet',
                          {**cabinet('cab-a', oak=3, walnut=3), 'label': '旧牌', 'at': 10})
        self.assertTrue(first['registered'])
        self.assertFalse(again['registered'])
        # 换柜牌：柜号、库存指纹不变，推荐仍按库存算出同一柜。
        relabeled = self.call('relabel-classroom-cabinet', {'key': 'cab-a', 'label': '新牌'})
        self.assertEqual(relabeled['fingerprint'], first['fingerprint'])
        self.call('register-classroom-cabinet',
                  {**cabinet('cab-b', oak=1, walnut=1), 'label': '乙', 'at': 11})
        trial = self.call('classroom-room-trial', {'class': cls(2, ['oak', 'walnut'])})
        self.assertEqual(trial['recommended'], 'cab-b')
        self.assertEqual(trial['sample_consumption'], 0)

    def test_stock_change_under_same_key_requires_relabel_workflow(self):
        self.call('register-classroom-cabinet',
                  {**cabinet('cab-a', oak=3, walnut=3), 'label': '甲', 'at': 10})
        with self.assertRaises(ServiceError) as caught:
            self.call('register-classroom-cabinet',
                      {**cabinet('cab-a', oak=2, walnut=3), 'label': '甲', 'at': 10})
        self.assertEqual(caught.exception.status, 409)
        updated = self.call('relabel-classroom-cabinet',
                            {'key': 'cab-a', 'stock': {'oak': 2, 'walnut': 3}})
        self.assertEqual(updated['initial_stock'], {'oak': 3, 'walnut': 3})
        self.assertEqual(updated['stock'], {'oak': 2, 'walnut': 3})

    def test_deferred_schedule_blocks_second_ticket_until_draw_arrives(self):
        self.register_pair()
        scheduled = self.call('schedule-classroom-arrangement', {
            'schedule_id': 'ticket-1', 'mode': 'deferred', 'at': 100, 'classes': self.classes()})
        self.assertEqual(scheduled['plan']['deferred_release']['percent'], 75.0)
        door = self.call('read-classroom-schedule', {'schedule_id': 'ticket-1'})
        self.assertFalse(door['promised']['available'])
        self.assertIsNone(door['promised']['second_class_cabinet'])

        first_cabinet = scheduled['plan']['deferred_release']['first_class_cabinet']
        draw = self.call('record-classroom-draw', {
            'draw_id': 'draw-1', 'schedule_id': 'ticket-1', 'cabinet': first_cabinet,
            'drawn': {'walnut': 1}, 'at': 200, 'received': 210})
        self.assertTrue(draw['recorded'])
        self.assertEqual(draw['released_ticket']['second_class_cabinet'], first_cabinet)
        self.assertEqual(draw['released_ticket']['second_class_chance']['percent'], 100.0)
        door_after = self.call('read-classroom-schedule', {'schedule_id': 'ticket-1'})
        self.assertTrue(door_after['promised']['available'])
        self.assertEqual(door_after['promised']['released_at'], 210)
        self.assertEqual(door_after['first_draw'], {'walnut': 1})
        # 门口还能按余下样件查到现在可去的柜。
        self.assertTrue(door_after['current_options'])
        top = door_after['current_options'][0]
        self.assertEqual(top['key'], first_cabinet)

    def test_early_ticket_keeps_original_cabinet_even_when_last_oak_leaves(self):
        self.register_pair()
        scheduled = self.call('schedule-classroom-arrangement', {
            'schedule_id': 'ticket-2', 'mode': 'early', 'at': 100, 'classes': self.classes()})
        self.assertEqual(scheduled['plan']['early_release']['percent'], 50.0)
        first = scheduled['plan']['early_release']['first_class_cabinet']
        second = scheduled['plan']['early_release']['second_class_cabinet']
        self.call('record-classroom-draw', {
            'draw_id': 'draw-2', 'schedule_id': 'ticket-2', 'cabinet': first,
            'drawn': {'oak': 1}, 'at': 200, 'received': 210})
        door = self.call('read-classroom-schedule', {'schedule_id': 'ticket-2'})
        # 提前发的牌认原柜。
        self.assertEqual(door['promised']['second_class_cabinet'], second)
        self.assertEqual(door['promised']['ticket_binding'], 'original_cabinet')
        live = {row['key']: row for row in door['current_options']}
        # 该柜最后一件橡木已被头班抽走，按余下样件上课机会为 0，但门口仍指向原柜。
        if first == second:
            self.assertEqual(live[second]['probability'], 0.0)

    def test_late_draw_record_reads_back_original_promise_and_live_options(self):
        self.register_pair()
        scheduled = self.call('schedule-classroom-arrangement', {
            'schedule_id': 'ticket-3', 'mode': 'deferred', 'at': 100, 'classes': self.classes()})
        first_cabinet = scheduled['plan']['deferred_release']['first_class_cabinet']
        # 晚到的记录：received 远晚于 at，仍按课单号回读当初答应的领牌时间与机会。
        draw = self.call('record-classroom-draw', {
            'draw_id': 'draw-3', 'schedule_id': 'ticket-3',
            'cabinet': first_cabinet, 'drawn': {'oak': 1}, 'at': 200, 'received': 900})
        self.assertEqual(draw['released_ticket']['released_at'], 900)
        door = self.call('read-classroom-schedule', {'schedule_id': 'ticket-3'})
        self.assertEqual(door['promised']['joint_chance']['percent'], 75.0)
        self.assertEqual(door['promised']['released_at'], 900)
        self.assertTrue(all('percent' in row for row in door['current_options']))

    def test_draw_rejects_oversell_and_wrong_cabinet(self):
        self.register_pair()
        self.call('schedule-classroom-arrangement', {
            'schedule_id': 'ticket-4', 'mode': 'deferred', 'at': 100, 'classes': self.classes()})
        with self.assertRaises(ServiceError) as oversell:
            self.call('record-classroom-draw', {
                'draw_id': 'draw-4', 'schedule_id': 'ticket-4', 'cabinet': 'cab-north',
                'drawn': {'oak': 2}, 'at': 200, 'received': 210})
        self.assertEqual(oversell.exception.status, 409)
        first = self.call('read-classroom-schedule', {'schedule_id': 'ticket-4'})
        with self.assertRaises(ServiceError) as mismatch:
            self.call('record-classroom-draw', {
                'draw_id': 'draw-5', 'schedule_id': 'ticket-4',
                'cabinet': ('cab-south' if first['promised']['first_class_cabinet'] == 'cab-north'
                            else 'cab-north'),
                'drawn': {'oak': 1}, 'at': 200, 'received': 210})
        self.assertEqual(mismatch.exception.code, 'cabinet_mismatch')

    def test_draw_id_replay_returns_same_record(self):
        self.register_pair()
        payload = {'draw_id': 'draw-6', 'cabinet': 'cab-north',
                   'drawn': {'oak': 1}, 'at': 200, 'received': 210}
        first, replayed_first = self.app.submit('record-classroom-draw', payload, 'idem-1')
        second, replayed_second = self.app.submit('record-classroom-draw', payload, 'idem-1')
        self.assertTrue(first['recorded'])
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(second, first)
        with self.assertRaises(ServiceError):
            self.app.submit('record-classroom-draw',
                            {**payload, 'drawn': {'walnut': 1}}, 'idem-1')

    def test_unknown_schedule_and_cabinet_are_404(self):
        with self.assertRaises(ServiceError) as missing:
            self.call('read-classroom-schedule', {'schedule_id': 'nope'})
        self.assertEqual(missing.exception.status, 404)
        with self.assertRaises(ServiceError) as no_cab:
            self.call('classroom-room-trial',
                      {'cabinets': [{'key': 'ghost'}], 'class': cls(1, ['oak'])})
        self.assertEqual(no_cab.exception.status, 404)

    def test_schedule_id_conflict_is_rejected(self):
        self.register_pair()
        payload = {'schedule_id': 'dup-1', 'mode': 'deferred', 'at': 100,
                   'classes': self.classes()}
        self.call('schedule-classroom-arrangement', payload)
        with self.assertRaises(ServiceError) as conflict:
            self.call('schedule-classroom-arrangement', payload)
        self.assertEqual(conflict.exception.code, 'schedule_exists')

    def test_second_draw_against_same_schedule_is_rejected(self):
        self.register_pair()
        scheduled = self.call('schedule-classroom-arrangement', {
            'schedule_id': 'once-1', 'mode': 'deferred', 'at': 100, 'classes': self.classes()})
        first_cabinet = scheduled['plan']['deferred_release']['first_class_cabinet']
        self.call('record-classroom-draw', {
            'draw_id': 'once-d1', 'schedule_id': 'once-1', 'cabinet': first_cabinet,
            'drawn': {'walnut': 1}, 'at': 200, 'received': 210})
        with self.assertRaises(ServiceError) as twice:
            self.call('record-classroom-draw', {
                'draw_id': 'once-d2', 'schedule_id': 'once-1', 'cabinet': first_cabinet,
                'drawn': {'oak': 1}, 'at': 220, 'received': 230})
        self.assertEqual(twice.exception.code, 'draw_already_reported')

    def test_door_recomputes_live_options_after_late_record_consumes_stock(self):
        # 两柜各 2 橡 1 胡桃；晚到记录抽走一柜的橡木后，门口实时反映两柜机会差异。
        self.call('register-classroom-cabinet',
                  {**cabinet('cab-north', oak=2, walnut=1), 'label': 'n', 'at': 10})
        self.call('register-classroom-cabinet',
                  {**cabinet('cab-south', oak=2, walnut=1), 'label': 's', 'at': 10})
        self.call('schedule-classroom-arrangement', {
            'schedule_id': 'late-1', 'mode': 'deferred', 'at': 100,
            'classes': [cls(1, ['oak', 'walnut'], 'any'), cls(1, ['oak'], 'all')]})
        first_cabinet = self.call('read-classroom-schedule',
                                  {'schedule_id': 'late-1'})['promised']['first_class_cabinet']
        self.call('record-classroom-draw', {
            'draw_id': 'late-d1', 'schedule_id': 'late-1', 'cabinet': first_cabinet,
            'drawn': {'oak': 1}, 'at': 200, 'received': 999})
        door = self.call('read-classroom-schedule', {'schedule_id': 'late-1'})
        live = {row['key']: row for row in door['current_options']}
        # 被抽走一件橡木的柜：剩 1 橡 1 胡桃 -> 橡木机会 1/2；另一柜仍为 2/3。
        self.assertEqual(live[first_cabinet]['percent'], 50.0)
        other = next(key for key in live if key != first_cabinet)
        self.assertEqual(live[other]['percent'], round(100 * 2 / 3, 2))
        self.assertEqual(door['promised']['released_at'], 999)


class ClassroomPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'perf.sqlite'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS, workflow.STATELESS_ACTIONS)
        self.payload = {
            'cabinets': [cabinet('cab-a', oak=3, walnut=3), cabinet('cab-b', oak=1, walnut=1)],
            'class': cls(2, ['oak', 'walnut'])}
        self.arrangement = {
            'cabinets': [cabinet('cab-north', oak=1, walnut=1),
                         cabinet('cab-south', oak=1, walnut=1)],
            'classes': [cls(1, ['oak', 'walnut'], 'any'), cls(1, ['oak'], 'all')]}

    def test_two_teachers_twenty_four_concurrent_trials_meet_latency_budget(self):
        def teacher(_):
            timings = []
            for _ in range(24):
                start = time.perf_counter()
                self.app.submit('classroom-trial-arrangement', self.arrangement)
                timings.append((time.perf_counter() - start) * 1000)
            return timings

        with ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(teacher, range(2)))
        latencies = sorted(value for batch in batches for value in batch)
        self.assertEqual(len(latencies), 48)
        within = sum(value <= 120 for value in latencies)
        self.assertGreaterEqual(within / len(latencies), 0.95,
                                f'only {within}/48 within 120ms; p95={latencies[int(0.95*48)]:.1f}ms')

    def test_trials_write_no_audit_and_consume_no_samples(self):
        for _ in range(5):
            self.app.submit('classroom-trial-cabinet', self.payload)
            self.app.submit('classroom-trial-arrangement', self.arrangement)
        self.assertEqual(self.app.recent_actions(100), [])
        # 没有登记过任何柜，库内无样件状态可被改动。
        with self.assertRaises(ServiceError):
            self.app.submit('classroom-room-trial', {'class': cls(1, ['oak'])})


class ClassroomHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        app = Application(Path(cls.directory.name) / 'http.sqlite', workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS, workflow.STATELESS_ACTIONS)
        cls.api = ApiServer(('127.0.0.1', 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def post(self, action, body):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request('POST', f'/v1/actions/{action}', json.dumps(body),
                     {'Content-Type': 'application/json'})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_stateless_trial_over_http_and_action_discovery(self):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request('GET', '/v1/actions')
        actions = json.loads(conn.getresponse().read())['actions']
        self.assertIn('classroom-trial-cabinet', actions)
        self.assertIn('schedule-classroom-arrangement', actions)
        status, body = self.post('classroom-trial-cabinet', {
            'cabinets': [cabinet('cab-a', oak=3, walnut=3), cabinet('cab-b', oak=1, walnut=1)],
            'class': cls(2, ['oak', 'walnut'])})
        self.assertEqual(status, 200)
        self.assertFalse(body['replayed'])
        self.assertEqual(body['result']['recommended'], 'cab-b')

    def test_invalid_trial_input_is_422_without_audit_side_effects(self):
        status, body = self.post('classroom-trial-cabinet',
                                 {'cabinets': [], 'class': cls(1, ['oak'])})
        self.assertEqual(status, 422)
        self.assertEqual(body['error']['code'], 'invalid_action_input')


if __name__ == '__main__':
    unittest.main()
