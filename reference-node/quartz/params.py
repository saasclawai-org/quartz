"""Pinned consensus parameters — VD-3 (genesis + consensus-parameter pinning).

Review 04 P0-6 / Jaroslav: no consensus-touching value may vary by
environment. Every parameter that determines which chain is valid lives
in exactly ONE canonical registry below, versioned by a content hash.
An independent verifier can recompute the hash and compare against the
release notes — no source archaeology required.

Rules enforced here:
1. blockchain.py / consensus.py module constants are the RUNTIME copies;
   `verify_pinned()` asserts they equal the pinned values at boot. If
   someone edits a constant without updating the registry, the node
   refuses consensus duty (fail loud, not fail silent).
2. Environment may SELECT a network profile (QUARTZ_NETWORK=testnet|mainnet)
   but may NEVER OVERRIDE a pinned value. Testnet's difficulty profile
   (fast blocks) is a registered profile, not a code-local override.
3. The genesis block spec (timestamp, difficulty, coinbase rule) is part
   of the registry — two fresh boots on the same profile must produce
   byte-identical genesis headers.
"""

import hashlib
import json

# === Pinned parameter registry ============================================
# One profile = the complete rulebook for a network. Values here are the
# ONLY authoritative source; runtime modules must match (verify_pinned).

PINNED_PARAMS = {
    'mainnet': {
        'version': 1,
        # --- block structure ---
        'header_size': 80,
        'tx_input_size': 129,
        'tx_output_size': 40,
        'max_block_size': 100_000,
        'max_block_txs': None,  # (size-bounded; None = not separately pinned)
        # --- emission (CONSENSUS.md §4.3, SUPPLY RETUNE 2026-08-16) ---
        'block_time': 120,
        'halving_interval': 500_000,
        'initial_reward': 4_200_000_000,   # 42 QZ in quartz-sats
        'total_supply': 42_000_000 * 10**8,
        'miner_share': 1.0,
        'relayer_share': 0.0,              # activates at the future mesh fork
        'quantum_share': 0.0,
        'dev_fund_reward': 0,              # dev fund: PERMANENT policy NO
        'early_bonus_miners': 1000,
        'early_bonus_days': 30,
        # --- difficulty ---
        'difficulty_bits': 20,
        'retarget_period': 1,
        'max_difficulty_change': 0.25,
        'difficulty_controller': 'workrate',
        'workrate_min_interval_s': 600,
        'workrate_transition_scan': 4320,
        # --- consensus rules ---
        'coinbase_maturity': 100,
        'mempool_max': 1000,
        'min_relay_fee': 1,
        'tx_data_limit': 256,
        'max_reorg_depth': 2016,
        'orphan_max_depth': 72,
        'timestamp_skew_s': 120,
        'mempool_expiry_hours': 72,
        'mempool_max_tx_size': 4096,
        # --- crypto / PoW ---
        'scratchpad_size': 256 * 1024,
        'mixing_rounds': 64,
        'hmac_interval': 8,
        'key_rotation_warn_at': 240,
        'key_rotation_limit': 256,
        'quartz_derivation_path': "m/44'/789'/0'/0'/n",
        # --- founder covenant ---
        'founder_timelock_blocks': 2_102_400,
        # --- genesis spec (deterministic — no wall-clock, no env) ---
        'genesis': {
            'version': 1,
            'timestamp': 0,          # epoch-zero genesis; pinned, not time()
            'difficulty_target': 20,
            # 2026-12-18 (Norman): 50 QZ genesis premine allocated to the
            # faucet wallet — live on testnet, pinned here for mainnet.
            'coinbase': 'faucet',
        },
    },
    'testnet': {
        'version': 1,
        # testnet = mainnet rules with a fast-mining difficulty profile.
        # Everything consensus-critical is INHERITED from mainnet unless
        # explicitly pinned differently here — a divergence list, not a
        # fresh rulebook.
        '_inherits': 'mainnet',
        'difficulty_bits': 12,       # fast testnet PoW (was code override)
        'difficulty_target_boot': 16,  # TESTNET_DIFFICULTY default boot bits
        'block_time': 30,            # 30s testnet blocks (was code override)
        'genesis': {
            'version': 1,
            'timestamp': 0,
            'difficulty_target': 16,
            # 2026-12-18 (Norman): 50 QZ premine to the faucet wallet (the
            # live genesis already pays it — the pin now matches policy).
            'coinbase': 'faucet',
        },
    },
}


def _resolve(profile):
    """Resolve _inherits: testnet overlay on top of mainnet."""
    base = dict(PINNED_PARAMS[profile])
    inh = base.pop('_inherits', None)
    if inh:
        merged = dict(PINNED_PARAMS[inh])
        merged.pop('genesis', None)  # genesis is per-profile, never inherited
        merged.update(base)
        return merged
    return base


def effective_params(network='testnet'):
    """The complete resolved rulebook for a profile."""
    return _resolve(network)


def params_hash(network='testnet', divergences=None):
    """SHA-256 over the canonical JSON of the resolved rulebook.

    `divergences` records any env-selected consensus deviations (e.g. an
    active founder covenant on the testnet seed) — they are part of the
    EFFECTIVE rulebook and therefore of the hash, so two nodes only share
    a hash when they truly enforce identical rules.
    """
    p = effective_params(network)
    doc = {'network': network, 'params': p, 'divergences': sorted(divergences or [])}
    blob = json.dumps(doc, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(blob).hexdigest()


def active_network():
    import os
    net = os.environ.get('QUARTZ_NETWORK', 'testnet').strip().lower()
    if net not in PINNED_PARAMS:
        raise SystemExit(
            f"QUARTZ_NETWORK={net!r} is not a pinned profile "
            f"({sorted(PINNED_PARAMS)}) — refusing to boot with ad-hoc rules")
    return net


def apply_profile(network='testnet'):
    """Apply profile-carried runtime overrides FROM the registry.

    Some constants are profile-carried (testnet's fast PoW) — the
    registry is authoritative and the runtime constant is derived from
    it, never the reverse. Non-carried constants (emission, supply,
    rules) are NOT touched here; verify_pinned() fails loud on any
    drift in those.
    """
    import quartz.blockchain as bc
    p = effective_params(network)
    bc.DIFFICULTY_BITS = p['difficulty_bits']
    return p


def verify_pinned(network='testnet'):
    """Assert runtime module constants match the pinned registry.

    Raises RuntimeError naming the first mismatch — the node must never
    run consensus against unpinned rules.
    """
    import quartz.blockchain as bc
    import quartz.consensus as cons
    import quartz.crystal_hash as ch
    import quartz.crypto as cr

    # Profile-carried constants are applied from the registry first —
    # the registry is the source of truth (see apply_profile).
    apply_profile(network)

    p = effective_params(network)
    checks = [
        (bc, 'HEADER_SIZE', 'header_size', False),
        (bc, 'TX_INPUT_SIZE', 'tx_input_size', False),
        (bc, 'TX_OUTPUT_SIZE', 'tx_output_size', False),
        # bc.BLOCK_TIME is the MAINNET carrier; non-mainnet profiles carry
        # block time as their own constant (testnet: TESTNET_BLOCK_TIME in
        # testnet.py, checked there against the registry).
        (bc, 'BLOCK_TIME', 'block_time', True),
        (bc, 'HALVING_INTERVAL', 'halving_interval', False),
        (bc, 'INITIAL_REWARD', 'initial_reward', False),
        (bc, 'TOTAL_SUPPLY', 'total_supply', False),
        (bc, 'MINER_SHARE', 'miner_share', False),
        (bc, 'RELAYER_SHARE', 'relayer_share', False),
        (bc, 'QUANTUM_SHARE', 'quantum_share', False),
        (bc, 'DEV_FUND_REWARD', 'dev_fund_reward', False),
        (bc, 'EARLY_BONUS_MINERS', 'early_bonus_miners', False),
        (bc, 'EARLY_BONUS_DAYS', 'early_bonus_days', False),
        (bc, 'DIFFICULTY_BITS', 'difficulty_bits', False),
        (bc, 'RETARGET_PERIOD', 'retarget_period', False),
        (bc, 'MAX_DIFFICULTY_CHANGE', 'max_difficulty_change', False),
        (cons, 'MAX_BLOCK_SIZE', 'max_block_size', False),
        (cons, 'COINBASE_MATURITY', 'coinbase_maturity', False),
        (cons, 'MEMPOOL_MAX', 'mempool_max', False),
        (cons, 'MIN_RELAY_FEE', 'min_relay_fee', False),
        (cons, 'TX_DATA_LIMIT', 'tx_data_limit', False),
        (cons, 'MAX_REORG_DEPTH', 'max_reorg_depth', False),
        (cons, 'ORPHAN_MAX_DEPTH', 'orphan_max_depth', False),
        (cons, 'TIMESTAMP_SKEW_S', 'timestamp_skew_s', False),
        (cons, 'MEMPOOL_EXPIRY_HOURS', 'mempool_expiry_hours', False),
        (cons, 'MEMPOOL_MAX_TX_SIZE', 'mempool_max_tx_size', False),
        (cons, 'FOUNDER_TIMELOCK_BLOCKS', 'founder_timelock_blocks', False),
        (ch, 'SCRATCHPAD_SIZE', 'scratchpad_size', False),
        (ch, 'MIXING_ROUNDS', 'mixing_rounds', False),
        (ch, 'HMAC_INTERVAL', 'hmac_interval', False),
        (cr, 'QUARTZ_DERIVATION_PATH', 'quartz_derivation_path', False),
    ]
    for mod, attr, key, mainnet_only in checks:
        if mainnet_only and network != 'mainnet':
            continue
        want = p.get(key)
        if want is None:
            continue
        have = getattr(mod, attr, _MISSING)
        if have is _MISSING:
            raise RuntimeError(
                f"VD-3 pinning: {mod.__name__}.{attr} missing but pinned as "
                f"{key}={want!r}")
        if have != want:
            raise RuntimeError(
                f"VD-3 pinning VIOLATION: {mod.__name__}.{attr}={have!r} but "
                f"the pinned registry says {key}={want!r} for network "
                f"{network!r}. Update the registry in quartz/params.py — "
                f"never change consensus rules by editing constants.")
    return params_hash(network)


_MISSING = object()


def check_env_divergences(network='testnet'):
    """Env vars that AFFECT CONSENSUS on this boot — reported, never silent.

    Returns a list of {'var', 'value', 'impact'} dicts. Selection/config
    knobs (ports, peers, storage) are NOT consensus divergence and stay
    out of this list on purpose.
    """
    import os
    divs = []
    ctrl = os.environ.get('QUARTZ_DIFF_CONTROLLER', '').strip().lower()
    if ctrl and ctrl not in ('workrate',):
        if ctrl in ('count', 'count-rule', 'legacy'):
            divs.append({'var': 'QUARTZ_DIFF_CONTROLLER', 'value': ctrl,
                         'impact': 'difficulty controller demoted to legacy '
                                   'wall-clock estimator (rollback lane)'})
        else:
            raise SystemExit(
                f"QUARTZ_DIFF_CONTROLLER={ctrl!r} is not a known controller "
                f"— refusing to boot with undefined consensus rules")
    founders = [a.strip() for a in
                os.environ.get('QUARTZ_FOUNDER_ADDRESSES', '').split(',')
                if a.strip()]
    if founders:
        divs.append({'var': 'QUARTZ_FOUNDER_ADDRESSES', 'value': f'{len(founders)} address(es)',
                     'impact': 'founder timelock covenant ACTIVE — coinbase '
                               'outputs to those addresses are locked'})
    if os.environ.get('QUARTZ_DEV_WALLET') == '1':
        divs.append({'var': 'QUARTZ_DEV_WALLET', 'value': '1',
                     'impact': 'dev wallet opt-in on this node — a FRESH chain '
                               'would mine a dev coinbase into genesis '
                               '(genesis divergence; emission stays pinned at 0)'})
    return divs
