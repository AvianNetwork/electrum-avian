"""A mining reward must not read as settled six confirmations in.

get_tx_status() ended with

    status = 3 + min(conf, 6)

which maps six or more confirmations to the "confirmed" tick, for every
transaction. A coinbase output cannot be spent until COINBASE_MATURITY (100)
blocks have passed, and get_balance()/get_utxos() already know that: they put
immature coins in a separate bucket and leave them out of mature_only
selection. So the history claimed a mining payout was settled while the
wallet itself would refuse to spend it -- visible side by side with Avian
Core, which runs its own icon over maturity.

The clock now runs over maturity for a coinbase, using the same stored
is_coinbase flag the balance code reads, so what the history shows and what
is spendable cannot drift apart.

Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
which this fork does not define.
"""
import unittest

from electrum import constants
from electrum.util import TxMinedInfo
from electrum.wallet import Abstract_Wallet
from electrum.gui.qt.history_list import TX_ICONS

MATURITY = constants.net.COINBASE_MATURITY


class _StubDB:
    def get_transaction(self, txid):
        return None


class _StubADB:
    def __init__(self, coinbase_txids=()):
        self.coinbase_txids = set(coinbase_txids)

    def get_local_height(self):
        return 5_451_600

    def get_tx_fee(self, txid):
        return None

    def is_coinbase_tx(self, tx_hash):
        return tx_hash in self.coinbase_txids


class _Wallet:
    get_tx_status = Abstract_Wallet.get_tx_status

    def __init__(self, coinbase_txids=()):
        self.db = _StubDB()
        self.adb = _StubADB(coinbase_txids)
        self.config = None


COINBASE = 'cb' * 32
ORDINARY = 'ab' * 32


def status_for(txid, conf, *, coinbase):
    wallet = _Wallet([COINBASE] if coinbase else [])
    tmi = TxMinedInfo(height=5_451_000, conf=conf, timestamp=1700000000)
    return wallet.get_tx_status(txid, tmi)


class TestCoinbaseMaturity(unittest.TestCase):

    def test_coinbase_is_not_confirmed_before_maturity(self):
        confirmed = TX_ICONS.index('confirmed.png')
        for conf in (1, 6, 7, 50, MATURITY - 1):
            status, _s = status_for(COINBASE, conf, coinbase=True)
            self.assertNotEqual(
                confirmed, status,
                f'a coinbase with {conf} confirmations is not spendable yet, '
                f'so it must not show as confirmed')

    def test_coinbase_is_confirmed_at_maturity(self):
        confirmed = TX_ICONS.index('confirmed.png')
        for conf in (MATURITY, MATURITY + 1, 10_000):
            status, _s = status_for(COINBASE, conf, coinbase=True)
            self.assertEqual(confirmed, status)

    def test_clock_advances_across_maturity(self):
        """It should move, not sit on one icon for a hundred blocks."""
        seen = [status_for(COINBASE, conf, coinbase=True)[0]
                for conf in range(1, MATURITY)]
        self.assertEqual(sorted(seen), seen, 'status must not go backwards')
        # the five clock faces, and only those
        self.assertEqual({4, 5, 6, 7, 8}, set(seen))

    def test_every_status_maps_to_an_icon(self):
        for conf in list(range(0, MATURITY + 3)) + [10_000]:
            for coinbase in (True, False):
                status, _s = status_for(
                    COINBASE if coinbase else ORDINARY, conf, coinbase=coinbase)
                self.assertIsInstance(status, int)
                self.assertTrue(0 <= status < len(TX_ICONS),
                                f'status {status} has no icon')

    def test_immature_is_said_so(self):
        _st, status_str = status_for(COINBASE, 5, coinbase=True)
        self.assertIn('immature', status_str)

    def test_mature_coinbase_says_nothing_extra(self):
        _st, status_str = status_for(COINBASE, MATURITY, coinbase=True)
        self.assertNotIn('immature', status_str)


class TestOrdinaryTransactionsAreUnchanged(unittest.TestCase):
    """The six-confirmation rule must still hold for everything else."""

    def test_matches_the_old_formula(self):
        for conf in list(range(1, 200)) + [10_000]:
            status, _s = status_for(ORDINARY, conf, coinbase=False)
            self.assertEqual(3 + min(conf, 6), status)

    def test_confirmed_at_six(self):
        confirmed = TX_ICONS.index('confirmed.png')
        self.assertEqual(confirmed, status_for(ORDINARY, 6, coinbase=False)[0])

    def test_unconfirmed_is_untouched(self):
        """conf == 0 returns before the coinbase branch is reached."""
        wallet = _Wallet([COINBASE])
        tmi = TxMinedInfo(height=0, conf=0, timestamp=None)
        status, status_str = wallet.get_tx_status(COINBASE, tmi)
        # the stub db holds no transaction, so this takes the early
        # "unknown" return rather than falling through to a TX_STATUS entry
        self.assertEqual(2, status)
        self.assertEqual('unknown', status_str)

    def test_no_coinbase_lookup_for_unconfirmed(self):
        """is_coinbase_tx hits the db, so it must stay off the conf==0 path."""
        wallet = _Wallet([COINBASE])
        calls = []
        wallet.adb.is_coinbase_tx = lambda h: calls.append(h) or True
        wallet.get_tx_status(COINBASE, TxMinedInfo(height=0, conf=0, timestamp=None))
        self.assertEqual([], calls)


if __name__ == '__main__':
    unittest.main()
