import threading
import time
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import QTimer

from electrum import bitcoin, constants
from electrum.fee_policy import FeePolicy
from electrum.i18n import _
from electrum.plugin import BasePlugin, hook
from electrum.transaction import PartialTxOutput
from electrum.util import format_satoshis

if TYPE_CHECKING:
    from electrum.gui.qt.main_window import ElectrumWindow
    from electrum.wallet import Abstract_Wallet


# ===========================================================================
# Settings (edit these)
# ===========================================================================

# Network this plugin operates on. Use "testnet" or "mainnet".
# (Use "testnet4" if you want to sweep on testnet4 instead.)
NETWORK = "mainnet"

# Sweep when the spendable balance is at least this amount, in LTC.
THRESHOLD_LTC = 200.25

# Destination address for each network.
# The mainnet address is the same witness program as the testnet address,
# re-encoded with the "ltc" prefix.
DESTINATIONS = {
    "testnet": "tltc1q93sq9c9ryy37esuxrxgv3fh2sg3rg5h7w79rqz",
    "testnet4": "tltc1q93sq9c9ryy37esuxrxgv3fh2sg3rg5h7w79rqz",
    "mainnet": "LRukauVeqrGtHbVCwLxPvZYaY4smi29wHt",
}

# ===========================================================================

THRESHOLD_SAT = int(round(THRESHOLD_LTC * 100_000_000))
DESTINATION = DESTINATIONS.get(NETWORK)
FEERATE_SAT_PER_KVB = 2000  # 2 sat/vbyte
POLL_INTERVAL_MS = 2000
RETRY_COOLDOWN_S = 60


class Plugin(BasePlugin):

    def __init__(self, parent, config, name):
        BasePlugin.__init__(self, parent, config, name)
        self._wallet: Optional['Abstract_Wallet'] = None
        self._window: Optional['ElectrumWindow'] = None
        self._timer: Optional[QTimer] = None
        self._busy = False
        self._last_attempt = 0.0
        self._pending_tx = None

    @hook
    def load_wallet(self, wallet: 'Abstract_Wallet', window: 'ElectrumWindow'):
        self._wallet = wallet
        self._window = window
        self._busy = False
        self._pending_tx = None
        if self._timer is None:
            self._timer = QTimer()
            self._timer.setInterval(POLL_INTERVAL_MS)
            self._timer.timeout.connect(self._maybe_sweep)
        self._timer.start()
        self.logger.info(
            f"autosweep enabled: network={NETWORK} destination={DESTINATION} "
            f"threshold={format_satoshis(THRESHOLD_SAT)} LTC")
        self._maybe_sweep()

    @hook
    def close_wallet(self, wallet: 'Abstract_Wallet'):
        if wallet is self._wallet:
            if self._timer is not None:
                self._timer.stop()
            self._wallet = None
            self._window = None

    def on_close(self):
        if self._timer is not None:
            self._timer.stop()

    def _maybe_sweep(self):
        wallet = self._wallet
        if wallet is None or self._busy:
            return
        if time.monotonic() - self._last_attempt < RETRY_COOLDOWN_S:
            return
        if self._pending_tx is not None:
            # Broadcast failed earlier (e.g. the parent tx had not propagated
            # yet). Retry the exact same, already signed transaction.
            self._last_attempt = time.monotonic()
            self._busy = True
            self._start_broadcast(wallet, self._pending_tx)
            return
        if constants.net.NET_NAME != NETWORK:
            return
        if DESTINATION is None:
            self.logger.error(f"autosweep: no destination configured for network {NETWORK!r}")
            return
        if not bitcoin.is_address(DESTINATION, net=constants.net):
            self.logger.error(
                f"autosweep: destination {DESTINATION!r} is not a {constants.net.NET_NAME} address")
            return
        network = wallet.network
        if network is None or not network.is_connected():
            return
        # The trigger condition is the spendable amount. We do not wait for the
        # wallet to be fully synced: as soon as Electrum considers the coins
        # spendable, sweep them.
        try:
            coins = list(wallet.get_spendable_coins())
        except Exception:
            self.logger.exception("autosweep: could not get spendable coins")
            return
        total = sum(coin.value_sats() for coin in coins)
        if total < THRESHOLD_SAT:
            return
        if wallet.is_watching_only():
            return
        if not wallet.is_unlocked():
            self.logger.info(
                "autosweep: spendable balance found, but wallet is locked; skipping")
            return
        self._last_attempt = time.monotonic()
        self._busy = True
        try:
            self._create_and_broadcast(wallet, coins, total)
        except Exception:
            self.logger.exception("autosweep: failed to create/sign transaction")
            self._busy = False

    def _create_and_broadcast(self, wallet: 'Abstract_Wallet', coins, total: int):
        outputs = [PartialTxOutput.from_address_and_value(DESTINATION, '!')]
        fee_policy = FeePolicy(f'feerate:{FEERATE_SAT_PER_KVB}')
        tx = wallet.make_unsigned_transaction(
            outputs=outputs,
            fee_policy=fee_policy,
            coins=coins,
            # Use locktime 0: make_unsigned_transaction() would otherwise use the
            # current chain height, which makes the tx non-final until the next
            # block and causes immediate broadcasts to be rejected.
            locktime=0,
        )
        wallet.sign_transaction(tx, wallet.get_unlocked_password())
        if not tx.is_complete():
            raise Exception("transaction is not complete after signing")
        if not wallet.adb.add_transaction(tx):
            raise Exception("could not add transaction to wallet")
        wallet.save_db()
        txid = tx.txid()
        amount_sat = sum(txout.value for txout in tx.outputs())
        self.logger.info(
            f"autosweep: created tx {txid} spending {total} sat, "
            f"sending {amount_sat} sat to {DESTINATION}")
        if self._window is not None:
            self._window.notify(
                _("Auto-sweep: sending {} LTC to {}").format(
                    format_satoshis(amount_sat), DESTINATION))
        self._pending_tx = tx
        self._start_broadcast(wallet, tx)

    def _start_broadcast(self, wallet: 'Abstract_Wallet', tx):
        threading.Thread(
            target=self._broadcast, args=(wallet, tx), daemon=True,
            name="autosweep-broadcast",
        ).start()

    def _broadcast(self, wallet: 'Abstract_Wallet', tx):
        txid = tx.txid()
        try:
            try:
                # Normal path: wallet.broadcast_transaction() goes through the
                # local mwebd/neutrino node in this Electrum-LTC fork.
                wallet.network.run_from_another_thread(wallet.broadcast_transaction(tx))
                self.logger.info(f"autosweep: broadcast ok (mwebd): {txid}")
            except Exception as e:
                # neutrino sometimes fails to get a getdata reply from its
                # peers ("no peers replied to inv message"), even though the
                # tx is valid. Fall back to the connected Electrum server,
                # which broadcasts through its own full node.
                self.logger.warning(
                    f"autosweep: mwebd broadcast failed ({e!r}); "
                    f"trying via electrum server")
                wallet.network.run_from_another_thread(
                    self._broadcast_via_server(wallet, tx))
                self.logger.info(f"autosweep: broadcast ok (server): {txid}")
            self._pending_tx = None
        except Exception:
            # Keep the tx pending so the polling timer retries it later.
            self.logger.exception(
                f"autosweep: broadcast failed, will retry: {txid}")
        finally:
            self._busy = False

    async def _broadcast_via_server(self, wallet: 'Abstract_Wallet', tx):
        interface = wallet.network.interface
        if interface is None or interface.session is None:
            raise Exception("not connected to an electrum server")
        raw_tx = tx.serialize()
        try:
            return await interface.session.send_request(
                'blockchain.transaction.broadcast', [raw_tx])
        except Exception:
            # A failed broadcast is not fatal if the server already knows the
            # tx (e.g. "txn-already-in-mempool" or it was mined meanwhile).
            try:
                known = await interface.session.send_request(
                    'blockchain.transaction.get', [tx.txid()])
            except Exception:
                known = None
            if known:
                return tx.txid()
            raise
