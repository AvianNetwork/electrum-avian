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


if __name__ == '__main__':
    unittest.main()
