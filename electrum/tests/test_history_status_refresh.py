"""The invariant HistoryModel.refresh_status relies on.

A new block changes nothing about which transactions a wallet holds or what
they moved -- only how deeply buried they are. HistoryModel.refresh_status
therefore re-reads confirmation counts in place instead of rebuilding the
model, and it skips any row already buried `settled_conf` deep on the grounds
that such a row can never be drawn differently again.

That shortcut is only sound if wallet.get_tx_status really is a fixed point
past that depth. These tests pin it, because if it ever stops being true the
history tab would quietly stop updating rows it should still be redrawing --
a wrong display, not a crash, and nothing else would notice.

The depth is max(6, COINBASE_MATURITY). Two branches have to settle by then:

    ordinary      status = 3 + min(conf, 6)                  settles at 6
    coinbase      status = 3 + min(1 + (conf*5)//maturity, 5) settles at
                  maturity, where it falls through to the ordinary branch and
                  drops its "immature" marker

Avian pays mining rewards, so on a mining wallet nearly every row is coinbase
and the second branch is the one that matters.
"""

import unittest

from electrum import constants
from electrum.util import TxMinedInfo
from electrum.wallet import Abstract_Wallet

from . import ElectrumTestCase


# The depth refresh_status treats as settled. Kept as its own expression rather
# than imported so that a change to the GUI's threshold shows up here as a
# failure instead of being silently adopted by the test.
SETTLED_CONF = max(6, constants.AvianMainnet.COINBASE_MATURITY)

A_TIMESTAMP = 1_600_000_000


class _FakeADB:
    def __init__(self, *, coinbase: bool):
        self._coinbase = coinbase

    def is_coinbase_tx(self, tx_hash):
        return self._coinbase

    def get_local_height(self):
        return 1_000_000


class _FakeWallet:
    """Just enough wallet for get_tx_status, which for conf > 0 needs only
    is_coinbase_tx and the network's COINBASE_MATURITY."""

    get_tx_status = Abstract_Wallet.get_tx_status

    def __init__(self, *, coinbase: bool):
        self.adb = _FakeADB(coinbase=coinbase)


def status_at(conf: int, *, coinbase: bool):
    wallet = _FakeWallet(coinbase=coinbase)
    tx_mined_info = TxMinedInfo(height=500_000, conf=conf, timestamp=A_TIMESTAMP)
    return wallet.get_tx_status('ff' * 32, tx_mined_info)


class TestStatusSettlesWithDepth(ElectrumTestCase):

    def test_maturity_is_what_the_threshold_assumes(self):
        # If Avian ever changed this, SETTLED_CONF moves with it, but the
        # reasoning in refresh_status is pinned to consensus.h either way.
        self.assertEqual(100, constants.AvianMainnet.COINBASE_MATURITY)
        self.assertEqual(100, SETTLED_CONF)

    def test_ordinary_status_is_fixed_past_settled_depth(self):
        settled = status_at(SETTLED_CONF, coinbase=False)
        for conf in (SETTLED_CONF + 1, SETTLED_CONF + 1000, 10_000_000):
            self.assertEqual(settled, status_at(conf, coinbase=False),
                             msg=f'ordinary status moved at conf={conf}')

    def test_coinbase_status_is_fixed_past_settled_depth(self):
        settled = status_at(SETTLED_CONF, coinbase=True)
        for conf in (SETTLED_CONF + 1, SETTLED_CONF + 1000, 10_000_000):
            self.assertEqual(settled, status_at(conf, coinbase=True),
                             msg=f'coinbase status moved at conf={conf}')

    def test_coinbase_and_ordinary_agree_once_settled(self):
        # Past maturity the coinbase branch is not taken at all, so the two
        # must be indistinguishable. This is what lets one threshold cover both.
        self.assertEqual(status_at(SETTLED_CONF, coinbase=False),
                         status_at(SETTLED_CONF, coinbase=True))

    def test_status_does_move_below_settled_depth(self):
        # The converse: the threshold must not be so low that it skips rows
        # that still change. A coinbase row is redrawn repeatedly on its way to
        # maturity, which is exactly the work refresh_status must still do.
        seen = {status_at(conf, coinbase=True) for conf in range(1, SETTLED_CONF)}
        self.assertGreater(len(seen), 1)

    def test_immature_marker_clears_exactly_at_maturity(self):
        maturity = constants.AvianMainnet.COINBASE_MATURITY
        self.assertIn('immature', status_at(maturity - 1, coinbase=True)[1])
        self.assertNotIn('immature', status_at(maturity, coinbase=True)[1])

    def test_settled_status_is_the_timestamp_not_a_countdown(self):
        # status >= 4 renders as the transaction's time, which is why a settled
        # row needs no redrawing: nothing in the string depends on the height.
        status, status_str = status_at(SETTLED_CONF, coinbase=True)
        self.assertGreaterEqual(status, 4)
        self.assertNotIn('immature', status_str)


if __name__ == '__main__':
    unittest.main()
