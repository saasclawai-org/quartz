"""VD-3 tests — pinned consensus parameters + deterministic genesis
(2026-12-18, Review 04 P0-6 / Jaroslav).

Gates:
- verify_pinned() passes on both profiles (runtime constants == registry).
- params_hash is stable per profile, differs across profiles, and changes
  when effective divergences change (two nodes share a hash ONLY when
  they enforce identical rules).
- Genesis is deterministic: two fresh constructions with pinned
  timestamp/target produce byte-identical headers (no wall-clock).
- Consensus-affecting env vars surface as divergences; unknown values
  fail loud (SystemExit), never silently redefine rules.
"""

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from quartz.blockchain import Block
from quartz.params import (
    PINNED_PARAMS, check_env_divergences, effective_params,
    params_hash, verify_pinned,
)


def test_verify_pinned_testnet():
    h = verify_pinned('testnet')
    assert len(h) == 64


def test_verify_pinned_mainnet_subprocess():
    # Run in a subprocess so the testnet profile's runtime overrides
    # (_bc.DIFFICULTY_BITS = 12 etc.) can't leak into this process.
    repo = os.path.dirname(os.path.dirname(__file__))
    r = subprocess.run(
        [sys.executable, '-c', 'from quartz.params import verify_pinned; '
         'print(verify_pinned("mainnet"))'],
        capture_output=True, text=True, cwd=repo, env={**os.environ})
    assert r.returncode == 0, r.stderr
    assert len(r.stdout.strip()) == 64


def test_params_hash_stable_and_profile_distinct():
    assert params_hash('testnet') == params_hash('testnet')
    assert params_hash('mainnet') != params_hash('testnet')


def test_divergences_change_the_hash():
    base = params_hash('testnet')
    diverged = params_hash('testnet', divergences=[
        {'var': 'QUARTZ_FOUNDER_ADDRESSES', 'value': '1 address(es)',
         'impact': 'covenant active'}])
    assert base != diverged


def test_unknown_profile_rejected():
    with pytest.raises((KeyError, SystemExit)):
        effective_params('bogus')


def test_env_divergences_detected(monkeypatch):
    monkeypatch.setenv('QUARTZ_DIFF_CONTROLLER', 'count')
    divs = check_env_divergences('testnet')
    assert any(d['var'] == 'QUARTZ_DIFF_CONTROLLER' for d in divs)

    monkeypatch.setenv('QUARTZ_FOUNDER_ADDRESSES', 'addr1, addr2')
    divs = check_env_divergences('testnet')
    assert any(d['var'] == 'QUARTZ_FOUNDER_ADDRESSES' for d in divs)


def test_unknown_controller_fails_loud(monkeypatch):
    monkeypatch.setenv('QUARTZ_DIFF_CONTROLLER', 'nonsense')
    with pytest.raises(SystemExit):
        check_env_divergences('testnet')


def test_genesis_deterministic():
    g = effective_params('testnet')['genesis']
    a = Block.create_genesis(timestamp=g['timestamp'],
                             difficulty_target=g['difficulty_target'])
    b = Block.create_genesis(timestamp=g['timestamp'],
                             difficulty_target=g['difficulty_target'])
    assert a.header.hash == b.header.hash
    assert a.header.timestamp == g['timestamp']
    assert a.header.difficulty_target == g['difficulty_target']
    assert a.transactions == []  # pinned: no premine, no dev coinbase


def test_testnet_seed_module_boots_pinned():
    # Importing the seed module runs the VD-3 boot check — a violation
    # would SystemExit at import time.
    import testnet
    assert len(testnet.PARAMS_HASH) == 64
    assert testnet.TESTNET_DIFFICULTY == \
        testnet.effective_params('testnet')['genesis']['difficulty_target']
    assert testnet.TESTNET_BLOCK_TIME == \
        testnet.effective_params('testnet')['block_time']
    assert testnet.GENESIS_TIMESTAMP == \
        testnet.effective_params('testnet')['genesis']['timestamp']
