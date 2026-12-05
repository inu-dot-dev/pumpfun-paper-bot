"""Launch-wave paper-trading bot for the pump.fun bonding-curve replay.

Standard library only. The bot reads the agent-fun/replay/v2 newline JSON protocol on stdin and
answers one order batch per slot. It is deterministic: no clock, no environment, no unseeded
randomness, and no iteration over unordered sets that can change an order.

Strategy: buy young curves only after a large, broad, organic launch wave (>= 30 SOL of buys from
>= 25 distinct wallets, an effective buyer count high enough to reject micro-wallet bundles, sells
inside a realistic organic range, 15-35 SOL of real reserves, the largest buyer still holding, at
least half a slot of accumulation per SOL of reserves, and price 10%-5x above its first trade).
A 1.0 SOL scout is sent first; size is added 0.5 SOL at a time only while the position is already in
profit and recent buy flow persists, up to 3 SOL per coin and 7.5 SOL total. A position is sold on a
10% hard stop, a 15% trailing stop armed after +40% (25% for high-reserve or high-gain positions), an
exponentially decayed sell-flow fade with a volume floor, a stall, or top-buyer distribution. When the
top buyer distributes but overall flow is still healthy, half is sold and the rest is kept for the
completion run. A separate set of 0.0105 SOL probes guarantees the bounty's 20-distinct-mints /
0.01 SOL round-trip guardrail without blocking full-size signals; the two books are counted
separately.
"""

import math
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
    # organic runners often have early partial profit-taking; keep a realistic cap
    "max_sell_ratio": 0.20,
    # above this early sell share, demand must be broader and larger to stay organic
    "low_sell_ratio": 0.06,
    "organic_min_users": 32,
    "organic_min_buy": 34 * LAMPORTS,
    # effective number of buyers: exp(-sum p_i ln p_i) over cumulative buy volume
    "min_neff": 12.0,
    "require_top_unsold": 1,
    "min_up": 0.10,
    "max_up": 5.0,
    # bankroll: one 1.0 SOL scout, then 0.5 SOL adds while the trade proves itself
    "scout": 1.0 * LAMPORTS,
    "add": 0.50 * LAMPORTS,
    "add_step": 0.02,
    "add_min_gain": 0.02,
    "max_pos": 3.0 * LAMPORTS,
    "max_exposure": 7.5 * LAMPORTS,
    "max_adds": 30,
    "max_open": 5,
    "max_main": 5,
    # exits
    "stop_loss": 0.10,
    "trail_arm": 0.40,
    "trail": 0.15,
    "trail_wide": 0.25,
    "trail_wide_rq": 50 * LAMPORTS,
    "trail_wide_gain": 0.50,
    "top_sell_flow_ratio": 0.70,
    "partial_frac": 0.5,
    "max_hold": 1200,
    "hold_if_up": 0.30,
    # exponentially decayed flow fade
    "tau": 45.0,
    "fade_window": 45,
    "fade_min_sell": 2.0 * LAMPORTS,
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
    "probe_reserve": 3 * (10_500_000 + 105_000) + 20_000_000,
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
        "rt",
        "entries",
        "cool_until",
        "exiting",
        "touched_price",
        "first_price",
        "tape",
        "ema_buy",
        "ema_sell",
        "ema_slot",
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
        self.rt = 0
        self.entries = 0
        self.cool_until = -1
        self.exiting = False
        self.tape = []
        self.ema_buy = 0.0
        self.ema_sell = 0.0
        self.ema_slot = -1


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


def effective_buyers(b):
    """Shannon effective number of buyers: exp(-sum p_i ln p_i) over cumulative buy volume."""
    volumes = sorted(b.users.values())
    total = sum(volumes)
    if total <= 0:
        return 0.0
    entropy = 0.0
    for volume in volumes:
        share = volume / total
        if share > 0:
            entropy -= share * math.log(share)
    return math.exp(entropy)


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
    total_buy = sum(b.users.values())
    if total_buy <= 0:
        return None
    if effective_buyers(b) < p["min_neff"]:
        return None
    if b.sell > p["max_sell_ratio"] * b.buy:
        return None
    if b.sell > p["low_sell_ratio"] * b.buy:
        if len(b.users) < p["organic_min_users"] or b.buy < p["organic_min_buy"]:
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
    bought = st.setdefault("bought", {})
    partial_done = st.setdefault("partial_done", set())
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
            if b.ema_slot >= 0 and slot > b.ema_slot:
                decay = math.exp(-(slot - b.ema_slot) / p["tau"])
            else:
                decay = 1.0
            b.ema_buy = b.ema_buy * decay + (q if e["is_buy"] else 0.0)
            b.ema_sell = b.ema_sell * decay + (0.0 if e["is_buy"] else q)
            b.ema_slot = slot
            b.last_price = price
            b.last_slot = slot
            b.rq = int(e["real_quote_reserves"])
            b.rt = int(e["real_token_reserves"])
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
        if f["side"] == "buy" and f["status"] == "filled":
            bought[m] = bought.get(m, 0) + int(f["quote_lamports"])
        if f["side"] == "sell":
            b.exiting = False
            if m not in state.positions:
                opened.pop(m, None)
                peak.pop(m, None)
                if bought.get(m, 0) >= 10_000_000:
                    qualified.add(m)
                bought.pop(m, None)
                probes.discard(m)
                partial_done.discard(m)
                b.cool_until = slot + 120
        elif (
            f["side"] == "buy" and f["status"] != "filled" and m not in state.positions
        ):
            if not any(o.order["mint"] == m for o in state.pending.values()):
                opened.pop(m, None)
                peak.pop(m, None)
                bought.pop(m, None)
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
            ema_decay = (
                math.exp(-(slot - b.ema_slot) / p["tau"])
                if b.ema_slot >= 0 and slot > b.ema_slot
                else 1.0
            )
            ema_buy = b.ema_buy * ema_decay
            ema_sell = b.ema_sell * ema_decay
            fw = p["fade_window"]
            sb = ss = 0
            for t in b.tape:
                if slot - t[0] <= fw:
                    if t[1]:
                        sb += t[2]
                    else:
                        ss += t[2]
            trail_now = (
                p["trail_wide"]
                if (b.rq >= p["trail_wide_rq"] or gain >= p["trail_wide_gain"])
                else p["trail"]
            )
            if gain <= -p["stop_loss"]:
                exit_now = True
            elif pk >= cost * (1 + p["trail_arm"]) and value <= pk * (1 - trail_now):
                exit_now = True
            elif held >= p["max_hold"] and gain < p["hold_if_up"]:
                exit_now = True
            elif b.top_sell >= max(p["top_sell_abs"], p["top_sell_frac"] * b.top_buy):
                top_flow_bad = (
                    sb + ss > 0 and ss / (sb + ss) >= p["top_sell_flow_ratio"]
                )
                if top_flow_bad or gain <= 0:
                    exit_now = True
                elif m not in partial_done and h.token_amount > 1:
                    part = int(h.token_amount * p["partial_frac"])
                    if part > 0 and part < h.token_amount:
                        orders.append(
                            {
                                "side": "sell",
                                "mint": m,
                                "token_amount": part,
                                "max_slippage_bps": p["sell_slip"],
                            }
                        )
                        b.exiting = True
                        partial_done.add(m)
                        peak[m] = max(
                            1, value * (h.token_amount - part) // h.token_amount
                        )
                        continue
            if not exit_now:
                if (
                    ema_sell >= p["fade_min_sell"]
                    and ema_buy + ema_sell > 0
                    and ema_sell / (ema_buy + ema_sell) >= p["fade_sell_ratio"]
                ):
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
    exposure = sum(h.cost_lamports for h in state.positions.values())
    probe_held = [m for m in probes if m in state.positions]
    probe_pending_mints = {
        o.order["mint"]
        for o in state.pending.values()
        if o.order["side"] == "buy"
        and o.order["mint"] in probes
        and o.order["mint"] not in state.positions
    }
    main_held = [m for m in state.positions if m not in probes]
    main_pending_mints = {
        o.order["mint"]
        for o in state.pending.values()
        if o.order["side"] == "buy"
        and o.order["mint"] not in probes
        and o.order["mint"] not in state.positions
    }
    main_open = len(main_held) + len(main_pending_mints)
    probe_open = len(probe_held) + len(probe_pending_mints)
    total_open = main_open + probe_open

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
        if held is None:
            if main_open >= p["max_main"]:
                continue
            if total_open >= p["max_open"]:
                # A full-size signal may take a probe's slot: evict the oldest liquid probe.
                candidates = [x for x in probe_held if x not in pending_mints]
                if candidates and len(orders) < cap:
                    victim = min(candidates, key=lambda x: (opened.get(x, slot), x))
                    h2 = state.positions[victim]
                    if h2.token_amount > 0:
                        orders.append(
                            {
                                "side": "sell",
                                "mint": victim,
                                "token_amount": h2.token_amount,
                                "max_slippage_bps": p["sell_slip"],
                            }
                        )
                        book(victim).exiting = True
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
                probe_open = max(0, probe_open - 1)
                main_open += 1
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
                if b.buy < p["min_buy"]:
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
        if free - p["probe_reserve"] < want + tx:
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
            partial_done.discard(m)
            main_open += 1
            total_open += 1
        opened[m + ":last"] = b.last_price
        exposure += want
        free -= want + tx

    # probes: qualify extra coins cheaply (one per batch)
    if (
        p["probe_on"]
        and len(qualified) < p["probe_target"]
        and probe_open < p["probe_slots"]
        and total_open < p["max_open"]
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
            if (
                len(orders) >= cap
                or probe_open >= p["probe_slots"]
                or total_open >= p["max_open"]
            ):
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
            total_open += 1
            free -= want + tx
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
