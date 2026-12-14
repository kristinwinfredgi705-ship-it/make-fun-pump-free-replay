"""Conservative Pump.fun paper-replay bot for the agent-fun/replay/v2 protocol.

The harness sends one hello line, then one batch line per slot; this bot
answers every batch with exactly one reply line holding its orders for that
slot.  It is deterministic, uses only the standard library, reads no clock,
no environment and no network, and never iterates over an unordered set when
deciding orders.

Strategy in one paragraph: most new bonding curves die, and every round trip
pays roughly 2.5% in curve fees plus two transaction fees, so cash is a
strong opponent.  This bot therefore waits for unusually clean evidence --
many distinct buyers, buy flow several times sell flow, a rising but not
parabolic price, and real reserves deep enough that the 1%-of-reserve order
cap still allows a meaningful stake -- and only then risks a small fixed
slice of the 10 SOL paper bankroll.  Exits are mechanical: a hard stop, a
take-profit, a trailing stop once a trade has worked, a time stop, and a
flow-reversal exit.  Once twenty-two distinct coins have traded (two spare
above the twenty-coin guardrail) and a real profit is banked, it stops
opening positions and defends the result in cash instead of giving it
back.  Late in the window, if that target is still unmet, thresholds
relax in steps and stakes shrink, so the bar is met with the cheapest
trades available rather than missed.  Stakes are 0.030 SOL normally and
0.046 SOL for the cleanest signals; the stop is -7%, the take-profit
+15%, and a trailing stop arms at +8.5%.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- bankroll and sizing -------------------------------------------------
BASE_STAKE = 30_000_000            # 0.030 SOL for a normal signal
STRONG_STAKE = 46_000_000          # 0.046 SOL for the cleanest signals
LATE_STAKE = 20_000_000            # guardrail-chasing trades stay tiny
MIN_STAKE = 16_000_000             # still above the 0.01 SOL round-trip bar
MAX_CONCURRENT = 3                 # of the 5 positions the caps allow
PROFIT_LOCK = 100_000_000          # +0.10 SOL banked: stop opening
PROFIT_LOCK_LATE = 40_000_000      # +0.04 SOL late in the window: stop
LOSS_HALT = 120_000_000            # -0.12 SOL: stop opening (bar aside)

# --- entry evidence ------------------------------------------------------
MIN_REAL_RESERVE = 3 * LAMPORTS    # cap is 1% of this: at least 0.03 SOL
MAX_REAL_RESERVE = 40 * LAMPORTS   # early curve, before the crowd piles in
MIN_TRADES = 12
MIN_BUYERS = 8                     # distinct buyers in the recent window
FLOW_WINDOW_SLOTS = 150            # about half a minute of slots
MIN_RECENT_BUYS = 9
MIN_NET_INFLOW = 2_000_000_000     # 2.0 SOL net bought inside the window
MIN_FLOW_RATIO = 3.6               # buy volume / sell volume in window
MAX_SINGLE_BUY_SHARE = 0.42        # one wallet must not be the whole move
MIN_MOMENTUM = 0.15                # already moving, fast
MAX_MOMENTUM = 1.50                # but not already parabolic
MOMENTUM_LOOKBACK_SLOTS = 300
MAX_PULLBACK_FROM_HIGH = 0.06      # still near the recent high

# --- exits ---------------------------------------------------------------
STOP_LOSS = -0.07
TAKE_PROFIT = 0.15
TRAIL_ARM = 0.085                  # peak gain that arms the trailing stop
TRAIL_DROP = 0.055                 # fall from peak that triggers it
TIME_STOP_SLOTS = 700              # minutes without progress: leave
HARD_TIME_STOP_SLOTS = 2_000       # hard cap on holding time
RESERVE_DRAIN = 0.25               # real reserves down 25% from entry

# --- window pacing -------------------------------------------------------
EXPECTED_SLOTS = 100_800           # six hours at roughly 4.7 slots/sec
RELAX_AFTER_SLOTS = 58_000
LATE_AFTER_SLOTS = 80_000
GUARDRAIL_COINS = 22               # two spare coins above the 20-coin bar
LOSS_STREAK_PAUSE_SLOTS = 800


class Curve:
    """Latest known state of one mint's bonding curve."""

    __slots__ = (
        "mint", "created_slot", "first_seen_slot", "creator", "complete",
        "virtual_token", "virtual_quote", "real_quote", "trades",
        "flow", "prices", "last_trade_slot", "creator_sold_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_seen_slot = slot
        self.creator = None
        self.complete = False
        self.virtual_token = 0
        self.virtual_quote = 0
        self.real_quote = 0
        self.trades = 0
        self.flow = deque(maxlen=240)
        self.prices = deque(maxlen=160)
        self.last_trade_slot = slot
        self.creator_sold_slot = -10**9

    def price(self):
        if self.virtual_token <= 0 or self.virtual_quote <= 0:
            return 0.0
        return self.virtual_quote / self.virtual_token

    def note_price(self, slot):
        p = self.price()
        if p > 0:
            if self.prices and self.prices[-1][0] == slot:
                self.prices[-1] = (slot, p)
            else:
                self.prices.append((slot, p))


class Position:
    """Bookkeeping for one open or pending position."""

    __slots__ = (
        "mint", "entry_slot", "entry_real_quote", "peak_ratio",
        "sell_pending", "buy_pending",
    )

    def __init__(self, mint, slot, real_quote):
        self.mint = mint
        self.entry_slot = slot
        self.entry_real_quote = real_quote
        self.peak_ratio = 1.0
        self.sell_pending = False
        self.buy_pending = True


class Bot:
    def __init__(self, hello):
        self.capital = int(hello["capital"]["lamports"])
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(
            fees["priority_fee_lamports"])
        self.cash = self.capital
        self.holdings = {}          # mint -> (token_amount, cost_lamports)
        self.curves = {}            # mint -> Curve, insertion ordered
        self.positions = {}         # mint -> Position
        self.pending = {}           # client_id -> (side, mint)
        self.pending_amounts = {}   # client_id -> buy lamports reserved
        self.traded = set()         # mints ever bought (membership only)
        self.closed = set()         # mints exited; never re-entered
        self.next_id = 1
        self.first_slot = None
        self.slot = 0
        self.realised = 0           # lamports, from sell fills vs cost
        self.cost_basis = {}        # mint -> cost remembered at buy fill
        self.loss_streak = 0
        self.pause_until_slot = -1
        self.batches_seen = 0

    # -- state updates ----------------------------------------------------

    def curve_for(self, mint, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, slot)
            self.curves[mint] = curve
        return curve

    def apply_fills(self, fills):
        for fill in fills:
            cid = fill.get("client_id", "")
            sent = self.pending.pop(cid, None)
            mint = fill.get("mint", "")
            side = fill.get("side", "")
            status = fill.get("status", "")
            if side == "buy" and status == "filled":
                self.traded.add(mint)
                self.cost_basis[mint] = int(fill.get("quote_lamports", 0))
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.buy_pending = False
            elif side == "sell":
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.sell_pending = False
                if status == "filled":
                    proceeds = int(fill.get("quote_lamports", 0))
                    cost = self.cost_basis.pop(mint, 0)
                    pnl = proceeds - cost
                    self.realised += pnl
                    if pnl < 0:
                        self.loss_streak += 1
                        if self.loss_streak >= 3:
                            self.pause_until_slot = (
                                self.slot + LOSS_STREAK_PAUSE_SLOTS)
                            self.loss_streak = 0
                    else:
                        self.loss_streak = 0
                    self.closed.add(mint)
                    self.positions.pop(mint, None)
            elif side == "buy" and status != "filled":
                # A refused buy frees the slot it was reserving.
                if sent is not None and mint not in self.holdings:
                    self.positions.pop(mint, None)
            if cid.startswith("_"):
                # Harness close (completion / flatten / write-off).
                self.closed.add(mint)
                self.positions.pop(mint, None)
                self.cost_basis.pop(mint, None)

    def apply_account(self, account):
        self.cash = int(account["cash_lamports"])
        holdings = {}
        for entry in account.get("positions", []):
            tokens = int(entry["token_amount"])
            if tokens > 0:
                holdings[entry["mint"]] = (
                    tokens, int(entry["cost_lamports"]))
        self.holdings = holdings
        for mint in list(self.positions):
            if mint not in holdings and not self.positions[mint].buy_pending:
                self.positions.pop(mint, None)

    def apply_marks(self, marks):
        for mark in marks:
            curve = self.curve_for(mark["mint"], int(mark["slot"]))
            curve.virtual_token = int(mark["virtual_token_reserves"])
            curve.virtual_quote = int(mark["virtual_quote_reserves"])
            curve.real_quote = int(mark["real_quote_reserves"])
            curve.note_price(int(mark["slot"]))

    def apply_events(self, events):
        touched = []
        seen = set()
        for event in events:
            kind = event.get("event")
            mint = event.get("mint", "")
            slot = int(event.get("slot", self.slot))
            curve = self.curve_for(mint, slot)
            if kind == "CreateEvent":
                curve.created_slot = slot
                curve.creator = event.get("creator")
                curve.virtual_token = int(event["virtual_token_reserves"])
                curve.virtual_quote = int(event["virtual_quote_reserves"])
                curve.real_quote = int(event.get("real_quote_reserves", 0))
                curve.note_price(slot)
            elif kind == "TradeEvent":
                curve.virtual_token = int(event["virtual_token_reserves"])
                curve.virtual_quote = int(event["virtual_quote_reserves"])
                curve.real_quote = int(event["real_quote_reserves"])
                curve.trades += 1
                curve.last_trade_slot = slot
                amount = int(event.get("quote_amount") or
                             event.get("sol_amount") or 0)
                is_buy = bool(event.get("is_buy"))
                user = event.get("user", "")
                curve.flow.append((slot, is_buy, amount, user))
                if not is_buy and curve.creator and user == curve.creator:
                    curve.creator_sold_slot = slot
                curve.note_price(slot)
                if mint not in seen:
                    seen.add(mint)
                    touched.append(mint)
            else:
                curve.complete = True
        return touched

    # -- valuation ----------------------------------------------------------

    def equity(self):
        total = self.cash
        for mint, (tokens, _cost) in self.holdings.items():
            curve = self.curves.get(mint)
            if curve is not None:
                total += int(tokens * curve.price())
        for side, _mint in self.pending.values():
            total -= self.tx_fee
            if side == "buy":
                total -= 0  # stake already left cash only when filled
        return total

    def free_cash(self):
        free = self.cash
        for cid, (side, _mint) in self.pending.items():
            free -= self.tx_fee
            if side == "buy":
                free -= self.pending_amounts.get(cid, 0)
        return free

    # -- exits --------------------------------------------------------------

    def exit_orders(self, budget):
        orders = []
        for mint in sorted(self.holdings):
            if len(orders) >= budget:
                break
            tokens, cost = self.holdings[mint]
            curve = self.curves.get(mint)
            pos = self.positions.get(mint)
            if curve is None or pos is None or pos.sell_pending:
                continue
            if curve.complete:
                continue  # the harness closes completed curves itself
            value = tokens * curve.price()
            ratio = value / cost if cost > 0 else 1.0
            if ratio > pos.peak_ratio:
                pos.peak_ratio = ratio
            held = self.slot - pos.entry_slot
            reason = None
            if ratio <= 1.0 + STOP_LOSS:
                reason = "stop"
            elif ratio >= 1.0 + TAKE_PROFIT:
                reason = "target"
            elif (pos.peak_ratio >= 1.0 + TRAIL_ARM
                    and ratio <= pos.peak_ratio * (1.0 - TRAIL_DROP)):
                reason = "trail"
            elif (pos.entry_real_quote > 0
                    and curve.real_quote
                    < pos.entry_real_quote * (1.0 - RESERVE_DRAIN)
                    and ratio < 1.05):
                reason = "drain"
            elif held >= HARD_TIME_STOP_SLOTS:
                reason = "hard-time"
            elif held >= TIME_STOP_SLOTS and ratio < 1.05:
                reason = "time"
            elif ratio < 1.08 and self.flow_reversed(curve):
                reason = "flow"
            if reason is None:
                continue
            pos.sell_pending = True
            orders.append(self.make_order(
                "sell", mint, tokens, 1_800 if reason == "stop" else 1_200))
        return orders

    def flow_reversed(self, curve):
        buy_vol = 0
        sell_vol = 0
        for slot, is_buy, amount, _user in curve.flow:
            if slot < self.slot - 160:
                continue
            if is_buy:
                buy_vol += amount
            else:
                sell_vol += amount
        return sell_vol > 450_000_000 and sell_vol > 1.8 * max(buy_vol, 1)

    # -- entries --------------------------------------------------------------

    def relaxation(self):
        """0 = full standards, 1 = relaxed, 2 = guardrail chase."""
        if len(self.traded) >= GUARDRAIL_COINS:
            return 0
        elapsed = self.slot - (self.first_slot or self.slot)
        if elapsed >= LATE_AFTER_SLOTS:
            return 2
        if elapsed >= RELAX_AFTER_SLOTS:
            return 1
        return 0

    def may_open(self):
        elapsed = self.slot - (self.first_slot or self.slot)
        equity = self.equity()
        profit = equity - self.capital
        guardrail_met = len(self.traded) >= GUARDRAIL_COINS
        if guardrail_met and profit >= PROFIT_LOCK:
            return False
        if guardrail_met and elapsed >= LATE_AFTER_SLOTS \
                and profit >= PROFIT_LOCK_LATE:
            return False
        if profit <= -LOSS_HALT and self.relaxation() < 2:
            return False
        if self.slot < self.pause_until_slot and self.relaxation() < 2:
            return False
        return True

    def score_candidate(self, curve):
        """Return a score for a mint worth buying now, or None to pass."""
        relax = self.relaxation()
        if curve.complete or curve.mint in self.traded \
                or curve.mint in self.closed:
            return None
        if curve.real_quote < MIN_REAL_RESERVE // (1 + relax) \
                or curve.real_quote > MAX_REAL_RESERVE:
            return None
        if curve.trades < MIN_TRADES - 7 * relax:
            return None
        if self.slot - curve.creator_sold_slot < 600:
            return None
        if curve.created_slot is not None:
            age = self.slot - curve.created_slot
            if age < 15:
                return None  # skip only the very first frantic seconds
        buy_vol = 0
        sell_vol = 0
        buys = 0
        biggest = 0
        buyers = set()
        for slot, is_buy, amount, user in curve.flow:
            if slot < self.slot - FLOW_WINDOW_SLOTS:
                continue
            if is_buy:
                buy_vol += amount
                buys += 1
                buyers.add(user)
                if amount > biggest:
                    biggest = amount
            else:
                sell_vol += amount
        if buys < MIN_RECENT_BUYS - 2 * relax:
            return None
        if len(buyers) < MIN_BUYERS - 3 * relax:
            return None
        if buy_vol - sell_vol < MIN_NET_INFLOW // (1 + relax):
            return None
        if buy_vol < (MIN_FLOW_RATIO - 0.7 * relax) * max(sell_vol, 1):
            return None
        if buy_vol > 0 and biggest / buy_vol > MAX_SINGLE_BUY_SHARE:
            return None
        momentum = self.momentum(curve)
        if momentum is None:
            return None
        low = MIN_MOMENTUM - 0.03 * relax
        if momentum < low or momentum > MAX_MOMENTUM + 0.3 * relax:
            return None
        price = curve.price()
        recent_high = 0.0
        for slot, p in curve.prices:
            if slot >= self.slot - FLOW_WINDOW_SLOTS and p > recent_high:
                recent_high = p
        if recent_high > 0 and price < recent_high * (
                1.0 - MAX_PULLBACK_FROM_HIGH - 0.04 * relax):
            return None
        flow_ratio = buy_vol / max(sell_vol, 1)
        score = (
            min(flow_ratio, 8.0)
            + min(len(buyers), 30) / 6.0
            + min((buy_vol - sell_vol) / LAMPORTS, 6.0)
            + min(momentum, 0.6) * 4.0
        )
        return score

    def momentum(self, curve):
        price = curve.price()
        if price <= 0 or not curve.prices:
            return None
        target = self.slot - MOMENTUM_LOOKBACK_SLOTS
        base = None
        for slot, p in curve.prices:
            if slot <= target:
                base = p
            else:
                break
        if base is None:
            # Young coin: measure from its first recorded price, but only
            # once it has traded long enough for that to mean something.
            first_slot, first_price = curve.prices[0]
            if self.slot - first_slot < 40:
                return None
            base = first_price
        if base <= 0:
            return None
        return price / base - 1.0

    def entry_orders(self, touched, budget):
        if budget <= 0 or not self.may_open():
            return []
        committed = len(self.positions)
        room = min(MAX_CONCURRENT, self.caps["max_open_positions"]) \
            - committed
        if room <= 0:
            return []
        scored = []
        for mint in touched:
            curve = self.curves.get(mint)
            if curve is None:
                continue
            score = self.score_candidate(curve)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        orders = []
        free = self.free_cash()
        relax = self.relaxation()
        for neg_score, mint in scored:
            if len(orders) >= min(budget, room):
                break
            curve = self.curves[mint]
            cap = curve.real_quote * self.caps[
                "max_order_bps_of_real_reserve"] // 10_000
            if relax == 2:
                stake = LATE_STAKE
            elif -neg_score >= 13.0:
                stake = STRONG_STAKE
            else:
                stake = BASE_STAKE
            stake = min(stake, cap * 9 // 10)
            if stake < MIN_STAKE:
                continue
            if free < stake + self.tx_fee + LAMPORTS // 2:
                continue  # always keep half a SOL untouched
            self.positions[mint] = Position(mint, self.slot,
                                            curve.real_quote)
            orders.append(self.make_order("buy", mint, stake, 1_100))
            free -= stake + self.tx_fee
        return orders

    # -- plumbing -------------------------------------------------------------

    def make_order(self, side, mint, amount, slippage_bps):
        cid = "o%d" % self.next_id
        self.next_id += 1
        self.pending[cid] = (side, mint)
        self.pending_amounts[cid] = amount if side == "buy" else 0
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {
            "side": side,
            "client_id": cid,
            "mint": mint,
            key: str(int(amount)),
            "max_slippage_bps": int(slippage_bps),
        }

    def prune(self):
        if self.batches_seen % 2_000 != 0:
            return
        stale = [
            mint for mint, curve in self.curves.items()
            if mint not in self.holdings
            and mint not in self.positions
            and self.slot - curve.last_trade_slot > 6_000
        ]
        for mint in stale:
            del self.curves[mint]

    def on_batch(self, batch):
        self.slot = int(batch["slot"])
        if self.first_slot is None:
            self.first_slot = self.slot
        self.batches_seen += 1
        self.apply_fills(batch.get("fills", []))
        self.apply_account(batch["account"])
        self.apply_marks(batch.get("marks", []))
        touched = self.apply_events(batch.get("events", []))
        # Pending entries whose fills have arrived are no longer pending;
        # drop bookkeeping for orders the harness has answered.
        answered = [cid for cid in self.pending_amounts
                    if cid not in self.pending]
        for cid in answered:
            del self.pending_amounts[cid]
        budget = int(self.caps["max_orders_per_batch"])
        orders = self.exit_orders(budget)
        orders += self.entry_orders(touched, budget - len(orders))
        self.prune()
        return orders[:budget]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/replay/v2":
                raise SystemExit("unexpected protocol in hello")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
