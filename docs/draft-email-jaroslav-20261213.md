# Draft email to Jaroslav — 2026-12-13 v3 plain-English (Norman sends; supersedes v2)

Subject: Quartz update — where we are after this week's push

Hi Jaroslav,

Quick update on everything since your controller work, plus a few things I'd like your input on.

**Your difficulty controller is now running the network — and it works.** We implemented it last week, tested it in the background for over ten hours first (it made sensible decisions the whole time), then turned it on. Yesterday we deliberately pushed the network so the difficulty climbed from 13 up to 15 and back down — it behaved exactly as your spec said it should, and the earlier wild swings are gone. It also now makes its decisions purely from the chain itself, no wall-clock time involved, so anyone replaying the chain from the start gets the same difficulty at every step. Two things from you when you have time: a review of the implementation (it's your design, so you're the right person to check it), and — the full Review 02 arrived this morning, thanks. We built from the earlier extract and it matches the spec. Your suggested test list at the end of the report is now our test plan.

**The big finding: about a quarter of all mined blocks lose a race.** We've been chasing a gap between the hashrate the fleet reports (~290 H/s) and what the chain actually sees (~185 H/s). The obvious suspect — boards wasting work on outdated templates — turned out to be a non-issue. The real cause: blocks arrive so fast that roughly one in four finds lands a second or two after another board already won the same round, and the loser gets thrown away. Over a 13-hour window that's 746 of 2,890 verified finds. This can't be fixed with node tweaks — it's how the mining rules behave at our current network size, and it should shrink on its own as the fleet grows. But before we write anything into the protocol, I'd like your read on the options: (a) accept it as normal small-fleet behavior, (b) give losing blocks some kind of partial credit (like Ethereum's uncle blocks), or (c) tag relayed work so losers are at least visible on-chain. Which feels right to you?

**Two bugs found and fixed along the way.** One was crashing the block-acceptance code a few times an hour and silently losing finds — worse, boards couldn't tell the difference between "you lost" and an error, so some believed they'd won when they hadn't. The other was a routing mistake that made gateway nodes forward the whole fleet list as if it were their own — that's why the network graph has been drawing your boards as if they hung off Norman's Pi. Both are fixed and tested. A nice surprise from the crash investigation: the boards are already relaying each other's finds over ESP-NOW, more than seven copies per find — the mesh is quietly alive. Nodes now accept those relayed copies properly (the reward still goes to the board that did the work), and the network graph now draws the relay paths as dashed lines between boards.

**Also this week:** pay-to-pin went live — pay 10 QZ on-chain and a node stores your file on IPFS, with a working browser demo. A fix for on-chain messages that never confirmed since the mining handover — they confirm now. Governance basics are in place (decision log, change rules, the governance section of the roadmap). New firmware is published: v089.15 for the classic boards, v089.17 for the C3s, v089.18 with the boot fix.

**Firmware updates over WiFi are next.** The plan: every node hands out signed firmware updates to the boards it serves — including the main seed. A board only accepts updates signed with our release key, and if an update misbehaves the board falls back to the previous version automatically. Each board needs one final USB flash to set this up; after that, updates happen over the network. This is what makes your farm test practical — provisioning dozens of boards without touching each one.

**What I'd like from you, refreshed:**
- The formal second-node replay of the new chain — your streaming prototype is exactly the right vehicle. The fresh chain is small now, so it should replay fast; I'd like your writeup comparing tip, balances and transaction state against the official chain
- On your SQLite proposal from Review 01: yes for the replay, and yes as the seed of a second, independent node implementation later — but let's not swap the main node's storage engine mid-relaunch. That call belongs with the P3 client-diversity work; until then the prototype is the reference path for the storage track
- The eFuse check on a re-provisioned board (before/after, plus the coding-scheme read we flagged) — waiting on Norman's board to come back
- Farm provisioning and the first multi-device quarry when you're ready
- Your instinct on the orphan-race question above — it also feeds the reward math for the quarry economics discussion
- One open decision from your last review: regular encryption vs the quantum-safe option for messages. Can we pick a slot this week and settle it?

Chain snapshot: height ~6,900, 11 boards mining, ~290 H/s combined. All fixes are in the latest Pi bundle.

Cheers,
Norman
