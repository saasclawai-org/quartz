"""
Node hygiene batch (2026-12-27) — small, independent hardening fixes to the
reference node's HTTP layer. One section per change; nothing here touches
consensus, the chain, or the running node: every request goes to an
in-process QuartzAPIHandler on an ephemeral loopback port.
"""

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import testnet  # noqa: E402  (module-level import is side-effect-free)


class _ChainStub:
    """Just enough chain for the handlers under test."""

    def __init__(self):
        self._save_lock = threading.Lock()
        self.balances = {}
        self._pending_msgs = []
        self.node_registry = {}
        self._node_reg_rate = {}

    def save_pending_msgs(self):
        pass


def _address(seed_byte=b'\x01'):
    """A syntactically valid Quartz address (throwaway, holds nothing)."""
    from quartz.crypto import public_key_to_address
    return public_key_to_address(bytes(seed_byte) * 32)


@pytest.fixture
def node_server(tmp_path, monkeypatch):
    """QuartzAPIHandler on an ephemeral loopback port (never port 21100).
    All file locations the handlers may write are pointed at tmp_path."""
    data_dir = tmp_path / 'node-data'
    data_dir.mkdir()
    monkeypatch.setattr(testnet, 'DATA_DIR', str(data_dir))
    monkeypatch.setattr(testnet, 'NODES_FILE', str(data_dir / 'nodes.json'))
    monkeypatch.setattr(testnet, 'PENDING_MSGS_FILE',
                        str(data_dir / 'pending_msgs.json'))

    old_chain = testnet.QuartzAPIHandler.chain
    old_relay = testnet.QuartzAPIHandler.relay_url
    chain = _ChainStub()
    testnet.QuartzAPIHandler.chain = chain
    testnet.QuartzAPIHandler.relay_url = None  # exercise the local handlers
    # Fresh rate limiters so no test inherits another test's events.
    monkeypatch.setattr(testnet, 'MSG_RATE_MIN', testnet.IPRateLimiter(10, 60))
    monkeypatch.setattr(testnet, 'MSG_RATE_HOUR', testnet.IPRateLimiter(60, 3600))

    server = ThreadingHTTPServer(('127.0.0.1', 0), testnet.QuartzAPIHandler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f'http://127.0.0.1:{server.server_address[1]}'

    yield {'base': base, 'chain': chain, 'dir': tmp_path}

    server.shutdown()
    server.server_close()
    t.join(timeout=5)
    testnet.QuartzAPIHandler.chain = old_chain
    testnet.QuartzAPIHandler.relay_url = old_relay


def _post(url, payload=None, headers=None, raw=None):
    """POST and return (status, parsed-JSON-or-raw-bytes)."""
    data = raw if raw is not None else json.dumps(payload if payload is not None else {}).encode()
    req = urllib.request.Request(url, data=data, method='POST',
                                 headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body


def _get(url, headers=None):
    req = urllib.request.Request(url, method='GET', headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
    return status, json.loads(body)


# ---------------------------------------------------------------------------
# 1. POST /api/v1/agent/decide — the LLM forwarding is removed (410 Gone)
# ---------------------------------------------------------------------------

def test_agent_decide_answers_410_and_contacts_no_llm(node_server, monkeypatch):
    base = node_server['base']
    outbound = []
    real_urlopen = urllib.request.urlopen

    def _trap(req, *args, **kwargs):
        # The test's own call to the in-process server is fine; anything
        # else (an LLM endpoint) is a failure.
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        if not str(url).startswith(base):
            outbound.append(url)
            raise AssertionError('the node tried to make an outbound request')
        return real_urlopen(req, *args, **kwargs)

    monkeypatch.setattr(urllib.request, 'urlopen', _trap)
    # Even with the LLM settings present, nothing may use them.
    monkeypatch.setenv('QUARTZ_LLM_URL', 'http://127.0.0.1:9/v1/chat/completions')
    monkeypatch.setenv('QUARTZ_LLM_API_KEY', 'not-a-real-key')
    monkeypatch.setenv('QUARTZ_LLM_MODEL', 'x')

    status, body = _post(base + '/api/v1/agent/decide',
                         {'device_id': 'aa:bb', 'temperature': 44,
                          'text': 'caller-written text must go nowhere'})

    assert status == 410
    assert isinstance(body, dict) and 'error' in body
    assert outbound == []


def test_agent_decide_handler_only_reports_the_error():
    seen = []

    class H(testnet.QuartzAPIHandler):
        def __init__(self):
            pass

        def json_error(self, code, message):
            seen.append(('error', code, message))

        def json_response(self, data, code=200):
            seen.append(('response', code, data))

    assert H().handle_agent_decide({'device_id': 'x'}) is None
    assert len(seen) == 1 and seen[0][0] == 'error' and seen[0][1] == 410


# ---------------------------------------------------------------------------
# 2. POST /api/v1/messages/send — `from` must be "anonymous" or a valid address
# ---------------------------------------------------------------------------

def _msg(node_server, **fields):
    return _post(node_server['base'] + '/api/v1/messages/send',
                 {'text': 'hello', **fields})


def test_messages_send_accepts_anonymous_and_a_valid_address(node_server):
    good = _address()
    assert testnet.validate_address(good)

    for sender in (good, 'anonymous'):
        status, body = _msg(node_server, **{'from': sender})
        assert status == 200, body
        assert body['status'] == 'queued'
        assert node_server['chain']._pending_msgs[-1]['from'] == sender


def test_messages_send_absent_from_still_defaults_to_anonymous(node_server):
    status, body = _msg(node_server)
    assert status == 200, body
    assert node_server['chain']._pending_msgs[-1]['from'] == 'anonymous'


_GOOD = _address()
_BAD_FROM = [
    ('name', 'satoshi'),                                  # free-form name
    ('wrong-checksum', 'Q' * 34),                         # right length, no checksum
    ('corrupted', _GOOD[:-1] + ('1' if _GOOD[-1] != '1' else '2')),
]


@pytest.mark.parametrize('bad', [v for _, v in _BAD_FROM],
                         ids=[i for i, _ in _BAD_FROM])
def test_messages_send_rejects_a_from_that_is_not_an_address(node_server, bad):
    assert bad != 'anonymous' and not testnet.validate_address(bad)
    status, body = _msg(node_server, **{'from': bad})
    assert status == 400, body
    assert 'error' in body
    assert node_server['chain']._pending_msgs == []   # nothing was queued


def test_messages_send_keeps_its_other_rules(node_server):
    url = node_server['base'] + '/api/v1/messages/send'
    status, body = _post(url, {'from': 'anonymous', 'text': ''})
    assert status == 400 and 'Missing text' in body['error']
    status, body = _post(url, {'from': 'anonymous', 'text': 'x' * 161})
    assert status == 400 and 'too long' in body['error']
    status, body = _post(url, {'from': 'f' * 65, 'text': 'x'})
    assert status == 400 and 'too long' in body['error']
    assert node_server['chain']._pending_msgs == []


def test_messages_send_empty_from_is_treated_as_absent(node_server):
    # Firmware posts "from":"" when it has no sender name; that keeps
    # working exactly as before (stored empty, as it always was).
    status, body = _msg(node_server, **{'from': ''})
    assert status == 200, body
    assert node_server['chain']._pending_msgs[-1]['from'] == ''


# ---------------------------------------------------------------------------
# 3. POST /api/v1/mining/register — validate, write both files atomically
# ---------------------------------------------------------------------------

_KEY_A = 'ab' * 32          # 64 hex chars — a throwaway, registered with nobody
_KEY_B = 'cd' * 32


@pytest.fixture
def miner_files(node_server, monkeypatch):
    """Both registry files live in tmp_path; the loaders' caches and the
    consensus key matrix are isolated from the rest of the process."""
    d = node_server['dir']
    monkeypatch.setattr(testnet, 'MINER_KEYS_PATH', str(d / 'miner_keys.json'))
    monkeypatch.setattr(testnet, 'ALLOWED_MINERS_PATH', str(d / 'allowed_miners.json'))
    monkeypatch.setattr(testnet, '_miner_keys_cache', {'mtime': None, 'map': {}})
    monkeypatch.setattr(testnet, '_allowed_cache', {'mtime': None, 'set': frozenset()})
    pushes = []
    monkeypatch.setattr(testnet, 'set_device_keys', lambda km: pushes.append(dict(km)))
    return {'keys': d / 'miner_keys.json', 'allow': d / 'allowed_miners.json',
            'pushes': pushes, 'dir': d}


def _mode(p):
    return oct(os.stat(p).st_mode & 0o777)


def _register(node_server, address, key):
    return _post(node_server['base'] + '/api/v1/mining/register',
                 {'address': address, 'key': key})


def test_mining_register_rejects_an_invalid_address(node_server, miner_files):
    for bad in ('miner-01', 'Q' * 34, '', _address()[:-1] + '1'):
        status, body = _register(node_server, bad, _KEY_A)
        assert status == 400, body
    assert not miner_files['keys'].exists()
    assert not miner_files['allow'].exists()


@pytest.mark.parametrize('key', ['ab' * 31, 'ab' * 33, 'zz' * 32, 'ab' * 31 + 'g ',
                                 ' ' + 'ab' * 31 + 'f'],
                         ids=['63-chars', '65-chars', 'non-hex', 'g-suffix', 'leading-space'])
def test_mining_register_requires_exactly_64_hex_chars(node_server, miner_files, key):
    status, body = _register(node_server, _address(), key)
    assert status == 400, body
    assert not miner_files['keys'].exists()


def test_mining_register_writes_both_files_once_and_privately(node_server, miner_files):
    addr = _address()
    status, body = _register(node_server, addr, _KEY_A)
    assert status == 200, body
    assert body['status'] == 'registered'

    assert json.loads(miner_files['keys'].read_text()) == {addr: _KEY_A}
    assert json.loads(miner_files['allow'].read_text()) == {'addresses': [addr]}
    assert _mode(miner_files['keys']) == '0o600'
    assert _mode(miner_files['allow']) == '0o600'
    # No temporary file is left next to the registries.
    assert sorted(p.name for p in miner_files['dir'].iterdir()) == [
        'allowed_miners.json', 'miner_keys.json', 'node-data']
    # The new key is live in this process right away (pushed to consensus).
    assert miner_files['pushes'][-1] == {addr: _KEY_A}
    assert testnet._load_allowed_miners() == frozenset([addr])


def test_mining_register_never_duplicates_an_allowlist_entry(node_server, miner_files):
    addr, other = _address(), _address(b'\x02')
    for a, k in ((addr, _KEY_A), (addr, _KEY_A), (other, _KEY_B), (addr, _KEY_A)):
        status, _ = _register(node_server, a, k)
        assert status == 200
    allow = json.loads(miner_files['allow'].read_text())['addresses']
    assert allow.count(addr) == 1 and allow.count(other) == 1
    assert json.loads(miner_files['keys'].read_text()) == {addr: _KEY_A, other: _KEY_B}


def test_mining_register_conflicting_key_changes_nothing(node_server, miner_files):
    addr = _address()
    assert _register(node_server, addr, _KEY_A)[0] == 200
    before = (miner_files['keys'].read_bytes(), miner_files['allow'].read_bytes())
    status, body = _register(node_server, addr, _KEY_B)
    assert status == 409, body
    assert (miner_files['keys'].read_bytes(), miner_files['allow'].read_bytes()) == before


def test_mining_register_tightens_existing_wider_files_and_keeps_entries(node_server, miner_files):
    old = _address(b'\x03')
    miner_files['keys'].write_text(json.dumps({old: _KEY_B}))
    miner_files['allow'].write_text(json.dumps([old, old]))   # legacy list form
    os.chmod(miner_files['keys'], 0o644)
    os.chmod(miner_files['allow'], 0o644)

    addr = _address()
    assert _register(node_server, addr, _KEY_A)[0] == 200

    assert json.loads(miner_files['keys'].read_text()) == {old: _KEY_B, addr: _KEY_A}
    assert json.loads(miner_files['allow'].read_text()) == {'addresses': sorted([old, addr])}
    assert _mode(miner_files['keys']) == '0o600' and _mode(miner_files['allow']) == '0o600'


def test_mining_register_failed_write_leaves_the_old_file_whole(node_server, miner_files,
                                                                monkeypatch):
    addr, new = _address(), _address(b'\x04')
    assert _register(node_server, addr, _KEY_A)[0] == 200
    before = miner_files['keys'].read_bytes()

    real_dump = json.dump

    def _dump_then_die(obj, f, **kw):
        f.write('{"partial": ')            # half a file ...
        raise OSError(28, 'No space left on device')

    monkeypatch.setattr(testnet.json, 'dump', _dump_then_die)
    status, body = _register(node_server, new, _KEY_B)
    monkeypatch.setattr(testnet.json, 'dump', real_dump)

    assert status == 500 and 'error' in body
    assert miner_files['keys'].read_bytes() == before          # untouched
    assert testnet._load_miner_keys() == {addr: _KEY_A}        # still what is on disk
    assert not [p for p in miner_files['dir'].iterdir() if p.name.endswith('.tmp')]


def test_write_json_private_replaces_whole_and_cleans_up(tmp_path):
    target = tmp_path / 'f.json'
    target.write_text('{"old": 1}')
    os.chmod(target, 0o644)
    testnet._write_json_private(str(target), {'new': [1, 2]})
    assert json.loads(target.read_text()) == {'new': [1, 2]}
    assert _mode(target) == '0o600'
    assert [p.name for p in tmp_path.iterdir()] == ['f.json']

    class _Boom(Exception):
        pass

    def _die(obj, f, **kw):
        f.write('{')
        raise _Boom()

    import testnet as _t
    real = _t.json.dump
    _t.json.dump = _die
    try:
        with pytest.raises(_Boom):
            _t._write_json_private(str(target), {'x': 1})
    finally:
        _t.json.dump = real
    assert json.loads(target.read_text()) == {'new': [1, 2]}
    assert [p.name for p in tmp_path.iterdir()] == ['f.json']


def test_mining_register_concurrently_keeps_both_files_intact(node_server, miner_files):
    pairs = [(_address(bytes([i + 10])), '%064x' % (i + 1)) for i in range(24)]
    results = []

    def _one(a, k):
        results.append(_register(node_server, a, k)[0])

    threads = [threading.Thread(target=_one, args=pk) for pk in pairs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert results == [200] * len(pairs)

    keys = json.loads(miner_files['keys'].read_text())
    allow = json.loads(miner_files['allow'].read_text())['addresses']
    assert keys == dict(pairs)
    assert sorted(allow) == sorted(a for a, _ in pairs)      # each exactly once
    assert not [p for p in miner_files['dir'].iterdir() if p.name.endswith('.tmp')]


# ---------------------------------------------------------------------------
# 4. do_POST refuses an oversized body with 413 before reading it
# ---------------------------------------------------------------------------

def _post_stub(content_length, path='/api/v1/nothing'):
    """A handler with no socket. Its rfile RECORDS every read (it must not
    raise: do_POST wraps the body read in a bare ``except: pass``)."""
    seen = {}

    class _Rfile:
        @staticmethod
        def read(n=-1):
            seen.setdefault('reads', []).append(n)
            return b'{}'

    class H(testnet.QuartzAPIHandler):
        def __init__(self):
            self.path = path
            self.headers = {'Content-Length': str(content_length)}
            self.rfile = _Rfile()
            self.client_address = ('127.0.0.1', 0)

        def json_error(self, code, message):
            seen['error'] = (code, message)

        def json_response(self, data, code=200):
            seen['response'] = (code, data)

        def _relay_request(self, method):
            seen['relayed'] = True

    return H(), seen


def test_post_body_over_the_cap_is_413_without_being_read():
    cap = testnet.MAX_POST_BODY_BYTES
    for length in (cap + 1, 10 * cap, 25 * 1024 * 1024):
        h, seen = _post_stub(length)
        h.do_POST()
        assert seen['error'][0] == 413, length
        assert 'reads' not in seen and 'response' not in seen, length


def test_post_body_at_the_cap_is_still_read():
    # Exactly the cap is allowed: the limit applies to anything above it.
    # (An unknown path: the body is read and parsed, then answered 404.)
    h, seen = _post_stub(testnet.MAX_POST_BODY_BYTES)
    h.do_POST()
    assert seen['reads'] == [testnet.MAX_POST_BODY_BYTES]
    assert seen['error'][0] == 404


def test_post_body_over_the_cap_is_refused_before_relaying(monkeypatch):
    monkeypatch.setattr(testnet.QuartzAPIHandler, 'relay_url',
                        'http://upstream.invalid')
    h, seen = _post_stub(testnet.MAX_POST_BODY_BYTES + 1,
                         path='/api/v1/inference/request')
    assert h._should_relay('/api/v1/inference/request')      # would have been relayed
    h.do_POST()
    assert seen['error'][0] == 413
    assert 'relayed' not in seen and 'reads' not in seen


def test_post_body_cap_is_far_above_the_largest_legitimate_bodies(node_server):
    cap = testnet.MAX_POST_BODY_BYTES

    # Largest nodes/register body the handler keeps anything from.
    miners = ','.join(f'{i:010d}:123456' for i in range(200))    # > 2000 chars
    biggest = json.dumps({'node_id': 'a' * 32, 'role': 'gateway', 'height': 1,
                          'miners': miners}).encode()
    # Largest inference request: the full 784-byte input, hex-encoded.
    inference = json.dumps({'payer': _address(), 'input': 'ab' * 784}).encode()
    assert len(biggest) > len(inference) > 1500
    assert cap >= 16 * len(biggest)            # at least an order of magnitude

    base = node_server['base']
    status, body = _post(base + '/api/v1/nodes/register', raw=biggest)
    assert status == 200, body                      # accepted, not 413
    status, body = _post(base + '/api/v1/inference/request', raw=inference)
    assert status == 402, body                      # parsed; refused for balance
    assert 'balance' in body['error']


def test_post_body_cap_leaves_ordinary_requests_alone(node_server):
    # Over the wire: one byte too many is refused even on a path that would
    # otherwise queue a message, and nothing is queued or counted; a body of
    # exactly the cap is handled as usual.
    url = node_server['base'] + '/api/v1/messages/send'
    overhead = len(json.dumps({'text': 'hi', 'pad': ''}).encode())
    cap = testnet.MAX_POST_BODY_BYTES

    too_big = json.dumps({'text': 'hi', 'pad': 'x' * (cap - overhead + 1)}).encode()
    assert len(too_big) == cap + 1
    status, body = _post(url, raw=too_big)
    assert status == 413 and 'too large' in body['error']
    assert node_server['chain']._pending_msgs == []
    assert testnet.MSG_RATE_MIN._events == {}

    fits = json.dumps({'text': 'hi', 'pad': 'x' * (cap - overhead)}).encode()
    assert len(fits) == cap
    status, body = _post(url, raw=fits)
    assert status == 200 and body['status'] == 'queued'
    assert len(node_server['chain']._pending_msgs) == 1


# ---------------------------------------------------------------------------
# 5. One client-address rule for the per-IP rate limits
# ---------------------------------------------------------------------------

def _peer(peer, **headers):
    class _H:
        client_address = (peer, 40000)
    _H.headers = headers
    return testnet._client_ip(_H())


class _Recorder:
    """Stands in for a rate limiter: notes each key, answers as told."""
    def __init__(self, answer=(True, 0)):
        self.keys = []
        self.answer = answer

    def allow(self, *args):
        self.keys.append(args)
        return self.answer

    def commit(self, *args):
        self.committed = args


def test_client_ip_prefers_cf_connecting_ip_behind_the_web_server():
    # Through the web server the peer is loopback; Cloudflare's header names
    # the visitor and wins over everything else.
    assert _peer('127.0.0.1', **{'CF-Connecting-IP': '203.0.113.7',
                                 'X-Real-IP': '172.64.0.1',
                                 'X-Forwarded-For': '9.9.9.9, 203.0.113.7'}) == '203.0.113.7'
    assert _peer('::1', **{'CF-Connecting-IP': '203.0.113.7'}) == '203.0.113.7'
    assert _peer('::ffff:127.0.0.1', **{'CF-Connecting-IP': '203.0.113.7'}) == '203.0.113.7'
    assert _peer('127.0.0.1', **{'CF-Connecting-IP': ' 2001:DB8::1 '}) == '2001:db8::1'


def test_client_ip_falls_back_to_x_real_ip_then_the_peer():
    for bad in ('', 'not-an-ip', '203.0.113.7, 198.51.100.1', '<script>'):
        assert _peer('127.0.0.1', **{'CF-Connecting-IP': bad,
                                     'X-Real-IP': '172.64.0.1'}) == '172.64.0.1', bad
        assert _peer('127.0.0.1', **{'CF-Connecting-IP': bad,
                                     'X-Real-IP': bad}) == '127.0.0.1', bad
    # No usable header at all: the peer itself.
    assert _peer('127.0.0.1') == '127.0.0.1'
    assert _peer('::1') == '::1'
    # X-Forwarded-For is never consulted (its first value is client-chosen).
    assert _peer('127.0.0.1', **{'X-Forwarded-For': '9.9.9.9'}) == '127.0.0.1'


def test_client_ip_ignores_headers_from_a_direct_client():
    # A board or process that connects straight to the port writes its own
    # headers; they must not choose its rate-limit bucket.
    for peer in ('192.168.4.23', '10.0.0.8', 'fe80::1'):
        assert _peer(peer, **{'CF-Connecting-IP': '203.0.113.7',
                              'X-Real-IP': '172.64.0.1',
                              'X-Forwarded-For': '9.9.9.9'}) == peer


def test_messages_send_rate_limits_the_cf_visitor_not_the_forwarded_for(node_server,
                                                                        monkeypatch):
    monkeypatch.setattr(testnet, 'MSG_RATE_MIN', _Recorder())
    monkeypatch.setattr(testnet, 'MSG_RATE_HOUR', _Recorder())
    status, _ = _post(node_server['base'] + '/api/v1/messages/send', {'text': 'hi'},
                      headers={'CF-Connecting-IP': '203.0.113.7',
                               'X-Forwarded-For': '9.9.9.9, 203.0.113.7',
                               'X-Real-IP': '172.64.0.1'})
    assert status == 200
    assert testnet.MSG_RATE_MIN.keys == [('203.0.113.7',)]
    assert testnet.MSG_RATE_HOUR.keys == [('203.0.113.7',)]


def test_faucet_rate_limits_the_cf_visitor(node_server, monkeypatch):
    wallet = node_server['dir'] / 'faucet.json'          # never opened on this path
    wallet.write_text('{}')
    monkeypatch.setenv('QUARTZ_FAUCET_WALLET', str(wallet))
    monkeypatch.setattr(testnet, 'FAUCET_LIMIT', _Recorder(answer=(False, 1, 'test')))
    status, body = _post(node_server['base'] + '/api/v1/faucet',
                         {'address': _address()},
                         headers={'CF-Connecting-IP': '203.0.113.8',
                                  'X-Forwarded-For': '9.9.9.9, 203.0.113.8',
                                  'X-Real-IP': '172.64.0.1'})
    assert status == 429
    assert testnet.FAUCET_LIMIT.keys == [(_address(), '203.0.113.8')]


@pytest.mark.parametrize('method', ['get', 'post'])
def test_nodes_register_rate_limits_the_cf_visitor(node_server, method, monkeypatch):
    monkeypatch.setattr(testnet, '_save_node_registry', lambda reg: None)
    headers = {'CF-Connecting-IP': '203.0.113.9',
               'X-Forwarded-For': '9.9.9.9, 203.0.113.9',
               'X-Real-IP': '172.64.0.1'}
    url = node_server['base'] + '/api/v1/nodes/register'
    if method == 'get':
        status, body = _get(url + '?node_id=' + 'ab' * 16 + '&role=gateway', headers)
    else:
        status, body = _post(url, {'node_id': 'ab' * 16, 'role': 'gateway'}, headers)
    assert status == 200, body
    assert list(node_server['chain']._node_reg_rate) == ['203.0.113.9']


def test_rate_limit_numbers_are_unchanged():
    assert (testnet.MSG_RATE_MIN.max, testnet.MSG_RATE_MIN.window) == (10, 60)
    assert (testnet.MSG_RATE_HOUR.max, testnet.MSG_RATE_HOUR.window) == (60, 3600)
    assert (testnet.FaucetRateLimiter.IP_MAX, testnet.FaucetRateLimiter.IP_WINDOW_S) == (5, 3600)
    assert testnet.FaucetRateLimiter.ADDR_WINDOW_S == 86400


# ---------------------------------------------------------------------------
# 7. The UMask=0077 drop-in shipped for the node service (deploy/umask.conf)
# ---------------------------------------------------------------------------

def test_deploy_drop_in_sets_a_private_umask_only():
    import configparser
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'deploy', 'umask.conf')
    cp = configparser.ConfigParser(strict=False)
    cp.read(p)
    assert cp.sections() == ['Service']
    assert dict(cp.items('Service')) == {'umask': '0077'}
