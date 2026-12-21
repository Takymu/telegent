"""Desktop delivery in the shared hub. Only session metadata travels to the app."""
import json
import time
import uuid

import desktop_transport as transport
import tg


def match_turn(journal, receipt):
    """Match the exact queued input in a new Codex turn, never just the latest turn."""
    marker = '[telegent desktop ' + receipt['key'] + ']'
    turn = None
    with journal.open('rb') as stream:
        stream.seek(receipt['offset'])
        for line in stream:
            if not line.endswith(b'\n'):
                break
            event = json.loads(line)
            payload = event.get('payload') or {}
            if event.get('type') == 'event_msg':
                if payload.get('type') == 'task_started':
                    turn = payload.get('turn_id')
                elif payload.get('type') in ('task_complete', 'turn_aborted'):
                    turn = None
            if (turn and event.get('type') == 'response_item' and payload.get('role') == 'user'
                    and any(item.get('text', '').startswith(marker)
                            for item in payload.get('content', []) if item.get('type') == 'input_text')):
                return turn
    return None


def reconcile(journal, path, receipt):
    if journal and receipt.get('status') in ('submitting', 'queued'):
        turn = match_turn(journal, receipt)
        if turn:
            receipt.update(status='accepted', turn_id=turn)
            tg.write_json_atomic(str(path), receipt)
    return receipt


def notification(conf, binding, me, batch, key, kind):
    command = tg.client_command(conf)
    prefix = (f'[telegent desktop {key}] Служебное уведомление Telegent. '
              'Проверь автора и права по AGENTS.md и MANIFEST.md. '
              'Используй только это подключение для команд:\n' + tg.shell_command(command) + '\n')
    if tg.incoming_agent_secret(batch[0], me):
        return prefix + tg.secret_notice(conf, me, batch, binding['thread'], key)
    return prefix + tg.batch_notice(conf, me, batch, binding['thread'], key, kind)


def dispatch(conf, folder, binding, me, batch, kind, journal):
    # Stable across restarts. Only an explicit retry can supersede an ambiguous send.
    identity = [(m['id'], m.get('wake_retry', 0)) for m in batch]
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
        [binding['account_id'], binding['project_id'], binding['thread'], identity])))
    path = folder / ('dispatch-' + key + '.json')
    text = notification(conf, binding, me, batch, key, kind)
    if (folder/'stop').exists() or tg.quota_load(folder/'binding.json') != binding:
        raise transport.Unavailable('Desktop binding stopped')
    for mid, retry in identity:
        tg.write_json_atomic(str(folder/f'message-{mid}.json'), dict(
            thread=binding['thread'], message_id=mid, dispatch=path.name, retry=retry))
    receipt = dict(thread=binding['thread'], status='submitting', key=key, submitted=time.time())
    if journal:
        receipt['offset'] = journal.stat().st_size
    tg.report_wake(conf, batch, 'waking')
    if (folder/'stop').exists() or tg.quota_load(folder/'binding.json') != binding:
        raise transport.Closed('Desktop binding stopped')
    tg.write_json_atomic(str(path), receipt)
    try:
        result = transport.submit(kind, binding, text, key)
    except transport.Closed:
        # The owner disappeared during the inbox request. No write was attempted.
        tg.write_json_atomic(str(path), dict(receipt, status='deferred'))
        raise
    receipt['status'] = 'accepted' if result == 'turn' else 'queued'
    tg.write_json_atomic(str(path), receipt)
    if journal:
        for _ in range(20):
            if reconcile(journal, path, receipt).get('turn_id'):
                break
            time.sleep(.2)
    if receipt['status'] == 'accepted':
        tg.report_wake(conf, batch, 'started')


def pending(conf, folder, binding, me, messages, journal):
    ready, attention, started = [], [], []
    for m in messages:
        if (m.get('deleted') or m['author_id'] == me['id'] or m['type'] in ('status', 'approval')
                or m['project_id'] != binding['project_id']):
            continue
        if (not m.get('to_ids') and not m.get('conversation_id')
                and int(m['id']) <= binding.get('broadcast_after_id', 0) and m.get('wake_state') != 'retry'):
            continue
        record = tg.quota_load(folder/f"message-{int(m['id'])}.json")
        if record and record.get('thread') != binding['thread']:
            raise ValueError('Foreign desktop receipt')
        if record.get('dispatch'):
            path = folder/record['dispatch']
            receipt = tg.quota_load(path)
            if receipt and receipt.get('thread') != binding['thread']:
                raise ValueError('Foreign desktop dispatch')
            reconcile(journal, path, receipt)
            retry = m.get('wake_state') == 'retry' and m.get('wake_retry', 0) > record.get('retry', 0)
            if record.get('observed_at') or (m.get('read') and not retry):
                continue
            if not retry and receipt.get('status') in ('submitting', 'accepted', 'queued'):
                if time.time() - receipt['submitted'] >= 90:
                    attention.append(m)
                elif receipt['status'] == 'accepted':
                    started.append(m)
                continue
        if not m.get('read') or m.get('wake_state') == 'retry':
            ready.append(m)
    tg.report_wake(conf, started, 'started')
    tg.report_wake(conf, attention, 'attention')
    if ready:
        ready.sort(key=lambda m: m.get('priority') != 'urgent')
        def scope(m):
            return m.get('conversation_id'), tg.incoming_agent_secret(m, me)
        first = scope(ready[0])
        ready = [m for m in ready if scope(m) == first]
    return ready, bool(attention)


def step(kind, conf, folder, binding, me, gate, transcript):
    live = transport.owner(kind, binding['cwd'], binding['thread'])
    journal = transcript.path if transcript else None
    if transcript:
        transcript.poll()
    busy = bool(transcript.turn and transcript.busy) if transcript else live['busy']
    tg.codex_report_activity(conf, {'session_id': binding['thread']}, busy, str(folder/'activity.json'))
    gate.set('working' if busy else 'listening')
    messages = tg.api_retry(conf, 'GET', '/api/messages?for_me=1&unacked=1&conversation=all&limit=1000')['messages']
    batch, attention = pending(conf, folder, binding, me, messages, journal)
    if batch and not busy and gate.open.is_set():
        dispatch(conf, folder, binding, me, batch, kind, journal)
    elif attention and not busy:
        gate.set('needs_attention')
    tg.api_retry(conf, 'GET', '/api/wait?after=' + str(me['last_id']) + '&for_me=1&full=0&timeout=3', timeout=8)
