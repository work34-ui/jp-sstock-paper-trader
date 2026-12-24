"""JP S-stock PAPER trading only. No broker APIs or real orders."""
import argparse
import copy
import json
import math
import shutil
import statistics
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))


def money(x):
    return round(float(x) + 1e-10, 2)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def retrieve(config):
    import yfinance as yf
    result = {}
    for code in config["watchlist"]:
        hist = yf.Ticker(code + ".T").history(
            period="8mo", interval="1d", auto_adjust=False, actions=True)
        if hist.empty:
            raise RuntimeError(code + ": 株価データがありません")
        bars = []
        for stamp, row in hist.iterrows():
            op = float(row.get("Open", 0))
            close = float(row.get("Close", 0))
            split = float(row.get("Stock Splits", 0) or 0)
            if not all(math.isfinite(v) for v in (op, close, split)):
                raise RuntimeError(code + ": 無効な株価/株式分割を検出")
            if op <= 0 or close <= 0 or split < 0:
                continue
            bars.append({"date": stamp.date().isoformat(), "open": money(op),
                         "close": money(close), "split": split})
        bars.sort(key=lambda v: v["date"])
        if len(bars) < config["lookback"]:
            raise RuntimeError(code + ": 過去株価が不足")
        if len({bar["date"] for bar in bars}) != len(bars):
            raise RuntimeError(code + ": 日付重複")
        result[code] = bars
    last_dates = {bars[-1]["date"] for bars in result.values()}
    if len(last_dates) != 1:
        raise RuntimeError("銘柄間で最新の取引日が異なります。売買停止")
    return result


def nav(state):
    total = state["cash"]
    for code, pos in state["positions"].items():
        price = state["quotes"].get(code, {}).get("close")
        if price is None:
            price = pos["cost_total"] / pos["shares"]
        total += price * pos["shares"]
    return money(total)


def score(bars):
    if len(bars) < 61:
        return None
    close = [b["close"] for b in bars]
    cur = close[-1]
    mom = cur / close[-21] - 1
    r = [close[i] / close[i-1] - 1 for i in range(len(close)-20, len(close))]
    vol = statistics.pstdev(r)
    if not (cur > statistics.mean(close[-20:]) and
            cur > statistics.mean(close[-60:]) and mom > 0 and vol < 0.055):
        return None
    return {"score": mom - 1.5 * vol, "mom": mom, "vol": vol, "price": cur}


def trade(state, config, code, side, shares, price, trade_date, reason):
    if not isinstance(shares, int) or shares < 1 or not math.isfinite(price) or price <= 0:
        raise RuntimeError("無効な仮想約定")
    positions = state["positions"]
    if side == "BUY":
        cost = money(shares * price)
        if cost > state["cash"] + 1e-8:
            raise RuntimeError("買付余力超過は禁止")
        pos = positions.setdefault(code, {"name": config["watchlist"][code],
                                           "shares": 0, "cost_total": 0})
        if pos["shares"] + shares > config["holdings_cap"]:
            raise RuntimeError("S株数量上限を超過")
        pos["shares"] += shares
        pos["cost_total"] = money(pos["cost_total"] + cost)
        state["cash"] = money(state["cash"] - cost)
    elif side == "SELL":
        pos = positions.get(code)
        if pos is None or shares > pos["shares"]:
            raise RuntimeError("空売りは禁止")
        basis = pos["cost_total"] * shares / pos["shares"]
        proceeds = money(shares * price)
        state["cash"] = money(state["cash"] + proceeds)
        state["realized_pnl"] = money(state["realized_pnl"] + proceeds - basis)
        pos["shares"] -= shares
        pos["cost_total"] = money(pos["cost_total"] - basis)
        if pos["shares"] == 0:
            del positions[code]
    else:
        raise RuntimeError("無効な売買区分")
    state["trades"].append({"timestamp": trade_date + "T09:00:00+09:00", "side": side,
                             "code": code, "name": config["watchlist"][code],
                             "shares": shares, "price": money(price),
                             "notional": money(shares * price), "reason": reason})
    state["trades"] = state["trades"][-2000:]


def apply_splits(state, config, series, day):
    for code, bars in series.items():
        bar = next((b for b in bars if b["date"] == day), None)
        if not bar or bar["split"] in (0, 1) or code not in state["positions"]:
            continue
        old = state["positions"][code]["shares"]
        new = old * bar["split"]
        if abs(round(new) - new) > 1e-7 or new > config["holdings_cap"] or new < 1:
            raise RuntimeError(code + ": 分割/併合を安全処理できないため停止")
        state["positions"][code]["shares"] = int(round(new))
        state["corporate_actions"].append({"date": day, "code": code,
                                              "factor": bar["split"], "from": old, "to": int(new)})
        state["pending"] = [o for o in state["pending"] if o["code"] != code]
        state["alerts"].append(code + ": 分割・併合を反映。未約定注文は取消")


def settle(state, config, series, day):
    if not state["pending"]:
        return
    if min(o["decision_date"] for o in state["pending"]) >= day:
        return
    opens = {}
    for code, bars in series.items():
        bar = next((b for b in bars if b["date"] == day), None)
        if bar is None:
            raise RuntimeError(day + ": 一部始値が欠損。約定停止")
        opens[code] = bar["open"]
    orders = sorted(state["pending"], key=lambda o: o["side"] != "SELL")
    state["pending"] = []
    for order in orders:
        code, side, wanted = order["code"], order["side"], order["shares"]
        shares = wanted
        if side == "SELL":
            shares = min(wanted, state["positions"].get(code, {}).get("shares", 0))
        else:
            reserved = money(wanted * order["reserve_unit"])
            shares = min(wanted, int(min(state["cash"], reserved) // opens[code]))
        if shares >= 1:
            trade(state, config, code, side, shares, opens[code], day, order["reason"])
        if shares != wanted:
            state["alerts"].append(day + " " + code + ": 価格変動または余力不足で一部/全部見送り")


def review(state, config, series, day):
    week = date.fromisoformat(day).isocalendar()
    week_id = str(week.year) + "-W" + str(week.week).zfill(2)
    if state["last_review"] == week_id:
        return
    ranked = []
    for code, bars in series.items():
        subset = [bar for bar in bars if bar["date"] <= day]
        item = score(subset)
        if item:
            ranked.append((code, item))
    ranked.sort(key=lambda r: r[1]["score"], reverse=True)
    chosen = ranked[:config["max_holdings"]]
    selected = {c: v for c, v in chosen}
    current_nav = nav(state)
    targets = {}
    for code, v in chosen:
        allocation = min(config["max_weight"],
                         config["max_invested"] / config["max_holdings"]) * current_nav
        targets[code] = min(config["holdings_cap"], int(allocation // v["price"]))
    pending = []
    for code, pos in state["positions"].items():
        diff = pos["shares"] - targets.get(code, 0)
        if diff > 0 and (code not in selected or diff >= 2):
            pending.append({"code": code, "side": "SELL", "shares": diff,
                            "decision_date": day, "reserve_unit": 0,
                            "reason": "週次見直し：選定対象外または保有上限の縮小"})
    reservable = max(0, state["cash"] - 0.01)
    for code, item in chosen:
        held = state["positions"].get(code, {}).get("shares", 0)
        need = targets[code] - held
        if need <= 0 or (held and need < 2):
            continue
        reserve_unit = money(item["price"] * (1 + config["buffer"]))
        shares = min(need, int(reservable // reserve_unit))
        if shares < 1:
            continue
        reservable = money(reservable - shares * reserve_unit)
        pending.append({"code": code, "side": "BUY", "shares": shares,
                        "decision_date": day, "reserve_unit": reserve_unit,
                        "reason": "20日騰落率 " + format(item["mom"], "+.1%") +
                        "、日次変動率 " + format(item["vol"], ".1%") + "、20/60日移動平均上"})
    if sum(o["shares"] * o["reserve_unit"] for o in pending if o["side"] == "BUY") > state["cash"] + 0.01:
        raise RuntimeError("予約額が現金を超過")
    state["pending"] = pending
    previous = next((s for s in reversed(state["snapshots"])
                     if s["date"] <= (date.fromisoformat(day)-timedelta(days=6)).isoformat()), None)
    base = previous["total"] if previous else state["initial_cash"]
    delta = money(current_nav - base)
    names = "、".join(c + " " + config["watchlist"][c] for c, _ in chosen) or "該当なし（現金待機）"
    state["reports"].append({
        "date": day, "week": week_id,
        "summary": "総資産 " + format(current_nav, ",.0f") + "円。直近約1週間の増減 " +
                   format(delta, "+,.0f") + "円。選定: " + names +
                   "。仮想注文予約 " + str(len(pending)) + "件。",
        "next": "次の取引日の始値を取得後に仮想約定。翌週木曜日に再評価。",
        "risk": "最大3銘柄・1銘柄30%目安・株数99以下。非公式株価、株式分割、寄付きギャップに注意。"})
    state["reports"] = state["reports"][-100:]
    state["last_review"] = week_id


def update(state, config, series, today):
    state = copy.deepcopy(state)
    last_dates = {bars[-1]["date"] for bars in series.values()}
    if len(last_dates) != 1:
        raise RuntimeError("最新株価日が不一致")
    latest = next(iter(last_dates))
    if date.fromisoformat(latest) > today or (today - date.fromisoformat(latest)).days > 5:
        raise RuntimeError("価格日付が未来または古すぎるため売買を停止")
    prev = state.get("last_processed")
    if prev is None:
        # The initial account starts flat; never backfill trades before inception.
        state["last_processed"] = latest
    else:
        sessions = sorted(b["date"] for b in next(iter(series.values()))
                          if prev < b["date"] <= latest)
        for day in sessions:
            apply_splits(state, config, series, day)
            settle(state, config, series, day)
            state["last_processed"] = day
    state["quotes"] = {code: {"close": bars[-1]["close"], "date": latest}
                       for code, bars in series.items()}
    state["last_price_date"] = latest
    # Review after Thursday close; Friday opening prices are recorded after the fact.
    if today.weekday() == 3 and latest == today.isoformat() and not state["pending"]:
        review(state, config, series, latest)
    snapshot = {"date": latest, "total": nav(state), "cash": state["cash"]}
    state["snapshots"] = [s for s in state["snapshots"] if s["date"] != latest]
    state["snapshots"].append(snapshot)
    state["snapshots"].sort(key=lambda s: s["date"])
    state["snapshots"] = state["snapshots"][-550:]
    state["last_run"] = datetime.now(JST).isoformat(timespec="seconds")
    if state["cash"] < -0.001:
        raise RuntimeError("負の現金残高を検出")
    return state


def publish(state):
    save_json(ROOT / "docs" / "state.json", state)


def self_test():
    c = read_json(ROOT / "config.json")
    s = read_json(ROOT / "data" / "state.json")
    assert c["initial_cash"] == s["cash"] if not s["trades"] else True
    test = {"cash": 10000, "positions": {}, "trades": [], "realized_pnl": 0}
    trade(test, c, "7203", "BUY", 2, 1000, "2026-01-05", "unit test")
    assert test["cash"] == 8000 and test["positions"]["7203"]["shares"] == 2
    trade(test, c, "7203", "SELL", 1, 1100, "2026-01-06", "unit test")
    assert test["cash"] == 9100 and test["realized_pnl"] == 100
    before = copy.deepcopy(test)
    try:
        trade(test, c, "7203", "BUY", 100, 1000, "2026-01-07", "fail")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Overspend test failed")
    assert test == before
    print("Self-test passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--render-only", action="store_true")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    if args.test:
        self_test()
        return
    config = read_json(ROOT / "config.json")
    state = read_json(ROOT / "data" / "state.json")
    if not args.render_only:
        quotes = retrieve(config)
        updated = update(state, config, quotes, datetime.now(JST).date())
        save_json(ROOT / "data" / "state.json", updated)
        state = updated
    publish(state)
    print("Updated dashboard data: cash=" + str(state["cash"]) +
          " / trades=" + str(len(state["trades"])) +
          " / positions=" + str(len(state["positions"])))


if __name__ == "__main__":
    main()
