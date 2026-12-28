"""Read-only public reset signals from https://codex-reset.com/."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
import re
import time


POLL_SECONDS = 300
CURSOR_KEY = 'public_reset_cursor'
_REQUEST = {
    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
    'params': {'name': 'get_reset_timeline',
               'arguments': {'group': 'reset', 'limit': 50, 'locale': 'en'}},
}

# The service also publishes scheduled announcements in group=reset and has no
# completion field. Require explicit completion wording in a non-speculative clause.
_COMPLETED = re.compile(
    r'\b(?:done now|(?:all|fully) (?:done|propagated|reset)|done and dusted|'
    r'(?:usage |rate )?limits? (?:have (?:now )?been|(?:were|was)) reset|'
    r'(?:have|has) (?:now )?reset|(?:has now |has just )?completed the reset|'
    r'reset (?:has been|was) (?:applied|completed|processed|confirmed)|'
    r'(?:usage |rate )?limits? reset (?:for|across)\b|'
    r'reset (?:(?:has |already )?landed|is complete|completed|fully propagated|'
    r'all propagated|propagated to accounts)|'
    r'reset promised [^.!?;\n]{1,90} landed\b|'
    r'(?:full |hard )(?:usage )?reset (?:applied|processed))\b',
    re.IGNORECASE,
)
_SPECULATIVE = re.compile(
    r"\b(?:if|unless|once|when|will|would|should|could|may|might|not|never|"
    r"expected|scheduled|forecast|prediction|rumou?r|unconfirmed|tomorrow)\b|"
    r"n['’]t\b|\b(?:lands|landing|propagating|in the next|within the next|within the hour)\b",
    re.IGNORECASE,
)


def confirmed_resets(events, now):
    today = datetime.fromtimestamp(now, timezone.utc).date()
    for event in events:
        if not isinstance(event, dict):
            continue
        if (event.get('group'), event.get('type'), event.get('scope')) != ('reset', 'reset', 'global'):
            continue
        event_id, summary = event.get('id'), event.get('summary')
        if not isinstance(event_id, str) or not event_id or not isinstance(summary, str):
            continue
        if event.get('preview') is True or event.get('scheduled') is True:
            continue
        try:
            announced = datetime.fromisoformat(event['announced_at'])
            if announced.tzinfo is None or date.fromisoformat(event['date']) > today:
                continue
            stamp = announced.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if stamp > now:
            continue
        # A completed reset and a future reset can be mentioned in separate sentences.
        for clause in re.split(r'[.!?;\n]+', summary):
            if (_COMPLETED.search(clause) and not _SPECULATIVE.search(clause)
                    and re.search(r'\b(?:resets?|limits?|propagat\w*)\b', clause, re.IGNORECASE)):
                yield event_id, stamp
                break


def advance_cursor(store, events, *, now=None):
    now = time.time() if now is None else now
    confirmed = list(confirmed_resets(events, now))
    cursor = store.setting(CURSOR_KEY)
    if cursor is None:
        store.set_setting(CURSOR_KEY, {'after': now, 'ids': sorted({key for key, _ in confirmed})})
        return False

    seen = set(cursor['ids'])
    new = [(key, stamp) for key, stamp in confirmed if key not in seen and stamp > cursor['after']]
    if not new:
        return False
    store.set_setting(CURSOR_KEY, {'after': max(stamp for _, stamp in new), 'pending': True,
                                   'ids': sorted(seen | {key for key, _ in new})})
    return True


def pending_probe(store):
    cursor = store.setting(CURSOR_KEY, {})
    return cursor['after'] if cursor.get('pending') else None


def finish_probe(store, generation):
    cursor = store.setting(CURSOR_KEY)
    if cursor['after'] == generation:
        store.set_setting(CURSOR_KEY, dict(cursor, pending=False))


def decode_timeline(raw):
    envelope = json.loads(raw)
    if envelope.get('jsonrpc') != '2.0' or envelope.get('id') != _REQUEST['id'] or 'error' in envelope:
        raise ValueError('Invalid public reset RPC response')
    result = envelope['result']
    if result.get('isError') is not False:
        raise ValueError('Public reset tool failed')
    body = json.loads(next(item['text'] for item in result['content'] if item['type'] == 'text'))
    events = body['events']
    if body['filters']['group'] != 'reset' or not isinstance(events, list) or body['returned'] != len(events):
        raise ValueError('Invalid public reset timeline')
    return events


async def fetch_timeline():
    # The native app ships without Python dependencies. A bounded system curl
    # process can be killed on pause, sleep or quit, even with a request in flight.
    process = await asyncio.create_subprocess_exec(
        '/usr/bin/curl', '-q', '--silent', '--fail', '--max-time', '8',
        '--max-filesize', '262144',
        '--header', 'Content-Type: application/json',
        '--header', 'Accept: application/json, text/event-stream',
        '--header', 'MCP-Protocol-Version: 2025-06-18',
        '--data-binary', json.dumps(_REQUEST), 'https://codex-reset.com/mcp',
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        raw, _ = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
        raise
    if process.returncode:
        raise OSError(f'Public reset request failed (curl {process.returncode})')
    return decode_timeline(raw)
