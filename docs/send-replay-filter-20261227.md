# `/api/v1/send` replay filter — design and obstacle (2026-12-27)

**Status: not implemented.** Deliberately left out of the node hygiene batch
(`fix/node-hygiene-batch-2026-12-27`). This note records the design that was
considered and the reason it was not forced in.

## The problem

A payment is signed over `from‖to‖amount_sats` and nothing else
(`reference-node/testnet.py`, handler `/api/v1/send`; block validation
rebuilds exactly that message in `quartz/consensus.py`). A captured signed
payment can therefore be POSTed again by anyone. An immediate replay is
refused ("Previous payment is still confirming"), because it would spend
the same pending inputs — but once the first transaction is mined, the
replay selects the sender's next UTXOs and is accepted. Repeated with the
block cadence it drains the sender, always to the same recipient.

## Interim filter that was considered

- **Key:** SHA-256(public_key ‖ signature) of every transaction the node
  accepts into its memory pool — recorded only after `mempool.add()`
  succeeds, never for a submission that fails validation.
- **Store:** append-only JSON-lines file under `DATA_DIR`, loaded at boot
  into an in-memory set, compacted once it passes 2 × CAP entries
  (ring of the newest CAP = 100 000).
- **Check:** after signature verification, before UTXO selection; a
  recorded key answers `409 already submitted`.
- **Size:** about 80 lines, no new dependencies.

## The obstacle

Ed25519 signing is deterministic (RFC 8032 — PyNaCl in the reference tools,
BouncyCastle `Ed25519Signer` in the Android wallet), and the signed message
contains no nonce, height, timestamp or outpoint. A legitimate second
payment of the same amount to the same recipient therefore carries a
**byte-identical signature**. At the node it is indistinguishable from a
replay: a filter that refuses recorded signatures also refuses legitimate
repeat payments — paying the same price twice would answer
"already submitted" — for as long as the first signature is retained. That
changes what the node accepts, which this batch was not allowed to do.

Further limits, even if that trade-off were accepted:

- **Per node.** A replay handed to another node or gateway is not in this
  node's record.
- **Bounded.** A replay older than the retained window passes.
- **Fragile.** Losing the file reopens the window.

## What a real fix needs

Something unique per payment inside the signed message: a client-chosen
nonce (or timestamp/height), carried on the wire and stored with the
transaction. That touches the node's intake check, the message
reconstruction in `consensus.py`, the Android wallet
(`SoftwareWallet.kt`), the firmware and the bridge tools — a protocol
change, not a node patch. Until then, an interim signature filter is a
product decision (block identical repeat payments or not), not a safe
hygiene fix.
