import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from codex_autoresume import orca
from codex_autoresume.daemon import Watchdog
from codex_autoresume.gui_service import RelayService
from codex_autoresume.protocol import ProtocolError
from codex_autoresume.store import Store
from test_gui_service import GUIClient, empty_timeline


class OrcaRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'state.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.watch('s1', 'acct-A')
        self.store.allow_orca('s1', 'chat')
        self.client = GUIClient()
        self.client.observation_only = True
        self.client.orca_targets = {'s1': 'chat'}
        self.client.thread.update(orca_session='chat', status='notLoaded')
        self.client.thread['turns'][-1]['status'] = 'failed'
        self.watcher = Watchdog(self.store, self.client)
        self.watcher.recheck_waiting = True
        self.agent = dict(agent='codex', kind='chat', hostId='local', state='done',
                          mainAgentState='done', orcaSessionId='chat')
        self.sent = []
        self.orca_command = self.enterContext(patch.object(orca, 'command', side_effect=self.command))
        self.bindings = self.enterContext(patch.object(orca, 'bindings', return_value={'s1':'chat'}))
        self.turn = self.enterContext(patch.object(orca, 'last_turn', return_value=(
            's1', 'failed-t1', 'accepted', 0, 'settled', 'failure')))
        self.query = self.enterContext(patch.object(orca, 'query', return_value=[('new-turn',)]))

    async def command(self, action, session, *args):
        if action == 'show':
            return {'places':[self.agent]}
        self.assertEqual(action, 'send')
        sid = self.agent['orcaSessionId']
        self.assertEqual(session, 'orca_session_id:' + sid)
        job = next(job for job in self.store.thread_jobs('s1') if job['failed_turn_id'] == 'failed-t1')
        self.assertEqual(job['attempts'], 1)
        self.sent.append(args)
        return dict(status='accepted', receipt=dict(orcaSessionId=sid, requestId='request',
                    delivery='admitted_submitted', chat=dict(sessionId=sid, epoch='e', operationId='op')))

    async def test_quota_recovery_reserved_and_confirmed_once(self):
        self.client.quota_ready = False
        await self.watcher.once()
        self.assertFalse(self.sent)
        self.assertEqual(self.store.jobs()[0]['status'], 'waiting')
        self.client.quota_ready = True
        await self.watcher.once(refresh_limits=True)
        self.assertEqual(self.query.call_args.args[1], ('chat','e','op','s1'))
        job = self.store.jobs()[0]
        self.assertEqual(job['resumed_turn_id'], 'new-turn')
        self.assertEqual(json.loads(job['context'])['action_receipt']['source'], 'orca_ipc')
        self.client.thread['turns'].append({'id':'new-turn', 'status':'completed'})
        await self.watcher.once()
        self.assertEqual(self.store.jobs()[0]['status'], 'done')
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.client.calls)

    async def test_busy_remote_terminal_and_unmatched_chats_not_sent(self):
        for key, value in [('state','working'), ('mainAgentState','blocked'), ('kind','terminal'),
                           ('hostId','remote'), ('agent','claude'), ('orcaSessionId','other')]:
            with patch.dict(self.agent, {key:value}):
                await self.watcher.once()
        self.assertFalse(self.sent)
        self.assertEqual(self.store.jobs()[0]['attempts'], 0)

    async def test_revoked_permission_prevents_waiting_recovery(self):
        self.client.quota_ready = False
        await self.watcher.once()
        self.store.allow_orca('s1', None)
        self.client.quota_ready = True
        await self.watcher.once()
        self.assertFalse(self.sent)

    async def test_changed_account_stops_recovery(self):
        self.client.owner = 'acct-B'
        await self.watcher.once()
        self.assertFalse(self.sent)

    async def test_goal_and_normal_completions_never_substituted(self):
        self.client.thread['goal'] = {'status':'usageLimited'}
        await self.watcher.once()
        self.client.thread.pop('goal')
        self.client.thread['turns'][-1]['status'] = 'completed'
        await self.watcher.once()
        self.assertFalse(self.sent)
        self.assertFalse(self.store.jobs())

    async def test_changed_turn_and_missing_receipt_do_not_retry(self):
        self.turn.return_value = ('s1', 'changed', 'accepted', 0, 'settled', 'failure')
        with self.assertRaises(ProtocolError):
            await orca.ready(self.client, 'chat', 's1', 'failed-t1')
        self.turn.return_value = ('s1', 'failed-t1', 'accepted', 0, 'settled', 'failure')
        self.query.side_effect = TimeoutError()
        with self.assertLogs('codex_autoresume.daemon', 'ERROR'):
            await self.watcher.once()
        await self.watcher.once()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.store.jobs()[0]['status'], 'needs_attention')

    async def test_readiness_errors_retry_without_reserving_a_send(self):
        self.orca_command.side_effect = TimeoutError()
        await self.watcher.once()
        self.orca_command.side_effect = self.command
        self.turn.side_effect = sqlite3.OperationalError('database is locked')
        await self.watcher.once()
        job = self.store.jobs()[0]
        self.assertEqual(job['status'], 'waiting')
        self.assertEqual(job['attempts'], 0)
        self.assertGreater(job['retry_at'], job['updated_at'])
        self.assertFalse(self.sent)
        self.turn.side_effect = None
        await self.watcher.once()
        self.assertEqual(len(self.sent), 1)

    async def test_explicit_permission_rebinds_only_unsent_waiting_jobs(self):
        self.client.quota_ready = False
        await self.watcher.once()
        with patch('codex_autoresume.store.time.time', return_value=1):
            self.store.enqueue('s1', 'sent-earlier', 'usageLimitExceeded', 'acct-A')
            self.store.context('s1', 'sent-earlier', {'orca_session':'chat'})
            self.assertTrue(self.store.reserve('s1', 'sent-earlier'))
        self.store.enqueue('s1', 'different-account', 'usageLimitExceeded', 'acct-B')
        self.store.context('s1', 'different-account', {'orca_session':'chat'})
        self.store.enqueue('s1', 'desktop-job', 'usageLimitExceeded', 'acct-A')

        service = RelayService(self.path, self.client, timeline_fetch=empty_timeline)
        service.orca_enabled = True
        self.addAsyncCleanup(service.close)
        with patch.object(orca, 'available', AsyncMock(return_value={'s1':'new-chat'})):
            await service.dispatch('orca_permission', {'thread_id':'s1','enabled':True})
        jobs = {job['failed_turn_id']: json.loads(job['context'] or '{}')
                for job in self.store.thread_jobs('s1')}
        self.assertEqual(jobs['failed-t1']['orca_session'], 'new-chat')
        self.assertEqual(jobs['sent-earlier']['orca_session'], 'chat')
        self.assertEqual(jobs['different-account']['orca_session'], 'chat')
        self.assertNotIn('orca_session', jobs['desktop-job'])

        self.agent['orcaSessionId'] = 'new-chat'
        self.bindings.return_value = {'s1':'new-chat'}
        self.client.thread['orca_session'] = 'new-chat'
        self.client.quota_ready = True
        await self.watcher.once()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.query.call_args.args[1], ('new-chat','e','op','s1'))

    async def test_gui_permission_is_scoped_and_removed_on_unwatch(self):
        self.store.allow_orca('s1', None)
        service = RelayService(self.path, self.client, timeline_fetch=empty_timeline)
        service.orca_enabled = True
        self.addAsyncCleanup(service.close)
        with patch.object(orca, 'available', AsyncMock(return_value={'s1':'chat'})):
            state = await service.dispatch('orca_permission', {'thread_id':'s1','enabled':True})
            self.assertTrue(state['threads'][0]['orca_enabled'])
            self.assertEqual(self.store.watched()[0]['orca_session'], 'chat')
            await service.dispatch('watch', {'thread_id':'s1','enabled':False})
            self.assertEqual(self.client.orca_targets, {})
            with self.assertRaises(ValueError):
                await service.dispatch('orca_permission', {'thread_id':'s1','enabled':True})
