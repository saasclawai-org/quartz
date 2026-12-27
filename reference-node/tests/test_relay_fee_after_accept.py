"""Relay compensation is paid only for relayed finds the node accepted.

2026-12-27. The mesh-relay compensator pays 0.84 QZ per relayer per block
height from the node's relay edges. The node used to record an edge as soon
as a relayed find arrived, before accept_block, so rejected finds were paid.
These tests pin the helper and where it is called from; nothing here starts
a server or touches a chain."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import testnet  # noqa: E402


class _Chain:
    def __init__(self, height):
        self.blocks = [None] * height


FINDER = 'Qfinderfinderfinderfinderfinder01'
RELAYER = 'Qrelayerrelayerrelayerrelayer02'


def _only_edge(chain):
    edges = list(chain.relay_edges.values())
    assert len(edges) == 1, edges
    return edges[0]


def test_an_accepted_find_is_recorded_with_the_chain_height():
    chain = _Chain(17852)
    before = time.time()
    testnet._record_relay_edge(chain, FINDER, RELAYER)
    e = _only_edge(chain)
    assert (e['finder'], e['relayer'], e['count'], e['last_height']) == (FINDER, RELAYER, 1, 17852)
    assert before - 1 <= e['last_ts'] <= time.time() + 1


def test_each_further_accepted_find_counts_once_and_follows_the_height():
    chain = _Chain(17852)
    testnet._record_relay_edge(chain, FINDER, RELAYER)
    chain.blocks.append(None)
    testnet._record_relay_edge(chain, FINDER, RELAYER)
    e = _only_edge(chain)
    assert (e['count'], e['last_height']) == (2, 17853)


def test_another_relayer_gets_its_own_edge():
    chain = _Chain(5)
    testnet._record_relay_edge(chain, FINDER, RELAYER)
    testnet._record_relay_edge(chain, FINDER, 'Qotherotherotherotherotherother03')
    assert len(chain.relay_edges) == 2


def test_a_find_without_finder_or_relayer_records_nothing():
    chain = _Chain(5)
    testnet._record_relay_edge(chain, FINDER, RELAYER)
    snapshot = dict(chain.relay_edges)
    for finder, relayer in (('', RELAYER), (None, RELAYER), (FINDER, ''), (FINDER, None)):
        testnet._record_relay_edge(chain, finder, relayer)
    assert chain.relay_edges == snapshot
    bare = _Chain(5)
    testnet._record_relay_edge(bare, '', RELAYER)
    assert not hasattr(bare, 'relay_edges')


class _Broken:
    @property
    def blocks(self):
        raise RuntimeError('no chain')


def test_it_never_raises():
    testnet._record_relay_edge(_Broken(), FINDER, RELAYER)
    testnet._record_relay_edge(None, FINDER, RELAYER)


def test_the_node_records_an_edge_only_after_the_block_check():
    src = open(testnet.__file__, encoding='utf-8').read()
    check = src.index('self.chain.consensus.accept_block(')
    verdict = src.index('if not _is_valid:', check)
    accepted = src.index('# Mirror consensus state into the legacy chain view + persist', verdict)
    call = src.index('_record_relay_edge(self.chain', accepted)
    assert verdict < accepted < call
    assert src.count('_record_relay_edge(self.chain') == 1
    assert "_e['last_height'] = len(self.chain.blocks)" not in src
