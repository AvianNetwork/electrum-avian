"""get_full_history is cached, so every input to it must invalidate the cache.

The cache is worth having: adb.get_history walks each transaction's deltas and
then re-derives the whole balance as a sanity check, and more than one consumer
wants the result per update cycle. But a cache that outlives a change to what it
summarises does not crash -- it shows the user a wallet that is quietly out of
date, which is worse. So each test here changes one of the things an item is
built from and asserts the next call reflects it.

A test per input, rather than one broad test, so that a missed invalidation
names the input it missed.

Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
which this fork does not define.
"""
import os
import shutil
import tempfile
import unittest

SEED = 'bitter grass shiver impose acquire brush forget axis eager alone wine silver'


class FullHistoryCacheTestCase(unittest.TestCase):

    def setUp(self):
        from electrum import util
        from electrum.simple_config import SimpleConfig
        from electrum.wallet import restore_wallet_from_text
        self.tmp = tempfile.mkdtemp(prefix='avn-histcache-')
        self.loop, self._stop, self._thread = util.create_and_start_event_loop()
        config = SimpleConfig({'electrum_path': self.tmp, 'offline': True})
        d = restore_wallet_from_text(SEED, path=os.path.join(self.tmp, 'w'), config=config)
        self.wallet = d['wallet']
        self.adb = self.wallet.adb
        self.addr = self.wallet.get_receiving_addresses()[0]

    def tearDown(self):
        try:
            self.loop.call_soon_threadsafe(self._stop.set_result, 1)
            self._thread.join(timeout=5)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ----------------------------------------------------------

    def seed_history(self, entries):
        """Report `entries` as this address's history.

        Seeded directly, as test_address_synchronizer_perf does: building real
        transactions here would exercise the transaction machinery rather than
        the cache.
        """
        self.adb._history_local[self.addr] = {txid for txid, _ in entries}
        for txid, height in entries:
            self.adb.add_unverified_or_unconfirmed_tx(txid, height)
        self.wallet._invalidate_full_history_cache()

    def history_keys(self):
        return list(self.wallet.get_full_history().keys())

    def assert_cache_populated(self):
        self.assertTrue(self.wallet._full_history_cache,
                        'expected get_full_history to have cached something')

    # -- the cache does its job -------------------------------------------

    def test_a_second_call_is_served_from_cache(self):
        self.wallet.get_full_history()
        self.assert_cache_populated()

    def test_cached_result_is_a_copy_not_the_cached_object(self):
        """Consumers mutate what they get: the history model writes balances and
        confirmation counts into the items. If a hit handed back the cached
        object those writes would land in the cache, and HistoryModel.refresh's
        `transactions == self.transactions` would compare an object with
        itself and so never rebuild."""
        first = self.wallet.get_full_history()
        second = self.wallet.get_full_history()
        self.assertIsNot(first, second)
        self.assertEqual(first, second)
        if first:
            key = next(iter(first))
            self.assertIsNot(first[key], second[key])
            first[key]['balance'] = 'scribbled on'
            self.assertNotIn('balance', self.wallet.get_full_history()[key],
                             'a caller mutated the cache through its copy')

    def test_fiat_results_are_not_cached(self):
        """Fiat values go stale on a quote, not on a wallet change, and
        on_fx_history already forces a refresh for that."""
        self.wallet.get_full_history(None, include_fiat=True)
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_domain_is_part_of_the_key(self):
        self.wallet.get_full_history()
        self.wallet.get_full_history(onchain_domain=[self.addr])
        self.assertEqual(2, len(self.wallet._full_history_cache))

    # -- every input invalidates ------------------------------------------

    def test_a_hit_is_a_hit_and_an_invalidation_recomputes(self):
        """The contract the rest of these tests rest on: while the cache stands
        the work is not redone, and once it is dropped it is."""
        calls = []
        real_compute = self.wallet._compute_full_history

        def counting(*args, **kwargs):
            calls.append(1)
            return real_compute(*args, **kwargs)

        self.wallet._compute_full_history = counting
        self.wallet.get_full_history()
        self.assertEqual(1, len(calls))
        self.wallet.get_full_history()
        self.assertEqual(1, len(calls), 'the second call should have been a hit')
        self.wallet._invalidate_full_history_cache()
        self.wallet.get_full_history()
        self.assertEqual(2, len(calls), 'an invalidated cache must recompute')

    def test_invalidated_by_clear_tx_parents_cache(self):
        """The path a new or removed transaction takes: on_event_adb_added_tx
        and on_event_adb_removed_tx both go through here."""
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assert_cache_populated()
        self.wallet.clear_tx_parents_cache()
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_invalidated_by_a_new_block(self):
        """A block moves every mined transaction's confirmation count."""
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assert_cache_populated()
        self.wallet.on_event_blockchain_updated()
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_invalidated_by_verification(self):
        """Verification sets a transaction's height and timestamp, and so its
        position in the ordering."""
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assert_cache_populated()
        self.wallet.on_event_adb_added_verified_tx(self.adb, 'aa' * 32)
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_invalidated_by_unverification(self):
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assert_cache_populated()
        self.wallet.on_event_adb_removed_verified_tx(self.adb, 'aa' * 32)
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_invalidated_by_a_label_change(self):
        """get_onchain_history copies the label into every item it yields."""
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assert_cache_populated()
        self.assertTrue(self.wallet.set_label('aa' * 32, 'a new label'))
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_a_no_op_label_change_need_not_invalidate(self):
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assertFalse(self.wallet.set_label('aa' * 32, ''))
        self.assert_cache_populated()

    def test_invalidated_by_the_asset_blacklist(self):
        """The blacklist decides whether a row exists at all."""
        self.seed_history([('aa' * 32, 100)])
        self.wallet.get_full_history()
        self.assert_cache_populated()
        self.wallet.add_asset_regex_to_blacklist_for_asset('FLIGHTDECK')
        self.assertEqual({}, self.wallet._full_history_cache)

    def test_invalidating_also_drops_the_tx_parents_history(self):
        """_last_full_history is the same data under another name; letting one
        survive the other would reintroduce the staleness by the back door."""
        self.seed_history([('aa' * 32, 100)])
        self.wallet._last_full_history = {'stale': object()}
        self.wallet._invalidate_full_history_cache()
        self.assertIsNone(self.wallet._last_full_history)


if __name__ == '__main__':
    unittest.main()
