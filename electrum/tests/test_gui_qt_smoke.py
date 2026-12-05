"""Headless Qt smoke test: build a real ElectrumWindow and touch every tab.

This exists because two crashes shipped that neither `ast.parse` nor
`import` could see:

    request_list.py:  self.Columns.LN_RHASH      -> AttributeError
    main_window.py:   self.network.local_watchtower -> AttributeError

Both are attribute lookups resolved at call time, on an enum member and on
a Network instance. Importing the module does not execute either line; only
constructing the widgets does.

The Network object matters as much as the window: the watchtower bug hid
behind `if self.network and self.network.local_watchtower`, which
short-circuits whenever network is None, so an offline run never reaches it.
The network here is constructed but never start()ed, so nothing connects.

Note this test deliberately does not use ElectrumTestCase: that base class
calls constants.set_testnet(), which this fork does not define.
"""
import os
import shutil
import tempfile
import unittest

try:
    import PyQt5  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

# must be set before QApplication is constructed
if HAVE_QT and not os.environ.get('DISPLAY') and os.environ.get('QT_QPA_PLATFORM') is None:
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'

SEED = 'bitter grass shiver impose acquire brush forget axis eager alone wine silver'


def _make_tx(addr: str):
    """An unsigned tx paying `addr`, enough to drive get_tx_info()/can_sign()."""
    from electrum.transaction import (
        PartialTransaction, PartialTxInput, PartialTxOutput, TxOutpoint)
    txin = PartialTxInput(prevout=TxOutpoint(txid=bytes(32), out_idx=0))
    txin._trusted_value_sats = 100_000
    txout = PartialTxOutput.from_address_and_value(addr, 50_000)
    return PartialTransaction.from_io([txin], [txout], locktime=0)


@unittest.skipUnless(HAVE_QT, "PyQt5 not installed")
class TestQtGuiSmoke(unittest.TestCase):
    """One test: setup costs several seconds, so everything runs in sequence."""

    def test_window_builds_and_tabs_update(self):
        from electrum import util
        from electrum.simple_config import SimpleConfig
        from electrum.wallet import restore_wallet_from_text
        from electrum.plugin import Plugins
        from electrum.daemon import Daemon
        from electrum.network import Network
        from electrum.ipfs_db import IPFSDB

        tmp = tempfile.mkdtemp(prefix='avn-guismoke-')
        loop, stop_loop, loop_thread = util.create_and_start_event_loop()
        window = None
        gui = None
        try:
            config = SimpleConfig({'electrum_path': tmp, 'offline': True})
            # ElectrumWindow.__init__ raises a modal question if this is unset,
            # and a modal exec_() under the offscreen platform aborts.
            config.AUTOMATIC_CENTRALIZED_UPDATE_CHECKS = False

            plugins = Plugins(config, 'qt')
            daemon = Daemon(config, listen_jsonrpc=False)
            if daemon.network is None:
                daemon.network = Network(config, daemon=daemon)
            network = daemon.network

            if getattr(IPFSDB, '_instance', None) is None:
                IPFSDB.initialize(os.path.join(tmp, 'ipfs_db'),
                                  os.path.join(tmp, 'ipfs_raw'))

            d = restore_wallet_from_text(SEED, path=os.path.join(tmp, 'w1'),
                                         config=config)
            wallet = d['wallet']
            wallet.start_network(network)
            daemon.add_wallet(wallet)

            from electrum.gui.qt import ElectrumGui
            gui = ElectrumGui(config=config, daemon=daemon, plugins=plugins)

            errors = []

            def run_all():
                nonlocal window
                try:
                    # the path that raised AttributeError('LN_RHASH') and,
                    # via init_menubar(), AttributeError('local_watchtower')
                    window = gui._create_window_for_wallet(wallet)

                    window.history_list.update()
                    window.history_model.refresh('smoke')
                    window.address_list.update()
                    window.utxo_list.update()
                    window.receive_tab.request_list.update()
                    window.send_tab.invoice_list.update()
                    window.contact_list.update()
                    window.receive_tab.do_clear()
                    window.send_tab.do_clear()
                    window.update_status()
                    window.init_menubar()
                    window.receive_tab.request_list.set_visibility_of_columns()
                    window.update_console()

                    addr = wallet.get_receiving_addresses()[0]
                    wallet.create_request(amount_sat=10000, asset=None,
                                          message='smoke', exp_delay=86400,
                                          address=addr)
                    window.receive_tab.request_list.update()
                    window.receive_tab.update_current_request()

                    from electrum.gui.qt.settings_dialog import SettingsDialog
                    SettingsDialog(window, config)

                    # The tx dialog reaches wallet.get_tx_info(), which called a
                    # deleted swap helper; nothing above this line goes near it.
                    window.show_transaction(_make_tx(addr))

                    # listener bodies only run when the event fires
                    util.trigger_callback('wallet_updated', wallet)
                    util.trigger_callback('status')
                    util.trigger_callback('network_updated')
                    util.trigger_callback('blockchain_updated')
                    util.trigger_callback('on_quotes')
                    util.trigger_callback('on_history')
                    util.trigger_callback('fee_histogram')
                    util.trigger_callback('banner', 'smoke banner')
                    gui.app.processEvents()
                except Exception as e:  # noqa: BLE001 - reported below
                    errors.append(e)
                finally:
                    try:
                        if window is not None:
                            window.close()
                    except Exception:
                        pass
                    gui.app.quit()

            from PyQt5.QtCore import QTimer
            QTimer.singleShot(0, run_all)
            gui.app.exec_()

            if errors:
                raise errors[0]
            self.assertIsNotNone(window)
        finally:
            # the plugins thread calls on_stop(), which needs the asyncio loop,
            # so it has to wind down before the loop does
            try:
                plugins.stop()
                plugins.stopped_event.wait(5)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(stop_loop.set_result, 1)
                loop_thread.join(timeout=5)
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)
