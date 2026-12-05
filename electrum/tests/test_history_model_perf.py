"""HistoryModel.refresh() must not cost a second of GUI thread per call.

On a 15,161-transaction wallet, refresh() measured 2.00s, of which
get_full_history was only 0.47s. The remaining 1.5s was HistorySortModel
re-sorting every row: QSortFilterProxyModel calls lessThan() O(n log n)
times, each doing two sourceModel().data(idx, ROLE_SORT_ORDER) round-trips
into HistoryNode.get_data_for_role.

get_data_for_role answered ROLE_SORT_ORDER only after running its whole
preamble -- including a tx_status_cache lookup that always missed, so every
one of those ~400k calls built a TxMinedInfo and called wallet.get_tx_status()
-- and then built an eight-entry dict of every column's sort key to return
one of them. No sort key uses the status, so all of that was waste.

The cache always missed because get_data_for_role looks it up by bare txid:

    status, status_str = self.model.tx_status_cache[tx_hash]

while refresh() filled it keyed (txid, asset). The same mismatch made
update_tx_mined_status() a silent no-op on every call, so a transaction
becoming verified never updated its row until the next full refresh.

Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
which this fork does not define.
"""
import os
import sys
import time
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QModelIndex, Qt
from PyQt5.QtWidgets import QApplication

from electrum.logging import Logger
from electrum.util import OrderedDictWithIndex, Satoshis, TxMinedInfo, timestamp_to_datetime
from electrum.wallet import Abstract_Wallet
from electrum.gui.qt.custom_model import CustomModel
from electrum.gui.qt.history_list import (
    HistoryModel, HistoryNode, HistorySortModel, HistoryColumns, ROLE_SORT_ORDER)

_app = None


def setUpModule():
    global _app
    _app = QApplication.instance() or QApplication(sys.argv[:1])


class _StubDB:
    def get_transaction(self, txid):
        return None


class _StubADB:
    def get_local_height(self):
        return 5_451_600

    def get_tx_fee(self, txid):
        return None

    def is_coinbase_tx(self, tx_hash):
        return False


class _StubWallet:
    db = _StubDB()
    adb = _StubADB()
    config = None
    # the real implementation: that is the call the dead cache was repeating
    get_tx_status = Abstract_Wallet.get_tx_status


class _StubWindow:
    def __init__(self):
        self.wallet = _StubWallet()

    def format_amount(self, *args, **kwargs):
        return ''


def make_transactions(n, *, assets=(None,)):
    """n*len(assets) tx_items keyed (txid, asset), as get_full_history returns."""
    d = OrderedDictWithIndex()
    for i in range(n):
        txid = f'{i:064x}'
        conf = (i % 500) + 1
        ts = 1600000000 + i * 60
        for asset in assets:
            item = {
                'txid': txid, 'fee_sat': 2260, 'height': 5_000_000 + i,
                'confirmations': conf, 'timestamp': ts, 'monotonic_timestamp': ts,
                'incoming': True, 'asset': asset,
                'bc_value': Satoshis(1_234_500 + i),
                'bc_balance': Satoshis(10 ** 9 + i),
                'balance': Satoshis(10 ** 9 + i),
                'date': timestamp_to_datetime(ts), 'label': '',
                'txpos_in_block': i % 40, 'offcolor': bool(i % 2),
            }
            item['value'] = item['bc_value']
            d[(txid, asset)] = item
    d._recalc_index()
    return d


def make_model(transactions):
    """A HistoryModel with its rows built, without an ElectrumWindow."""
    model = HistoryModel.__new__(HistoryModel)
    CustomModel.__init__(model, None, len(HistoryColumns))
    Logger.__init__(model)
    model.window = _StubWindow()
    model.view = None
    model.transactions = transactions
    model.tx_status_cache = {}
    from collections import defaultdict
    model.txid_to_keys = defaultdict(list)
    model._root = HistoryNode(model, None)
    for tx_item in transactions.values():
        model._root.addChild(HistoryNode(model, tx_item))
    return model


def fill_caches(model):
    """The tail of refresh(), which is what populates both caches."""
    model.tx_status_cache.clear()
    model.txid_to_keys.clear()
    for key, tx_item in model.transactions.items():
        txid = key[0]
        model.txid_to_keys[txid].append(key)
        if txid not in model.tx_status_cache:
            tmi = model._tx_mined_info_from_tx_item(tx_item)
            model.tx_status_cache[txid] = model.window.wallet.get_tx_status(txid, tmi)


class TestSortKey(unittest.TestCase):
    """get_sort_key must return what the old inline dict returned."""

    def setUp(self):
        self.transactions = make_transactions(3)
        self.model = make_model(self.transactions)

    def _key(self, row, col):
        idx = self.model.index(row, col, QModelIndex())
        return self.model.data(idx, ROLE_SORT_ORDER).value()

    def test_status_is_negated_row(self):
        # the sort proxy uses this to reproduce get_full_history's own order
        for row in range(3):
            self.assertEqual(-row, self._key(row, HistoryColumns.STATUS))

    def test_each_column_key(self):
        tx_item = self.transactions.value_from_pos(1)
        cases = {
            HistoryColumns.DESCRIPTION: tx_item['label'],
            # .get('asset', '') -> None, because the key is present and None;
            # the '' default only applies to a tx_item without the key at all
            HistoryColumns.ASSET: None,
            HistoryColumns.AMOUNT: tx_item['bc_value'].value,
            HistoryColumns.BALANCE: tx_item['balance'].value,
            HistoryColumns.FIAT_VALUE: None,
            HistoryColumns.FIAT_ACQ_PRICE: None,
            HistoryColumns.FIAT_CAP_GAINS: None,
            HistoryColumns.TXID: tx_item['txid'],
            HistoryColumns.SHORT_ID: f"{tx_item['height']}x{tx_item['txpos_in_block']}",
        }
        for col, expected in cases.items():
            self.assertEqual(expected, self._key(1, col), msg=f'column {col!r}')

    def test_every_column_has_a_key(self):
        """The old code indexed a dict holding all ten columns."""
        for col in HistoryColumns:
            self.model.index(0, col, QModelIndex())  # must not raise

    def test_short_id_is_none_without_txpos(self):
        tx_item = self.transactions.value_from_pos(0)
        tx_item['txpos_in_block'] = None
        self.assertIsNone(self._key(0, HistoryColumns.SHORT_ID))
        tx_item['txpos_in_block'] = -1
        self.assertIsNone(self._key(0, HistoryColumns.SHORT_ID))

    def test_sort_key_does_not_consult_tx_status(self):
        """No sort key needs the status, so the sort must not price it in."""
        calls = []
        orig = _StubWallet.get_tx_status

        def counting(wallet_self, tx_hash, tx_mined_info):
            calls.append(tx_hash)
            return orig(wallet_self, tx_hash, tx_mined_info)

        self.model.window.wallet.get_tx_status = counting.__get__(
            self.model.window.wallet)
        self.model.tx_status_cache.clear()  # empty: a lookup would have to fall back
        for col in HistoryColumns:
            for row in range(3):
                self._key(row, col)
        self.assertEqual([], calls)


class TestStatusCacheKeys(unittest.TestCase):
    """The cache must be keyed the way get_data_for_role reads it."""

    def test_cache_is_hit_by_bare_txid(self):
        transactions = make_transactions(50)
        model = make_model(transactions)
        fill_caches(model)
        for (txid, asset) in transactions.keys():
            self.assertIn(txid, model.tx_status_cache,
                          'get_data_for_role looks the status up by bare txid')

    def test_display_role_does_not_recompute_status(self):
        transactions = make_transactions(20)
        model = make_model(transactions)
        fill_caches(model)
        calls = []
        orig = _StubWallet.get_tx_status

        def counting(wallet_self, tx_hash, tx_mined_info):
            calls.append(tx_hash)
            return orig(wallet_self, tx_hash, tx_mined_info)

        model.window.wallet.get_tx_status = counting.__get__(model.window.wallet)
        for row in range(20):
            idx = model.index(row, HistoryColumns.STATUS, QModelIndex())
            model.data(idx, Qt.DisplayRole)
        self.assertEqual([], calls, 'painting a row must come out of the cache')

    def test_one_txid_many_assets_shares_one_status(self):
        transactions = make_transactions(5, assets=(None, 'ASSETA', 'ASSETB'))
        model = make_model(transactions)
        fill_caches(model)
        self.assertEqual(15, len(transactions))
        self.assertEqual(5, len(model.tx_status_cache),
                         'get_tx_status depends on the tx, not on the asset row')
        for txid, keys in model.txid_to_keys.items():
            self.assertEqual(3, len(keys))


class TestUpdateTxMinedStatus(unittest.TestCase):
    """It used to look up a bare txid in a dict keyed (txid, asset)."""

    def test_updates_the_row(self):
        transactions = make_transactions(10)
        model = make_model(transactions)
        fill_caches(model)
        txid = f'{3:064x}'
        tmi = TxMinedInfo(height=5_400_000, conf=7, timestamp=1700000000, txpos=12)
        model.update_tx_mined_status(txid, tmi)
        tx_item = transactions[(txid, None)]
        self.assertEqual(7, tx_item['confirmations'])
        self.assertEqual(1700000000, tx_item['timestamp'])
        self.assertEqual(12, tx_item['txpos_in_block'])
        self.assertEqual(timestamp_to_datetime(1700000000), tx_item['date'])

    def test_updates_every_asset_row_of_the_txid(self):
        transactions = make_transactions(4, assets=(None, 'ASSETA', 'ASSETB'))
        model = make_model(transactions)
        fill_caches(model)
        txid = f'{2:064x}'
        tmi = TxMinedInfo(height=5_400_000, conf=9, timestamp=1700000001, txpos=3)
        model.update_tx_mined_status(txid, tmi)
        for asset in (None, 'ASSETA', 'ASSETB'):
            self.assertEqual(9, transactions[(txid, asset)]['confirmations'],
                             f'row for asset {asset!r} was left stale')

    def test_emits_data_changed(self):
        transactions = make_transactions(10)
        model = make_model(transactions)
        fill_caches(model)
        seen = []
        model.dataChanged.connect(lambda tl, br, *a: seen.append(tl.row()))
        txid = f'{5:064x}'
        model.update_tx_mined_status(
            txid, TxMinedInfo(height=5_400_000, conf=2, timestamp=1700000002, txpos=1))
        self.assertEqual([transactions.pos_from_key((txid, None))], seen)

    def test_unknown_txid_is_ignored(self):
        model = make_model(make_transactions(5))
        fill_caches(model)
        model.update_tx_mined_status(
            'ff' * 32, TxMinedInfo(height=1, conf=1, timestamp=1, txpos=0))

    def test_refreshes_the_status_cache(self):
        transactions = make_transactions(10)
        model = make_model(transactions)
        fill_caches(model)
        txid = f'{4:064x}'
        before = model.tx_status_cache[txid]
        model.update_tx_mined_status(
            txid, TxMinedInfo(height=5_451_599, conf=1, timestamp=1700000003, txpos=0))
        self.assertNotEqual(before, model.tx_status_cache[txid])


class TestSortIsNotQuadraticallyExpensive(unittest.TestCase):

    def test_sorting_a_large_history_is_not_a_freeze(self):
        n = 15_161  # the wallet this was reported on
        transactions = make_transactions(n)
        model = make_model(transactions)
        fill_caches(model)
        model.beginInsertRows(QModelIndex(), 0, n - 1)
        model.endInsertRows()
        proxy = HistorySortModel(None)

        t0 = time.perf_counter()
        proxy.setSourceModel(model)
        proxy.sort(HistoryColumns.STATUS, Qt.AscendingOrder)
        proxy.rowCount(QModelIndex())
        for row in range(n):
            proxy.index(row, 0, QModelIndex())
        elapsed = time.perf_counter() - t0

        # ~1.39s before the fix, ~0.75s after, of which ~0.5s is the
        # unavoidable cost of a Python lessThan. Loose enough not to be
        # flaky on a slow machine, tight enough to catch a regression that
        # puts per-row work back on the sort path.
        self.assertLess(
            elapsed, 1.15,
            f'sorting {n} rows took {elapsed:.2f}s; the sort path has probably '
            f'picked up per-row work again (e.g. a tx_status_cache miss)')

    def test_sort_order_matches_get_full_history(self):
        """Ascending STATUS reproduces get_full_history's order, reversed."""
        n = 40
        transactions = make_transactions(n)
        model = make_model(transactions)
        fill_caches(model)
        model.beginInsertRows(QModelIndex(), 0, n - 1)
        model.endInsertRows()
        proxy = HistorySortModel(None)
        proxy.setSourceModel(model)
        proxy.sort(HistoryColumns.STATUS, Qt.AscendingOrder)
        got = []
        for r in range(n):
            # a proxy index carries the proxy's own internal pointer, so it
            # has to be mapped back before the node can be read
            src = proxy.mapToSource(proxy.index(r, 0, QModelIndex()))
            got.append(src.internalPointer().get_data()['txid'])
        expected = [k[0] for k in transactions.keys()][::-1]
        self.assertEqual(expected, got)


class TestRefreshIsRateLimited(unittest.TestCase):

    def test_refresh_is_wrapped(self):
        """A >1s rebuild must not be runnable on every 500ms timer tick."""
        attr = '__refresh__RateLimiter'
        model = make_model(make_transactions(2))
        self.assertFalse(hasattr(model, attr))
        try:
            HistoryModel.refresh(model, 'test')
        except Exception:
            pass  # it will fail on the stubbed-out view; we only want the wrapper
        self.assertTrue(
            hasattr(model, attr),
            'HistoryModel.refresh is no longer rate-limited')


if __name__ == '__main__':
    unittest.main()
