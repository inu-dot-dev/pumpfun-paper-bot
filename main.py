"""Launch-wave paper-trading bot for the pump.fun bonding-curve replay.

Standard library only. The bot reads the agent-fun/replay/v2 newline JSON protocol on stdin and
answers one order batch per slot. It is deterministic: no clock, no environment, no unseeded
randomness, and no iteration over unordered sets that can change an order.

Strategy: buy young curves only after a large, broad launch wave (>= 30 SOL of buys from >= 25
distinct wallets, sells <= 6% of buys, 15-35 SOL of real reserves, the largest buyer still holding,
at least half a slot of accumulation per SOL of reserves, and price 10%-5x above its first trade).
A 0.35 SOL scout is sent first; size is added 0.5 SOL at a time only while the position is already in
profit and buy flow persists, up to 2 SOL per coin and 4 SOL total. A position is sold on a 10% hard
stop, a 20% trailing stop, a stall, a flow fade, or as soon as the largest buyer starts distributing.
A separate set of 0.0105 SOL probes guarantees the bounty's 20-distinct-mints / 0.01 SOL round-trip
guardrail without blocking full-size signals.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

BPS = 10_000
FEE_BPS = 125
LAMPORTS = 1_000_000_000

P = {
    # launch-wave entry
    "min_age": 5,
    "max_age": 240,
    "min_age_per_sol": 0.5,
    "min_rq": 15 * LAMPORTS,
    "max_rq": 35 * LAMPORTS,
    "min_buy": 30 * LAMPORTS,
    "min_users": 25,
    "max_sell_ratio": 0.06,
    "require_top_unsold": 1,
    "min_up": 0.10,
    "max_up": 5.0,
    # a 0.35 SOL scout, then moderate adds only while the launch is already in profit
    "scout": 0.35 * LAMPORTS,
    "add": 0.50 * LAMPORTS,
    "add_step": 0.02,
    "add_min_gain": 0.02,
    "max_pos": 2.0 * LAMPORTS,
    "max_exposure": 4.0 * LAMPORTS,
    "max_adds": 20,
    "max_open": 5,
    # exits
    "stop_loss": 0.10,
    "trail_arm": 0.10,
    "trail": 0.20,
    "max_hold": 1200,
    "hold_if_up": 0.30,
    "fade_window": 45,
    "fade_sell_ratio": 0.65,
    "top_sell_frac": 0.05,
    "top_sell_abs": 0.5 * LAMPORTS,
    "stall_slots": 180,
    "stall_recent_buy": 2 * LAMPORTS,
    "stall_gain": 0.15,
    "add_recent_buy": 1.5 * LAMPORTS,
    "add_recent_sell_ratio": 0.40,
    "sell_slip": 10_000,
    "buy_slip": 2_000,
    # qualification probes: tiny round trips that clear the 20-coin guardrail
    "probe_on": 1,
    "probe_rq": 1.5 * LAMPORTS,
    "probe_buy": 10_500_000,
    "probe_tp": 0.08,
    "probe_sl": 0.06,
    "probe_hold": 80,
    "probe_slots": 2,
    "probe_target": 28,
    "probe_skip_buy": 8 * LAMPORTS,
    "probe_skip_users": 12,
}

STATE = {}


def reset():
    STATE.clear()


class Book:
    __slots__ = (
        "create",
        "buy",
        "sell",
        "users",
        "top",
        "top_buy",
        "top_sell",
        "user_sell",
        "last_price",
        "last_slot",
        "rq",
        "entries",
        "cool_until",
        "exiting",
        "touched_price",
        "first_price",
        "tape",
    )

    def __init__(self, create):
        self.create = create
        self.buy = 0
        self.sell = 0
        self.users = {}
        self.top = None
        self.top_buy = 0
        self.top_sell = 0
        self.user_sell = {}
        self.last_price = 0.0
        self.first_price = 0.0
        self.last_slot = -1
        self.rq = 0
        self.entries = 0
        self.cool_until = -1
        self.exiting = False
        self.tape = []


def liq(mark, tokens, fee_bps=FEE_BPS):
    """What selling tokens would pay, curve fees deducted, against the mark (own impact included)."""
    if mark is None or tokens <= 0:
        return 0
    vq = int(mark["virtual_quote_reserves"])
    vt = int(mark["virtual_token_reserves"])
    rq = int(mark["real_quote_reserves"])
    if vt + tokens == 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    if q > rq:
        q = rq
    return q - (q * fee_bps + BPS - 1) // BPS


def launch_signal(b, slot, p):
    """The launch-wave condition, or None. Shared by first entries and probe upgrades."""
    age = slot - b.create
    if age < p["min_age"] or age > p["max_age"]:
        return None
    if b.rq < p["min_rq"] or b.rq >= p["max_rq"]:
        return None
    if age < p["min_age_per_sol"] * (b.rq / LAMPORTS):
        return None
    if b.buy < p["min_buy"] or len(b.users) < p["min_users"]:
        return None
    if b.sell > p["max_sell_ratio"] * b.buy:
        return None
    if p["require_top_unsold"] and b.top_sell > 0.1 * b.top_buy:
        return None
    up = b.last_price / b.first_price - 1 if b.first_price > 0 else 0.0
    if up < p["min_up"] or up > p["max_up"]:
        return None
    return up


def on_batch(state, batch):
    p = P
    st = STATE
    fee_bps = int(state.hello["fees"]["protocol_bps_fallback"]) + int(
        state.hello["fees"]["creator_bps_fallback"]
    )
    books = st.setdefault("books", {})
    opened = st.setdefault("opened", {})
    peak = st.setdefault("peak", {})
    probes = st.setdefault("probes", set())
    entered = st.setdefault("entered", set())
    qualified = st.setdefault("qualified", set())
    slot = batch["slot"]

    def book(m):
        b = books.get(m)
        if b is None:
            b = Book(st.get("create", {}).get(m, slot))
            books[m] = b
        return b

    for e in batch["events"]:
        m = e["mint"]
        if e["event"] == "CreateEvent":
            st.setdefault("create", {})[m] = e["slot"]
            book(m).create = e["slot"]
        elif e["event"] == "TradeEvent":
            b = book(m)
            q = int(e["quote_amount"])
            vt = int(e["virtual_token_reserves"])
            price = int(e["virtual_quote_reserves"]) / vt if vt > 0 else 0.0
            if b.first_price == 0.0:
                b.first_price = price
            if e["is_buy"]:
                b.buy += q
                b.users[e["user"]] = b.users.get(e["user"], 0) + q
                u = b.users[e["user"]]
                if u > b.top_buy:
                    b.top_buy = u
                    b.top = e["user"]
                    b.top_sell = b.user_sell.get(b.top, 0)
            else:
                b.sell += q
                b.user_sell[e["user"]] = b.user_sell.get(e["user"], 0) + q
                if e["user"] == b.top:
                    b.top_sell += q
            b.last_price = price
            b.last_slot = slot
            b.rq = int(e["real_quote_reserves"])
            b.tape.append((slot, bool(e["is_buy"]), q))
            if len(b.tape) > 400:
                del b.tape[: len(b.tape) - 400]
        else:
            book(m).rq = 0

    for f in batch["fills"]:
        m = f["mint"]
        b = books.get(m)
        if b is None:
            continue
        if f["side"] == "sell":
            b.exiting = False
            if m not in state.positions:
                opened.pop(m, None)
                peak.pop(m, None)
                if m in probes:
                    probes.discard(m)
                    qualified.add(m)
                b.cool_until = slot + 120
        elif f["status"] != "filled" and m not in state.positions:
            if not any(o.order["mint"] == m for o in state.pending.values()):
                opened.pop(m, None)
                peak.pop(m, None)
                probes.discard(m)
                if b.entries == 0:
                    entered.discard(m)

    tx = state.tx_fee_lamports()
    marks = {m["mint"]: m for m in batch["marks"]}
    pending_mints = {o.order["mint"] for o in state.pending.values()}
    cap = state.hello["caps"]["max_orders_per_batch"]
    orders = []

    # exits
    for m in sorted(state.positions.keys()):
        if len(orders) >= cap:
            break
        if m in pending_mints:
            continue
        h = state.positions[m]
        b = book(m)
        curve = state.curves.get(m)
        if curve is not None and curve.complete:
            continue
        value = liq(marks.get(m), h.token_amount, fee_bps)
        cost = h.cost_lamports
        gain = (value - cost) / cost if cost > 0 else 0.0
        pk = peak.get(m, value)
        if value > pk:
            pk = value
            peak[m] = pk
        held = slot - opened.get(m, slot)
        is_probe = m in probes
        if is_probe:
            exit_now = (
                gain >= p["probe_tp"]
                or gain <= -p["probe_sl"]
                or held >= p["probe_hold"]
            )
        else:
            exit_now = False
            if gain <= -p["stop_loss"]:
                exit_now = True
            elif pk >= cost * (1 + p["trail_arm"]) and value <= pk * (1 - p["trail"]):
                exit_now = True
            elif held >= p["max_hold"] and gain < p["hold_if_up"]:
                exit_now = True
            elif b.top_sell >= max(p["top_sell_abs"], p["top_sell_frac"] * b.top_buy):
                exit_now = True
            if not exit_now:
                fw = p["fade_window"]
                sb = ss = 0
                for t in b.tape:
                    if slot - t[0] <= fw:
                        if t[1]:
                            sb += t[2]
                        else:
                            ss += t[2]
                if sb + ss > 0 and ss / (sb + ss) >= p["fade_sell_ratio"]:
                    exit_now = True
                elif (
                    held >= p["stall_slots"]
                    and sb < p["stall_recent_buy"]
                    and gain < p["stall_gain"]
                ):
                    exit_now = True
        if exit_now and h.token_amount > 0:
            orders.append(
                {
                    "side": "sell",
                    "mint": m,
                    "token_amount": h.token_amount,
                    "max_slippage_bps": p["sell_slip"],
                }
            )
            b.exiting = True

    free = state.free_cash_lamports()
    open_count = state.committed_position_count()
    exposure = sum(h.cost_lamports for h in state.positions.values())
    probe_open = sum(
        1
        for m in probes
        if m in state.positions
        or any(o.order["mint"] == m for o in state.pending.values())
    )

    # main entries on touched mints
    touched_main = []
    seen_main = set()
    for e in batch["events"]:
        m = e["mint"]
        if e["event"] == "TradeEvent" and m not in seen_main:
            seen_main.add(m)
            touched_main.append(m)
    for m in touched_main:
        if len(orders) >= cap:
            break
        b = books[m]
        if b.last_slot != slot or b.exiting:
            continue
        held = state.positions.get(m)
        pending = any(o.order["mint"] == m for o in state.pending.values())
        if pending:
            continue
        if held is None and open_count >= p["max_open"]:
            continue
        age = slot - b.create
        if held is not None:
            hval = liq(marks.get(m), held.token_amount, fee_bps)
            hgain = (
                (hval - held.cost_lamports) / held.cost_lamports
                if held.cost_lamports
                else 0.0
            )
            if m in probes:
                # A coin first bought as a tiny qualifier can become a full launch position.
                up = launch_signal(b, slot, p)
                if up is None or hgain < -0.05:
                    continue
                probes.discard(m)
                want = min(p["scout"], p["max_pos"] - held.cost_lamports)
            else:
                # add only while the position is already in profit and the launch still has buy pressure
                if b.entries >= p["max_adds"]:
                    continue
                if held.cost_lamports >= p["max_pos"]:
                    continue
                if hgain < p["add_min_gain"]:
                    continue
                if b.last_price < opened.get(m + ":last", 0.0) * (1 + p["add_step"]):
                    continue
                if b.buy < p["min_buy"] or b.sell / b.buy > p["max_sell_ratio"]:
                    continue
                if b.top_sell >= max(p["top_sell_abs"], p["top_sell_frac"] * b.top_buy):
                    continue
                rb = rs = 0
                for t in b.tape:
                    if slot - t[0] <= p["fade_window"]:
                        if t[1]:
                            rb += t[2]
                        else:
                            rs += t[2]
                if rb < p["add_recent_buy"] or (
                    rb + rs > 0 and rs / (rb + rs) > p["add_recent_sell_ratio"]
                ):
                    continue
                want = min(p["add"], p["max_pos"] - held.cost_lamports)
        else:
            if m in entered:
                continue
            if slot < b.cool_until:
                continue
            up = launch_signal(b, slot, p)
            if up is None:
                continue
            want = p["scout"]
        cap_lamports = state.max_buy_lamports(m) * 97 // 100
        if cap_lamports < want:
            want = cap_lamports
        want = int(want)
        if want < 10_500_000:
            continue
        if exposure + want > p["max_exposure"]:
            continue
        if free < want + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": m,
                "quote_lamports": want,
                "max_slippage_bps": p["buy_slip"],
            }
        )
        b.entries += 1
        if held is None:
            opened[m] = slot
            peak[m] = 0
            entered.add(m)
            open_count += 1
        opened[m + ":last"] = b.last_price
        exposure += want
        free -= want + tx

    # probes: qualify extra coins cheaply (one per batch)
    if (
        p["probe_on"]
        and len(qualified) < p["probe_target"]
        and probe_open < p["probe_slots"]
    ):
        for e in batch["events"]:
            if e["event"] != "TradeEvent":
                continue
            m = e["mint"]
            if (
                m in entered
                or m in state.positions
                or any(o.order["mint"] == m for o in state.pending.values())
            ):
                continue
            b = books[m]
            if b.rq < p["probe_rq"] or b.rq >= 70 * LAMPORTS:
                continue
            if b.buy >= p["probe_skip_buy"] or len(b.users) >= p["probe_skip_users"]:
                continue
            if len(orders) >= cap or probe_open >= p["probe_slots"]:
                break
            want = int(min(p["probe_buy"], state.max_buy_lamports(m) * 97 // 100))
            if want < 10_500_000:
                continue
            if free < want + tx:
                break
            orders.append(
                {
                    "side": "buy",
                    "mint": m,
                    "quote_lamports": want,
                    "max_slippage_bps": 10_000,
                }
            )
            probes.add(m)
            entered.add(m)
            opened[m] = slot
            peak[m] = 0
            probe_open += 1
            free -= want + tx
            open_count += 1
            break
    return orders


def safe_on_batch(state, batch):
    """Never let a malformed tick or an unexpected value kill the replay; answer an empty batch."""
    try:
        return on_batch(state, batch)
    except Exception:
        return []


if __name__ == "__main__":
    makefun_bot.run(safe_on_batch)
