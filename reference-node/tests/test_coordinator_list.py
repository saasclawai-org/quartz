"""
Coordinator list (2026-12-29, Norman's decision): a wallet on the coordinator
list may hand in OTHER boards' finds (it is the submitter), but a
coordinator-only wallet may not mine. In-process QuartzAPIHandler on an
ephemeral loopback port; every file location the handlers touch is pointed at
tmp_path, so nothing here touches the running node or its lists.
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
    """Just enough chain for the submit handler up to the template match."""

    def __init__(self):
        self._save_lock = threading.Lock()
        self._tpl_build_lock = threading.Lock()
        self._p1_templates = {}
        self.balances = {}
        self._pending_msgs = []
        self.node_registry = {}
        self._node_reg_rate = {}

    def save_pending_msgs(self):
        pass


def _address(seed_byte=b'\x07'):
    """A syntactically valid Quartz address (throwaway, holds nothing)."""
    from quartz.crypto import public_key_to_address
    return public_key_to_address(bytes(seed_byte) * 32)


def _write_list(path, addresses):
    with open(path, 'w') as f:
        json.dump({'addresses': sorted(addresses)}, f)


@pytest.fixture
def node_server(tmp_path, monkeypatch):
    lists = tmp_path / 'lists'
    lists.mkdir()
    miners = lists / 'allowed_miners.json'
    coords = lists / 'coordinators.json'
    keys = lists / 'miner_keys.json'
    for p in (miners, coords, keys):
        _write_list(p, [])
    monkeypatch.setattr(testnet, 'ALLOWED_MINERS_PATH', str(miners))
    monkeypatch.setattr(testnet, 'COORDINATORS_PATH', str(coords))
    monkeypatch.setattr(testnet, 'MINER_KEYS_PATH', str(keys))
    monkeypatch.setattr(testnet, '_allowed_cache', {'mtime': None, 'set': frozenset()})
    monkeypatch.setattr(testnet, '_coordinators_cache', {'mtime': None, 'set': frozenset()})
    monkeypatch.setattr(testnet, '_miner_keys_cache', {'mtime': None, 'map': {}})
    monkeypatch.setattr(testnet, '_rate_limits', {})

    old_chain = testnet.QuartzAPIHandler.chain
    old_relay = testnet.QuartzAPIHandler.relay_url
    chain = _ChainStub()
    testnet.QuartzAPIHandler.chain = chain
    testnet.QuartzAPIHandler.relay_url = None  # exercise the local handler

    server = ThreadingHTTPServer(('127.0.0.1', 0), testnet.QuartzAPIHandler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f'http://127.0.0.1:{server.server_address[1]}'

    yield {'base': base, 'chain': chain, 'miners': miners,
           'coords': coords, 'dir': tmp_path}

    server.shutdown()
    server.server_close()
    t.join(timeout=5)
    testnet.QuartzAPIHandler.chain = old_chain
    testnet.QuartzAPIHandler.relay_url = old_relay


def _call(method, url, payload=None):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(url, data=data if method == 'POST' else None,
                                 method=method,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
    return status, json.loads(body)


def _submit(base, address, header=b'\x11' * 80, nonce=5):
    return _call('POST', base + '/api/v1/mining/submit', {
        'job_id': 'tpl_test', 'nonce': nonce, 'header': header.hex(),
        'address': address, 'hashrate': 10, 'gates': ''})


# ---------------------------------------------------------------------------
# 1. The door: unknown wallets are refused exactly as before
# ---------------------------------------------------------------------------

def test_unknown_wallet_is_refused_as_before(node_server):
    status, body = _submit(node_server['base'], _address(b'\x01'))
    assert status == 403
    assert 'not registered' in body['error']


def test_coordinator_passes_the_door(node_server):
    coord = _address(b'\x02')
    _write_list(node_server['coords'], [coord])
    status, body = _submit(node_server['base'], coord)
    assert status != 403                      # past the door
    assert status == 400 and 'unknown template' in body['error']


# ---------------------------------------------------------------------------
# 2. Coordinators do not mine: a find on the coordinator's OWN template
#    is refused, with a reason that names the rule
# ---------------------------------------------------------------------------

def test_coordinator_own_find_is_refused(node_server):
    coord = _address(b'\x03')
    _write_list(node_server['coords'], [coord])
    header = bytes(range(80))
    node_server['chain']._p1_templates = {
        'tpl_test': {'hdr_bytes': header, 'address': coord, 'target_bits': 12}}
    status, body = _submit(node_server['base'], coord, header=header, nonce=7)
    assert status == 400
    assert body['error'] == 'rejected: coordinator wallets do not mine'


def test_the_rule_is_only_for_coordinator_only_wallets():
    a, b = 'A', 'B'
    f = testnet._coordinator_self_mine
    assert f(a, a, set(), {a}) is True          # coordinator, own template
    assert f(a, b, set(), {a}) is False         # coordinator relaying someone else
    assert f(a, '', set(), {a}) is False        # address-less template
    assert f(a, a, {a}, {a}) is False           # also a miner → may mine
    assert f(a, a, {a}, set()) is False         # plain miner
    assert f('', '', set(), {''}) is False      # no address at all


# ---------------------------------------------------------------------------
# 3. A coordinator wallet cannot register as a miner
# ---------------------------------------------------------------------------

def test_register_refuses_a_coordinator_wallet(node_server):
    coord = _address(b'\x04')
    _write_list(node_server['coords'], [coord])
    status, body = _call('POST', node_server['base'] + '/api/v1/mining/register',
                         {'address': coord, 'key': '00' * 32})
    assert status == 409
    assert 'coordinator' in body['error']
    assert coord not in json.load(open(node_server['miners']))['addresses']


# ---------------------------------------------------------------------------
# 4. Read-only view of the list
# ---------------------------------------------------------------------------

def test_coordinators_endpoint_lists_the_file(node_server):
    coord = _address(b'\x05')
    _write_list(node_server['coords'], [coord])
    status, body = _call('GET', node_server['base'] + '/api/v1/coordinators')
    assert status == 200
    assert body == {'coordinators': [coord], 'count': 1}


def test_missing_file_means_no_coordinators(node_server):
    os.unlink(node_server['coords'])
    monkey = testnet._coordinators_cache
    monkey['mtime'] = None
    status, body = _call('GET', node_server['base'] + '/api/v1/coordinators')
    assert status == 200 and body['count'] == 0
