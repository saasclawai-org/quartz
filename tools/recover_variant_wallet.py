#!/usr/bin/env python3
"""Recover a Quartz wallet created on a firmware build with a key-derivation defect.

Offline, single-file tool: Python 3.8+ and PyNaCl (``pip install pynacl``).  If PyNaCl
is not installed it falls back to a slow pure-Python Ed25519 that gives identical results.

Why this exists
    Quartz derives its Ed25519 key from the 12 BIP39 words with PBKDF2-HMAC-SHA512
    (salt "mnemonic", 2048 iterations) and SLIP-0010 down m/44'/789'/0'/0'/0'.  The master
    key step is HMAC-SHA512 keyed with b"ed25519 seed".  Some classic-firmware builds
    (OTA v089.46 and later, merged v090.1/v090.2) passed a 14-byte key instead --
    b"ed25519 seed" + b"\\x00" + b"a" -- so a wallet created or recovered on such a build
    has a different key and address for the same words.  This tool derives both the
    VARIANT key (defective builds) and the STANDARD key (every other wallet) from the
    paper words, so the owner can tell which one the board holds and, if needed, sign a
    transfer out of it.

What it never does
    * open a network connection
    * write anything to disk, a log, or shell history
    * echo the words, or repeat them in an error message
    * print a private key (unless --show-key is given)

Modes
    --test-vector
        Self-check against two published reference addresses for the public test phrase
        "abandon abandon ... about".  Exit status 0 only if both match.

    (no mode flag)
        Prompts for the 12 words with hidden input and prints the VARIANT address and the
        STANDARD address.  Add --expect ADDRESS to compare against the address shown by the
        ``address`` command on the board's serial console.

    --sign-transfer TO AMOUNT
        Builds -- but does NOT send -- the JSON body for the node's POST /api/v1/send,
        signed with the VARIANT key.  AMOUNT is in QZ, at most 8 decimals.  Prints the body
        and a ready-to-paste curl command.  Nothing is executed; submitting the command
        moves coins on the chain.

The words can also come from --words-file FILE, which must be a regular file owned by you
with mode 600.  Never create that file with ``echo``/``printf`` on a command line (that
lands in shell history): use an editor, or ``umask 077; cat > FILE``.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import stat
import struct
import sys
import unicodedata
import warnings

# ---------------------------------------------------------------- signature backend
try:
    from nacl.signing import SigningKey as _NaclSigningKey
except ImportError:  # PyNaCl not installed: the pure-Python backend below is used.
    _NaclSigningKey = None


def ed25519_public_key(seed32: bytes) -> bytes:
    if _NaclSigningKey is not None:
        return _NaclSigningKey(seed32).verify_key.encode()
    return _pure_public_key(seed32)


def ed25519_sign(seed32: bytes, message: bytes) -> bytes:
    if _NaclSigningKey is not None:
        return _NaclSigningKey(seed32).sign(message).signature
    return _pure_sign(seed32, message)


# Pure-Python Ed25519 (RFC 8032), used only when PyNaCl is missing.  It is not
# constant-time, which is acceptable for an offline tool; the test-suite checks it
# byte-for-byte against PyNaCl (public keys and deterministic signatures).
_P = 2 ** 255 - 19                                            # field prime
_L = 2 ** 252 + 27742317777372353535851937790883648493       # group order
_D = -121665 * pow(121666, _P - 2, _P) % _P                  # curve constant d
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _point_add(p, q):
    x1, y1 = p
    x2, y2 = q
    x3 = (x1 * y2 + x2 * y1) * pow(1 + _D * x1 * x2 * y1 * y2, _P - 2, _P)
    y3 = (y1 * y2 + x1 * x2) * pow(1 - _D * x1 * x2 * y1 * y2, _P - 2, _P)
    return x3 % _P, y3 % _P


def _point_mul(scalar, point):
    result = (0, 1)                                           # neutral element
    while scalar:
        if scalar & 1:
            result = _point_add(result, point)
        point = _point_add(point, point)
        scalar >>= 1
    return result


def _point_compress(point):
    x, y = point                                             # affine coordinates
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


_BY = 4 * pow(5, _P - 2, _P) % _P
_X2 = (_BY * _BY - 1) * pow(_D * _BY * _BY + 1, _P - 2, _P) % _P
_BX = pow(_X2, (_P + 3) // 8, _P)
if (_BX * _BX - _X2) % _P:
    _BX = _BX * _SQRT_M1 % _P
if _BX & 1:
    _BX = _P - _BX
_BASE = (_BX, _BY)
if _BASE != (15112221349535400772501151409588531511454012693041857206046113283949847762202,
             46316835694926478169428394003475163141307993866256225615783033603165251855960):
    raise RuntimeError("Ed25519 base point self-check failed")


def _secret_expand(seed32):
    h = hashlib.sha512(seed32).digest()
    scalar = int.from_bytes(h[:32], "little")
    scalar &= (1 << 254) - 8                                   # clear the low 3 bits and bit 255
    scalar |= 1 << 254                                         # set bit 254
    return scalar, h[32:]


def _pure_public_key(seed32):
    scalar, _ = _secret_expand(seed32)
    return _point_compress(_point_mul(scalar, _BASE))


def _pure_sign(seed32, message):
    scalar, prefix = _secret_expand(seed32)
    public = _point_compress(_point_mul(scalar, _BASE))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_encoded = _point_compress(_point_mul(r, _BASE))
    h = int.from_bytes(hashlib.sha512(r_encoded + public + message).digest(), "little") % _L
    s = (r + h * scalar) % _L
    return r_encoded + s.to_bytes(32, "little")


# ---------------------------------------------------------------- BIP39 word list
# Official English list, embedded so the tool is one file with no data dependencies.
# Integrity: SHA-256 of the list as a newline-terminated file must equal
# 2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda (same file as the
# reference node and the web wallet).
_WORDLIST_TEXT = """
    abandon ability able about above absent absorb abstract absurd abuse access accident account accuse achieve acid
    acoustic acquire across act action actor actress actual adapt add addict address adjust admit adult advance
    advice aerobic affair afford afraid again age agent agree ahead aim air airport aisle alarm album
    alcohol alert alien all alley allow almost alone alpha already also alter always amateur amazing among
    amount amused analyst anchor ancient anger angle angry animal ankle announce annual another answer antenna antique
    anxiety any apart apology appear apple approve april arch arctic area arena argue arm armed armor
    army around arrange arrest arrive arrow art artefact artist artwork ask aspect assault asset assist assume
    asthma athlete atom attack attend attitude attract auction audit august aunt author auto autumn average avocado
    avoid awake aware away awesome awful awkward axis baby bachelor bacon badge bag balance balcony ball
    bamboo banana banner bar barely bargain barrel base basic basket battle beach bean beauty because become
    beef before begin behave behind believe below belt bench benefit best betray better between beyond bicycle
    bid bike bind biology bird birth bitter black blade blame blanket blast bleak bless blind blood
    blossom blouse blue blur blush board boat body boil bomb bone bonus book boost border boring
    borrow boss bottom bounce box boy bracket brain brand brass brave bread breeze brick bridge brief
    bright bring brisk broccoli broken bronze broom brother brown brush bubble buddy budget buffalo build bulb
    bulk bullet bundle bunker burden burger burst bus business busy butter buyer buzz cabbage cabin cable
    cactus cage cake call calm camera camp can canal cancel candy cannon canoe canvas canyon capable
    capital captain car carbon card cargo carpet carry cart case cash casino castle casual cat catalog
    catch category cattle caught cause caution cave ceiling celery cement census century cereal certain chair chalk
    champion change chaos chapter charge chase chat cheap check cheese chef cherry chest chicken chief child
    chimney choice choose chronic chuckle chunk churn cigar cinnamon circle citizen city civil claim clap clarify
    claw clay clean clerk clever click client cliff climb clinic clip clock clog close cloth cloud
    clown club clump cluster clutch coach coast coconut code coffee coil coin collect color column combine
    come comfort comic common company concert conduct confirm congress connect consider control convince cook cool copper
    copy coral core corn correct cost cotton couch country couple course cousin cover coyote crack cradle
    craft cram crane crash crater crawl crazy cream credit creek crew cricket crime crisp critic crop
    cross crouch crowd crucial cruel cruise crumble crunch crush cry crystal cube culture cup cupboard curious
    current curtain curve cushion custom cute cycle dad damage damp dance danger daring dash daughter dawn
    day deal debate debris decade december decide decline decorate decrease deer defense define defy degree delay
    deliver demand demise denial dentist deny depart depend deposit depth deputy derive describe desert design desk
    despair destroy detail detect develop device devote diagram dial diamond diary dice diesel diet differ digital
    dignity dilemma dinner dinosaur direct dirt disagree discover disease dish dismiss disorder display distance divert divide
    divorce dizzy doctor document dog doll dolphin domain donate donkey donor door dose double dove draft
    dragon drama drastic draw dream dress drift drill drink drip drive drop drum dry duck dumb
    dune during dust dutch duty dwarf dynamic eager eagle early earn earth easily east easy echo
    ecology economy edge edit educate effort egg eight either elbow elder electric elegant element elephant elevator
    elite else embark embody embrace emerge emotion employ empower empty enable enact end endless endorse enemy
    energy enforce engage engine enhance enjoy enlist enough enrich enroll ensure enter entire entry envelope episode
    equal equip era erase erode erosion error erupt escape essay essence estate eternal ethics evidence evil
    evoke evolve exact example excess exchange excite exclude excuse execute exercise exhaust exhibit exile exist exit
    exotic expand expect expire explain expose express extend extra eye eyebrow fabric face faculty fade faint
    faith fall false fame family famous fan fancy fantasy farm fashion fat fatal father fatigue fault
    favorite feature february federal fee feed feel female fence festival fetch fever few fiber fiction field
    figure file film filter final find fine finger finish fire firm first fiscal fish fit fitness
    fix flag flame flash flat flavor flee flight flip float flock floor flower fluid flush fly
    foam focus fog foil fold follow food foot force forest forget fork fortune forum forward fossil
    foster found fox fragile frame frequent fresh friend fringe frog front frost frown frozen fruit fuel
    fun funny furnace fury future gadget gain galaxy gallery game gap garage garbage garden garlic garment
    gas gasp gate gather gauge gaze general genius genre gentle genuine gesture ghost giant gift giggle
    ginger giraffe girl give glad glance glare glass glide glimpse globe gloom glory glove glow glue
    goat goddess gold good goose gorilla gospel gossip govern gown grab grace grain grant grape grass
    gravity great green grid grief grit grocery group grow grunt guard guess guide guilt guitar gun
    gym habit hair half hammer hamster hand happy harbor hard harsh harvest hat have hawk hazard
    head health heart heavy hedgehog height hello helmet help hen hero hidden high hill hint hip
    hire history hobby hockey hold hole holiday hollow home honey hood hope horn horror horse hospital
    host hotel hour hover hub huge human humble humor hundred hungry hunt hurdle hurry hurt husband
    hybrid ice icon idea identify idle ignore ill illegal illness image imitate immense immune impact impose
    improve impulse inch include income increase index indicate indoor industry infant inflict inform inhale inherit initial
    inject injury inmate inner innocent input inquiry insane insect inside inspire install intact interest into invest
    invite involve iron island isolate issue item ivory jacket jaguar jar jazz jealous jeans jelly jewel
    job join joke journey joy judge juice jump jungle junior junk just kangaroo keen keep ketchup
    key kick kid kidney kind kingdom kiss kit kitchen kite kitten kiwi knee knife knock know
    lab label labor ladder lady lake lamp language laptop large later latin laugh laundry lava law
    lawn lawsuit layer lazy leader leaf learn leave lecture left leg legal legend leisure lemon lend
    length lens leopard lesson letter level liar liberty library license life lift light like limb limit
    link lion liquid list little live lizard load loan lobster local lock logic lonely long loop
    lottery loud lounge love loyal lucky luggage lumber lunar lunch luxury lyrics machine mad magic magnet
    maid mail main major make mammal man manage mandate mango mansion manual maple marble march margin
    marine market marriage mask mass master match material math matrix matter maximum maze meadow mean measure
    meat mechanic medal media melody melt member memory mention menu mercy merge merit merry mesh message
    metal method middle midnight milk million mimic mind minimum minor minute miracle mirror misery miss mistake
    mix mixed mixture mobile model modify mom moment monitor monkey monster month moon moral more morning
    mosquito mother motion motor mountain mouse move movie much muffin mule multiply muscle museum mushroom music
    must mutual myself mystery myth naive name napkin narrow nasty nation nature near neck need negative
    neglect neither nephew nerve nest net network neutral never news next nice night noble noise nominee
    noodle normal north nose notable note nothing notice novel now nuclear number nurse nut oak obey
    object oblige obscure observe obtain obvious occur ocean october odor off offer office often oil okay
    old olive olympic omit once one onion online only open opera opinion oppose option orange orbit
    orchard order ordinary organ orient original orphan ostrich other outdoor outer output outside oval oven over
    own owner oxygen oyster ozone pact paddle page pair palace palm panda panel panic panther paper
    parade parent park parrot party pass patch path patient patrol pattern pause pave payment peace peanut
    pear peasant pelican pen penalty pencil people pepper perfect permit person pet phone photo phrase physical
    piano picnic picture piece pig pigeon pill pilot pink pioneer pipe pistol pitch pizza place planet
    plastic plate play please pledge pluck plug plunge poem poet point polar pole police pond pony
    pool popular portion position possible post potato pottery poverty powder power practice praise predict prefer prepare
    present pretty prevent price pride primary print priority prison private prize problem process produce profit program
    project promote proof property prosper protect proud provide public pudding pull pulp pulse pumpkin punch pupil
    puppy purchase purity purpose purse push put puzzle pyramid quality quantum quarter question quick quit quiz
    quote rabbit raccoon race rack radar radio rail rain raise rally ramp ranch random range rapid
    rare rate rather raven raw razor ready real reason rebel rebuild recall receive recipe record recycle
    reduce reflect reform refuse region regret regular reject relax release relief rely remain remember remind remove
    render renew rent reopen repair repeat replace report require rescue resemble resist resource response result retire
    retreat return reunion reveal review reward rhythm rib ribbon rice rich ride ridge rifle right rigid
    ring riot ripple risk ritual rival river road roast robot robust rocket romance roof rookie room
    rose rotate rough round route royal rubber rude rug rule run runway rural sad saddle sadness
    safe sail salad salmon salon salt salute same sample sand satisfy satoshi sauce sausage save say
    scale scan scare scatter scene scheme school science scissors scorpion scout scrap screen script scrub sea
    search season seat second secret section security seed seek segment select sell seminar senior sense sentence
    series service session settle setup seven shadow shaft shallow share shed shell sheriff shield shift shine
    ship shiver shock shoe shoot shop short shoulder shove shrimp shrug shuffle shy sibling sick side
    siege sight sign silent silk silly silver similar simple since sing siren sister situate six size
    skate sketch ski skill skin skirt skull slab slam sleep slender slice slide slight slim slogan
    slot slow slush small smart smile smoke smooth snack snake snap sniff snow soap soccer social
    sock soda soft solar soldier solid solution solve someone song soon sorry sort soul sound soup
    source south space spare spatial spawn speak special speed spell spend sphere spice spider spike spin
    spirit split spoil sponsor spoon sport spot spray spread spring spy square squeeze squirrel stable stadium
    staff stage stairs stamp stand start state stay steak steel stem step stereo stick still sting
    stock stomach stone stool story stove strategy street strike strong struggle student stuff stumble style subject
    submit subway success such sudden suffer sugar suggest suit summer sun sunny sunset super supply supreme
    sure surface surge surprise surround survey suspect sustain swallow swamp swap swarm swear sweet swift swim
    swing switch sword symbol symptom syrup system table tackle tag tail talent talk tank tape target
    task taste tattoo taxi teach team tell ten tenant tennis tent term test text thank that
    theme then theory there they thing this thought three thrive throw thumb thunder ticket tide tiger
    tilt timber time tiny tip tired tissue title toast tobacco today toddler toe together toilet token
    tomato tomorrow tone tongue tonight tool tooth top topic topple torch tornado tortoise toss total tourist
    toward tower town toy track trade traffic tragic train transfer trap trash travel tray treat tree
    trend trial tribe trick trigger trim trip trophy trouble truck true truly trumpet trust truth try
    tube tuition tumble tuna tunnel turkey turn turtle twelve twenty twice twin twist two type typical
    ugly umbrella unable unaware uncle uncover under undo unfair unfold unhappy uniform unique unit universe unknown
    unlock until unusual unveil update upgrade uphold upon upper upset urban urge usage use used useful
    useless usual utility vacant vacuum vague valid valley valve van vanish vapor various vast vault vehicle
    velvet vendor venture venue verb verify version very vessel veteran viable vibrant vicious victory video view
    village vintage violin virtual virus visa visit visual vital vivid vocal voice void volcano volume vote
    voyage wage wagon wait walk wall walnut want warfare warm warrior wash wasp waste water wave
    way wealth weapon wear weasel weather web wedding weekend weird welcome west wet whale what wheat
    wheel when where whip whisper wide width wife wild will win window wine wing wink winner
    winter wire wisdom wise wish witness wolf woman wonder wood wool word work world worry worth
    wrap wreck wrestle wrist write wrong yard year yellow you young youth zebra zero zone zoo
"""
WORDLIST = _WORDLIST_TEXT.split()
_WORDLIST_SHA256 = "2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda"
if (len(WORDLIST) != 2048
        or hashlib.sha256(("\n".join(WORDLIST) + "\n").encode()).hexdigest() != _WORDLIST_SHA256):
    raise RuntimeError("Embedded BIP39 word list failed its integrity check")
_WORD_INDEX = {word: index for index, word in enumerate(WORDLIST)}


class RecoveryError(Exception):
    """A refusal that is safe to print: it never contains any of the words."""


def parse_phrase(text: str) -> list:
    """Validate 12 BIP39 words (membership, count, checksum) and return the canonical words."""
    words = unicodedata.normalize("NFC", text).casefold().split()
    if len(words) != 12:
        raise RecoveryError("Expected 12 words, received %d. Nothing was derived." % len(words))
    indices = []
    for position, word in enumerate(words, 1):
        index = _WORD_INDEX.get(word)
        if index is None:
            # The rejected word is deliberately not repeated in the message.
            raise RecoveryError("Word %d is not in the BIP39 English word list. "
                                "Nothing was derived." % position)
        indices.append(index)
    combined = 0
    for index in indices:
        combined = (combined << 11) | index
    entropy = (combined >> 4).to_bytes(16, "big")             # 132 bits = 128 entropy + 4 checksum
    if (combined & 0xF) != (hashlib.sha256(entropy).digest()[0] >> 4):
        raise RecoveryError("Checksum mismatch: at least one word is wrong or out of order. "
                            "Nothing was derived.")
    return [WORDLIST[index] for index in indices]


def mnemonic_to_seed(words: list) -> bytearray:
    mnemonic = bytearray(" ".join(words).encode("utf-8"))
    try:
        return bytearray(hashlib.pbkdf2_hmac("sha512", mnemonic, b"mnemonic", 2048, dklen=64))
    finally:
        _zero(mnemonic)


def _zero(buffer) -> None:
    # Best effort only: the phrase itself is a str and Python gives no way to wipe a str.
    for i in range(len(buffer)):
        buffer[i] = 0


# ---------------------------------------------------------------- key derivation
STANDARD_MASTER_HMAC_KEY = b"ed25519 seed"          # 12 bytes: every correct implementation
VARIANT_MASTER_HMAC_KEY = b"ed25519 seed\x00a"      # 14 bytes: defective classic builds
DERIVATION_PATH = (44, 789, 0, 0, 0)                 # m/44'/789'/0'/0'/0', every level hardened
ADDRESS_PREFIX = 0x3B                                # 'Q' addresses (the node's default)


def slip10_master(seed, hmac_key: bytes):
    """Master (key, chain code) = HMAC-SHA512(hmac_key, seed) split in half (SLIP-0010)."""
    digest = hmac.new(hmac_key, seed, hashlib.sha512).digest()
    return digest[:32], digest[32:]


def slip10_hardened_child(key: bytes, chain: bytes, index: int):
    data = b"\x00" + key + struct.pack(">I", index | 0x80000000)
    digest = hmac.new(chain, data, hashlib.sha512).digest()
    return digest[:32], digest[32:]


def derive_key(words: list, master_hmac_key: bytes):
    """Return (32-byte Ed25519 seed, 32-byte public key) for the given master HMAC key."""
    seed = mnemonic_to_seed(words)
    try:
        key, chain = slip10_master(seed, master_hmac_key)
    finally:
        _zero(seed)
    for index in DERIVATION_PATH:
        key, chain = slip10_hardened_child(key, chain, index)
    return key, ed25519_public_key(key)


BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def base58_encode(data: bytes) -> str:
    num = int.from_bytes(data, "big")
    text = ""
    while num > 0:
        num, rem = divmod(num, 58)
        text = BASE58_ALPHABET[rem] + text
    pad = 0
    for byte in data:
        if byte:
            break
        pad += 1
    return "1" * pad + text


def base58_decode(text: str) -> bytes:
    num = 0
    for char in text:
        if char not in BASE58_ALPHABET:
            raise ValueError("invalid base58 character")
        num = num * 58 + BASE58_ALPHABET.index(char)
    result = num.to_bytes((num.bit_length() + 7) // 8, "big")
    pad = 0
    for char in text:
        if char != "1":
            break
        pad += 1
    return b"\x00" * pad + result


def _checksum(payload: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]


def public_key_to_address(public_key: bytes) -> str:
    """base58(0x3B || SHA-256(pubkey)[:20] || SHA-256(SHA-256(payload))[:4])."""
    payload = bytes([ADDRESS_PREFIX]) + hashlib.sha256(public_key).digest()[:20]
    return base58_encode(payload + _checksum(payload))


def validate_address(text: str) -> bool:
    try:
        decoded = base58_decode(text)
    except ValueError:
        return False
    return len(decoded) == 25 and decoded[21:] == _checksum(decoded[:21])


class Wallet:
    """Everything derived from one phrase.  variant = defective builds, standard = all others."""

    def __init__(self, words: list):
        self.variant_key, self.variant_public_key = derive_key(words, VARIANT_MASTER_HMAC_KEY)
        self.standard_key, self.standard_public_key = derive_key(words, STANDARD_MASTER_HMAC_KEY)
        self.variant_address = public_key_to_address(self.variant_public_key)
        self.standard_address = public_key_to_address(self.standard_public_key)


# ---------------------------------------------------------------- /api/v1/send body
# As the node's handler reads it (testnet.py, POST /api/v1/send):
#   from, to            base58 address strings
#   amount              JSON number, QZ; the node computes amount_sats = int(float(amount) * 1e8)
#   signature           hex, Ed25519 over from + to + str(amount_sats)  (ASCII, no separators)
#   public_key          hex, 32 raw bytes; must hash to `from`
#   message             optional hex of exactly that ASCII string; rejected if it differs
NODE_SEND_PATH = "/api/v1/send"
DEFAULT_NODE_URL = "http://127.0.0.1:21100"
_SATS_PER_QZ = 10 ** 8


def format_qz(sats: int) -> str:
    whole, rem = divmod(sats, _SATS_PER_QZ)
    fraction = ("%08d" % rem).rstrip("0")
    return "%d.%s" % (whole, fraction) if fraction else str(whole)


def parse_amount_qz(text: str):
    """Exact decimal parse (as the firmware does it): returns (sats, canonical decimal text)."""
    text = text.strip()
    if not re.fullmatch(r"[0-9]+(\.[0-9]{1,8})?", text):
        raise RecoveryError("AMOUNT must be a plain positive number of QZ with at most 8 "
                            "decimals, for example 1.5 or 0.25. Nothing was signed.")
    whole, _, fraction = text.partition(".")
    sats = int(whole) * _SATS_PER_QZ + int(fraction.ljust(8, "0"))
    if sats <= 0:
        raise RecoveryError("AMOUNT must be greater than zero. Nothing was signed.")
    return sats, format_qz(sats)


def node_amount_sats(amount_json_number) -> int:
    """The node's own conversion once it has parsed the JSON body."""
    return int(float(amount_json_number) * 1e8)


def sendable_sats(sats: int) -> bool:
    """True if the node's float arithmetic turns the plain spelling of `sats` back into `sats`."""
    return node_amount_sats(format_qz(sats)) == sats


def _nearest_sendable(sats: int) -> list:
    """Nearest amount below and nearest above (within 64 sats) that survive sendable_sats()."""
    lower = higher = None
    for delta in range(1, 65):
        if lower is None and sats - delta > 0 and sendable_sats(sats - delta):
            lower = sats - delta
        if higher is None and sendable_sats(sats + delta):
            higher = sats + delta
        if lower is not None and higher is not None:
            break
    return [s for s in (lower, higher) if s is not None]


def checked_amount(amount_text: str):
    """Exact sats, with the guarantee that the node reads the same figure back."""
    sats, amount = parse_amount_qz(amount_text)
    if sendable_sats(sats):
        return sats, amount
    nearby = _nearest_sendable(sats)
    hint = (" The nearest amounts the node converts exactly are %s QZ."
            % " and ".join(format_qz(s) for s in nearby)) if nearby else ""
    raise RecoveryError(
        "%s QZ cannot be sent through this endpoint: the node converts the amount with "
        "floating-point arithmetic and would get %d sats instead of %d, so it would reject "
        "the signature. Nothing was signed.%s" % (amount, node_amount_sats(amount), sats, hint))


def check_transfer_args(to_address: str, amount_text: str) -> None:
    """Reject a bad destination or amount BEFORE the owner has typed the words."""
    if not validate_address(to_address.strip()):
        raise RecoveryError("TO is not a valid Quartz address (base58 checksum failed). "
                            "Nothing was signed.")
    checked_amount(amount_text)


def build_send_request(from_address: str, to_address: str, amount_text: str,
                       private_key: bytes, public_key: bytes):
    """Return (body_text, message, signature, sats) for POST /api/v1/send.  Nothing is sent."""
    for label, address in (("from", from_address), ("to", to_address)):
        if not validate_address(address):
            raise RecoveryError("The %s address is not a valid Quartz address (base58 checksum "
                                "failed). Nothing was signed." % label)
    if public_key_to_address(public_key) != from_address:
        raise RecoveryError("The public key does not hash to the sending address. "
                            "Nothing was signed.")
    sats, amount = checked_amount(amount_text)
    fields = {
        "from": from_address,
        "to": to_address,
        "amount": "@@AMOUNT@@",                               # spliced in verbatim below
        "signature": "",
        "public_key": public_key.hex(),
        "message": "",
    }
    body_text = json.dumps(fields, indent=2).replace('"@@AMOUNT@@"', amount)
    if node_amount_sats(json.loads(body_text)["amount"]) != sats:      # on the text itself
        raise RecoveryError("The amount would not survive the node's conversion. "
                            "Nothing was signed.")
    message = ("%s%s%d" % (from_address, to_address, sats)).encode("ascii")
    signature = ed25519_sign(private_key, message)
    fields["signature"] = signature.hex()
    fields["message"] = message.hex()
    body_text = json.dumps(fields, indent=2).replace('"@@AMOUNT@@"', amount)
    return body_text, message, signature, sats


def curl_command(node_url: str, body_text: str) -> str:
    """Text only.  The body sits in a quoted heredoc, so the shell interprets nothing in it."""
    return ("curl -sS -X POST '%s%s' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  --data-binary @- <<'QUARTZ_SEND_BODY'\n"
            "%s\n"
            "QUARTZ_SEND_BODY" % (node_url.rstrip("/"), NODE_SEND_PATH, body_text))


# ---------------------------------------------------------------- reading the words
def read_words_hidden() -> str:
    try:
        with warnings.catch_warnings():
            # getpass() falls back to ECHOING its input when it cannot find a terminal;
            # turning that warning into an error makes the fallback a refusal instead.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("Recovery phrase, 12 words separated by spaces "
                                   "(input hidden): ")
    except getpass.GetPassWarning:
        raise RecoveryError("No terminal is available for hidden input and the words will not "
                            "be read from a pipe. Run this in a terminal, or use --words-file "
                            "with a file you own that has mode 600.") from None
    except EOFError:
        raise RecoveryError("No input was received. Nothing was derived.") from None
    except KeyboardInterrupt:
        raise RecoveryError("Cancelled. Nothing was derived.") from None


def read_words_file(path: str) -> str:
    """Read a 0600 regular file owned by the current user.  Refuse anything else."""
    if os.path.islink(path):
        raise RecoveryError("The words file is a symbolic link; refusing it. Nothing was read.")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise RecoveryError("Cannot open the words file (%s). Nothing was read."
                            % (exc.strerror or "OS error")) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RecoveryError("The words file must be a regular file. Nothing was read.")
        owner = os.getuid() if hasattr(os, "getuid") else info.st_uid
        if info.st_uid != owner:
            raise RecoveryError("The words file must be owned by the current user. "
                                "Nothing was read.")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise RecoveryError("The words file must have mode 600 (chmod 600 FILE). "
                                "Nothing was read.")
        data = os.read(fd, 4097)
        while len(data) <= 4096:
            chunk = os.read(fd, 4097 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > 4096:
        raise RecoveryError("The words file is too large (limit 4 KiB). Nothing was derived.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RecoveryError("The words file is not valid UTF-8 text. "
                            "Nothing was derived.") from None


# ---------------------------------------------------------------- modes
TEST_PHRASE = "abandon " * 11 + "about"
REFERENCE_ADDRESSES = {
    "variant": "QyCqDhLXfG57fEEPJ5CmY3hKFgpFUoTPFQ",
    "standard": "R1eqkyJfTwExEZQhagJ83au4BYrKZyCJjj",
}


def run_test_vector() -> int:
    wallet = Wallet(parse_phrase(TEST_PHRASE))
    print('Self-test on the public test phrase "%s"' % TEST_PHRASE)
    ok = True
    for name, label in (("variant", "variant  (14-byte master key)"),
                        ("standard", "standard (12-byte master key)")):
        address = getattr(wallet, name + "_address")
        expected = REFERENCE_ADDRESSES[name]
        match = address == expected
        ok = ok and match
        print("  %s  %s  expected %s  %s"
              % (label, address, expected, "OK" if match else "MISMATCH"))
    print("SELF-TEST %s" % ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


def _print_private_keys(wallet: Wallet) -> None:
    print("\nWARNING: PRIVATE KEYS follow.  Anyone who sees one can spend the funds.  "
          "Do not paste\nthem into chat, e-mail, logs or a web page.")
    print("  VARIANT  private key (32-byte Ed25519 seed, hex): %s" % wallet.variant_key.hex())
    print("  STANDARD private key (32-byte Ed25519 seed, hex): %s" % wallet.standard_key.hex())


def run_show_addresses(wallet: Wallet, expect, show_key: bool) -> int:
    rows = [("VARIANT address", "(defective firmware builds, 14-byte master key)",
             wallet.variant_address),
            ("STANDARD address", "(every other Quartz wallet, 12-byte master key)",
             wallet.standard_address)]
    width = max(len(label) + len(note) + 1 for label, note, _ in rows) + 2
    for label, note, address in rows:
        print("%s%s" % ((label + " " + note).ljust(width), address))
    print("Board check: on the board's serial console the `address` command prints "
          "`Address: ...`.\nIf that equals the VARIANT address, the wallet on the board is "
          "the variant one for\nthese words.  The words themselves never leave this machine.")
    status = 0
    if expect is not None:
        expect = expect.strip()
        if expect == wallet.variant_address:
            print("MATCH: the given address is the VARIANT address for these words.")
        elif expect == wallet.standard_address:
            print("MATCH: the given address is the STANDARD address for these words, so the "
                  "wallet is a normal one; the variant key does not control it.")
        else:
            print("NO MATCH: the given address equals neither derived address. Check the words "
                  "(order, handwriting) and that the address was copied in full.")
            status = 1
    if show_key:
        _print_private_keys(wallet)
    return status


def run_sign_transfer(wallet: Wallet, to_address: str, amount_text: str, node_url: str,
                      show_key: bool = False) -> int:
    to_address = to_address.strip()
    body_text, message, signature, sats = build_send_request(
        wallet.variant_address, to_address, amount_text,
        wallet.variant_key, wallet.variant_public_key)
    amount = format_qz(sats)
    print("WARNING: the output below is a SIGNED ORDER to move %s QZ (%d sats)" % (amount, sats))
    print("         from %s  (variant wallet)" % wallet.variant_address)
    print("         to   %s" % to_address)
    print("Anyone who submits it to a node moves the coins: treat it like cash.")
    print("This tool has NOT sent anything.  Submitting the curl command below moves coins on")
    print("the chain and cannot be undone.\n")
    if base58_decode(to_address)[0] != ADDRESS_PREFIX:
        print("Note: the destination does not have the usual 0x3B ('Q') prefix.  Make sure it")
        print("is an address this chain can pay out to.\n")
    if to_address == wallet.variant_address:
        print("Note: the destination is the variant wallet itself; only the fee would move.\n")
    print("The node pays its fee out of the variant wallet's unspent outputs (1000 sats or")
    print("more on large transactions) and returns change to the sender; the fee is not part")
    print("of the signed message.  The signature covers only from, to and amount -- no nonce,")
    print("no expiry -- so a node may accept the same body again while unspent outputs remain:")
    print("submit it once only.  This tool is offline and cannot see the balance, so ask for")
    print("at most the balance minus the fee.\n")
    print("--- JSON body for POST %s ---" % NODE_SEND_PATH)
    print(body_text)
    print("--- curl command (NOT executed; submitting it moves coins on the chain) ---")
    print(curl_command(node_url, body_text))
    if show_key:
        _print_private_keys(wallet)
    return 0


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="recover_variant_wallet.py",
        description="Recover a Quartz wallet created on a firmware build with a key-derivation "
                    "defect.  Offline only: nothing is sent, written or logged.")
    parser.add_argument("--test-vector", action="store_true",
                        help="self-check on the public test phrase; exit status 0 only if both "
                             "reference addresses match")
    parser.add_argument("--sign-transfer", nargs=2, metavar=("TO", "AMOUNT"),
                        help="build (do NOT send) a signed POST /api/v1/send body from the "
                             "VARIANT wallet; AMOUNT is in QZ")
    parser.add_argument("--words-file", metavar="FILE",
                        help="read the 12 words from FILE instead of a hidden prompt; FILE must "
                             "be a regular file you own with mode 600")
    parser.add_argument("--show-key", action="store_true",
                        help="also print the private keys (hex); anyone who sees them can spend "
                             "the funds")
    parser.add_argument("--expect", metavar="ADDRESS",
                        help="compare against ADDRESS (for example the one shown by `address` "
                             "on the board) and report whether it matches")
    parser.add_argument("--node-url", default=DEFAULT_NODE_URL,
                        help="node URL used in the printed curl command (default: %(default)s); "
                             "the tool never contacts it")
    args = parser.parse_args(argv)
    if args.test_vector and (args.sign_transfer or args.words_file or args.show_key
                             or args.expect):
        parser.error("--test-vector takes no other options")
    if args.expect and args.sign_transfer:
        parser.error("--expect is only used in address mode")
    if not re.fullmatch(r"https?://[^\s'\"]+", args.node_url):
        parser.error("--node-url must look like http://host:port")
    if args.expect is not None and not validate_address(args.expect.strip()):
        parser.error("--expect must be a valid Quartz address")
    return args


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.test_vector:
        return run_test_vector()
    if _NaclSigningKey is None:
        print("note: PyNaCl is not installed; using the built-in pure-Python Ed25519 "
              "(slower, same results)", file=sys.stderr)
    try:
        if args.sign_transfer:
            check_transfer_args(args.sign_transfer[0], args.sign_transfer[1])
        words = parse_phrase(read_words_file(args.words_file) if args.words_file
                             else read_words_hidden())
        try:
            wallet = Wallet(words)
        finally:
            del words
        if args.sign_transfer:
            return run_sign_transfer(wallet, args.sign_transfer[0], args.sign_transfer[1],
                                     args.node_url, args.show_key)
        return run_show_addresses(wallet, args.expect, args.show_key)
    except RecoveryError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:  # details are withheld: they could echo the input
        print("error: unexpected %s. Nothing further was derived." % type(exc).__name__,
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
