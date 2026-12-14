"""get_tx_parents() must not walk the whole wallet to draw one UTXO row.

The GUI froze on a 15,161-transaction wallet right after it finished syncing.
The log gave it away: a get_full_history with no history-model refresh in
front of it, from wallet.py's own _last_full_history, and then nothing more.

Three things compounded in get_tx_parents:

  - the first call eagerly computed the ancestry of *every* confirmed
    transaction in the wallet, so rendering one row in the UTXO list (which
    only wants a parent count) started a 15k-transaction traversal;
  - get_addr_io(), which rebuilds its dicts by walking an address's whole
    history, was called once per input of every transaction reached;
  - "uncles" are every earlier spend from an address an input spends from,
    i.e. address reuse. This is a mining wallet whose 15,287 transactions are
    all on one address, so every spend had ~15k uncles, each recursed into
    and each merging its own ancestor dict into the caller's -- quadratic in
    time and in memory.

get_num_parents() is gated on is_up_to_date(), which is why the freeze waited
for "set_up_to_date: True", and clear_tx_parents_cache() runs on every added
transaction, so a wallet still receiving payouts could never finish.

The traversal is now iterative, memoises each transaction's own edges rather
than a copy of its whole ancestor set, caches get_addr_io per address, and is
bounded. The equivalence tests below pin the new implementation against the
original recursive algorithm on graphs small enough that no bound trips.

Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
which this fork does not define.
"""
import time
import unittest
from typing import Dict, List, Optional, Tuple

from electrum.wallet import Abstract_Wallet


# --------------------------------------------------------------------------
# a synthetic transaction graph, enough of one for get_tx_parents to walk
# --------------------------------------------------------------------------

class FakeOutpoint:
    def __init__(self, txid: str, out_idx: int):
        self._txid = txid
        self.out_idx = out_idx

    class _Hex:
        def __init__(self, txid):
            self._txid = txid

        def hex(self):
            return self._txid

    @property
    def txid(self):
        return self._Hex(self._txid)

    def to_str(self):
        return f'{self._txid}:{self.out_idx}'


class FakeTxin:
    def __init__(self, prev_txid, out_idx, address):
        self.prevout = FakeOutpoint(prev_txid, out_idx)
        self.address = address


class FakeTx:
    def __init__(self, txins):
        self._txins = txins

    def inputs(self):
        return self._txins


class FakeADB:
    """Serves get_transaction / get_txin_address / get_addr_io off a graph."""

    def __init__(self):
        self.txs = {}            # txid -> FakeTx
        self.heights = {}        # txid -> (height, pos)
        self.addr_io_calls = []  # every get_addr_io(addr), to count them
        self._sent = {}          # address -> prevout_str -> (txid, height, pos)

    def add_tx(self, txid, *, height, pos, spends):
        """spends: list of (prev_txid, out_idx, address_being_spent_from)."""
        self.txs[txid] = FakeTx([FakeTxin(p, i, a) for (p, i, a) in spends])
        self.heights[txid] = (height, pos)
        for (prev_txid, out_idx, address) in spends:
            self._sent.setdefault(address, {})[f'{prev_txid}:{out_idx}'] = (
                txid, height, pos)

    def get_transaction(self, txid):
        return self.txs.get(txid)

    def get_txin_address(self, txin):
        return txin.address

    def get_addr_io(self, address):
        # the real one rebuilds this by walking the address's whole history;
        # indexed here so the fake is not itself quadratic
        self.addr_io_calls.append(address)
        return {}, dict(self._sent.get(address, {}))


class FakeWallet:
    """Borrows the real methods; nothing else of a wallet is involved."""

    TX_PARENTS_MAX_NODES = Abstract_Wallet.TX_PARENTS_MAX_NODES
    TX_PARENTS_MAX_REUSE_SCAN = Abstract_Wallet.TX_PARENTS_MAX_REUSE_SCAN

    get_tx_parents = Abstract_Wallet.get_tx_parents
    get_num_parents = Abstract_Wallet.get_num_parents
    _get_tx_edges = Abstract_Wallet._get_tx_edges
    _get_addr_sent = Abstract_Wallet._get_addr_sent
    clear_tx_parents_cache = Abstract_Wallet.clear_tx_parents_cache

    def __init__(self, adb, history):
        import threading
        self.lock = threading.RLock()
        self.transaction_lock = threading.RLock()
        self.adb = adb
        self._history = history
        self._last_full_history = None
        self._full_history_cache = {}
        self._tx_parents_cache = {}
        self._addr_sent_cache = {}
        self._tx_parents_incomplete = set()
        self._num_parents = {}
        self._up_to_date = True

    def is_up_to_date(self):
        return self._up_to_date

    def get_full_history(self, fx=None, **kwargs):
        # keyed (txid, asset), as the real one is
        return {(txid, None): item for txid, item in self._history.items()}


# --------------------------------------------------------------------------
# the original algorithm, to pin equivalence against
# --------------------------------------------------------------------------

def reference_get_tx_parents(wallet, txid, cache=None):
    """get_tx_parents as it was before the rewrite.

    The whole-wallet prefetch loop is left out: it only warmed the cache, and
    the closure for a given txid does not depend on it.
    """
    if cache is None:
        cache = {}
    result = cache.get(txid, None)
    if result is not None:
        return result
    result = {}
    parents = []
    uncles = []
    tx = wallet.adb.get_transaction(txid)
    assert tx, f"cannot find {txid} in db"
    for i, txin in enumerate(tx.inputs()):
        _txid = txin.prevout.txid.hex()
        parents.append(_txid)
        addr = wallet.adb.get_txin_address(txin)
        if addr is None:
            continue
        received, sent = wallet.adb.get_addr_io(addr)
        if len(sent) > 1:
            my_txid, my_height, my_pos = sent[txin.prevout.to_str()]
            assert my_txid == txid
            for k, v in sent.items():
                if k != txin.prevout.to_str():
                    reuse_txid, reuse_height, reuse_pos = v
                    if reuse_height <= 0:
                        continue
                    if (reuse_height, reuse_pos) < (my_height, my_pos):
                        uncle_txid, uncle_index = k.split(':')
                        uncles.append(uncle_txid)
    for _txid in parents + uncles:
        if _txid in wallet._last_full_history.keys():
            result.update(reference_get_tx_parents(wallet, _txid, cache))
    result[txid] = parents, uncles
    cache[txid] = result
    return result


def normalise(result):
    """Compare as sets: the rewrite reaches nodes in a different order."""
    return {k: (sorted(v[0]), sorted(v[1])) for k, v in result.items()}


# --------------------------------------------------------------------------


def chain(n, *, reuse_address=False):
    """A chain of n transactions, each spending the previous one's output 0."""
    adb = FakeADB()
    history = {}
    for i in range(n):
        txid = f'{i:064x}'
        prev = f'{i - 1:064x}'
        addr = 'ADDR_SHARED' if reuse_address else f'ADDR{i}'
        adb.add_tx(txid, height=1000 + i, pos=1, spends=[(prev, 0, addr)])
        history[txid] = {'height': 1000 + i}
    return adb, history


class TestEquivalenceWithOriginal(unittest.TestCase):
    """Below the bounds the rewrite must agree with the old algorithm."""

    def _check(self, adb, history, txid):
        w_new = FakeWallet(adb, history)
        got = w_new.get_tx_parents(txid)
        w_ref = FakeWallet(adb, history)
        w_ref._last_full_history = {k[0]: v for k, v in w_ref.get_full_history().items()}
        want = reference_get_tx_parents(w_ref, txid)
        self.assertEqual(normalise(want), normalise(got))
        return got

    def test_linear_chain(self):
        adb, history = chain(30)
        got = self._check(adb, history, f'{29:064x}')
        # the chain plus the genesis-ish parent that is not in history
        self.assertEqual(30, len(got))

    def test_single_transaction(self):
        adb, history = chain(1)
        self._check(adb, history, f'{0:064x}')

    def test_address_reuse_produces_uncles(self):
        adb, history = chain(6, reuse_address=True)
        got = self._check(adb, history, f'{5:064x}')
        # One uncle per earlier spend from the shared address. Note the id
        # recorded is the txid of the output that spend consumed, not of the
        # spending transaction -- odd, but preserved from the original.
        self.assertEqual(5, len(got[f'{5:064x}'][1]))

    def test_diamond(self):
        """Two parents reaching a common ancestor must appear once."""
        adb = FakeADB()
        adb.add_tx('a' * 64, height=100, pos=0, spends=[('f' * 64, 0, 'A0')])
        adb.add_tx('b' * 64, height=101, pos=0, spends=[('a' * 64, 0, 'A1')])
        adb.add_tx('c' * 64, height=102, pos=0, spends=[('a' * 64, 1, 'A2')])
        adb.add_tx('d' * 64, height=103, pos=0,
                   spends=[('b' * 64, 0, 'A3'), ('c' * 64, 0, 'A4')])
        history = {t * 64: {'height': 100} for t in 'abcd'}
        got = self._check(adb, history, 'd' * 64)
        self.assertEqual({'a' * 64, 'b' * 64, 'c' * 64, 'd' * 64}, set(got))

    def test_multiple_inputs(self):
        adb = FakeADB()
        adb.add_tx('a' * 64, height=100, pos=0, spends=[('f' * 64, 0, 'A0')])
        adb.add_tx('b' * 64, height=100, pos=1, spends=[('e' * 64, 0, 'A1')])
        adb.add_tx('c' * 64, height=101, pos=0,
                   spends=[('a' * 64, 0, 'A2'), ('b' * 64, 0, 'A3')])
        history = {t * 64: {'height': 100} for t in 'abc'}
        got = self._check(adb, history, 'c' * 64)
        self.assertEqual(sorted(['a' * 64, 'b' * 64]), sorted(got['c' * 64][0]))

    def test_unmined_uncles_are_excluded(self):
        """reuse_height <= 0 means not yet mined, so ordering is unknown."""
        adb = FakeADB()
        adb.add_tx('a' * 64, height=0, pos=-1, spends=[('f' * 64, 0, 'SHARED')])
        adb.add_tx('b' * 64, height=500, pos=2, spends=[('f' * 64, 1, 'SHARED')])
        history = {'a' * 64: {'height': 0}, 'b' * 64: {'height': 500}}
        got = self._check(adb, history, 'b' * 64)
        self.assertEqual([], got['b' * 64][1])


class TestNoWholeWalletTraversal(unittest.TestCase):

    def test_one_call_does_not_touch_unrelated_transactions(self):
        """The old code computed every confirmed transaction's ancestry."""
        adb, history = chain(50)
        # 50 unrelated transactions on their own addresses
        for i in range(50, 100):
            txid = f'{i:064x}'
            adb.add_tx(txid, height=9000 + i, pos=0,
                       spends=[(f'{i + 1000:064x}', 0, f'OTHER{i}')])
            history[txid] = {'height': 9000 + i}
        wallet = FakeWallet(adb, history)
        wallet.get_tx_parents(f'{10:064x}')
        # the chain up to tx 10 only: 11 transactions
        self.assertEqual(11, len(wallet._tx_parents_cache))

    def test_get_addr_io_is_called_once_per_address(self):
        adb, history = chain(40, reuse_address=True)
        wallet = FakeWallet(adb, history)
        wallet.get_tx_parents(f'{39:064x}')
        self.assertEqual(['ADDR_SHARED'], adb.addr_io_calls,
                         'get_addr_io walks the whole address history; it must '
                         'not be called once per input')

    def test_cache_is_shared_between_calls(self):
        adb, history = chain(40)
        wallet = FakeWallet(adb, history)
        wallet.get_tx_parents(f'{39:064x}')
        calls_after_first = len(adb.addr_io_calls)
        wallet.get_tx_parents(f'{38:064x}')
        self.assertEqual(calls_after_first, len(adb.addr_io_calls))


class TestBounds(unittest.TestCase):

    def test_heavily_reused_address_is_not_scanned(self):
        n = 3000  # all on one address, as the reported wallet is
        adb, history = chain(n, reuse_address=True)
        wallet = FakeWallet(adb, history)
        txid = f'{n - 1:064x}'

        t0 = time.perf_counter()
        result = wallet.get_tx_parents(txid)
        elapsed = time.perf_counter() - t0

        # the old algorithm is O(n^2) here: ~9m uncle comparisons plus a fresh
        # get_addr_io per input, and it merged an O(n) dict per transaction
        self.assertLess(elapsed, 2.0,
                        f'took {elapsed:.2f}s for {n} spends from one address')
        self.assertIn(txid, wallet._tx_parents_incomplete)
        self.assertIsNone(wallet.get_num_parents(txid),
                          'a count we could not compute must read as unknown, '
                          'not as a wrong number')
        # the parent chain is still reported
        self.assertEqual([f'{n - 2:064x}'], result[txid][0])

    def test_reuse_is_scanned_below_the_threshold(self):
        n = 40
        adb, history = chain(n, reuse_address=True)
        wallet = FakeWallet(adb, history)
        txid = f'{n - 1:064x}'
        wallet.get_tx_parents(txid)
        self.assertNotIn(txid, wallet._tx_parents_incomplete)
        self.assertIsInstance(wallet.get_num_parents(txid), int)

    def test_node_budget_caps_a_long_chain(self):
        n = Abstract_Wallet.TX_PARENTS_MAX_NODES + 500
        adb, history = chain(n)
        wallet = FakeWallet(adb, history)
        txid = f'{n - 1:064x}'
        result = wallet.get_tx_parents(txid)
        self.assertEqual(Abstract_Wallet.TX_PARENTS_MAX_NODES, len(result))
        self.assertIn(txid, wallet._tx_parents_incomplete)
        self.assertIsNone(wallet.get_num_parents(txid))

    def test_deep_chain_does_not_hit_the_recursion_limit(self):
        """The old implementation recursed once per ancestor."""
        n = 5000
        adb, history = chain(n)
        wallet = FakeWallet(adb, history)
        result = wallet.get_tx_parents(f'{n - 1:064x}')
        self.assertEqual(n, len(result))


class TestCaching(unittest.TestCase):

    def test_num_parents_is_none_while_not_up_to_date(self):
        adb, history = chain(5)
        wallet = FakeWallet(adb, history)
        wallet._up_to_date = False
        self.assertIsNone(wallet.get_num_parents(f'{4:064x}'))

    def test_clear_drops_every_cache(self):
        adb, history = chain(3000, reuse_address=True)
        wallet = FakeWallet(adb, history)
        wallet.get_num_parents(f'{2999:064x}')
        self.assertTrue(wallet._tx_parents_cache)
        self.assertTrue(wallet._addr_sent_cache)
        self.assertTrue(wallet._tx_parents_incomplete)
        self.assertTrue(wallet._num_parents)
        wallet._full_history_cache['sentinel'] = object()
        wallet.clear_tx_parents_cache()
        self.assertFalse(wallet._full_history_cache)
        self.assertFalse(wallet._tx_parents_cache)
        self.assertFalse(wallet._addr_sent_cache)
        self.assertFalse(wallet._tx_parents_incomplete)
        self.assertFalse(wallet._num_parents)
        self.assertIsNone(wallet._last_full_history)

    def test_missing_requested_tx_still_asserts(self):
        adb, history = chain(3)
        wallet = FakeWallet(adb, history)
        with self.assertRaises(AssertionError):
            wallet.get_tx_parents('ab' * 32)

    def test_missing_ancestor_is_skipped(self):
        """An ancestor in history but not in the db used to crash the list."""
        adb, history = chain(5)
        history['ff' * 32] = {'height': 1}
        adb.txs[f'{4:064x}'] = FakeTx(
            [FakeTxin('ff' * 32, 0, 'A'), FakeTxin(f'{3:064x}', 0, 'B')])
        wallet = FakeWallet(adb, history)
        result = wallet.get_tx_parents(f'{4:064x}')
        self.assertNotIn('ff' * 32, result)
        self.assertIn(f'{3:064x}', result)


if __name__ == '__main__':
    unittest.main()
