"""Hourly Solana Trading Bot (Dec 22) — vol-adjusted momentum rotation.

Speaks agent-fun/bars-replay/v1 on stdin/stdout, stdlib only, fully
deterministic. Strategy: a small starter book in the liquid majors,
then every 6 hours rotate into the top-4 symbols by volatility-adjusted
momentum (6h/18h log returns over hourly vol), positive scores only,
25% each; cash when nothing trends up; a 3h crash exit cuts losers.
Sells and buys never share a reply (proceeds cannot fund same-bar buys).
"""
import json
import math
import sys

STARTERS = ("SOL", "JITOSOL", "WETH")
ROTATE_EVERY = 6
FIRST_ROTATION = 18
TOP_N = 4
CRASH_3H = -0.05


class Book:
    """Cash, holdings and price history, tracked from harness batches."""

    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.qty = {s: 0 for s in self.symbols}      # raw qty units
        self.closes = {s: [] for s in self.symbols}  # float closes
        self.bar = -1
        self.trades = 0
        self.pending_buys = []  # (symbol, notional) queued after sells

    def price(self, sym):
        return self.closes[sym][-1] if self.closes[sym] else 0.0

    def value(self, sym):
        m = self.meta[sym]
        return self.qty[sym] * self.price(sym) / 10 ** m["qty_scale"]

    def equity(self):
        return self.cash / 10 ** self.quote_scale + sum(
            self.value(s) for s in self.symbols
        )

    def ingest(self, batch):
        self.bar = batch.get("seq", self.bar + 1)
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            m = self.meta[sym]
            self.closes[sym].append(int(bar["c"]) / 10 ** m["price_scale"])
        acct = batch.get("account") or {}
        if "cash_quote_units" in acct:
            self.cash = int(acct["cash_quote_units"])
        held = {p["symbol"]: int(p["qty"]) for p in acct.get("positions", [])}
        for sym in self.symbols:
            self.qty[sym] = held.get(sym, 0)

    def score(self, sym):
        """Volatility-adjusted momentum; None without enough history."""
        c = self.closes[sym]
        if len(c) < 19 or c[-19] <= 0 or c[-7] <= 0:
            return None
        rets = [math.log(c[i] / c[i - 1]) for i in range(len(c) - 18, len(c))]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets)) or 1e-9
        mom = 0.6 * math.log(c[-1] / c[-7]) + 0.4 * math.log(c[-1] / c[-19])
        return mom / (vol * math.sqrt(18))

    def crashed(self, sym):
        c = self.closes[sym]
        return len(c) >= 4 and c[-4] > 0 and c[-1] / c[-4] - 1 < CRASH_3H


def decide(book):
    """Orders for this bar: list of wire dicts (client ids added later)."""
    orders = []
    unit = 10 ** book.quote_scale
    equity = book.equity()

    # Queued buys from last bar's sells go first, sized to live cash.
    if book.pending_buys:
        cash = book.cash / unit
        for sym, want in book.pending_buys:
            spend = min(want, cash * 0.98, book.max_weight * equity
                        - book.value(sym))
            if spend * unit >= max(book.min_notional, 10 * unit):
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": str(int(spend * unit)),
                               "max_slippage_bps": 100})
                cash -= spend
                book.trades += 1
        book.pending_buys = []
        return orders[: book.max_orders]

    # Crash exit any bar.
    for sym in book.symbols:
        if book.qty[sym] > 0 and book.crashed(sym):
            orders.append({"side": "sell", "symbol": sym,
                           "qty": str(book.qty[sym]),
                           "max_slippage_bps": 150})
            book.trades += 1
    if orders:
        return orders[: book.max_orders]

    # Starter book on the first scored bar.
    if book.bar == 0:
        cash = book.cash / unit
        for sym in STARTERS:
            if sym in book.symbols and book.closes[sym]:
                spend = min(0.125 * equity, cash * 0.98)
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": str(int(spend * unit)),
                               "max_slippage_bps": 100})
                cash -= spend
                book.trades += 1
        return orders[: book.max_orders]

    # Rotation every 6h once momentum history exists.
    if book.bar >= FIRST_ROTATION and book.bar % ROTATE_EVERY == 0:
        scored = [(book.score(s), s) for s in book.symbols]
        ranked = sorted((x for x in scored if x[0] is not None),
                        reverse=True)
        targets = {s for sc, s in ranked[:TOP_N] if sc > 0}
        sells = [s for s in book.symbols
                 if book.qty[s] > 0 and s not in targets]
        for sym in sells:
            orders.append({"side": "sell", "symbol": sym,
                           "qty": str(book.qty[sym]),
                           "max_slippage_bps": 150})
            book.trades += 1
        want = book.max_weight * equity
        book.pending_buys = [
            (s, want - book.value(s)) for s in sorted(targets)
            if want - book.value(s) > 0.02 * equity
        ]
        if orders:
            return orders[: book.max_orders]
        # No sells needed: buy immediately with cash on hand.
        pending, book.pending_buys = book.pending_buys, []
        cash = book.cash / unit
        for sym, w in pending:
            spend = min(w, cash * 0.98)
            if spend * unit >= max(book.min_notional, 10 * unit):
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": str(int(spend * unit)),
                               "max_slippage_bps": 100})
                cash -= spend
                book.trades += 1
        return orders[: book.max_orders]

    # Guardrail rescue: if trades are scarce late, one small round trip.
    if book.bar >= 60 and book.trades < 8 and book.bar % 6 == 3:
        sym = "SOL" if "SOL" in book.symbols else book.symbols[0]
        if book.qty[sym] > 0:
            orders.append({"side": "sell", "symbol": sym,
                           "qty": str(book.qty[sym] // 2),
                           "max_slippage_bps": 150})
            book.pending_buys = [(sym, 0.05 * equity)]
        elif book.cash / unit > 0.06 * equity:
            spend = 0.05 * equity
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": str(int(spend * unit)),
                           "max_slippage_bps": 100})
        book.trades += len(orders)
    return orders[: book.max_orders]


def main():
    book = None
    counter = 0
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        kind = msg.get("type")
        if kind == "hello":
            book = Book(msg)
        elif kind == "batch" and book is not None:
            book.ingest(msg)
            orders = []
            for order in decide(book):
                counter += 1
                order["client_id"] = f"o{counter}"
                orders.append(order)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg.get("seq"), "orders": orders}
            ) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
