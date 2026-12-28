"""Local Orca chat control. Only the Orca CLI writes to Orca."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3

from .protocol import ProtocolError
from .rules import quota_failure, state_name


log = logging.getLogger(__name__)
CLI = '/Applications/Orca.app/Contents/Resources/bin/orca'
DATABASE = Path.home() / 'Library/Application Support/Orca/agent-session-domain.db'


async def command(*args):
    process = await asyncio.create_subprocess_exec(
        CLI, 'agent', *args, '--environment', 'local', '--json',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        raw, _ = await asyncio.wait_for(process.communicate(), 8)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if process.returncode or not (payload := json.loads(raw)).get('ok'):
        raise ProtocolError('Orca IPC unavailable')
    return payload['result']


def query(sql, params):
    # The CLI lists Orca IDs, but not their underlying Codex thread IDs.
    with closing(sqlite3.connect(DATABASE.as_uri() + '?mode=ro', uri=True, timeout=.5)) as db:
        return db.execute(sql, params).fetchall()


def bindings(sessions):
    if not sessions:
        return {}
    home = Path(os.environ.get('CODEX_HOME', '~/.codex')).expanduser()
    rows = query(f"""
        SELECT session_id, adopted_native_id FROM agent_session_records
        WHERE session_id IN ({','.join('?' for _ in sessions)})
          AND json_extract(record_json, '$.provider') = 'codex'
          AND json_extract(record_json, '$.accountHome.path') = ?
    """, (*sessions, str(home)))
    result = {}
    for sid, tid in rows:
        if tid:
            result[tid] = sid if tid not in result else None
    return {tid: sid for tid, sid in result.items() if sid}


def local_chat(agent):
    return (agent.get('agent') == 'codex' and agent.get('kind') == 'chat'
            and agent.get('hostId') == 'local' and bool(agent.get('orcaSessionId')))


async def available():
    if not DATABASE.is_file() or not Path(CLI).is_file():
        return {}
    try:
        listing = await command('list')
        if listing.get('truncated'):
            return {}
        return await asyncio.to_thread(bindings, [a['orcaSessionId'] for a in listing['agents'] if local_chat(a)])
    except (OSError, sqlite3.Error, ValueError, ProtocolError, TimeoutError, KeyError) as exc:
        log.warning('Orca discovery unavailable: %s', type(exc).__name__)
        return {}


def last_turn(sid, tid):
    rows = query("""
        SELECT a.codex_thread_id, a.codex_turn_id, a.dispatch_state, a.queued,
               json_extract(r.record_json, '$.lastTurn.state'),
               json_extract(r.record_json, '$.lastTurn.outcome')
        FROM agent_session_records r JOIN journal_submission_attempts a ON a.session_id=r.session_id
        WHERE r.session_id=? AND r.adopted_native_id=? AND a.current=1
        ORDER BY a.submitted_at DESC LIMIT 1
    """, (sid, tid))
    return rows[0] if rows else None


async def send(sid, tid, can_act):
    if not can_act():
        raise ProtocolError('Monitoring stopped')
    result = await command('send', 'orca_session_id:' + sid, '이전 작업을 중단된 지점부터 계속해 주세요.')
    receipt = result.get('receipt') or {}
    chat = receipt.get('chat') or {}
    if (result.get('status') != 'accepted' or receipt.get('orcaSessionId') != sid
            or chat.get('sessionId') != sid or receipt.get('delivery') != 'admitted_submitted'):
        raise ProtocolError('Orca submission unconfirmed')
    for _ in range(40):
        rows = await asyncio.to_thread(query, """
            SELECT codex_turn_id FROM journal_submission_attempts
            WHERE session_id=? AND epoch=? AND message_id=? AND codex_thread_id=?
              AND current=1 AND dispatch_state='accepted' AND queued=0
        """, (sid, chat['epoch'], chat['operationId'], tid))
        if len(rows) == 1 and rows[0][0]:
            return {'turn': {'id': rows[0][0]}, 'source': 'orca_ipc',
                    'control_method': 'agent send', 'acknowledgement': receipt['requestId']}
        await asyncio.sleep(.25)
    raise ProtocolError('Orca turn unconfirmed')


async def ready(client, sid, tid, failed):
    thread = await client.read_thread(tid)
    failure = quota_failure(thread)
    if (thread.get('orca_session') != sid or thread.get('goal') or thread.get('requests')
            or state_name(thread.get('status')) not in ('idle', 'notLoaded')
            or not failure or failure[0] != failed):
        raise ProtocolError('Orca thread changed')
    places = (await command('show', 'orca_session_id:' + sid))['places']
    if (len(places) != 1 or not local_chat(places[0]) or places[0]['orcaSessionId'] != sid
            or places[0].get('state') != 'done'
            or places[0].get('mainAgentState') != 'done'):
        return False
    if (await asyncio.to_thread(bindings, [sid])).get(tid) != sid:
        raise ProtocolError('Orca session changed')
    if await asyncio.to_thread(last_turn, sid, tid) != (tid, failed, 'accepted', 0, 'settled', 'failure'):
        raise ProtocolError('Orca turn changed')
    return True
