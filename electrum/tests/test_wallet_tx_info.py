"""get_tx_info() / can_sign() across every wallet type.

Both called a submarine-swap helper that the Lightning removal deleted:

    wallet.py:798   is_swap = bool(self.get_swap_by_claim_tx(tx))   # get_tx_info
    wallet.py:2506  if self.get_swap_by_claim_tx(tx):               # can_sign

get_tx_info() is what the transaction dialog calls, so the first one crashed
on any double-click in the history list. Neither is reachable by importing
the module or by building a wallet; they need a transaction passed in.

These run against each wallet type because the crash was reported on an
Imported_Wallet, and the wallet classes override enough of this path that
testing only the standard one would not have caught it.

Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
which this fork does not define.
"""
import os
import shutil
import tempfile
import unittest

SEED = 'bitter grass shiver impose acquire brush forget axis eager alone wine silver'
# standard test vector key; WIF_PREFIX here is 128, same as Bitcoin mainnet
PRIVKEY_HEX = '11' * 32
XPUB = ('zpub6nsHdRuY92FsMKdbn9BfjBCG6X8pyhCibNP6uDvpnw2cyrVhecvHRMa3Ne8kdJZxjx'
        'gwnpbHLkcR4bfnhHy6auHPJyDTQ3kianeuVLdkCYQ')


def _make_tx(addr: str):
    """An unsigned tx paying `addr`: enough to drive get_tx_info()/can_sign()."""
    from electrum.transaction import (
        PartialTransaction, PartialTxInput, PartialTxOutput, TxOutpoint)
    txin = PartialTxInput(prevout=TxOutpoint(txid=bytes(32), out_idx=0))
    txin._trusted_value_sats = 100_000
    txout = PartialTxOutput.from_address_and_value(addr, 50_000)
    return PartialTransaction.from_io([txin], [txout], locktime=0)


class TestWalletTxInfo(unittest.TestCase):

    def setUp(self):
        from electrum import util
        from electrum.simple_config import SimpleConfig
        self.tmp = tempfile.mkdtemp(prefix='avn-txinfo-')
        self.loop, self._stop_loop, self._loop_thread = util.create_and_start_event_loop()
        self.config = SimpleConfig({'electrum_path': self.tmp, 'offline': True})

    def tearDown(self):
        try:
            self.loop.call_soon_threadsafe(self._stop_loop.set_result, 1)
            self._loop_thread.join(timeout=5)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _restore(self, text, name):
        from electrum.wallet import restore_wallet_from_text
        d = restore_wallet_from_text(text, path=os.path.join(self.tmp, name),
                                     config=self.config)
        return d['wallet']

    def _check(self, wallet, *, expect_can_sign):
        addr = wallet.get_addresses()[0]
        tx = _make_tx(addr)
        # the two calls that raised AttributeError on a deleted swap helper
        info = wallet.get_tx_info(tx)
        self.assertIsNotNone(info)
        self.assertIs(wallet.can_sign(tx), expect_can_sign)
        # can_bump used to be `is_any_input_ismine or is_swap`; with swaps gone
        # it must not claim an unrelated tx is bumpable
        self.assertFalse(info.can_bump)

    def test_standard_wallet(self):
        self._check(self._restore(SEED, 'w_std'), expect_can_sign=False)

    def test_imported_privkey_wallet(self):
        from electrum import bitcoin
        wif = bitcoin.serialize_privkey(bytes.fromhex(PRIVKEY_HEX),
                                        compressed=True, txin_type='p2pkh')
        wallet = self._restore(wif, 'w_imported')
        self.assertEqual('Imported_Wallet', type(wallet).__name__)
        self._check(wallet, expect_can_sign=False)

    def test_imported_address_wallet(self):
        from electrum import bitcoin
        addr = bitcoin.public_key_to_p2pkh(
            __import__('electrum.ecc', fromlist=['ECPrivkey'])
            .ECPrivkey(bytes.fromhex(PRIVKEY_HEX)).get_public_key_bytes())
        wallet = self._restore(addr, 'w_addr')
        self.assertEqual('Imported_Wallet', type(wallet).__name__)
        self._check(wallet, expect_can_sign=False)

    def test_watchonly_wallet(self):
        self._check(self._restore(XPUB, 'w_watch'), expect_can_sign=False)


if __name__ == '__main__':
    unittest.main()
