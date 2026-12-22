import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import yaml
import pump_risk as rules
import storage
from pumpfun import PumpTrader, TradeError
from pump_replay import replay

M = "mintpump"
METRICS = dict(
    age_min=120,
    liq=45000,
    mcap=100000,
    vol_h1=60000,
    ch_m5=3,
    ch_h1=20,
    b1=100,
    b5=30,
    s5=15,
)
REPORT = dict(
    mint=M,
    rugged=False,
    token=dict(supply=1000, mintAuthority=None, freezeAuthority=None),
    creator="dev",
    creatorBalance=5,
    risks=[],
    topHolders=[dict(owner=str(i), pct=2) for i in range(12)],
)


class PumpTests(unittest.TestCase):
    def setUp(self):
        self.config = yaml.safe_load(Path("config.yaml").read_text())
        self.c = self.config["pump"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.enterContext(patch.object(storage, "DB", None))
        self.e = Mock(cfg=self.config)
        self.e.paused.return_value = False
        self.p = PumpTrader(self.e, rpc=Mock(), http=Mock())
        self.p._addr = "me"

    def test_legacy(self):
        self.c["mode"] = "live"
        self.assertEqual(self.p.mode, "paper")
        self.c["mode"] = "live_v2"
        self.assertEqual(self.p.mode, "live")

    def test_concentration(self):
        self.assertIsNone(rules.screen(REPORT, M, self.c))
        for r in (
            {},
            dict(REPORT, creatorBalance=70),
            dict(REPORT, rugged=True),
            dict(REPORT, topHolders=[dict(owner="same", pct=2)] * 12),
        ):
            self.assertTrue(rules.screen(r, M, self.c))

    def test_signal(self):
        self.assertIsNone(rules.signal(METRICS, self.c["auto"]))
        for d in (dict(liq=8000), dict(ch_h1=180), dict(s5=0), dict(vol_h1=1e8)):
            self.assertTrue(rules.signal(dict(METRICS, **d), self.c["auto"]))

    def test_budget(self):
        self.c["max_positions"] = 3
        self.assertIsNone(rules.budget(self.c, 0.01, {}, 0, True))
        self.assertTrue(rules.budget(self.c, 0.01, {"a": {"cost": 0.01}}, 0, True))
        self.assertTrue(rules.budget(self.c, 0.01, {}, -0.01, True))

    def test_partial_and_trail(self):
        p = self.p
        token=self.approval()
        with patch.object(p,'_screen',return_value=None):
            p.approve(token)
        pos = p.positions()[M]
        original = pos["cost"]
        for price in (1.30, 1.31):
            p._manage_one(
                "paper", M, p.positions()[M], {M: dict(price_sol=price)}, self.c
            )
            self.assertAlmostEqual(p.positions()[M]["cost"], original / 2)
        p._manage_one("paper", M, p.positions()[M], {M: dict(price_sol=1.1)}, self.c)
        self.assertFalse(p.positions())
        self.assertEqual(
            [r["event"] for r in storage.recent_trades()], ["TRAIL", "PARTIAL", "OPEN"]
        )
        self.assertAlmostEqual(p.paper_balance() - 1, p.day_pnl())
        p.rpc.send.assert_not_called()

    def test_database_outage(self):
        with patch.object(storage, "closed_trades", side_effect=RuntimeError):
            self.assertTrue(self.p.skip_reason(dict(mint=M, leader="auto")))

    def test_recovery(self):
        p = self.p
        intent = dict(
            action="buy",
            sig="sig",
            at=time.time(),
            context=dict(mint=M, leader="auto", sol=0),
        )
        storage.put("pump:pending", {M: intent})
        p.rpc.transaction.return_value = None
        p.reconcile()
        self.assertFalse(p.positions("live"))
        self.assertIn(M, storage.get("pump:pending"))
        tx = dict(
            transaction=dict(
                signatures=["sig"], message=dict(accountKeys=["me", "ata"])
            ),
            meta=dict(
                err=None,
                fee=5000,
                preBalances=[100000000, 0],
                postBalances=[78000000, 2000000],
                preTokenBalances=[],
                postTokenBalances=[
                    dict(
                        accountIndex=1,
                        owner="me",
                        mint=M,
                        uiTokenAmount=dict(amount="100", decimals=1),
                    )
                ],
            ),
        )
        p.rpc.transaction.return_value = tx
        p.reconcile()
        p.reconcile()
        self.assertEqual(len(storage.recent_trades()), 1)
        self.assertAlmostEqual(p.positions("live")[M]["cost"], 0.02)
        self.assertEqual(p.positions("live")[M]["tokens"], 10)
        self.assertFalse(storage.get("pump:pending"))
        p.rpc.send.assert_not_called()

    def test_duplicate(self):
        storage.put("pump:pending", {M: dict(sig="sig")})
        with self.assertRaises(TradeError):
            self.p._live_sell(M)
        self.p.http.post.assert_not_called()

    def test_creator_distribution(self):
        with patch("solana.is_address", return_value=True):
            self.p.rpc.signatures.return_value = [
                dict(signature="s", blockTime=time.time())
            ]
            self.p.rpc.transaction.return_value = dict(
                meta=dict(
                    preTokenBalances=[
                        dict(mint=M, owner="dev", uiTokenAmount=dict(amount="25"))
                    ],
                    postTokenBalances=[],
                )
            )
            self.assertTrue(self.p._creator_activity("dev", M))

    def test_missing_report(self):
        with patch("solana.is_address", return_value=True):
            self.p.http.get.return_value.status_code = 429
            self.assertTrue(self.p._screen(dict(mint=M)))
            self.p.http.post.assert_not_called()

    def test_live_partial_receipt(self):
        p = self.p
        p.positions("live")[M] = dict(
            tokens=10, cost=0.02, entry=0.002, symbol="m", opened=time.time()
        )
        storage.put(
            "pump:pending",
            {
                M: dict(
                    action="sell",
                    sig="s",
                    context=dict(reason="PARTIAL"),
                    at=time.time(),
                )
            },
        )

        def token(n):
            return [
                dict(
                    owner="me",
                    mint=M,
                    accountIndex=1,
                    uiTokenAmount=dict(amount=str(n), decimals=0),
                )
            ]

        p.rpc.transaction.return_value = dict(
            transaction=dict(signatures=["s"], message=dict(accountKeys=["me", "ata"])),
            meta=dict(
                err=None,
                fee=5000,
                preBalances=[78000000, 2000000],
                postBalances=[93000000, 2000000],
                preTokenBalances=token(10),
                postTokenBalances=token(5),
            ),
        )
        p.reconcile()
        p.reconcile()
        self.assertEqual(p.positions("live")[M]["tokens"], 5)
        self.assertAlmostEqual(storage.recent_trades()[0]["pnl_sol"], 0.005)
        p.rpc.send.assert_not_called()

    def approval(self):
        p=self.p
        p._offer(dict(mint=M, checked_mode='paper', checked=time.time(),
                      leader='auto', sol=0, price_sol=1))
        return p.review(p.opportunities()[0][0])[0]

    def test_scan_never_orders(self):
        p=self.p
        with patch.object(p,'_dex_list',return_value=[M]),patch.object(p,'token_info',return_value={
            M:dict(pair={},price_sol=1,liq=45000,symbol="Test")}),patch.object(p,'_metrics',return_value=METRICS),patch.object(p,'_screen',return_value=None),patch.object(p,'_buy') as buy:
            p.auto_scan(force=True)
            self.assertEqual(len(p.opportunities()),1)
            p.handle(dict(mint=M,leader='other',sol=1,type='buy'))
            buy.assert_not_called()
            self.assertFalse(p.positions())
            self.assertEqual(storage.get('pump:last_scan')['matched'],1)

    def test_approval_once(self):
        token=self.approval()
        with patch.object(self.p,'_screen',return_value=None):
            self.p.approve(token)
            self.p.approve(token)
        self.assertEqual(len(storage.recent_trades()),1)
        self.p.rpc.send.assert_not_called()

    def test_daily_loss_after_review(self):
        token=self.approval()
        with patch.object(self.p,'day_pnl',return_value=-.045257),patch.object(self.p,'_buy') as buy:
            self.assertIn('المخاطر',self.p.approve(token))
            buy.assert_not_called()

    def test_expired(self):
        token=self.approval()
        with patch('time.monotonic',return_value=1e12),patch.object(self.p,'_buy') as buy:
            self.p.approve(token)
            buy.assert_not_called()

    def test_amount_changed(self):
        token=self.approval()
        self.c['size_pct']=1
        with patch.object(self.p,'_screen',return_value=None),patch.object(self.p,'_buy') as buy:
            self.p.approve(token)
            buy.assert_not_called()

    def test_no_order_after_mode_change(self):
        token=self.approval()
        self.c['mode']='live_v2'
        with patch.object(self.p,'_buy') as buy:
            self.p.approve(token)
            buy.assert_not_called()

    def test_stale_quote(self):
        token=self.approval()
        with patch.object(self.p,'_screen',return_value='السعر تغير'):
            self.p.approve(token)
        self.assertFalse(self.p.positions())

    def test_trade_timeout(self):
        p = self.p
        p.rpc.simulate.return_value = dict(err=None, lamports_after=2000)
        p.rpc.send.return_value = "pending"
        p.rpc.confirm.return_value = (False, "timeout")
        p.rpc.transaction.return_value = None
        with (
            patch.object(p, "_key"),
            patch("solana.sign_tx", return_value=b"signed"),
            patch("solana.tx_signature", return_value="pending"),
        ):
            with self.assertRaises(TradeError):
                p._execute(b"x", 1000, 200, M, "sell", dict(reason="SL"))
            p.reconcile()
            with self.assertRaises(TradeError):
                p._live_sell(M)
        p.rpc.send.assert_called_once()
        self.assertIn(M, storage.get("pump:pending"))

    def test_replay(self):
        rows = [
            dict(ts=100000, mint=M, price=1, metrics=METRICS, report=REPORT),
            dict(ts=100003, mint=M, price=0.05),
        ]
        result = replay(rows, self.config)
        self.assertEqual(result["events"][-1]["event"], "SL")
        self.assertLess(result["realized_sol"], -0.028)
        with self.assertRaises(ValueError):
            replay(rows[::-1], self.config)


if __name__ == "__main__":
    unittest.main()
