"""receive_history_callback() must not be quadratic in history length.

It used to test membership of each old entry against `hist`, which is a list:

    for tx_hash, height in old_hist.items():
        if (tx_hash, height) not in hist:

That is O(len(old_hist) * len(hist)). A wallet with ~15k transactions on one
address spent over a second of blocking CPU there per history response, on
the event loop and holding self.lock, so every other network task stalled
behind it. Being quadratic, it degrades as the square of wallet size.

The correctness tests pin the behaviour the fix must preserve; the timing
test is deliberately loose, sized so that the quadratic version misses it by
more than an order of magnitude rather than by a hair.

The second loop in the same method was worse. The server resends an
address's entire history whenever it changes, and that loop re-ran
add_transaction() over all of it every time:

    for tx_hash, tx_height in hist:
        ...
        self.add_transaction(tx, allow_unrelated=True, is_new=False)

On the same wallet that is ~15k calls per new payout, each one re-parsing
the transaction's scripts and re-hashing them to scripthashes, and it left
gaps of 8-16 seconds in the log with the event loop blocked throughout:

    7.98 | synchronizer | receiving history RXt29... 15287
   24.57 | address_synchronizer | ...:1 is non-deterministic

add_transaction() is re-run on purpose -- "a transaction may need to be
added several times, if our list of addresses has increased" -- but its
writes are a function of the transaction and of which addresses are ours, so
with an unchanged address set it writes the same values back. It is now
skipped for a transaction already in the address's history, as long as no
address has become ours since that history was last processed in full.

Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
which this fork does not define.
"""
import os
import random
import shutil
import tempfile
import time
import unittest

SEED = 'bitter grass shiver impose acquire brush forget axis eager alone wine silver'


def _fake_hist(n, *, seed=0):
    rng = random.Random(seed)
    return [(''.join(rng.choices('0123456789abcdef', k=64)), rng.randint(1, 5_000_000))
            for _ in range(n)]


class TestReceiveHistoryCallback(unittest.TestCase):

    def setUp(self):
        from electrum import util
        from electrum.simple_config import SimpleConfig
        from electrum.wallet import restore_wallet_from_text
        self.tmp = tempfile.mkdtemp(prefix='avn-adbperf-')
        self.loop, self._stop, self._thread = util.create_and_start_event_loop()
        config = SimpleConfig({'electrum_path': self.tmp, 'offline': True})
        d = restore_wallet_from_text(SEED, path=os.path.join(self.tmp, 'w'),
                                     config=config)
        self.wallet = d['wallet']
        self.adb = self.wallet.adb
        self.addr = self.wallet.get_receiving_addresses()[0]

    def _seed_old_history(self, hist):
        """Make get_address_history() report `hist` for self.addr.

        It is built from adb._history_local, which is normally filled by
        add_transaction() as real transactions arrive. Constructing thousands
        of real transactions here would test the transaction machinery rather
        than this loop, so the two structures it reads are seeded directly.
        """
        self.adb._history_local[self.addr] = {tx_hash for tx_hash, _ in hist}
        for tx_hash, height in hist:
            self.adb.add_unverified_or_unconfirmed_tx(tx_hash, height)

    def tearDown(self):
        try:
            self.loop.call_soon_threadsafe(self._stop.set_result, 1)
            self._thread.join(timeout=5)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_history_is_stored(self):
        hist = _fake_hist(50)
        self.adb.receive_history_callback(self.addr, hist, {})
        self.assertEqual(dict(hist), dict(self.adb.db.get_addr_history(self.addr)))

    def test_dropped_txs_are_made_local(self):
        """The loop's actual job: anything gone from the new history is unpinned."""
        hist = _fake_hist(50)
        self._seed_old_history(hist)
        self.assertEqual(len(hist), len(self.adb.get_address_history(self.addr)))
        for tx_hash, _ in hist:
            self.assertIn(tx_hash, self.adb.unverified_tx)

        kept, dropped = hist[:30], hist[30:]
        self.adb.receive_history_callback(self.addr, kept, {})
        for tx_hash, _ in kept:
            self.assertIn(tx_hash, self.adb.unverified_tx)
        for tx_hash, _ in dropped:
            self.assertNotIn(tx_hash, self.adb.unverified_tx)

    def test_changed_height_counts_as_dropped_then_readded(self):
        """Membership is on the (tx_hash, height) pair, not the txid alone."""
        hist = _fake_hist(20)
        self._seed_old_history(hist)
        tx_hash, old_height = hist[0]
        moved = [(tx_hash, old_height + 1)] + hist[1:]
        self.adb.receive_history_callback(self.addr, moved, {})
        self.assertEqual(old_height + 1,
                         dict(self.adb.db.get_addr_history(self.addr))[tx_hash])

    def test_not_quadratic_in_history_length(self):
        n = 40_000
        hist = _fake_hist(n, seed=1)
        self._seed_old_history(hist)

        # replace a tenth of it, so the dropped-tx branch does real work
        new_hist = hist[: n * 9 // 10] + _fake_hist(n // 10, seed=2)
        t0 = time.perf_counter()
        self.adb.receive_history_callback(self.addr, new_hist, {})
        elapsed = time.perf_counter() - t0

        # quadratic takes ~9s here, linear a few hundredths of a second
        self.assertLess(
            elapsed, 3.0,
            f'receive_history_callback took {elapsed:.2f}s for {n} entries; '
            f'it is probably quadratic in history length again')


class TestHistoryIsNotReprocessed(unittest.TestCase):
    """add_transaction() must not be re-run over the whole history each time."""

    def setUp(self):
        from electrum import util
        from electrum.simple_config import SimpleConfig
        from electrum.wallet import restore_wallet_from_text
        self.tmp = tempfile.mkdtemp(prefix='avn-adbreproc-')
        self.loop, self._stop, self._thread = util.create_and_start_event_loop()
        config = SimpleConfig({'electrum_path': self.tmp, 'offline': True})
        d = restore_wallet_from_text(SEED, path=os.path.join(self.tmp, 'w'),
                                     config=config)
        self.wallet = d['wallet']
        self.adb = self.wallet.adb
        self.addr = self.wallet.get_receiving_addresses()[0]
        self.added = []

    def tearDown(self):
        try:
            self.loop.call_soon_threadsafe(self._stop.set_result, 1)
            self._thread.join(timeout=5)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _arm(self, hist):
        """Make every tx of `hist` look known, and count the re-adds.

        Seeding _history_local is what makes get_address_history() -- the
        `old_hist` the skip is decided against -- report these txids, exactly
        as a real add_transaction() would have done via
        _add_tx_to_local_history.
        """
        txs = {tx_hash: f'tx:{tx_hash}' for tx_hash, _ in hist}
        self.adb.db.get_transaction = lambda h: txs.get(h)
        self.adb._history_local[self.addr] = set(txs)
        for tx_hash, height in hist:
            self.adb.add_unverified_or_unconfirmed_tx(tx_hash, height)
        self.adb.add_transaction = self._count_add

    def _count_add(self, tx, **kwargs):
        self.added.append(tx)
        return True

    def _deliver(self, hist):
        self.added.clear()
        self.adb.receive_history_callback(self.addr, hist, {})
        return len(self.added)

    def test_first_response_processes_everything(self):
        hist = _fake_hist(20)
        self._arm(hist)
        self.assertEqual(20, self._deliver(hist))

    def test_unchanged_response_processes_nothing(self):
        hist = _fake_hist(20)
        self._arm(hist)
        self._deliver(hist)
        self.assertEqual(0, self._deliver(hist),
                         'the whole history was re-added for no new information')

    def test_only_the_new_transaction_is_processed(self):
        hist = _fake_hist(20)
        self._arm(hist)
        self._deliver(hist)
        new_tx = ('ab' * 32, 5_000_001)
        grown = hist + [new_tx]
        # the new tx is in the db but not yet in this address's local history
        self.adb.db.get_transaction = (
            lambda h, _known=dict([(t, f'tx:{t}') for t, _ in grown]): _known.get(h))
        self.assertEqual(1, self._deliver(grown))
        self.assertEqual([f'tx:{new_tx[0]}'], self.added)

    def test_a_new_address_forces_a_full_pass(self):
        """That is the documented reason add_transaction is re-run at all."""
        hist = _fake_hist(20)
        self._arm(hist)
        self._deliver(hist)
        self.assertEqual(0, self._deliver(hist))
        self.adb.add_address('RXt29uFKBr8RnyUqyp7m71S4DXPtauYyXm')
        self.assertEqual(20, self._deliver(hist),
                         'a grown address set means add_transaction can learn '
                         'more about transactions we already hold')

    def test_re_adding_a_known_address_does_not_force_a_pass(self):
        hist = _fake_hist(20)
        self._arm(hist)
        self._deliver(hist)
        self.adb.add_address(self.addr)  # already ours
        self.assertEqual(0, self._deliver(hist))

    def test_load_local_history_forces_a_full_pass(self):
        hist = _fake_hist(20)
        self._arm(hist)
        self._deliver(hist)
        self.adb.load_local_history()
        self._arm(hist)  # load_local_history() wiped _history_local
        self.assertEqual(20, self._deliver(hist))

    def test_height_change_is_still_reported(self):
        """Skipping the re-add must not skip the height-changed callback."""
        from electrum import util
        hist = _fake_hist(10)
        self._arm(hist)
        self._deliver(hist)
        seen = []

        def on_height_changed(*args):
            seen.append(args)

        util.register_callback(on_height_changed, ['adb_tx_height_changed'])
        try:
            tx_hash, height = hist[0]
            moved = [(tx_hash, height + 7)] + hist[1:]
            self.assertEqual(0, self._deliver(moved))
            # the callback is fired on the event loop; give it a moment
            for _ in range(50):
                if seen:
                    break
                time.sleep(0.02)
            self.assertTrue(seen, 'adb_tx_height_changed was not fired')
            self.assertEqual(height + 7, seen[0][-1])
        finally:
            util.unregister_callback(on_height_changed)

    def test_dropped_txs_are_still_unpinned(self):
        """The first loop must keep working alongside the skip."""
        hist = _fake_hist(20)
        self._arm(hist)
        self._deliver(hist)
        kept, dropped = hist[:12], hist[12:]
        self._deliver(kept)
        for tx_hash, _ in dropped:
            self.assertNotIn(tx_hash, self.adb.unverified_tx)

    def test_large_history_is_cheap_the_second_time(self):
        n = 15_287  # the reported wallet
        hist = _fake_hist(n, seed=3)
        self._arm(hist)
        self._deliver(hist)
        t0 = time.perf_counter()
        count = self._deliver(hist)
        elapsed = time.perf_counter() - t0
        self.assertEqual(0, count)
        self.assertLess(elapsed, 3.0,
                        f'an unchanged {n}-entry history took {elapsed:.2f}s')


if __name__ == '__main__':
    unittest.main()
