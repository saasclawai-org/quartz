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
