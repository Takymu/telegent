#!/usr/bin/env python3
"""Export numeric Kimi usage events without retaining message or tool content."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tg


TURN_KEYS = ('turn_id', 'turnId')
INPUT_KEYS = ('input_tokens', 'inputTokens', 'input', 'prompt_tokens', 'promptTokens', 'input_other', 'inputOther')
OUTPUT_KEYS = ('output_tokens', 'outputTokens', 'output', 'completion_tokens', 'completionTokens')
CACHED_KEYS = ('cached_tokens', 'cachedTokens', 'cached', 'input_cache_read', 'cache_read_input_tokens', 'inputCacheRead')
TIMESTAMP_KEYS = ('timestamp', 'ts', 'created_at', 'createdAt', 'time')
EVENT_KEYS = {'turn_id', 'client', 'model', 'input_tokens', 'output_tokens', 'cached_tokens', 'timestamp'}
CURRENT_KEYS = {'native_id', 'turn_id', 'agent_id', 'client', 'model', 'input_tokens', 'output_tokens',
                'cached_tokens', 'timestamp', 'has_usage', 'last_input', 'last_output', 'last_cached'}
_MISSING = object()


def _field(containers, names):
    for container in containers:
        if not isinstance(container, dict):
            continue
        for name in names:
            if name in container:
                return container[name]
    return _MISSING


def _token_count(containers, names, required=True):
    value = _field(containers, names)
    if value is _MISSING or value is None:
        if required:
            raise ValueError('missing token count')
        return None
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError('invalid token count')
    return value


def _timestamp(containers, default=None):
    value = _field(containers, TIMESTAMP_KEYS)
    if type(value) in (int, float) and value > 100_000_000_000:
        value /= 1000
    if type(value) not in (int, float) or not 0 < value <= time.time() + 300:
        return time.time() if default is None else default
    return float(value)


def _model(value):
    if isinstance(value, dict):
        value = value.get('id') or value.get('name')
    if not isinstance(value, str) or not value.strip():
        return None
    if len(value) > 200 or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    return value


def _usage_record(record):
    if not isinstance(record, dict):
        return None
    if record.get('type') == 'usage.record':
        return record, record
    for key in ('event', 'message'):
        nested = record.get(key)
        if isinstance(nested, dict) and nested.get('type') == 'usage.record':
            return record, nested
    return None


def parse_usage_record(record, now=None):
    envelope = _usage_record(record)
    if envelope is None:
        return None
    outer, body = envelope
    candidates = [body]
    for key in ('payload', 'record'):
        if isinstance(body.get(key), dict):
            candidates.append(body[key])
    containers = list(candidates)
    for candidate in candidates:
        for key in ('usage', 'tokens'):
            if isinstance(candidate.get(key), dict):
                containers.append(candidate[key])
    try:
        input_tokens = _token_count(containers, INPUT_KEYS)
        output_tokens = _token_count(containers, OUTPUT_KEYS)
        cached_tokens = _token_count(containers, CACHED_KEYS, required=False)
    except ValueError:
        return None

    turn_id = _field(containers, TURN_KEYS)
    if turn_id is _MISSING:
        turn = _field(containers, ('turn',))
        turn_id = turn.get('id') if isinstance(turn, dict) else turn
    if (not isinstance(turn_id, str) or not 1 <= len(turn_id) <= 200 or turn_id != turn_id.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in turn_id)):
        return None
    model = _model(_field(containers, ('model', 'model_id', 'modelId')))
    return {
        'turn_id': turn_id,
        'client': 'kimi',
        'model': model,
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'cached_tokens': cached_tokens,
        'timestamp': _timestamp([outer] + containers, now),
    }


def _wire_session(path):
    parts = Path(path).parts
    if len(parts) >= 4 and parts[-1] == 'wire.jsonl' and parts[-3] == 'agents':
        return parts[-4], parts[-2]
    return None, None


class UsageReporter:
    def __init__(self, conf, wire_path, state_path=None, session=None):
        self.conf = conf
        self.wire_path = os.path.abspath(os.fspath(wire_path))
        self.state_path = os.path.abspath(os.fspath(state_path or conf.state_path + '.usage.json'))
        discovered_session, self.wire_agent = _wire_session(self.wire_path)
        self.session = session or discovered_session
        self.offset = 0
        self.pending = []
        self.current = None
        self.next_turn = 0
        self._load_state()

    def _load_state(self):
        try:
            with open(self.state_path, encoding='utf-8') as stream:
                state = json.load(stream)
        except (OSError, ValueError):
            return
        same_source = state.get('source') == self.wire_path
        if same_source and type(state.get('offset')) is int:
            self.offset = max(0, state['offset'])
        if same_source and type(state.get('next_turn')) is int:
            self.next_turn = max(0, state['next_turn'])
        pending = state.get('pending')
        if isinstance(pending, list):
            self.pending = [event for event in pending
                            if isinstance(event, dict) and set(event) == EVENT_KEYS
                            and isinstance(event.get('turn_id'), str)]
        current = state.get('current')
        if same_source and isinstance(current, dict) and set(current) == CURRENT_KEYS:
            self.current = current

    def save_state(self):
        folder = os.path.dirname(self.state_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tg.write_json_atomic(self.state_path, {
            'version': 2,
            'source': self.wire_path,
            'offset': self.offset,
            'next_turn': self.next_turn,
            'current': self.current,
            'pending': self.pending,
        })

    def _queue(self, event):
        for index, previous in enumerate(self.pending):
            if previous['turn_id'] == event['turn_id']:
                self.pending[index] = event
                break
        else:
            self.pending.append(event)

    def _agent_id(self, record):
        value = record.get('agentId')
        if isinstance(value, str) and value and len(value) <= 100 and not any(ord(c) < 32 for c in value):
            return value
        return self.wire_agent or 'main'

    def _start_turn(self, number, record):
        if self.current and self.current['native_id'] == number:
            return 0
        finished = self._finish_current()
        if not self.session:
            self.current = None
            return finished
        agent = self._agent_id(record)
        turn_id = '{}:{}:turn:{}'.format(self.session, agent, number)
        if len(turn_id) > 200:
            self.current = None
            return finished
        self.current = {
            'native_id': number,
            'turn_id': turn_id,
            'agent_id': agent,
            'client': 'kimi',
            'model': None,
            'input_tokens': 0,
            'output_tokens': 0,
            'cached_tokens': None,
            'timestamp': _timestamp([record]),
            'has_usage': False,
        }
        return finished

    def _finish_current(self, record=None):
        if not self.current:
            return 0
        current, self.current = self.current, None
        if not current['has_usage']:
            return 0
        event = {key: current[key] for key in EVENT_KEYS}
        if record is not None:
            event['timestamp'] = _timestamp([record], current['timestamp'])
        self._queue(event)
        return 1

    def _consume_native(self, record):
        if not isinstance(record, dict):
            return 0
        kind = record.get('type')
        if kind in ('turn.prompt', 'agent.turn.started'):
            number = record.get('turnId')
            if type(number) is not int or number < 0:
                number = self.next_turn
            self.next_turn = max(self.next_turn, number + 1)
            return self._start_turn(number, record)
        if kind == 'context.append_loop_event':
            event = record.get('event') or {}
            value = event.get('turnId') if isinstance(event, dict) else None
            number = value if type(value) is int else int(value) if isinstance(value, str) and value.isdigit() else None
            if number is not None and number >= 0 and (not self.current or self.current['native_id'] != number):
                self.next_turn = max(self.next_turn, number + 1)
                return self._start_turn(number, record)
            return 0
        if kind in ('turn.ended', 'agent.turn.ended'):
            number = record.get('turnId')
            if self.current and type(number) is int and self.current['native_id'] == number:
                return self._finish_current(record)
            return 0
        if kind != 'usage.record' or record.get('usageScope') != 'turn' or not self.current:
            return 0
        usage = record.get('usage')
        if not isinstance(usage, dict):
            return 0
        try:
            input_tokens = _token_count([usage], ('inputOther',))
            output_tokens = _token_count([usage], ('output',))
            cached_tokens = _token_count([usage], ('inputCacheRead',), required=False)
        except ValueError:
            return 0
        current = self.current
        model = _model(record.get('model'))
        if current['has_usage']:
            for field, last, value in (('input_tokens', 'last_input', input_tokens),
                                       ('output_tokens', 'last_output', output_tokens),
                                       ('cached_tokens', 'last_cached', cached_tokens)):
                if value is None:
                    continue
                previous = current.get(last)
                if previous is not None:
                    current[field] = (current[field] or 0) + (value - previous if value >= previous else value)
                current[last] = value
            if current['model'] != model:
                current['model'] = None
        else:
            current['input_tokens'] = input_tokens
            current['output_tokens'] = output_tokens
            current['cached_tokens'] = cached_tokens
            current['last_input'] = input_tokens
            current['last_output'] = output_tokens
            current['last_cached'] = cached_tokens
            current['model'] = model
            current['has_usage'] = True
        current['timestamp'] = _timestamp([record], current['timestamp'])
        return 0

    def read_new(self):
        found = 0
        try:
            size = os.path.getsize(self.wire_path)
            if size < self.offset:
                self.offset = 0
                self.current = None
                self.next_turn = 0
            with open(self.wire_path, 'rb') as stream:
                stream.seek(self.offset)
                while True:
                    position = stream.tell()
                    line = stream.readline()
                    if not line.endswith(b'\n'):
                        stream.seek(position)
                        break
                    self.offset = stream.tell()
                    try:
                        record = json.loads(line.decode('utf-8'))
                    except (ValueError, UnicodeError):
                        continue
                    event = parse_usage_record(record)
                    if event is not None:
                        self._queue(event)
                        found += 1
                    else:
                        found += self._consume_native(record)
        except FileNotFoundError:
            self.offset = 0
            self.current = None
            self.next_turn = 0
        self.save_state()
        return found

    def flush(self):
        accepted = duplicates = 0
        while self.pending:
            batch = self.pending[:100]
            result = tg.api(self.conf, 'POST', '/api/usage', {'events': batch}, timeout=10)
            accepted += result.get('accepted', 0)
            duplicates += result.get('duplicates', 0)
            del self.pending[:len(batch)]
            self.save_state()
        return accepted, duplicates

    def poll(self):
        found = self.read_new()
        accepted, duplicates = self.flush()
        return {'found': found, 'accepted': accepted, 'duplicates': duplicates, 'pending': len(self.pending)}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Отправка фактического расхода токенов из Kimi wire.jsonl')
    parser.add_argument('--config', help='конфиг telegent')
    parser.add_argument('--wire', required=True, help='путь к wire.jsonl привязанной сессии')
    parser.add_argument('--session', help='стабильный id сессии для числовых turn id; обычно виден из пути')
    parser.add_argument('--state', help='путь к локальной очереди без текста сообщений')
    parser.add_argument('--follow', action='store_true', help='продолжать читать новые записи')
    parser.add_argument('--interval', type=float, default=2.0, help='интервал опроса в режиме --follow')
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error('--interval должен быть положительным')
    conf = tg.Conf(args.config)
    reporter = UsageReporter(conf, args.wire, args.state, session=args.session)
    try:
        while True:
            try:
                result = reporter.poll()
            except tg.NetError as error:
                if not args.follow:
                    print('usage: нет связи; очередь сохранена: ' + str(error), file=sys.stderr)
                    return 3
                tg.discover_server(conf)
                time.sleep(args.interval)
                continue
            if not args.follow or result['found'] or result['accepted'] or result['duplicates']:
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if not args.follow:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    except OSError as error:
        print('usage: ошибка локального файла: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
