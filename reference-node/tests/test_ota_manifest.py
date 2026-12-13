"""
test_ota_manifest.py — signed-manifest OTA (2026-12-13, P2)

Covers the node side of fleet OTA:

1. tools/ota-release.py canonicalization:
   - wire form is canonical JSON (sorted keys, compact separators)
   - signed payload = wire form minus the trailing `,"signature":"…"}`
     (matches what the firmware's ed25519_verify() hashes byte-for-byte)
2. Ed25519 cross-checks:
   - RFC 8032 TEST 1 (known vector) — pure-python impl must match the RFC
   - pure-python signer == `cryptography` signer (when available)
   - tampered payload / wrong key / wrong version → verify fails
3. Release flow end-to-end: bins → sha256 → signed manifest in
   <data-dir>/ota/ + bins copied alongside
4. Node endpoints (live HTTP against QuartzAPIHandler):
   - GET /api/v1/ota/manifest serves the file verbatim (json, no-store)
   - GET /api/v1/ota/bins/<file> serves the bin verbatim (octet-stream)
   - 404s: missing manifest / missing bin
   - traversal + junk names rejected on /api/v1/ota/bins/<name>

No consensus or mining behavior touched — this is additive endpoint +
release tooling only.
"""

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import urllib.request
import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import testnet  # noqa: E402  (module-level import is side-effect-free)
from http.server import ThreadingHTTPServer  # noqa: E402


# ---------------------------------------------------------------------------
# Load tools/ota-release.py (hyphenated filename → importlib)
# ---------------------------------------------------------------------------

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_release_tool():
    spec = importlib.util.spec_from_file_location(
        "ota_release_under_test", os.path.join(_REPO, "tools", "ota-release.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ota_release = _load_release_tool()

RFC8032_TEST1_SEED = bytes.fromhex(
    '9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
RFC8032_TEST1_PUB = bytes.fromhex(
    'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a')
RFC8032_TEST1_SIG = bytes.fromhex(
    'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155'
    '5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')


# ---------------------------------------------------------------------------
# 1. Canonicalization
# ---------------------------------------------------------------------------

def test_wire_form_is_canonical():
    manifest = {
        'ota_version': 3,
        'released_at': '2026-12-13T17:00:00Z',
        'bins': {'classic': {'file': 'a.bin', 'sha256': 'ab' * 32, 'size': 1},
                 'c3': {'file': 'b.bin', 'sha256': 'cd' * 32, 'size': 2}},
    }
    wire = ota_release.wire_form(manifest, '11' * 64)
    # sorted keys, compact separators, signature last
    assert wire.startswith(b'{"bins":{"c3":')
    assert b'{"bins":{"c3":{"file":"b.bin","sha256":"' + b'cd' * 32 \
        + b'","size":2},"classic":{"file":"a.bin","sha256":"' + b'ab' * 32 \
        + b'","size":1}},"ota_version":3,"released_at":"2026-12-13T17:00:00Z","signature":"' in wire
    assert wire.endswith(b'"}')
    # round-trips as strict JSON
    parsed = json.loads(wire.decode())
    assert parsed['ota_version'] == 3
    assert parsed['signature'] == '11' * 64


def test_signed_payload_is_wire_prefix():
    """The firmware reconstructs the signed bytes by stripping
    ,"signature":"…" and re-appending the root closing brace the comma
    replaced. The result must be byte-identical to canonical_payload()."""
    manifest = {
        'ota_version': 1,
        'released_at': '2026-12-13T17:00:00Z',
        'bins': {'c3': {'file': 'b.bin', 'sha256': 'cd' * 32, 'size': 2}},
    }
    wire = ota_release.wire_form(manifest, '22' * 64)
    marker = b',"signature":"'
    pos = wire.index(marker)
    # what the firmware hashes: everything before the comma, plus '}'
    reconstructed = wire[:pos] + b'}'
    assert reconstructed == ota_release.canonical_payload(manifest)
    # and the wire form is the canonical serialization of the full dict
    full = dict(manifest, signature='22' * 64)
    assert wire == json.dumps(full, sort_keys=True,
                              separators=(',', ':')).encode()


# ---------------------------------------------------------------------------
# 2. Ed25519
# ---------------------------------------------------------------------------

def test_pure_ed25519_rfc8032_test1():
    """RFC 8032 §7.1 TEST 1 — empty message."""
    pub = ota_release._pub_from_seed_pure(RFC8032_TEST1_SEED)
    assert pub == RFC8032_TEST1_PUB
    sig = ota_release._sign_pure(RFC8032_TEST1_SEED, b'')
    assert sig == RFC8032_TEST1_SIG
    assert ota_release._ed25519_verify_pub(RFC8032_TEST1_PUB, b'',
                                           RFC8032_TEST1_SIG)


def test_pure_ed25519_rejects_tampered():
    bad = bytearray(RFC8032_TEST1_SIG)
    bad[0] ^= 0x01
    assert not ota_release._ed25519_verify_pub(RFC8032_TEST1_PUB, b'',
                                               bytes(bad))
    assert not ota_release._ed25519_verify_pub(RFC8032_TEST1_PUB, b'x',
                                               RFC8032_TEST1_SIG)
    other_key = bytes(32)
    assert not ota_release._ed25519_verify_pub(other_key, b'',
                                               RFC8032_TEST1_SIG)


def test_pure_and_cryptography_signers_agree():
    """Both paths are RFC 8032 — deterministic signatures must be
    byte-identical, and each must verify the other's output."""
    pytest.importorskip("cryptography")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey, Ed25519PublicKey)

    seed = os.urandom(32)
    msg = b'{"bins":{"c3":{"file":"q.bin","sha256":"' + b'ef' * 32 + \
        b'","size":9}},"ota_version":2,"released_at":"2026-12-13T17:00:00Z"}'
    fast = ota_release._sign_cryptography(seed, msg)
    pure = ota_release._sign_pure(seed, msg)
    assert fast == pure

    pub_raw = Ed25519PrivateKey.from_private_bytes(seed).public_key(
    ).public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pub = Ed25519PublicKey.from_public_bytes(pub_raw)
    pub.verify(fast, msg)          # cryptography accepts pure's output
    with pytest.raises(InvalidSignature):
        pub.verify(fast, msg + b'tamper')
    # pure verifier accepts cryptography's signature
    assert ota_release._ed25519_verify_pub(pub_raw, msg, fast)


# ---------------------------------------------------------------------------
# 3. Release flow end-to-end (throwaway key, temp data dir)
# ---------------------------------------------------------------------------

@pytest.fixture
def release_env(tmp_path):
    """Temp release key + temp node data dir."""
    priv = tmp_path / 'ota-release-key.priv'
    pub = tmp_path / 'ota-release-key.pub'
    seed = os.urandom(32)
    priv.write_text(seed.hex())
    pub.write_text(ota_release._pub_from_seed_pure(seed).hex())
    ota_release.KEY_PRIV = str(priv)
    ota_release.KEY_PUB = str(pub)

    data_dir = tmp_path / 'node-data'
    bins = {}
    for name in ('quartz-app-test-classic.bin', 'quartz-app-test-c3.bin'):
        p = tmp_path / name
        p.write_bytes(os.urandom(1500) + name.encode())  # pseudo-firmware
        bins[name] = p
    yield {'data_dir': data_dir, 'bins': bins,
           'pub': bytes.fromhex(pub.read_text())}

    # restore module globals
    ota_release.KEY_PRIV = os.path.join(_REPO, 'tools', 'ota-release-key.priv')
    ota_release.KEY_PUB = os.path.join(_REPO, 'tools', 'ota-release-key.pub')


def test_release_flow_end_to_end(release_env):
    import argparse
    args = argparse.Namespace(
        ota_version=7, classic=str(release_env['bins']['quartz-app-test-classic.bin']),
        c3=str(release_env['bins']['quartz-app-test-c3.bin']),
        data_dir=str(release_env['data_dir']), released_at=None)
    ota_release.cmd_release(args)

    ota_dir = release_env['data_dir'] / 'ota'
    manifest_path = ota_dir / 'manifest.json'
    assert manifest_path.is_file()
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)

    assert manifest['ota_version'] == 7
    assert manifest['bins']['classic']['file'] == 'quartz-app-test-classic.bin'
    assert manifest['bins']['classic']['size'] == \
        release_env['bins']['quartz-app-test-classic.bin'].stat().st_size
    assert manifest['bins']['classic']['sha256'] == hashlib.sha256(
        release_env['bins']['quartz-app-test-classic.bin'].read_bytes()).hexdigest()

    # bins copied verbatim
    assert (ota_dir / 'quartz-app-test-classic.bin').read_bytes() == \
        release_env['bins']['quartz-app-test-classic.bin'].read_bytes()
    assert (ota_dir / 'quartz-app-test-c3.bin').read_bytes() == \
        release_env['bins']['quartz-app-test-c3.bin'].read_bytes()

    # signature covers the canonical payload and verifies
    payload = ota_release.canonical_payload(manifest)
    sig = bytes.fromhex(manifest['signature'])
    assert ota_release._ed25519_verify_pub(release_env['pub'], payload, sig)
    # firmware-side reconstruction from the wire form matches the payload
    raw_wire = raw
    fw_payload = raw_wire[:raw_wire.index(b',"signature":"')] + b'}'
    assert fw_payload == payload

    # tampered manifest fails verification
    bad = json.loads(raw)
    bad['ota_version'] = 8
    assert not ota_release._ed25519_verify_pub(
        release_env['pub'], ota_release.canonical_payload(bad), sig)


def test_release_refuses_unsafe_bin_names(release_env, tmp_path):
    import argparse
    evil = tmp_path / 'evil name@bad.bin'
    evil.write_bytes(b'x')
    args = argparse.Namespace(
        ota_version=1, classic=str(evil), c3=None,
        data_dir=str(release_env['data_dir']), released_at=None)
    with pytest.raises(SystemExit):
        ota_release.cmd_release(args)


# ---------------------------------------------------------------------------
# 4. Node endpoints (live HTTP)
# ---------------------------------------------------------------------------

@pytest.fixture
def ota_server(tmp_path):
    """QuartzAPIHandler on an ephemeral port; DATA_DIR pointed at tmp.
    chain=None is safe: the OTA paths never touch the chain object."""
    data_dir = tmp_path / 'node-data'
    ota_dir = data_dir / 'ota'
    ota_dir.mkdir(parents=True)

    manifest = {
        'ota_version': 1,
        'released_at': '2026-12-13T17:00:00Z',
        'bins': {'classic': {'file': 'quartz-app-t.bin', 'sha256': 'ab' * 32,
                             'size': 64}},
        'signature': '11' * 64,
    }
    (ota_dir / 'manifest.json').write_bytes(
        json.dumps(manifest, sort_keys=True,
                   separators=(',', ':')).encode())
    (ota_dir / 'quartz-app-t.bin').write_bytes(b'Q' * 64)

    old_dir = testnet.DATA_DIR
    testnet.DATA_DIR = str(data_dir)
    old_chain = testnet.QuartzAPIHandler.chain
    testnet.QuartzAPIHandler.chain = None

    server = ThreadingHTTPServer(('127.0.0.1', 0), testnet.QuartzAPIHandler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f'http://127.0.0.1:{server.server_address[1]}'
    yield {'base': base, 'ota_dir': ota_dir}

    server.shutdown()
    server.server_close()
    testnet.DATA_DIR = old_dir
    testnet.QuartzAPIHandler.chain = old_chain


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_node_serves_manifest_verbatim(ota_server):
    code, hdrs, body = _get(ota_server['base'] + '/api/v1/ota/manifest')
    assert code == 200
    assert hdrs.get('Content-Type') == 'application/json'
    assert hdrs.get('Cache-Control') == 'no-store'
    assert body == (ota_server['ota_dir'] / 'manifest.json').read_bytes()


def test_node_serves_bin_verbatim(ota_server):
    code, hdrs, body = _get(ota_server['base'] + '/api/v1/ota/bins/quartz-app-t.bin')
    assert code == 200
    assert hdrs.get('Content-Type') == 'application/octet-stream'
    assert hdrs.get('Cache-Control') == 'no-store'
    assert body == b'Q' * 64


def test_node_ota_404s(ota_server):
    code, _, body = _get(ota_server['base'] + '/api/v1/ota/bins/nope.bin')
    assert code == 404
    assert b'not found' in body.lower()

    (ota_server['ota_dir'] / 'manifest.json').unlink()
    code, _, body = _get(ota_server['base'] + '/api/v1/ota/manifest')
    assert code == 404
    assert b'no ota manifest' in body.lower()


@pytest.mark.parametrize('evil', [
    '..', '../secret', 'a/../../etc/passwd', 'a/b', '%2e%2e',
    'quartz..bin', '.hidden', '', 'x' * 65, 'bin;rm', 'bin\\win',
])
def test_node_ota_bin_traversal_rejected(ota_server, evil):
    from urllib.parse import quote
    code, _, body = _get(
        ota_server['base'] + '/api/v1/ota/bins/' + quote(evil, safe=''))
    assert code in (400, 404), f"{evil!r} → {code}"
    if code == 400:
        assert b'bad ota bin name' in body.lower()


def test_node_ota_paths_dont_relay(ota_server):
    """OTA is served LOCALLY by every node (airgap-safe LAN farms) — it
    must never be added to RELAY_PREFIXES. If someone adds it, this
    catches the regression."""
    assert '/api/v1/ota' not in testnet.QuartzAPIHandler.RELAY_PREFIXES
    assert not any(p.startswith('/api/v1/ota')
                   for p in testnet.QuartzAPIHandler.RELAY_PREFIXES)
