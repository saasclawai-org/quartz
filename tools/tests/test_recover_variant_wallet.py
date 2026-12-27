"""Tests for tools/recover_variant_wallet.py.

Run from the repository root:

    python3 -m unittest discover -s tools/tests -v
    python3 -m unittest tools/tests/test_recover_variant_wallet.py -v

The signature tests use the reference node's own verify_signature(), loaded read-only by
file path from QUARTZ_NODE_CRYPTO (default /srv/quartz-node/quartz/crypto.py); they are
skipped where that file does not exist.  Everything here is offline.
"""
import ast
import contextlib
import io
import json
import os
import pty
import random
import re
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest
import warnings
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.normpath(os.path.join(HERE, "..", "recover_variant_wallet.py"))
REPO_ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
REPO_WORDLIST = os.path.join(REPO_ROOT, "reference-node", "quartz", "bip39_english.txt")
NODE_CRYPTO = os.environ.get("QUARTZ_NODE_CRYPTO", "/srv/quartz-node/quartz/crypto.py")
NODE_WORDLIST = os.path.join(os.path.dirname(NODE_CRYPTO), "bip39_english.txt")

# The public BIP39 test phrase (not a secret) and the reference addresses from the brief.
PHRASE = "abandon " * 11 + "about"
VARIANT_ADDRESS = "QyCqDhLXfG57fEEPJ5CmY3hKFgpFUoTPFQ"
STANDARD_ADDRESS = "R1eqkyJfTwExEZQhagJ83au4BYrKZyCJjj"
BODY_KEYS = ["from", "to", "amount", "signature", "public_key", "message"]


def load_file_as_module(name, path):
    """Import by file path, strictly read-only: plain read + compile, never writes a .pyc."""
    module = types.ModuleType(name)
    module.__file__ = path
    with open(path, "rb") as handle:
        exec(compile(handle.read(), path, "exec"), module.__dict__)
    return module


tool = load_file_as_module("recover_variant_wallet", TOOL)
node = (load_file_as_module("quartz_node_crypto", NODE_CRYPTO)
        if os.path.exists(NODE_CRYPTO) else None)


def pyNaCl_available():
    try:
        import nacl.signing  # noqa: F401
        return True
    except Exception:
        return False


NACL = pyNaCl_available()
FALLBACK_NOTE = ("note: PyNaCl is not installed; using the built-in pure-Python Ed25519 "
                 "(slower, same results)\n")


def requires_node(test):
    reason = "reference node sources not found at " + NODE_CRYPTO
    return unittest.skipUnless(node is not None, reason)(test)


def requires_node_and_nacl(test):
    # The node's own key derivation and verify_signature() themselves need PyNaCl.
    return unittest.skipUnless(node is not None and NACL,
                               "needs the reference node and PyNaCl")(test)


def run_tool(*argv):
    """Run the tool in-process; returns (exit code, stdout, stderr) without the backend note."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = tool.main(list(argv))
    return code, out.getvalue(), err.getvalue().replace(FALLBACK_NOTE, "")


def write_private_file(path, text, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, mode)                                          # undo any umask
    return path


def extract_body(stdout):
    match = re.search(r"--- JSON body for POST /api/v1/send ---\n(.*?)\n--- curl command",
                      stdout, re.S)
    if not match:
        raise AssertionError("no JSON body in tool output:\n" + stdout)
    return json.loads(match.group(1))


class WithWordsFile(unittest.TestCase):
    """A 0600 file holding the public phrase, removed afterwards."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="qz-recover-test-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.words_file = write_private_file(os.path.join(self.dir, "words.txt"), PHRASE + "\n")
        self.wallet = tool.Wallet(tool.parse_phrase(PHRASE))


# ------------------------------------------------------------------ reference values


class ReferenceVectors(WithWordsFile):
    def test_variant_and_standard_addresses_for_public_phrase(self):
        self.assertEqual(self.wallet.variant_address, VARIANT_ADDRESS)
        self.assertEqual(self.wallet.standard_address, STANDARD_ADDRESS)
        self.assertNotEqual(self.wallet.variant_address, self.wallet.standard_address)

    def test_master_keys_differ_between_12_and_14_byte_hmac_key(self):
        self.assertEqual(tool.STANDARD_MASTER_HMAC_KEY, b"ed25519 seed")
        self.assertEqual(len(tool.STANDARD_MASTER_HMAC_KEY), 12)
        self.assertEqual(tool.VARIANT_MASTER_HMAC_KEY, b"ed25519 seed" + b"\x00" + b"a")
        self.assertEqual(len(tool.VARIANT_MASTER_HMAC_KEY), 14)
        seed = bytes(range(64))
        key12, chain12 = tool.slip10_master(seed, tool.STANDARD_MASTER_HMAC_KEY)
        key14, chain14 = tool.slip10_master(seed, tool.VARIANT_MASTER_HMAC_KEY)
        self.assertEqual((len(key12), len(chain12), len(key14), len(chain14)), (32, 32, 32, 32))
        self.assertNotEqual(key12, key14)
        self.assertNotEqual(chain12, chain14)
        words = tool.parse_phrase(PHRASE)
        variant_key, variant_pub = tool.derive_key(words, tool.VARIANT_MASTER_HMAC_KEY)
        standard_key, standard_pub = tool.derive_key(words, tool.STANDARD_MASTER_HMAC_KEY)
        self.assertEqual((variant_key, variant_pub),
                         (self.wallet.variant_key, self.wallet.variant_public_key))
        self.assertNotEqual(variant_key, standard_key)
        self.assertNotEqual(variant_pub, standard_pub)

    @requires_node_and_nacl
    def test_standard_key_equals_reference_node_derivation(self):
        words = PHRASE.split()
        priv, pub = node.derive_quartz_keypair(words)               # node's own derivation
        self.assertEqual((priv, pub), (self.wallet.standard_key, self.wallet.standard_public_key))
        self.assertEqual(node.public_key_to_address(pub), self.wallet.standard_address)

    @requires_node
    def test_slip10_steps_match_reference_node(self):
        key, chain = bytes(range(32)), bytes(range(32, 64))
        for index in (0x80000000, 44 | 0x80000000, 789 | 0x80000000, 5 | 0x80000000):
            self.assertEqual(tool.slip10_hardened_child(key, chain, index),
                             node.derive_child_key(key, chain, index))
        self.assertEqual(tool.slip10_master(bytes(range(64)), tool.STANDARD_MASTER_HMAC_KEY),
                         node.seed_to_master_key(bytes(range(64))))


# ------------------------------------------------------------------ phrase validation


class PhraseValidation(unittest.TestCase):
    def test_invalid_checksum_is_rejected(self):
        with self.assertRaises(tool.RecoveryError) as caught:
            tool.parse_phrase("abandon " * 12)                      # famous invalid phrase
        self.assertIn("Checksum mismatch", str(caught.exception))

    def test_every_rejection_leaves_the_words_out_of_the_message(self):
        bad_inputs = ["abandon " * 12,                               # bad checksum
                      "abandon " * 10 + "notaword about",            # unknown word
                      "abandon " * 11,                               # too few
                      PHRASE + " zoo",                               # too many
                      "", "   \n"]                                   # nothing
        for text in bad_inputs:
            with self.subTest(text=text):
                with self.assertRaises(tool.RecoveryError) as caught:
                    tool.parse_phrase(text)
                message = str(caught.exception)
                self.assertIn("Nothing was derived", message)
                for word in set(text.split()) - {"notaword"}:
                    self.assertNotIn(word, message)

    def test_case_and_whitespace_are_normalised(self):
        messy = "  " + " \t".join(word.upper() for word in PHRASE.split()) + " \n"
        self.assertEqual(tool.parse_phrase(messy), PHRASE.split())

    @requires_node
    def test_accepts_and_rejects_exactly_like_the_reference_node(self):
        rng = random.Random(20261227)
        accepted = rejected = 0
        for _ in range(40):
            words = node.generate_mnemonic(128)
            broken = list(words)
            position = rng.randrange(12)
            shift = rng.randrange(1, 2047)                           # corrupt one word
            broken[position] = node.BIP39_WORDLIST[(node.BIP39_WORDLIST.index(words[position])
                                                     + shift) % 2048]
            for candidate in (words, broken):
                try:
                    node.mnemonic_to_entropy(candidate)                # the node's own check
                    node_verdict = "accepted"
                except (ValueError, AssertionError):
                    node_verdict = "rejected"
                try:
                    tool_verdict = " ".join(tool.parse_phrase(" ".join(candidate)))
                except tool.RecoveryError:
                    tool_verdict = "rejected"
                with self.subTest(phrase=candidate):
                    self.assertEqual(tool_verdict, "rejected" if node_verdict == "rejected"
                                     else " ".join(candidate))
                accepted += node_verdict == "accepted"
                rejected += node_verdict == "rejected"
        self.assertGreaterEqual(accepted, 35)                          # sanity: mix is real
        self.assertGreaterEqual(rejected, 5)


class Wordlist(unittest.TestCase):
    def test_embedded_list_equals_repository_file(self):
        with open(REPO_WORDLIST, encoding="ascii") as handle:
            self.assertEqual(tool.WORDLIST, handle.read().split())

    @unittest.skipUnless(os.path.exists(NODE_WORDLIST), "reference node wordlist not found")
    def test_embedded_list_equals_reference_node_file(self):
        with open(NODE_WORDLIST, encoding="ascii") as handle:
            self.assertEqual(tool.WORDLIST, handle.read().split())


# ------------------------------------------------------------------ words file


class WordsFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="qz-recover-test-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_read_from_0600_file_owned_by_current_user(self):
        path = write_private_file(os.path.join(self.dir, "w"), "  " + PHRASE + "\n")
        self.assertEqual(tool.read_words_file(path), "  " + PHRASE + "\n")

    def test_any_other_mode_is_refused(self):
        for mode in (0o400, 0o640, 0o644, 0o664, 0o666, 0o700, 0o755, 0o777):
            with self.subTest(octal=oct(mode)):
                path = write_private_file(os.path.join(self.dir, "w%o" % mode), PHRASE, mode)
                with self.assertRaises(tool.RecoveryError) as caught:
                    tool.read_words_file(path)
                self.assertIn("mode 600", str(caught.exception))
                self.assertNotIn("abandon", str(caught.exception))

    def test_file_owned_by_someone_else_is_refused(self):
        path = write_private_file(os.path.join(self.dir, "w"), PHRASE)
        real_uid = os.getuid()
        with mock.patch.object(os, "getuid", return_value=real_uid + 1):
            with self.assertRaises(tool.RecoveryError) as caught:
                tool.read_words_file(path)
        self.assertIn("owned by the current user", str(caught.exception))

    def test_symlink_is_refused_even_when_target_is_0600(self):
        target = write_private_file(os.path.join(self.dir, "target"), PHRASE)
        link = os.path.join(self.dir, "link")
        os.symlink(target, link)
        with self.assertRaises(tool.RecoveryError):
            tool.read_words_file(link)

    def test_missing_file_and_directory_are_refused(self):
        with self.assertRaises(tool.RecoveryError):
            tool.read_words_file(os.path.join(self.dir, "nope"))
        with self.assertRaises(tool.RecoveryError):
            tool.read_words_file(self.dir)

    def test_oversized_file_is_refused(self):
        path = write_private_file(os.path.join(self.dir, "big"), "x" * 5000)
        with self.assertRaises(tool.RecoveryError):
            tool.read_words_file(path)


# ------------------------------------------------------------------ mode (b): show addresses


class AddressMode(WithWordsFile):
    def test_prints_both_addresses_clearly_labelled(self):
        code, out, err = run_tool("--words-file", self.words_file)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = {line.split()[0]: line for line in out.splitlines()}
        self.assertIn(VARIANT_ADDRESS, lines["VARIANT"])
        self.assertIn(STANDARD_ADDRESS, lines["STANDARD"])

    def test_private_keys_are_never_printed_without_show_key(self):
        for argv in (["--words-file", self.words_file],
                     ["--words-file", self.words_file, "--show-key"],
                     ["--words-file", self.words_file, "--sign-transfer", STANDARD_ADDRESS, "1.5"],
                     ["--words-file", self.words_file, "--sign-transfer", STANDARD_ADDRESS, "1.5",
                      "--show-key"]):
            with self.subTest(argv=argv):
                code, out, _ = run_tool(*argv)
                self.assertEqual(code, 0)
                for secret in (self.wallet.variant_key.hex(), self.wallet.standard_key.hex()):
                    self.assertEqual(secret in out, "--show-key" in argv)
                self.assertEqual("WARNING: PRIVATE KEYS" in out, "--show-key" in argv)

    def test_expect_address(self):
        cases = [(VARIANT_ADDRESS, "MATCH", 0), (STANDARD_ADDRESS, "MATCH", 0),
                 ("QkUigUUNvCVLeJ3BwMSJETTsGqw4joT5k2", "NO MATCH", 1)]
        for address, verdict, expected_code in cases:
            with self.subTest(address=address):
                code, out, err = run_tool("--words-file", self.words_file, "--expect", address)
                self.assertEqual(code, expected_code)
                self.assertIn(verdict + ":", out)
        with contextlib.redirect_stderr(io.StringIO()):            # bad --expect = usage error
            with self.assertRaises(SystemExit) as caught:
                run_tool("--words-file", self.words_file, "--expect", "not-an-address")
        self.assertEqual(caught.exception.code, 2)

    def test_bad_phrase_reports_error_without_repeating_words(self):
        path = write_private_file(os.path.join(self.dir, "bad"), "abandon " * 12)
        code, out, err = run_tool("--words-file", path)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Checksum mismatch", err)
        self.assertNotIn("abandon", err)


# ------------------------------------------------------------------ hidden prompt


class HiddenPrompt(unittest.TestCase):
    def test_words_come_from_getpass(self):
        with mock.patch.object(tool.getpass, "getpass", return_value=PHRASE) as prompt:
            code, out, err = run_tool()
        self.assertEqual(prompt.call_count, 1)
        self.assertEqual(code, 0)
        self.assertIn(VARIANT_ADDRESS, out)
        self.assertNotIn("abandon", out + err)

    def test_backend_fallback_is_announced_on_stderr(self):
        with mock.patch.object(tool.getpass, "getpass", return_value=PHRASE), \
                mock.patch.object(tool, "_NaclSigningKey", None), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = tool.main([])
        self.assertEqual(code, 0)
        self.assertIn(VARIANT_ADDRESS, out.getvalue())
        self.assertEqual(err.getvalue(), FALLBACK_NOTE)

    def test_refuses_when_getpass_would_echo(self):
        def echoing_getpass(_prompt, *args, **kwargs):
            warnings.warn("Password input may be echoed", tool.getpass.GetPassWarning)
            return PHRASE

        with mock.patch.object(tool.getpass, "getpass", echoing_getpass):
            code, out, err = run_tool()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("will not be read from a pipe", err)
        self.assertNotIn("abandon", err)

    @staticmethod
    def _read_until(fd, needle, timeout=20.0):
        data = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not (needle and needle in data):
            if not select.select([fd], [], [], 0.25)[0]:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:                                        # EIO: child closed the tty
                break
            if not chunk:
                break
            data += chunk
        return data

    def test_on_a_real_terminal_the_words_are_not_echoed(self):
        pid, master = pty.fork()
        if pid == 0:                                               # child: tool on a new pty
            try:
                os.execv(sys.executable, [sys.executable, TOOL])
            finally:
                os._exit(127)
        output = b""
        try:
            self.assertTrue(self._read_until(master, b"input hidden"), "no prompt appeared")
            os.write(master, (PHRASE + "\n").encode())
            output = self._read_until(master, None)
            _, status = os.waitpid(pid, 0)
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
            os.close(master)
        text = output.decode("utf-8", "replace")
        self.assertNotIn("abandon", text)                          # nothing echoed back
        self.assertIn(VARIANT_ADDRESS, text)
        self.assertEqual(status, 0)


# ------------------------------------------------------------------ mode (c): sign transfer


class SignTransfer(WithWordsFile):
    def signed(self, amount="1.5", to=STANDARD_ADDRESS):
        code, out, err = run_tool("--words-file", self.words_file, "--sign-transfer", to, amount)
        self.assertEqual((code, err), (0, ""))
        return extract_body(out), out

    def test_body_fields_names_and_encodings(self):
        body, _ = self.signed()
        self.assertEqual(list(body), BODY_KEYS)
        self.assertEqual(body["from"], VARIANT_ADDRESS)
        self.assertEqual(body["to"], STANDARD_ADDRESS)
        self.assertEqual(body["amount"], 1.5)
        self.assertEqual(body["public_key"], self.wallet.variant_public_key.hex())
        self.assertEqual(len(bytes.fromhex(body["signature"])), 64)
        message = ("%s%s%d" % (VARIANT_ADDRESS, STANDARD_ADDRESS, 150000000)).encode("ascii")
        self.assertEqual(bytes.fromhex(body["message"]), message)

    @requires_node_and_nacl
    def test_signature_verifies_with_the_node_and_fails_for_any_other_message(self):
        body, _ = self.signed("1.5")
        public_key = bytes.fromhex(body["public_key"])
        signature = bytes.fromhex(body["signature"])
        message = bytes.fromhex(body["message"])
        self.assertTrue(node.verify_signature(public_key, message, signature))
        for different in (message + b"0", message.replace(b"150000000", b"150000001"),
                          message.replace(STANDARD_ADDRESS.encode(), VARIANT_ADDRESS.encode()),
                          message[:-1]):
            with self.subTest(message=different):
                self.assertFalse(node.verify_signature(public_key, different, signature))
        self.assertFalse(node.verify_signature(self.wallet.standard_public_key, message, signature))

    @requires_node_and_nacl
    def test_passes_every_check_in_the_node_send_handler(self):
        body, _ = self.signed("0.00000001")
        # Literally what testnet.py's /api/v1/send branch does before building the transaction.
        from_addr, to_addr = body.get("from", ""), body.get("to", "")
        amount_qz = float(body.get("amount", 0))
        pub_key = bytes.fromhex(body.get("public_key", ""))
        sig = bytes.fromhex(body.get("signature", ""))
        amount_sats = int(amount_qz * 1e8)
        self.assertEqual(node.public_key_to_address(pub_key), from_addr)
        msg = ("%s%s%s" % (from_addr, to_addr, amount_sats)).encode()
        self.assertEqual(bytes.fromhex(body.get("message", "")), msg)
        self.assertTrue(node.verify_signature(pub_key, msg, sig))

    def test_output_is_a_warning_a_body_and_a_curl_command(self):
        body, out = self.signed()
        self.assertIn("WARNING", out)
        self.assertIn("moves coins on the chain", out)
        self.assertIn("curl -sS -X POST 'http://127.0.0.1:21100/api/v1/send'", out)
        self.assertIn("--data-binary @- <<'QUARTZ_SEND_BODY'", out)
        heredoc = out.split("<<'QUARTZ_SEND_BODY'\n", 1)[1].split("\nQUARTZ_SEND_BODY", 1)[0]
        self.assertEqual(json.loads(heredoc), body)

    def test_amount_is_parsed_exactly_and_survives_the_node_float_arithmetic(self):
        for amount, sats in (("1.5", 150000000), ("0.00000001", 1), ("0.25", 25000000),
                             ("2.30", 230000000), ("12", 1200000000)):
            if not tool.sendable_sats(sats):
                continue
            with self.subTest(amount=amount):
                body, _ = self.signed(amount)
                self.assertEqual(tool.node_amount_sats(body["amount"]), sats)
                self.assertTrue(bytes.fromhex(body["message"]).endswith(str(sats).encode()))
        for amount, sats in (("0.29", 28999999), ("2.3", 229999999)):
            with self.subTest(amount=amount):                     # node would read one sat less
                self.assertEqual(tool.node_amount_sats(float(amount)), sats)
                code, out, err = run_tool("--words-file", self.words_file,
                                          "--sign-transfer", STANDARD_ADDRESS, amount)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("Nothing was signed", err)
                self.assertIn("would get %d sats instead of %d" % (sats, sats + 1), err)
                hint = err.split("exactly are ", 1)[1]
                suggestions = re.findall(r"\d+\.\d+", hint)
                self.assertEqual(len(suggestions), 2)                # one below, one above
                for suggestion in suggestions:
                    suggested = tool.parse_amount_qz(suggestion)[0]
                    self.assertTrue(tool.sendable_sats(suggested))
                    self.assertLess(abs(suggested - sats), 64)

    def test_invalid_amounts_and_destinations_are_refused(self):
        key, pub = self.wallet.variant_key, self.wallet.variant_public_key
        for amount in ("", "0", "-1", "1e-5", "1.123456789", "abc", "1,5", "NaN", "1 QZ"):
            with self.subTest(amount=amount):
                with self.assertRaises(tool.RecoveryError):
                    tool.build_send_request(VARIANT_ADDRESS, STANDARD_ADDRESS, amount, key, pub)
        for to in ("", "not-an-address", STANDARD_ADDRESS[:-1] + "X", STANDARD_ADDRESS + "1"):
            with self.subTest(to=to):
                with self.assertRaises(tool.RecoveryError):
                    tool.build_send_request(VARIANT_ADDRESS, to, "1.5", key, pub)
                code, out, _ = run_tool("--words-file", self.words_file,
                                        "--sign-transfer", to, "1.5")
                self.assertEqual((code, out), (1, ""))
        with self.assertRaises(tool.RecoveryError):             # key must hash to the sender
            tool.build_send_request(VARIANT_ADDRESS, STANDARD_ADDRESS, "1.5", key,
                                    self.wallet.standard_public_key)

    def test_only_the_variant_key_signs(self):
        body, _ = self.signed()
        expected = tool.ed25519_sign(self.wallet.variant_key, bytes.fromhex(body["message"]))
        self.assertEqual(body["signature"], expected.hex())
        self.assertNotEqual(body["signature"],
                            tool.ed25519_sign(self.wallet.standard_key,
                                              bytes.fromhex(body["message"])).hex())

    def test_bad_to_or_amount_is_refused_before_the_words_are_asked_for(self):
        for to, amount in ((STANDARD_ADDRESS, "0.29"), ("bad-address", "1.5"),
                           (STANDARD_ADDRESS, "1.123456789")):
            with self.subTest(to=to, amount=amount):
                with mock.patch.object(tool.getpass, "getpass") as prompt:
                    code, out, err = run_tool("--sign-transfer", to, amount)
                self.assertEqual((code, out, prompt.call_count), (1, "", 0))
                self.assertIn("Nothing was signed", err)


# ------------------------------------------------------------------ signature backend


class SignatureBackend(unittest.TestCase):
    def nacl(self):
        try:
            from nacl.signing import SigningKey
        except ImportError:
            self.skipTest("PyNaCl not installed")
        return SigningKey

    def test_pynacl_is_used_when_available(self):
        self.assertIs(tool._NaclSigningKey, self.nacl())

    def test_pure_python_ed25519_matches_pynacl_byte_for_byte(self):
        signing_key = self.nacl()
        rng = random.Random(20261227)
        seeds = [tool.Wallet(tool.parse_phrase(PHRASE)).variant_key]
        seeds += [bytes(rng.randrange(256) for _ in range(32)) for _ in range(4)]
        for seed in seeds:
            reference = signing_key(seed)
            self.assertEqual(tool._pure_public_key(seed), bytes(reference.verify_key))
            for message in (b"", b"Quartz", bytes(rng.randrange(256) for _ in range(139))):
                with self.subTest(seed=seed.hex(), length=len(message)):
                    self.assertEqual(tool._pure_sign(seed, message),
                                     reference.sign(message).signature)

    @requires_node_and_nacl
    def test_fallback_backend_passes_the_same_checks_end_to_end(self):
        with tempfile.TemporaryDirectory(prefix="qz-recover-test-") as tmp:
            words_file = write_private_file(os.path.join(tmp, "words.txt"), PHRASE)
            with mock.patch.object(tool, "_NaclSigningKey", None):
                self.assertEqual(run_tool("--test-vector")[0], 0)
                code, out, err = run_tool("--words-file", words_file, "--sign-transfer",
                                          STANDARD_ADDRESS, "1.5")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        body = extract_body(out)
        self.assertTrue(node.verify_signature(bytes.fromhex(body["public_key"]),
                                              bytes.fromhex(body["message"]),
                                              bytes.fromhex(body["signature"])))


# ------------------------------------------------------------------ mode (a) and hygiene


class TestVectorMode(unittest.TestCase):
    def test_passes_with_exit_status_zero(self):
        code, out, err = run_tool("--test-vector")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(VARIANT_ADDRESS, out)
        self.assertIn(STANDARD_ADDRESS, out)
        self.assertIn("SELF-TEST PASSED", out)

    def test_exits_non_zero_when_an_address_differs(self):
        with mock.patch.dict(tool.REFERENCE_ADDRESSES, {"variant": "Q" * 34}):
            self.assertEqual(run_tool("--test-vector")[0], 1)
        with mock.patch.dict(tool.REFERENCE_ADDRESSES, {"standard": "R" * 34}):
            self.assertEqual(run_tool("--test-vector")[0], 1)

    def test_subprocess_exit_status_and_option_exclusivity(self):
        result = subprocess.run([sys.executable, TOOL, "--test-vector"], capture_output=True,
                                text=True, timeout=60)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        for argv in (["--test-vector", "--show-key"], ["--test-vector", "--words-file", "x"],
                     ["--node-url", "http://a b"], ["--node-url", "ftp://x"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    tool.main(argv)
                self.assertEqual(caught.exception.code, 2)


class NeverTouchesNetworkOrDisk(unittest.TestCase):
    WRAPPER = textwrap.dedent("""
        import runpy, socket, sys
        def blocked(*args, **kwargs):
            raise AssertionError("network access attempted")
        for name in ("socket", "socketpair", "create_connection", "getaddrinfo",
                     "gethostbyname", "gethostbyaddr"):
            setattr(socket, name, blocked)
        script = sys.argv[1]
        sys.argv = [script] + sys.argv[2:]
        runpy.run_path(script, run_name="__main__")
    """)

    def run_blocked(self, *argv, cwd):
        return subprocess.run([sys.executable, "-c", self.WRAPPER, TOOL, *argv],
                              capture_output=True, text=True, timeout=120, cwd=cwd)

    def test_every_mode_runs_with_sockets_blocked_and_writes_nothing(self):
        with tempfile.TemporaryDirectory(prefix="qz-recover-test-") as tmp:
            words_file = write_private_file(os.path.join(tmp, "words.txt"), PHRASE + "\n")
            for argv in (["--test-vector"], ["--words-file", words_file],
                         ["--words-file", words_file, "--show-key"],
                         ["--words-file", words_file, "--sign-transfer", STANDARD_ADDRESS, "1.5"]):
                with self.subTest(argv=argv):
                    before = sorted(os.listdir(tmp))
                    result = self.run_blocked(*argv, cwd=tmp)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("network access attempted", result.stderr)
                    self.assertEqual(sorted(os.listdir(tmp)), before)

    def test_source_imports_nothing_that_can_reach_the_network(self):
        with open(TOOL, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for item in ast.walk(tree):
            if isinstance(item, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in item.names)
            elif isinstance(item, ast.ImportFrom) and item.module:
                imported.add(item.module.split(".")[0])
        self.assertEqual(imported, {"__future__", "argparse", "getpass", "hashlib", "hmac", "json",
                                    "os", "re", "stat", "struct", "sys", "unicodedata", "warnings",
                                    "nacl"})


if __name__ == "__main__":
    unittest.main()
