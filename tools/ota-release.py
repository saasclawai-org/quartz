#!/usr/bin/env python3
"""
ota-release.py — Quartz fleet OTA release tool (signed manifests).

Produces the signed OTA manifest served by every node at
GET /api/v1/ota/manifest, plus the firmware bins served at
GET /api/v1/ota/bins/<file>. Boards verify the Ed25519 signature with a
public key baked into the firmware build, then the sha256 of the bin.

MANIFEST FORMAT (wire form = canonical JSON, sorted keys, compact
separators, UTF-8):

    {"bins":{"classic":{"file":"...","sha256":"...","size":N},
             "c3":{"file":"...","sha256":"...","size":N}},
     "ota_version":1,
     "released_at":"2026-12-13T17:30:00Z",
     "signature":"<128 hex chars>"}

The Ed25519 signature covers the canonical JSON of the manifest WITHOUT
the "signature" field (sorted keys, separators (',',':')) — a
163-byte-payload-shaped object ending in its own root '}'. Because
"signature" sorts last, the wire form is the canonical serialization of
the FULL manifest; a verifier reconstructs the signed bytes by stripping
the trailing `,"signature":"<128 hex>"` and re-appending the root
closing brace that the comma replaced:

    wire    = {"bins":…,"ota_version":N,"released_at":"…","signature":"…"}
    payload = wire[:pos_of_signature_comma] + '}'

The firmware does exactly this (no JSON re-serialization — two string
ops), then ed25519_verify(sig, payload, QZ_OTA_PUBKEY).

"ota_version" is a monotonically increasing integer. Boards keep an NVS
floor (qz_ota/floor) that is raised to the installed version ONLY after
the new firmware self-confirms (5 consecutive successful work polls);
downgrades (ota_version <= floor) are refused.

RELEASE FLOW (documented in docs/ota-design-20261213.md):

    1. Build firmware with ESP-IDF (classic + C3) — see firmware dirs.
    2. One-time per release machine:
           python3 tools/ota-release.py genkey
       (writes tools/ota-release-key.priv — GITIGNORED, back it up
        somewhere safe; the .pub and the generated firmware headers are
        committed so every build embeds the same key.)
    3. Every release:
           python3 tools/ota-release.py release \
               --ota-version 2 \
               --classic firmware/build/quartz-miner.bin \
               --c3 firmware-c3/build/quartz-miner.bin \
               --data-dir reference-node/testnet-data
       → copies bins + writes signed manifest.json to <data-dir>/ota/
    4. Distribute to every node that serves boards:
           rsync -a <data-dir>/ota/ nodeN:<same>/ota/
    5. Verify what a node actually serves:
           python3 tools/ota-release.py verify --manifest <data-dir>/ota/manifest.json

Bump ota_version by exactly 1 per fleet release. If a release turns out
bad, roll FORWARD with a higher version — never re-release a lower one
(boards that confirmed the bad build have raised their floor).
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_PRIV = os.path.join(REPO_ROOT, 'tools', 'ota-release-key.priv')
KEY_PUB = os.path.join(REPO_ROOT, 'tools', 'ota-release-key.pub')
FIRMWARE_HEADERS = (
    os.path.join(REPO_ROOT, 'firmware', 'main', 'ota_pubkey.h'),
    os.path.join(REPO_ROOT, 'firmware-c3', 'main', 'ota_pubkey.h'),
)
DEFAULT_DATA_DIR = os.path.join(REPO_ROOT, 'reference-node', 'testnet-data')


# ============================================================================
# Ed25519 signing. Primary: the `cryptography` package (fast, maintained).
# Fallback: compact pure-python RFC 8032 implementation (stdlib-only,
# slow-but-fine for ~1KB manifests — matches the node's stdlib-only ethos).
# Both paths produce identical deterministic RFC 8032 signatures and are
# cross-checked in reference-node/tests/test_ota_manifest.py.
# ============================================================================

def _ed25519_priv_bytes():
    """Load the release seed as 32 raw bytes."""
    if not os.path.isfile(KEY_PRIV):
        sys.exit(
            "No release key at tools/ota-release-key.priv — run:\n"
            "    python3 tools/ota-release.py genkey\n"
            "(then commit the .pub + regenerated firmware headers)")
    with open(KEY_PRIV) as f:
        seed_hex = f.read().strip()
    if len(seed_hex) != 64:
        sys.exit("corrupt key file: expected 64 hex chars (32-byte seed)")
    return bytes.fromhex(seed_hex)


def _ed25519_pub_bytes():
    with open(KEY_PUB) as f:
        return bytes.fromhex(f.read().strip())


def _sign_cryptography(seed, msg):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)
    return Ed25519PrivateKey.from_private_bytes(seed).sign(msg)


# --- shared pure-python ed25519 primitives (RFC 8032) ----------------------

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493


def _ed_inv(x):
    return pow(x, _P - 2, _P)


_ED_D = -121665 * _ed_inv(121666) % _P
_ED_I = pow(2, (_P - 1) // 4, _P)


def _ed_xrecover(y):
    xx = (y * y - 1) * _ed_inv(_ED_D * y * y + 1)
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _ED_I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_ED_By = (4 * _ed_inv(5)) % _P
_ED_Bx = _ed_xrecover(_ED_By)
_ED_B = (_ED_Bx, _ED_By, 1, _ED_Bx * _ED_By % _P)   # extended coords
_ED_IDENT = (0, 1, 1, 0)


def _ed_add(P, Q):
    x1, y1, z1, t1 = P
    x2, y2, z2, t2 = Q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _ED_D * t2 % _P
    dd = z1 * 2 * z2 % _P
    e, f, g, h = b - a, dd - c, dd + c, b + a
    # add-2008-hwcd-3: X3=E*F, Y3=G*H, Z3=F*G, T3=E*H
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _ed_mult(P, e):
    Q = _ED_IDENT
    while e > 0:
        if e & 1:
            Q = _ed_add(Q, P)
        P = _ed_add(P, P)
        e >>= 1
    return Q


def _ed_compress(P):
    x, y, z, _ = P
    zi = _ed_inv(z)
    x, y = x * zi % _P, y * zi % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, 'little')


def _ed_decompress(s):
    y = int.from_bytes(s, 'little')
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= _P:
        return None
    xx = (y * y - 1) * _ed_inv(_ED_D * y * y + 1) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _ED_I) % _P
    if (x * x - xx) % _P != 0:
        return None
    if x == 0 and sign:
        return None
    if x & 1 != sign:
        x = _P - x
    return (x, y, 1, x * y % _P)


def _ed_secret_expand(seed):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], 'little')
    a &= (1 << 254) - 8
    a |= (1 << 254)
    return a, h[32:]


def _ed_equal(P, Q):
    x1, y1, z1, _ = P
    x2, y2, z2, _ = Q
    return (x1 * z2 - x2 * z1) % _P == 0 and \
           (y1 * z2 - y2 * z1) % _P == 0


def _sign_pure(seed, msg):
    """RFC 8032 Ed25519 — deterministic 64-byte signature (pure python).
    Cross-verified against `cryptography` and RFC 8032 §7.1 TEST 1 in
    reference-node/tests/test_ota_manifest.py."""
    a, prefix = _ed_secret_expand(seed)
    A = _ed_compress(_ed_mult(_ED_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + msg).digest(), 'little') % _L
    R = _ed_compress(_ed_mult(_ED_B, r))
    h = int.from_bytes(
        hashlib.sha512(R + A + msg).digest(), 'little') % _L
    s = (r + h * a) % _L
    return R + int.to_bytes(s, 32, 'little')


def _pub_from_seed_pure(seed):
    a, _ = _ed_secret_expand(seed)
    return _ed_compress(_ed_mult(_ED_B, a))



def _has_cryptography():
    try:
        import cryptography  # noqa: F401
        return True
    except ImportError:
        return False


def ed25519_sign(seed, msg):
    """Deterministic 64-byte RFC 8032 signature over msg."""
    if _has_cryptography():
        return _sign_cryptography(seed, msg)
    return _sign_pure(seed, msg)


# ============================================================================
# Canonical manifest helpers (the wire format the firmware verifies)
# ============================================================================

def canonical_payload(manifest: dict) -> bytes:
    """Signed bytes: canonical JSON of the manifest WITHOUT the signature
    field (sorted keys, compact separators) — the exact definition the
    firmware's ed25519_verify() call relies on."""
    core = {k: v for k, v in manifest.items() if k != 'signature'}
    return json.dumps(core, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def wire_form(manifest: dict, sig_hex: str) -> bytes:
    """Full manifest bytes (canonical JSON including the signature).
    'signature' sorts last, so this equals json.dumps(full_manifest,
    sort_keys=True, separators=(',',':')). The FIRMWARE reconstructs the
    signed payload by stripping `,"signature":"…"` and re-appending the
    root '}' — see the module docstring."""
    payload = canonical_payload(manifest).decode('utf-8')
    assert payload.endswith('}')
    return (payload[:-1] + ',"signature":"' + sig_hex + '"}').encode('utf-8')


def _bin_entry(path: str) -> dict:
    with open(path, 'rb') as f:
        data = f.read()
    name = os.path.basename(path)
    allowed = set('abcdefghijklmnopqrstuvwxyz'
                  'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')
    if not name or len(name) > 64 or not all(c in allowed for c in name):
        sys.exit(f"bin filename not OTA-safe (allowlist [A-Za-z0-9._-], "
                 f"max 64 chars): {name!r}")
    return {'file': name, 'sha256': hashlib.sha256(data).hexdigest(),
            'size': len(data)}


# ============================================================================
# Subcommands
# ============================================================================

def cmd_genkey(_args):
    # Prompt for ALL files first, only then delete — an abort mid-flow must
    # never leave a half-deleted keypair behind.
    existing = [p for p in (KEY_PRIV, KEY_PUB) if os.path.exists(p)]
    if existing:
        for p in existing:
            try:
                ans = input(f"{p} exists — overwrite? [y/N] ").strip().lower()
            except EOFError:
                ans = ''
            if ans != 'y':
                sys.exit("aborted (existing key kept)")
        for p in existing:
            os.remove(p)

    seed = os.urandom(32)
    if _has_cryptography():
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey)
        from cryptography.hazmat.primitives import serialization
        sk = Ed25519PrivateKey.from_private_bytes(seed)
        pub = sk.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw)
    else:
        pub = None  # derive with the pure impl below
    if pub is None:
        pub = _pub_from_seed_pure(seed)

    with open(KEY_PRIV, 'w') as f:
        f.write(seed.hex())
    os.chmod(KEY_PRIV, 0o600)
    with open(KEY_PUB, 'w') as f:
        f.write(pub.hex())

    lines = ['    ' + ', '.join('0x%02x' % pub[i + j] for j in range(8))
             for i in range(0, 32, 8)]
    hdr = (
        "/* AUTO-GENERATED by tools/ota-release.py genkey — DO NOT EDIT.\n"
        " * Ed25519 public key of the OTA release signer.\n"
        " * Source of truth: tools/ota-release-key.pub (committed).\n"
        " * Regenerate:  python3 tools/ota-release.py genkey\n"
        " * Verify a manifest on-device with ed25519_verify(sig, payload,\n"
        " * len, QZ_OTA_PUBKEY) from main/ed25519-lib. */\n"
        "#ifndef QZ_OTA_PUBKEY_H\n"
        "#define QZ_OTA_PUBKEY_H\n\n"
        "#include <stdint.h>\n\n"
        "static const uint8_t QZ_OTA_PUBKEY[32] = {\n"
        + ',\n'.join(lines)
        + "\n};\n\n#endif /* QZ_OTA_PUBKEY_H */\n")
    for hdr_path in FIRMWARE_HEADERS:
        with open(hdr_path, 'w') as f:
            f.write(hdr)

    print("✅ release keypair written:")
    print(f"   priv  {KEY_PRIV}  (GITIGNORED — back it up safely)")
    print(f"   pub   {KEY_PUB}")
    for hdr_path in FIRMWARE_HEADERS:
        print(f"   hdr   {hdr_path}")
    if not _has_cryptography():
        print("   (signed with the embedded pure-python ed25519 — "
              "pip install cryptography for the fast path)")


def cmd_release(args):
    if not args.classic and not args.c3:
        sys.exit("nothing to release: pass --classic and/or --c3")
    if args.ota_version < 1:
        sys.exit("--ota-version must be >= 1")

    seed = _ed25519_priv_bytes()
    _ed25519_pub_bytes()  # sanity: .pub must exist alongside .priv

    ota_dir = os.path.join(args.data_dir, 'ota')
    os.makedirs(ota_dir, exist_ok=True)

    bins = {}
    if args.classic:
        entry = _bin_entry(args.classic)
        bins['classic'] = entry
    if args.c3:
        entry = _bin_entry(args.c3)
        bins['c3'] = entry

    # The two chips' bins MUST have distinct filenames — they are served
    # from ONE flat directory and boards fetch by name.
    names = [e['file'] for e in bins.values()]
    if len(set(names)) != len(names):
        sys.exit("bin filenames collide between chips — name them distinctly "
                 "(e.g. quartz-v08919-classic.bin / quartz-v08918-c3.bin)")

    for chip, e in bins.items():
        shutil.copyfile(args.classic if chip == 'classic' else args.c3,
                        os.path.join(ota_dir, e['file']))

    # v0.2.40-era IPFS flow (Norman directive 2026-12-19: IPFS is a node
    # requirement — every release is published + pinned to the
    # content-addressed swarm; the CIDs ride in the signed manifest):
    if not args.no_ipfs:
        import subprocess
        for chip, e in sorted(bins.items()):
            src = args.classic if chip == 'classic' else args.c3
            r = subprocess.run(
                ['ipfs', 'add', '--cid-version', '1', '--raw-leaves',
                 '--quieter', src],
                capture_output=True, text=True)
            if r.returncode != 0:
                sys.exit(f"ipfs add failed for {chip}: {r.stderr.strip()[-300:]}")
            cid = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ''
            if not cid:
                sys.exit(f"ipfs add returned no CID for {chip}")
            e['cid'] = cid

    released_at = args.released_at or datetime.now(
        timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    manifest = {
        'ota_version': args.ota_version,
        'released_at': released_at,
        'bins': bins,
    }
    payload = canonical_payload(manifest)
    sig = ed25519_sign(seed, payload)
    sig_hex = sig.hex()

    manifest_path = os.path.join(ota_dir, 'manifest.json')
    with open(manifest_path, 'wb') as f:
        f.write(wire_form(manifest, sig_hex))

    print(f"✅ OTA release v{args.ota_version} written to {ota_dir}/")
    for chip, e in sorted(bins.items()):
        print(f"   {chip:8s} {e['file']}  {e['size']:,} bytes  "
              f"sha256 {e['sha256'][:16]}…")
    print(f"   manifest {manifest_path}  ({len(payload)}-byte signed payload)")
    print("   → distribute to every node: rsync -a "
          f"{ota_dir}/ nodeN:<DATA_DIR>/ota/")


def cmd_verify(args):
    with open(args.manifest, 'rb') as f:
        raw = f.read()
    manifest = json.loads(raw.decode('utf-8'))
    sig_hex = manifest.get('signature')
    if not sig_hex or len(sig_hex) != 128:
        sys.exit("manifest has no 128-hex 'signature' field")
    payload = canonical_payload(manifest)
    pub = _ed25519_pub_bytes()
    ok = _ed25519_verify_pub(pub, payload, bytes.fromhex(sig_hex))
    if not ok and _has_cryptography():
        # cross-check with cryptography if the pure verifier said no
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey)
        try:
            Ed25519PublicKey.from_public_bytes(pub).verify(
                bytes.fromhex(sig_hex), payload)
            ok = True
        except InvalidSignature:
            ok = False
    if not ok:
        sys.exit("❌ signature INVALID")
    print(f"✅ signature VALID (payload {len(payload)} bytes, "
          f"ota_version {manifest.get('ota_version')})")
    ota_dir = os.path.dirname(os.path.abspath(args.manifest))
    for chip, e in sorted(manifest.get('bins', {}).items()):
        p = os.path.join(ota_dir, e['file'])
        if os.path.isfile(p):
            with open(p, 'rb') as f:
                actual = hashlib.sha256(f.read()).hexdigest()
            match = actual == e['sha256']
            print(f"   {chip:8s} {e['file']}  {e['size']:,} bytes  "
                  f"{'sha256 OK' if match else '❌ SHA256 MISMATCH'}")
        else:
            print(f"   {chip:8s} {e['file']}  (bin not present here)")
    if not args.skip_check_secrets:
        _check_no_secrets(manifest, args.manifest)


def _check_no_secrets(manifest, path):
    """Paranoia: released artifacts must never carry key material."""
    with open(path, 'rb') as f:
        raw = f.read()
    if os.path.isfile(KEY_PRIV):
        with open(KEY_PRIV, 'rb') as f:
            seed_hex = f.read().strip()
        if seed_hex in raw or bytes.fromhex(seed_hex.decode()) in raw:
            sys.exit("❌ FATAL: manifest contains release key material")


def _ed25519_verify_pub(pub, msg, sig):
    """Pure-python verify (RFC 8032): [s]B == R + [h]A."""
    if len(sig) != 64 or len(pub) != 32:
        return False
    A = _ed_decompress(pub)
    R = _ed_decompress(sig[:32])
    if A is None or R is None:
        return False
    s = int.from_bytes(sig[32:], 'little')
    if s >= _L:
        return False
    h = int.from_bytes(
        hashlib.sha512(sig[:32] + pub + msg).digest(), 'little') % _L
    return _ed_equal(_ed_mult(_ED_B, s), _ed_add(R, _ed_mult(A, h)))

def cmd_site(args):
    """Mirror the site docroot to IPFS, pin it, report the root CID.
    Phase a of the site-on-IPFS roadmap (docs/ota-ipfs-design.md §11)."""
    import subprocess
    root = args.docroot
    if not os.path.isdir(root):
        sys.exit(f"docroot not found: {root}")
    r = subprocess.run(
        ['ipfs', 'add', '-r', '--cid-version', '1', '--raw-leaves',
         '--quieter', root],
        capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"ipfs add -r failed: {r.stderr.strip()[-300:]}")
    cid = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ''
    if not cid:
        sys.exit("ipfs add -r returned no root CID")
    rec = os.path.join(REPO_ROOT, 'tools', 'site-mirror-cid.txt')
    with open(rec, 'w') as f:
        f.write(cid + '\n')
    print(f"🌐 site mirror root CID: {cid}")
    print(f"   local gateway:  http://127.0.0.1:8080/ipfs/{cid}/")
    print(f"   public gateway: https://ipfs.io/ipfs/{cid}/ (rate-limited)")
    print(f"   recorded: {rec}")
    # Phase c: update DNSLink TXT so ipfs.quartzchain.net serves this release.
    # Token is scoped to the quartzchain.net zone (Zone:Read/DNS:Edit/Cache Purge).
    # Helper is root-only (reads /root/.secrets/cloudflare-quartz.ini), so invoked via sudo.
    if getattr(args, 'skip_dnslink', False):
        print('   dnslink: skipped (--skip-dnslink) — subdomain keeps previous CID')
        return
    try:
        r = subprocess.run(['sudo', '/usr/local/bin/quartz-dnslink-update.sh', cid],
                           capture_output=True, text=True, timeout=60)
        out = (r.stdout + r.stderr).strip()
        print(f"   dnslink: {out if out else 'updated'}")
    except Exception as e:
        print(f'   dnslink: WARNING — update failed ({e}); site published but TXT not moved')


def main():
    ap = argparse.ArgumentParser(
        description='Quartz OTA release tool (signed manifests)')
    sub = ap.add_subparsers(dest='cmd', required=True)

    g = sub.add_parser('genkey', help='generate release keypair + firmware headers')
    g.set_defaults(func=cmd_genkey)

    r = sub.add_parser('release', help='build manifest, sign, publish to DATA_DIR/ota/')
    r.add_argument('--ota-version', type=int, required=True,
                   help='monotonic release version (boards refuse <= NVS floor)')
    r.add_argument('--classic', help='classic ESP32 (WROOM) app bin')
    r.add_argument('--c3', help='ESP32-C3 app bin')
    r.add_argument('--data-dir', default=DEFAULT_DATA_DIR,
                   help='node DATA_DIR (default: reference-node/testnet-data)')
    r.add_argument('--no-ipfs', action='store_true',
                   help='skip the ipfs add+pin (local-dir release only)')
    r.add_argument('--released-at', help='ISO timestamp override')
    r.set_defaults(func=cmd_release)

    v = sub.add_parser('verify', help='verify a manifest + on-disk bins')
    v.add_argument('--manifest', required=True)
    v.add_argument('--skip-check-secrets', action='store_true')
    v.set_defaults(func=cmd_verify)

    s = sub.add_parser('site', help='mirror the site docroot to IPFS + pin (Phase a)')
    s.add_argument('--docroot', default='/srv/saasclaw/projects/quartz/repo',
                   help='site docroot to mirror')
    s.add_argument('--skip-dnslink', action='store_true',
                   help='skip the DNSLink TXT update (subdomain keeps previous CID)')
    s.set_defaults(func=cmd_site)

    args = ap.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
