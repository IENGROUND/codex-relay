import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import queue
import tempfile
import time
import unittest
from unittest.mock import patch

from codex_autoresume.gui_service import RelayService, main
from codex_autoresume.reset_timeline import (
    CURSOR_KEY, advance_cursor, confirmed_resets, decode_timeline, finish_probe, pending_probe,
)
from codex_autoresume.store import Store
from test_gui_service import GUIClient


def event(key, stamp, summary='Codex usage limits have been reset.', **fields):
    announced = datetime.fromtimestamp(stamp, timezone.utc)
    return dict({
        'id': key, 'date': announced.date().isoformat(), 'announced_at': announced.isoformat(),
        'type': 'reset', 'group': 'reset', 'scope': 'global', 'summary': summary,
    }, **fields)


class TimelineTest(unittest.TestCase):
    def test_real_format_and_error(self):
        body = {'filters': {'group': 'reset', 'preview': None}, 'returned': 1, 'events': [event('a', 10)]}
        response = {'jsonrpc': '2.0', 'id': 1, 'result': {
            'content': [{'type': 'text', 'text': json.dumps(body)}], 'isError': False,
        }}
        self.assertEqual(decode_timeline(json.dumps(response)), body['events'])
        response['result']['isError'] = True
        with self.assertRaises(ValueError):
            decode_timeline(json.dumps(response))
        response['result']['isError'] = False
        body['returned'] = 2
        response['result']['content'][0]['text'] = json.dumps(body)
        with self.assertRaises(ValueError):
            decode_timeline(json.dumps(response))

    def test_confirmation_excludes_schedules_forecasts_boosts_and_credits(self):
        events = [
            event('mixed', 10, 'Plus reset got a bit stuck, but done now. Tomorrow there is another one.'),
            event('all-paid', 11, 'Usage limits reset for all paid users of ChatGPT Work and Codex.'),
            event('propagated', 12, 'Good Sunday reset propagated to accounts.'),
            event('done', 13, 'Hi. It is done. This completed the reset promised for Monday.'),
            event('landed', 14, 'The global reset promised “by EOD PST” landed at 05:03 UTC.'),
            event('scheduled', 15, 'Reset lands before 1pm PST today.'),
            event('tomorrow', 16, 'Global reset tomorrow around 4pm PST.'),
            event('partial', 17, 'Mostly propagated. Second reset landing tomorrow by 4pm PST.'),
            event('conditional', 18, 'If the reset has landed, confirm it.'),
            event('negative', 19, 'Codex usage limits have not been reset.'),
            event('forecast', 20, 'Codex usage limits are expected to be reset soon.'),
            event('unrelated', 21, 'The release is all done. Reset tomorrow.'),
            event('lands', 21, 'Usage limits reset for all paid users, lands by 5pm PST.'),
            event('boost', 22, group='boost', type='boost'),
            event('credit', 23, group='credits', type='credits'),
            event('unlock', 24, group='unlock', type='unlock'),
            event('preview', 25, preview=True),
            event('personal', 26, scope='personal'),
            event('future', 500),
        ]
        self.assertEqual([key for key, _ in confirmed_resets(events, 100)],
                         ['mixed', 'all-paid', 'propagated', 'done', 'landed'])

    def test_cursor_persists_and_skips_duplicates_and_past_events(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'relay.db'
            store = Store(db)
            self.assertFalse(advance_cursor(store, [event('initial', 10)], now=20))
            self.assertIsNone(pending_probe(store))
            self.assertFalse(advance_cursor(store, [event('old', 19), event('initial', 21)], now=25))
            self.assertTrue(advance_cursor(store, [event('new', 26)], now=30))
            self.assertEqual(pending_probe(store), 26)
            store.close()

            store = Store(db)
            try:
                self.assertFalse(advance_cursor(store, [event('new', 31), event('old', 25)], now=35))
                self.assertEqual(pending_probe(store), 26)
                self.assertTrue(advance_cursor(store, [event('later', 36)], now=40))
                finish_probe(store, 26)
                self.assertEqual(pending_probe(store), 36)
                finish_probe(store, 36)
                self.assertIsNone(pending_probe(store))
            finally:
                store.close()


class TimelineMonitorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.incoming = asyncio.Queue()
        self.fetches = asyncio.Queue()
        self.cycles = asyncio.Queue()
        self.cancelled = asyncio.Event()
        self.client = GUIClient()
        self.client.quota_ready = False
        self.quota_reads = 0
        self.quota_unavailable = False
        self.base_limits = self.client.limits
        self.client.limits = self.read_limits
        self.service = RelayService(Path(self.directory.name) / 'relay.db', self.client, timeline_fetch=self.fetch)
        self.addAsyncCleanup(self.service.close)
        self.service.store.watch('s1', 'acct-A')
        self.service.store.watch('s2', 'acct-A')
        base_thread = self.client.read_thread

        async def read_thread(tid):
            thread = await base_thread(tid)
            return dict(thread, id=tid)

        self.client.read_thread = read_thread
        once = self.service.watcher.once

        async def cycle(*, refresh_limits=False):
            before = self.quota_reads
            await once(refresh_limits=refresh_limits)
            self.cycles.put_nowait((refresh_limits, self.quota_reads - before))

        self.service.watcher.once = cycle
        poll = patch('codex_autoresume.gui_service.POLL_SECONDS', .01)
        poll.start()
        self.addCleanup(poll.stop)

    async def read_limits(self):
        self.quota_reads += 1
        if self.quota_unavailable:
            raise RuntimeError('quota offline')
        return await self.base_limits()

    async def fetch(self):
        self.fetches.put_nowait(None)
        try:
            result = await self.incoming.get()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        if isinstance(result, Exception):
            raise result
        return result

    async def start(self):
        await self.service.dispatch('monitor', {'enabled': True})
        self.assertFalse((await self.next(self.cycles))[0])
        await self.next(self.fetches)

    async def send(self, result):
        self.incoming.put_nowait(result)
        await self.next(self.fetches)

    @staticmethod
    async def next(queue):
        return await asyncio.wait_for(queue.get(), 2)

    async def test_first_success_and_duplicate_do_not_probe_but_new_reset_shares_limits(self):
        self.client.thread['turns'][-1]['status'] = 'failed'
        self.service.store.set_setting('polling', {'early_reset_checks': False})
        await self.start()
        await self.send([event('initial', time.time() - 60)])
        self.assertIsNotNone(self.service.store.setting(CURSOR_KEY))
        self.assertTrue(self.cycles.empty())
        self.assertEqual(self.service.schedule['mode'], 'quota_wait')
        self.assertGreater(self.service.next_check_at, time.time() + 1000)
        cursor = self.service.store.setting(CURSOR_KEY)['after']
        await self.send([event('old', cursor - 1), event('initial', (cursor + time.time()) / 2)])
        self.assertTrue(self.cycles.empty())

        await self.send([event('new', time.time())])
        self.assertEqual(await self.next(self.cycles), (True, 1))
        self.assertEqual([job['status'] for job in self.service.store.jobs()], ['waiting', 'waiting'])
        self.assertFalse(self.client.calls)
        self.assertIsNone(pending_probe(self.service.store))
        await self.send([event('new', time.time())])
        self.assertTrue(self.cycles.empty())

    async def test_timeline_fault_keeps_manual_and_scheduled_checks_available(self):
        await self.start()
        with self.assertLogs('codex_autoresume.gui_service', 'WARNING') as captured:
            await self.send(TimeoutError())
        self.assertIn('Public reset timeline unavailable', captured.output[0])
        self.assertIsNone(self.service.store.setting(CURSOR_KEY))
        self.assertIsNone(self.service.last_error)
        # Wake with a due deadline without setting a manual or reset force flag.
        for thread in self.service.schedule['threads'].values():
            thread['next_check_at'] = time.time() - 1
        self.service.wake.set()
        self.assertFalse((await self.next(self.cycles))[0])
        await self.service.dispatch('state', {'force': True})
        self.assertFalse((await self.next(self.cycles))[0])
        await self.send([])
        self.assertIsNotNone(self.service.store.setting(CURSOR_KEY))
        self.assertTrue(self.cycles.empty())

    async def test_quota_read_failure_remains_pending_without_enabling_actions(self):
        self.client.thread['turns'][-1]['status'] = 'failed'
        await self.start()
        await self.send([])
        self.quota_unavailable = True
        await self.send([event('new', time.time())])
        self.assertEqual(await self.next(self.cycles), (True, 1))
        self.assertIsNotNone(pending_probe(self.service.store))
        self.assertFalse(self.client.calls)
        self.assertTrue(self.cycles.empty())
        self.quota_unavailable = False
        await self.service.dispatch('state', {'force': True})
        self.assertEqual(await self.next(self.cycles), (True, 1))
        self.assertIsNone(pending_probe(self.service.store))

    async def test_sleep_preserves_pending_probe_and_pause_cancels_poll(self):
        await self.start()
        await self.send([])
        async with self.service.lock:
            await self.send([event('new', time.time())])
            self.assertIsNotNone(pending_probe(self.service.store))
            await self.service.dispatch('system_sleep', {'sleeping': True})
            self.assertTrue(self.cancelled.is_set())
            self.assertIsNone(self.service.timeline_task)
        self.assertTrue(self.cycles.empty())
        self.cancelled.clear()
        await self.service.dispatch('system_sleep', {'sleeping': False})
        await self.next(self.fetches)
        self.assertEqual(await self.next(self.cycles), (True, 1))
        self.assertIsNone(pending_probe(self.service.store))
        await self.service.dispatch('monitor', {'enabled': False})
        self.assertTrue(self.cancelled.is_set())
        self.assertIsNone(self.service.timeline_task)

    async def test_stop_on_monitor_shutdown(self):
        await self.start()
        await self.service.stop_monitor()
        self.assertTrue(self.cancelled.is_set())
        self.assertIsNone(self.service.timeline_task)
        self.assertIsNone(self.service.monitor_task)


class PowerNotificationTest(unittest.IsolatedAsyncioTestCase):
    async def test_sleep_notification_precedes_slow_ui_request_completion(self):
        incoming = queue.Queue()
        outgoing = asyncio.Queue()
        started, release = asyncio.Event(), asyncio.Event()

        class Service:
            async def dispatch(self, action, params):
                if action == 'state':
                    started.set()
                    await release.wait()
                return params

            async def close(self):
                pass

        def respond(response, stream):
            outgoing.put_nowait(response)
            return True

        with (patch('codex_autoresume.gui_service.RelayService', Service),
              patch('codex_autoresume.gui_service.configure_logging'),
              patch('codex_autoresume.gui_service.sys.stdin') as stdin,
              patch('codex_autoresume.gui_service.write_response', respond)):
            stdin.readline.side_effect = incoming.get
            backend = asyncio.create_task(main())
            try:
                incoming.put(json.dumps({'id': 1, 'action': 'state'}))
                await asyncio.wait_for(started.wait(), 2)
                incoming.put(json.dumps({'id': 2, 'action': 'system_sleep', 'params': {'sleeping': True}}))
                self.assertEqual((await asyncio.wait_for(outgoing.get(), 2))['id'], 2)
                release.set()
                self.assertEqual((await asyncio.wait_for(outgoing.get(), 2))['id'], 1)
            finally:
                release.set()
                incoming.put('')
                await asyncio.wait_for(backend, 2)
