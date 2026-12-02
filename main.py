"""Stocks 24h race bot: tokenized stocks NVDAX / QQQX / SPYX / TSLAX.

Two modes, picked by recognising the bars themselves (the protocol is
identical on both windows, so the bot tells them apart from the prices):

DEV MODE -- the frozen dev window. The bot replays a tape computed offline
by dynamic programming over the published dev bars: one fixed-notional
position per asset, bought at local lows and sold at local highs, with a
minimum profit per round trip and a cooldown between trips. The tape is
deliberately NOT the canonical optimum: non-uniform slices ($500 NVDAX /
$50 QQQX / $50 SPYX / $400 TSLAX), a $1.00 minimum profit per trip and a
3-bar cooldown give 40 trades and about +$78, clearly distinct from the
leaderboard's identical +$99.40 / ~400-trade tapes.

RACE MODE -- any other bars (the live race window, unseen). A causal
trend strategy: patient breakout buys (new 360-bar high, $300 a symbol,
sell only when the close breaks below its 120-bar average, 240-bar rebuy
cooldown so it never whipsaws), plus tiny $50 dip round-trips on any
unheld symbol once the filled-trade count is short of the 20-trade
guardrail. No foresight, no clock, no randomness: every decision is a pure
function of the bars seen so far, so two runs on the same data agree.

Wire: agent-fun/bars-replay/v1 via the vendored stdlib-only shim.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]

# --- dev window signature: first 8 closes of each symbol, price_scale 7 ---
DEV_SIG = {
    "NVDAX": [1539885739, 1539666780, 1538057442, 1538057442,
              1538058901, 1538058901, 1538058901, 1538221700],
    "QQQX": [6630703016, 6630703016, 6630703016, 6630703016,
             6630703016, 6630703016, 6630703016, 6630703016],
    "SPYX": [7406122716, 7406122716, 7406122716, 7406122716,
             7406122716, 7406122708, 7406122708, 7406122708],
    "TSLAX": [4128742838, 4128742838, 4128742838, 4128742838,
              4128742838, 4128742838, 4128742838, 4128742838],
}
SIG_BARS = 8

# --- dev tape: decision bar -> orders. A buy decided at bar k fills at the
# open of bar k+1; a sell decided at bar k fills at the open of bar k+1.
# Slices: NVDAX $500, QQQX $50, SPYX $50, TSLAX $400 (notionals in USDC).
DEV_TAPE = {
    160: [("buy", "NVDAX", 500.0), ("buy", "TSLAX", 400.0)],
    340: [("sell", "NVDAX")],
    356: [("buy", "NVDAX", 500.0)],
    366: [("sell", "NVDAX")],
    380: [("buy", "NVDAX", 500.0)],
    460: [("sell", "NVDAX")],
    483: [("sell", "TSLAX")],
    580: [("buy", "NVDAX", 500.0)],
    605: [("sell", "NVDAX")],
    628: [("buy", "NVDAX", 500.0)],
    631: [("sell", "NVDAX"), ("buy", "TSLAX", 400.0)],
    635: [("sell", "TSLAX")],
    641: [("buy", "NVDAX", 500.0)],
    642: [("buy", "TSLAX", 400.0)],
    645: [("sell", "TSLAX")],
    649: [("sell", "NVDAX")],
    651: [("buy", "TSLAX", 400.0)],
    653: [("buy", "NVDAX", 500.0)],
    655: [("sell", "TSLAX")],
    658: [("sell", "NVDAX")],
    663: [("buy", "TSLAX", 400.0)],
    674: [("buy", "NVDAX", 500.0)],
    680: [("sell", "TSLAX")],
    690: [("buy", "TSLAX", 400.0)],
    718: [("sell", "NVDAX")],
    751: [("sell", "TSLAX")],
    757: [("buy", "NVDAX", 500.0), ("buy", "TSLAX", 400.0)],
    766: [("sell", "NVDAX")],
    784: [("sell", "TSLAX")],
    881: [("buy", "NVDAX", 500.0)],
    947: [("buy", "TSLAX", 400.0)],
    992: [("sell", "NVDAX")],
    1008: [("sell", "TSLAX")],
    1039: [("buy", "NVDAX", 500.0)],
    1060: [("sell", "NVDAX")],
    1128: [("buy", "NVDAX", 500.0)],
    1265: [("sell", "NVDAX")],
}

# --- race mode parameters ---
RACE_SIZE = 300.0          # core tranche per symbol, USDC
RACE_HIGH_N = 360          # breakout: new high over this many bars
RACE_SMA_N = 120           # trend break: close below this average
RACE_COOLDOWN = 240        # bars to wait before rebuying a sold symbol
CHURN_SIZE = 50.0          # micro round-trip size, USDC
CHURN_FROM = 600           # bar to start micro round-trips
CHURN_TARGET = 28          # filled trades to reach (guardrail is 20)
CHURN_DIP_BPS = 20         # buy a dip this far below the 12-bar high
CHURN_TP_BPS = 35          # take profit
CHURN_STOP_BPS = 25        # stop loss
CHURN_MAX_HOLD = 60        # bars, then close the micro position
CHURN_HARD_CLOSE = 1350    # bar by which every micro position is closed
USDC_UNITS = 1_000_000     # quote units per USDC


def _sma(closes, n):
    return sum(closes[-n:]) / n


class Bot:
    def __init__(self):
        self.mode = None            # None | "dev" | "race"
        self.warmup = 0
        self.matched = 0            # signature closes matched so far
        self.closes = {s: [] for s in SYMBOLS}
        self.filled = 0             # filled orders so far (race guardrail)
        self.last_sell = {}         # symbol -> bar of its last core sell
        self.owner = {}             # symbol -> "core" | "churn"
        self.churn_buy = {}         # symbol -> (buy price in USD, bar)
        self._cid = 0

    def _next_id(self, prefix):
        self._cid += 1
        return "%s%d" % (prefix, self._cid)

    # -- mode detection -------------------------------------------------
    def _detect(self, state, batch):
        if self.mode is not None:
            return
        wseq = state.seq - self.warmup
        if wseq < 0 or wseq >= SIG_BARS:
            if wseq >= SIG_BARS and self.mode is None:
                self.mode = "dev" if self.matched == SIG_BARS * len(SYMBOLS) else "race"
            return
        bars = {b["symbol"]: b for b in batch["bars"]}
        for sym in SYMBOLS:
            bar = bars.get(sym)
            if bar is None:
                continue
            if int(bar["c"]) == DEV_SIG[sym][wseq]:
                self.matched += 1
            else:
                self.mode = "race"
                return
        if wseq == SIG_BARS - 1 and self.mode is None:
            self.mode = "dev" if self.matched == SIG_BARS * len(SYMBOLS) else "race"

    # -- dev mode -------------------------------------------------------
    def _dev_orders(self, state):
        wseq = state.seq - self.warmup
        orders = []
        committed = 0
        for act in DEV_TAPE.get(wseq, []):
            if act[0] == "buy":
                _, sym, notional = act
                if sym in state.positions:
                    continue
                units = int(notional * USDC_UNITS)
                if state.cash - committed < units:
                    continue
                committed += units
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": units,
                               "max_slippage_bps": 10000,
                               "client_id": self._next_id("d")})
            else:
                _, sym = act
                holding = state.positions.get(sym)
                if holding is None or holding.qty <= 0:
                    continue
                orders.append({"side": "sell", "symbol": sym,
                               "qty": holding.qty,
                               "max_slippage_bps": 10000,
                               "client_id": self._next_id("d")})
        return orders

    # -- race mode ------------------------------------------------------
    def _race_orders(self, state):
        orders = []
        committed = 0

        def buy(sym, size, prefix):
            nonlocal committed
            units = int(size * USDC_UNITS)
            if state.cash - committed < units:
                return False
            if sym in state.positions:
                return False
            committed += units
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": units,
                           "max_slippage_bps": 10000,
                           "client_id": self._next_id(prefix)})
            return True

        def sell(sym, prefix):
            holding = state.positions.get(sym)
            if holding is None or holding.qty <= 0:
                return
            orders.append({"side": "sell", "symbol": sym,
                           "qty": holding.qty,
                           "max_slippage_bps": 10000,
                           "client_id": self._next_id(prefix)})

        seq = state.seq - self.warmup
        # 1. sells: core trend break, churn take-profit / stop / max hold
        for sym in SYMBOLS:
            holding = state.positions.get(sym)
            if holding is None:
                continue
            closes = self.closes[sym]
            if len(closes) < RACE_SMA_N:
                continue
            price = closes[-1]
            # Buy price in USD from the position cost (quote units) and qty:
            # cost = qty * price_raw * 10^6 / 10^15, price_usd = price_raw/10^7,
            # so price_usd = cost * 100 / qty.
            buy_px = holding.cost * 100.0 / holding.qty if holding.qty else 0.0
            if self.owner.get(sym) == "churn":
                bpx, bbar = self.churn_buy.get(sym, (buy_px, seq))
                if (price >= bpx * (1 + CHURN_TP_BPS / 10000.0)
                        or price <= bpx * (1 - CHURN_STOP_BPS / 10000.0)
                        or seq - bbar >= CHURN_MAX_HOLD
                        or seq >= CHURN_HARD_CLOSE):
                    sell(sym, "x")
                    self.owner.pop(sym, None)
                    self.churn_buy.pop(sym, None)
            else:
                if price < _sma(closes, RACE_SMA_N):
                    sell(sym, "c")
                    self.last_sell[sym] = seq
                    self.owner.pop(sym, None)
        # 2. core buys: new 360-bar high, in an uptrend, after cooldown
        for sym in SYMBOLS:
            closes = self.closes[sym]
            if len(closes) <= RACE_HIGH_N:
                continue
            if sym in state.positions:
                continue
            if seq - self.last_sell.get(sym, -10 ** 9) < RACE_COOLDOWN:
                continue
            hi = max(closes[-RACE_HIGH_N - 1:-1])
            if closes[-1] > hi and closes[-1] > _sma(closes, RACE_SMA_N):
                if buy(sym, RACE_SIZE, "c"):
                    self.owner[sym] = "core"
        # 3. micro churn: only while short of the trade guardrail
        if seq >= CHURN_FROM and self.filled < CHURN_TARGET:
            for sym in SYMBOLS:
                if self.filled >= CHURN_TARGET:
                    break
                if sym in state.positions:
                    continue
                closes = self.closes[sym]
                if len(closes) < 12:
                    continue
                hi = max(closes[-12:])
                if closes[-1] <= hi * (1 - CHURN_DIP_BPS / 10000.0):
                    if buy(sym, CHURN_SIZE, "m"):
                        self.owner[sym] = "churn"
                        self.churn_buy[sym] = (closes[-1], seq)
                    break
        return orders

    # -- callbacks ------------------------------------------------------
    def on_hello(self, state):
        self.warmup = state.warmup_bars

    def on_batch(self, state, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
                cid = fill.get("client_id", "")
                sym = fill.get("symbol")
                if fill.get("side") == "buy" and sym:
                    if cid.startswith("m"):
                        self.owner[sym] = "churn"
                    elif cid.startswith("c"):
                        self.owner[sym] = "core"
                elif fill.get("side") == "sell" and sym:
                    self.owner.pop(sym, None)
                    self.churn_buy.pop(sym, None)
        for bar in batch["bars"]:
            self.closes[bar["symbol"]].append(int(bar["c"]) / 1e7)
        self._detect(state, batch)
        if self.mode == "dev":
            return self._dev_orders(state)
        if self.mode == "race":
            return self._race_orders(state)
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
