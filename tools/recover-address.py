#!/usr/bin/env python3
"""QIP-0003 offline recovery: paper seed -> both candidate addresses.

Quartz firmware v060+ derived board addresses with a deviant SLIP-0010 master
HMAC key (14 bytes: "ed25519 seed\\0\\0" due to rodata zero-padding; see
docs/qips/QIP-0003). Standard wallets use the spec key (12 bytes). This tool
prints BOTH candidate addresses for a 12-word paper seed so an operator can
identify which one holds funds, without any board attached.

Usage:
  python3 recover-address.py word1 word2 ... word12
  python3 recover-address.py            # prompts for words (hidden)
"""
import hashlib
import sys
import unicodedata

try:
    from nacl.signing import SigningKey
except ImportError:
    sys.exit("need pynacl: pip install pynacl")

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
VERSION_TESTNET = 0x6F  # 'o' — matches firmware QZ_ADDR_VERSION_TESTNET


def base58(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    for c in b:
        if c == 0:
            out = "1" + out
        else:
            break
    return out


def sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def address(pubkey: bytes) -> str:
    payload = bytes([VERSION_TESTNET]) + sha256(pubkey)[:20]
    return base58(payload + sha256(sha256(payload))[:4])


def slip10_master(seed: bytes, key: bytes):
    i = hashlib.sha512(key + seed).digest() if False else hmac_sha512(key, seed)
    return i[:32], i[32:]


def hmac_sha512(key: bytes, data: bytes) -> bytes:
    import hmac as _h
    return _h.new(key, data, hashlib.sha512).digest()


def derive(words, legacy: bool):
    mnemonic = " ".join(unicodedata.normalize("NFKD", w.strip().lower()) for w in words)
    seed = hashlib.pbkdf2_hmac("sha512", mnemonic.encode(), b"mnemonic", 2048, 64)
    key = b"ed25519 seed" + (b"\x00\x00" if legacy else b"")
    k, c = hmac_sha512(key, seed)[:32], hmac_sha512(key, seed)[32:]
    for idx in (44, 789, 0, 0, 0):
        data = b"\x00" + k + ((idx | 0x80000000).to_bytes(4, "big"))
        i = hmac_sha512(c, data)
        k, c = i[:32], i[32:]
    pub = SigningKey(k).verify_key.encode()
    return pub


def main():
    words = sys.argv[1:] if len(sys.argv) > 1 else None
    if words is None:
        import getpass
        raw = getpass.getpass("12 words (space-separated, hidden): ")
        words = raw.split()
    if len(words) != 12:
        sys.exit(f"need 12 words, got {len(words)}")
    std = address(derive(words, legacy=False))
    leg = address(derive(words, legacy=True))
    print(f"standard (SLIP-0010 spec, app/web post-fix): {std}")
    print(f"legacy   (firmware v060+ boards):           {leg}")
    print("\nOne of these controls the paper wallet's funds. Check both on the")
    print("explorer/node: funded = your wallet; empty = derivation ghost.")


if __name__ == "__main__":
    main()
