# Quartz Decision Log

One line per protocol decision — date · what · why · consequence. Newest
first. Pre-git entries are reconstructed from code archaeology; rationale
marked unknown where lost.

## 2026-12-12

- consensus target design recorded — docs/CONSENSUS.md (PoW + PUF-attested hardware bound, heaviest-chain fork choice, work-rate controller, two-layer node registry) · Norman's directive into docs
- adaptive fee floor — fee = MIN_RELAY_FEE × serialized tx size + 50 margin, in /send + faucet · the flat 1000-sat fee rejected fragmented wallets (>8 inputs) · shipped (6823831)
- hardening sweep — messages/send rate limit (10/min + 60/hr per IP) + from/to caps + carrier queue cap 500; poison-tx eviction ported to the adopt-reject path; /send largest-first UTXO selection · flood/stall/fee-floor hardening from the bug sweep · shipped (fa09af5)
- message carriers attached to fleet-mined P1 templates · carriers never confirmed since the adopt flip (the attach lived only in the disabled seed-mining path) · shipped (380031d)
- faucet miner — quartz-faucet-miner.service, 25 H/s → faucet wallet · the dev fund is killed and the faucet had no income; bridge until PUF attestation changes mining economics · Norman's pick
- pay-to-pin service + web demo (payment → pin → receipt, on-chain anchor) · shipped

## Pre-git (rationale not recorded — reconstructed)

- dev fund killed — get_dev_fund_reward() stubbed "always 0" · rationale unknown · consequence: the faucet/dev wallet had no income and dried to 9.99996 QZ; required manual funding + the faucet miner (2026-12-12)
- testnet reset 2026-12-11 — fresh chain from block 0 (old chain archived at /srv/saasclaw/backups/quartz-testnet-archive-20261211) · legacy-balance mint removed; supply = 50 + 42×h from coinbase rewards only · Norman's call
