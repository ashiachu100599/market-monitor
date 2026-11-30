"""Quick offline tests for the alert rules (no Groww or Telegram needed).
Run: python test_rules.py
"""
import os
import tempfile
from datetime import datetime, timedelta

import monitor


def make():
    st = monitor.State(os.path.join(tempfile.mkdtemp(), "s.json"))
    return st, monitor.Rules(st)


def test_stoploss_and_target():
    st, r = make()
    st["levels"]["ICICIBANK"] = {"sl": 1300, "target": 1450}
    t = datetime(2026, 12, 1, 11, 0, tzinfo=monitor.IST)
    assert any("close to your stop-loss" in a for a in r.check("ICICIBANK", 1310, t))
    assert any("STOP-LOSS" in a for a in r.check("ICICIBANK", 1299, t + timedelta(seconds=5)))
    assert not any("STOP-LOSS" in a for a in r.check("ICICIBANK", 1295, t + timedelta(seconds=10)))
    assert any("TARGET" in a for a in r.check("ICICIBANK", 1451, t + timedelta(seconds=15)))


def test_fast_move():
    st, r = make()
    t = datetime(2026, 12, 1, 10, 0, tzinfo=monitor.IST)
    for i in range(0, 15 * 60, 5):
        assert r.check("SBIN", 800.0, t + timedelta(seconds=i)) == []
    alerts = r.check("SBIN", 815.0, t + timedelta(minutes=15))
    assert any("moved +1.88%" in a for a in alerts), alerts


def test_day_change_and_divergence():
    st, r = make()
    t = datetime(2026, 12, 1, 12, 0, tzinfo=monitor.IST)
    r.quotes["NIFTY"] = {"day_change_perc": 0.8}
    r.quotes["MARUTI"] = {"day_change_perc": -2.4, "ohlc": {"high": 13000, "low": 12600}}
    alerts = r.check("MARUTI", 12590, t)
    text = " | ".join(alerts)
    assert "down -2.40% today" in text
    assert "broke today's low" in text
    assert "moving against the market" in text
    assert r.check("MARUTI", 12590, t + timedelta(seconds=5)) == []


if __name__ == "__main__":
    test_stoploss_and_target()
    test_fast_move()
    test_day_change_and_divergence()
    print("All rule tests passed.")
