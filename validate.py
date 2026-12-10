"""Session Clock validation: do xStock LPs win or lose by US market session?

python validate.py fees     # pool fee split, read from the Raydium CLMM accounts on Solana
python validate.py fetch    # 30 days of trades + minute candles from CoinGecko -> data/
python validate.py analyze  # coverage check, markouts by session, PASS/FAIL
python validate.py fetch-monday && python validate.py monday  # pre-market back to launch: week-start vs Tue-Fri
python validate.py site     # site/data.json for the page
"""
import base64, datetime as dt, json, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

POOLS = {  # all Raydium CLMM, quoted in USDC
    "NVDAx": "49iMatQtoyabsYAQc8GafVq6aeBFVDxSRH44oiatyyw6",
    "TSLAx": "8aDaBQkTrS6HVMjyc6EZebgdiaXhLYGriDWKWWp1NpFF",
    "SPYx": "6truu3rZuiB9rKQg4VYC3Dt3QwV7DgwGqXrYUcrvnDDE",
}
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
RAYDIUM_CLMM = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK"
CG = "https://pro-api.coingecko.com/api/v3/onchain/networks/solana/pools/"
RPC = "https://api.mainnet-beta.solana.com"
ET = ZoneInfo("America/New_York")
HOLIDAYS = {dt.date(2026, 11, 26), dt.date(2026, 12, 25)}  # NYSE closed
EARLY_CLOSE = {dt.date(2026, 11, 27)}  # 13:00 ET
DAYS, HORIZONS = 30, (15, 60)
DATA = Path(__file__).parent / "data"


def api_key():
    for line in (Path(__file__).parent / ".env").read_text().splitlines():
        if line.startswith("COINGECKO_API_KEY="):
            return line.split("=", 1)[1].strip()
    sys.exit("COINGECKO_API_KEY missing from .env")


def get(url, headers=None, body=None):
    """GET (or POST json body) with backoff on 429/5xx. Never logs headers."""
    for attempt in range(8):
        req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})},
                                     data=json.dumps(body).encode() if body else None)
        if body:
            req.add_header("Content-Type", "application/json")
        try:
            return json.load(urllib.request.urlopen(req, timeout=60))
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise SystemExit(f"HTTP {e.code} on {url.split('?')[0]}: {e.read()[:300]!r}")
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(2 ** attempt)
    raise SystemExit(f"gave up on {url.split('?')[0]}")


# ---------- Solana: fee split straight from the pool's on-chain config ----------
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58(b):
    n, s = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        s = B58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


def account(addr):
    v = get(RPC, body={"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                       "params": [addr, {"encoding": "base64"}]})["result"]["value"]
    return v["owner"], base64.b64decode(v["data"][0])


def fees(pool):
    """LP share of each swap, as a fraction of notional. Layouts: raydium-clmm PoolState / AmmConfig."""
    owner, d = account(pool)
    assert owner == RAYDIUM_CLMM, owner
    assert USDC in (b58(d[73:105]), b58(d[105:137])), "offset check failed: USDC mint not where expected"
    _, c = account(b58(d[9:41]))
    proto, trade, fund = (int.from_bytes(c[o:o + 4], "little") for o in (43, 47, 53))
    assert 0 < trade < 100_000 and proto + fund < 1_000_000, (proto, trade, fund)  # units of 1e-6
    return {"trade_fee": trade / 1e6, "non_lp_cut": (proto + fund) / 1e6,
            "lp_fee": trade / 1e6 * (1 - (proto + fund) / 1e6)}


# ---------- CoinGecko: trades/range (Analyst) + minute candles ----------
COLS = ["ts", "kind", "vol_usd", "from_amt", "to_amt", "tx", "id"]


def trade_range(pool, a, b, hdr):
    """Every trade in [a, b] (one cursor chain). Both ends are inclusive, so callers de-duplicate on id."""
    rows, cursor = [], None
    while True:
        q = f"{CG}{pool}/trades/range?from={a}&to={b}&per_page=300" + (f"&cursor={cursor}" if cursor else "")
        r = get(q, hdr)
        rows += [(x["attributes"]["block_timestamp"], x["attributes"]["kind"], x["attributes"]["volume_in_usd"],
                  x["attributes"]["from_token_amount"], x["attributes"]["to_token_amount"], x["attributes"]["tx_hash"],
                  x["id"]) for x in r["data"]]
        cursor = r.get("meta", {}).get("next_cursor")
        if not cursor:
            return rows


def fetch(name, pool):
    DATA.mkdir(exist_ok=True)
    hdr = {"x-cg-pro-api-key": api_key()}
    to = int(time.time()) - 120
    frm = to - int(DAYS * 86400) + 300  # endpoint caps the window at 30 days

    def window(a, b):
        rows = trade_range(pool, a, b, hdr)
        print(f"  {name} {dt.datetime.fromtimestamp(a, dt.timezone.utc):%m-%d}: {len(rows):,} trades", flush=True)
        return rows

    edges = list(range(frm, to, 3 * 86400)) + [to]
    with ThreadPoolExecutor(8) as ex:  # 8 chains in flight stays near the 500/min limit; get() backs off on 429
        chunks = ex.map(lambda ab: window(*ab), zip(edges, edges[1:]))
    df = pd.DataFrame([r for c in chunks for r in c], columns=COLS)
    rows = df.drop_duplicates("id").drop(columns="id")
    rows.to_csv(DATA / f"{name}_trades.csv", index=False)

    candles, before = {}, to + 3600
    while before > frm - 3600:
        q = f"{CG}{pool}/ohlcv/minute?aggregate=1&limit=1000&currency=token&include_empty_intervals=true&before_timestamp={before}"
        lst = get(q, hdr)["data"]["attributes"]["ohlcv_list"]
        if not lst:
            break
        candles.update({c[0]: c for c in lst})
        before = min(candles) - 1
    pd.DataFrame(sorted(candles.values()), columns=["t", "o", "h", "l", "c", "v"]).to_csv(DATA / f"{name}_min.csv", index=False)
    print(f"{name}: {len(rows):,} trades, {len(candles):,} minute candles", flush=True)


# ---------- Analysis ----------
def session(t):
    """US-equity session for an ET timestamp. Fri 20:00 -> Sun 20:00 is the weekend."""
    d, wd, m = t.date(), t.weekday(), t.hour * 60 + t.minute
    if wd == 5 or (wd == 6 and m < 1200) or (wd == 4 and m >= 1200):
        return "weekend"
    if d in HOLIDAYS and 240 <= m < 1200:
        return "holiday"
    close = 780 if d in EARLY_CLOSE else 960
    if 570 <= m < 600: return "open 9:30-10"
    if 600 <= m < close: return "regular"
    if close <= m < 1200: return "post"
    if 240 <= m < 570: return "pre 4-9:30"
    return "overnight"


def markouts(name, fee):
    tr = pd.read_csv(DATA / f"{name}_trades.csv")
    mn = pd.read_csv(DATA / f"{name}_min.csv").set_index("t")["c"]
    tr["t"] = pd.to_datetime(tr.ts, utc=True)
    tr["epoch"] = (tr.t - pd.Timestamp(0, tz="UTC")) // pd.Timedelta("1s")  # unit-safe (pandas 3 uses us)
    buy = tr.kind.eq("buy")
    tr["px"] = np.where(buy, tr.from_amt / tr.to_amt, tr.to_amt / tr.from_amt)  # USDC per share, incl. fee
    tr["s"] = np.where(buy, 1, -1)  # +1: LP sold the share
    et = tr.t.dt.tz_convert(ET)
    tr["session"] = [session(x) for x in et]
    tr["day"] = [(x - dt.timedelta(hours=4)).date() if s != "weekend" else (x - dt.timedelta(days=x.weekday())).date()
                 for x, s in zip(et, tr.session)]
    tr["mid0"] = (tr.epoch // 60 * 60 - 60).map(mn)  # close of the minute before the trade
    for h in HORIZONS:
        tr[f"mid{h}"] = (tr.epoch // 60 * 60 + h * 60).map(mn)
        # LP P&L as a fraction of notional: realized spread (includes the fee) minus the protocol/fund cut
        tr[f"lp{h}"] = tr.s * (tr.px - tr[f"mid{h}"]) / tr.px - fee["trade_fee"] * fee["non_lp_cut"]
    return tr


def boot(g, col, n=2000, rng=np.random.default_rng(0)):
    """bps per $ traded, with a 90% CI from resampling whole session-days."""
    d = g.assign(pnl=g[col] * g.vol_usd).groupby("day")[["pnl", "vol_usd"]].sum()
    pnl, vol = d.pnl.to_numpy(), d.vol_usd.to_numpy()
    idx = rng.integers(0, len(d), (n, len(d)))
    draws = pnl[idx].sum(1) / vol[idx].sum(1) * 1e4
    return pnl.sum() / vol.sum() * 1e4, *np.percentile(draws, [5, 95]), len(d)


def analyze():
    worst, verdict = {}, True
    for name, pool in POOLS.items():
        fee = fees(pool)
        tr = markouts(name, fee)
        mn = pd.read_csv(DATA / f"{name}_min.csv")
        print(f"\n=== {name}  trade fee {fee['trade_fee']*1e4:.1f} bps, LP keeps {(1-fee['non_lp_cut']):.0%}")

        # Step 1: coverage + trades vs candles
        weekdays = {d for d, s in zip(tr.day, tr.session) if s not in ("weekend", "holiday")}
        hv = tr.groupby(tr.epoch // 3600).vol_usd.sum()
        cv = mn.groupby(mn.t // 3600).v.sum()  # candle volume is in quote (USDC) units
        both = pd.concat([hv, cv], axis=1, keys=["trades", "candles"]).dropna()
        both = both[both.candles > 1000]
        ratio = both.trades / both.candles
        px_err = (tr.px / tr.mid0 - 1).abs().median()
        print(f"trades {len(tr):,} | {tr.t.min():%m-%d %H:%M} -> {tr.t.max():%m-%d %H:%M} UTC | "
              f"{len(weekdays)} trading days | hourly trades/candles median {ratio.median():.3f}, "
              f"within ±10%: {ratio.between(0.9, 1.1).mean():.0%} | median |fill/mid-1| {px_err*1e4:.1f} bps")
        eff = (tr.s * (tr.px - tr.mid0) / tr.px).median() * 1e4
        print(f"median effective half-spread {eff:.1f} bps (should be >= the fee if fills include it)")
        verdict &= len(weekdays) >= 20

        for h in HORIZONS:
            res = {s: boot(g.dropna(subset=[f"lp{h}"]), f"lp{h}") for s, g in tr.groupby("session")}
            print(f"  h={h}m  {'session':14} {'bps':>7} {'90% CI':>17} {'days':>5} {'vol share':>9}")
            vol = tr.groupby("session").vol_usd.sum()
            for s, (b, lo, hi, n) in sorted(res.items(), key=lambda kv: -kv[1][0]):
                print(f"         {s:14} {b:7.2f} [{lo:7.2f},{hi:7.2f}] {n:5} {vol[s]/vol.sum():9.1%}")
            if h == 15:
                core = {s: v for s, v in res.items() if s != "holiday"}
                best, wst = max(core, key=lambda s: core[s][0]), min(core, key=lambda s: core[s][0])
                worst[name] = wst
                gap, sep = core[best][0] - core[wst][0], core[best][1] > core[wst][2]
                print(f"  best {best} vs worst {wst}: gap {gap:.2f} bps, CIs separate: {sep}")
                if name == "NVDAx":
                    verdict &= gap >= 5 and sep
    agree = max(list(worst.values()).count(s) for s in worst.values()) >= 2
    print(f"\nworst session per pool: {worst} -> same in >=2 pools: {agree}")
    print("PASS" if verdict and agree else "FAIL")


# ---------- Monday test: first pre-market after the weekend vs Tue-Fri, back to pool launch ----------
LAUNCH = {"NVDAx": dt.date(2026, 5, 1), "TSLAx": dt.date(2026, 2, 11), "SPYx": dt.date(2026, 2, 11)}
CLOSED = HOLIDAYS | {dt.date(2026, m, d) for m, d in [(1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19), (7, 3), (9, 7)]}


def trading_days(a, b):
    """[(date, is first trading day of its week)]. A Monday holiday makes Tuesday the first pre-market after the weekend."""
    days = [a + dt.timedelta(i) for i in range((b - a).days + 1)]
    days = [d for d in days if d.weekday() < 5 and d not in CLOSED]
    first = {}
    for d in days:
        first.setdefault(d.isocalendar()[:2], d)
    return [(d, first[d.isocalendar()[:2]] == d) for d in days]


def fetch_premarket(name, pool):
    hdr, now = {"x-cg-pro-api-key": api_key()}, time.time()

    def one(day):
        d, first = day
        a = int(dt.datetime(d.year, d.month, d.day, 4, tzinfo=ET).timestamp())
        b = a + 390 * 60  # 4:00-10:30 ET: pre-market, plus an hour of fills to price the 60m markout
        if b > now - 120:
            return [], []
        rows = [r + (d.isoformat(), first) for r in trade_range(pool, a, b, hdr)]
        q = f"{CG}{pool}/ohlcv/minute?aggregate=1&limit=1000&currency=token&include_empty_intervals=true&before_timestamp={b + 120}"
        return rows, get(q, hdr)["data"]["attributes"]["ohlcv_list"]

    with ThreadPoolExecutor(8) as ex:
        out = list(ex.map(one, trading_days(LAUNCH[name], dt.date.today())))
    pd.DataFrame([r for rows, _ in out for r in rows], columns=COLS + ["day", "first"]).to_csv(DATA / f"{name}_pre_trades.csv", index=False)
    pd.DataFrame([c for _, cs in out for c in cs], columns=["t", "o", "h", "l", "c", "v"]).drop_duplicates("t").to_csv(DATA / f"{name}_pre_min.csv", index=False)
    print(f"{name}: {sum(len(r) for r, _ in out):,} trades over {sum(1 for r, _ in out if r)} pre-market windows", flush=True)


def premarket(name, fee):
    """Pre-market (4:00-9:30 ET) trades with fill price px, LP side s, and end prices for each markout."""
    tr = pd.read_csv(DATA / f"{name}_pre_trades.csv").drop_duplicates("id")
    mn = pd.read_csv(DATA / f"{name}_pre_min.csv").set_index("t")["c"]
    tr["epoch"] = (pd.to_datetime(tr.ts, utc=True) - pd.Timestamp(0, tz="UTC")) // pd.Timedelta("1s")
    tr = tr.sort_values("epoch", kind="stable").reset_index(drop=True)
    buy = tr.kind.eq("buy")
    tr["px"] = np.where(buy, tr.from_amt / tr.to_amt, tr.to_amt / tr.from_amt)
    tr["s"] = np.where(buy, 1, -1)
    for h in HORIZONS:
        tr[f"candle{h}"] = (tr.epoch // 60 * 60 + h * 60).map(mn)
        # trade mid: halfway between the latest buy and latest sell fill, so the end price carries no bounce
        q = pd.DataFrame({"epoch": tr.epoch + h * 60})
        last = [pd.merge_asof(q, tr.loc[m, ["epoch", "px"]], on="epoch", tolerance=900).px for m in (buy, ~buy)]
        tr[f"tmid{h}"] = (last[0] + last[1]).to_numpy() / 2
    pre = tr[[session(x) == "pre 4-9:30" for x in pd.to_datetime(tr.ts, utc=True).dt.tz_convert(ET)]]
    return pre, fee["trade_fee"] * fee["non_lp_cut"]


def monday():
    ok = True
    for name, pool in POOLS.items():
        pre, cut = premarket(name, fees(pool))
        print(f"\n=== {name}  since {LAUNCH[name]}  pre-market trades {len(pre):,}")
        print(f"  {'group':9} {'price':6} {'h':>3} {'bps':>7} {'90% CI':>17} {'days':>5} {'losing days':>11}")
        for first, g in pre.groupby("first"):
            for m, h in [(m, h) for m in ("candle", "tmid") for h in HORIZONS]:
                g2 = g.assign(lp=g.s * (g.px - g[f"{m}{h}"]) / g.px - cut).dropna(subset=["lp"])
                b, lo, hi, n = boot(g2, "lp")
                daily = g2.assign(p=g2.lp * g2.vol_usd).groupby("day").p.sum()
                grp = "first/wk" if first else "Tue-Fri"
                print(f"  {grp:9} {m:6} {h:>3} {b:7.2f} [{lo:7.2f},{hi:7.2f}] {n:5} {(daily < 0).mean():11.0%}")
                if (m, h) == ("candle", 15) and name in ("NVDAx", "TSLAx"):  # the pre-registered test
                    ok &= ((daily < 0).mean() >= 0.7 and hi < 0) if first else (lo <= 0 <= hi)
        f = pre[pre["first"]]
        d = f.assign(p=(f.s * (f.px - f.candle15) / f.px - cut) * f.vol_usd).groupby("day").agg(p=("p", "sum"), v=("vol_usd", "sum"))
        print("  first/wk by day (bps, candle15):", " ".join(f"{k[5:]}:{r.p / r.v * 1e4:+.0f}" for k, r in d.iterrows()))
    print("\nPASS" if ok else "\nFAIL")


def site():
    """Daily pre-market LP P&L on the pre-registered measure (15m candle markout) -> site/data.json"""
    hdr, out = {"x-cg-pro-api-key": api_key()}, {}
    for name, pool in POOLS.items():
        fee = fees(pool)
        pre, cut = premarket(name, fee)
        pre = pre.assign(pnl=(pre.s * (pre.px - pre.candle15) / pre.px - cut) * pre.vol_usd).dropna(subset=["pnl"])
        d = pre.groupby(["day", "first"]).agg(pnl=("pnl", "sum"), vol=("vol_usd", "sum")).reset_index().round(2)
        worst = d[d["first"]].nsmallest(5, "pnl").day
        out[name] = {
            "pool": pool, "launch": LAUNCH[name].isoformat(),
            "trade_fee_bps": round(fee["trade_fee"] * 1e4, 2), "lp_fee_bps": round(fee["lp_fee"] * 1e4, 2),
            "tvl": float(get(f"{CG}{pool}", hdr)["data"]["attributes"]["reserve_in_usd"]),
            "days": d.values.tolist(),  # [day, first trading day of week, LP P&L $, volume $]
            "worst_trades": {day: pre[pre.day == day].nsmallest(3, "pnl")[["tx", "pnl"]].round(2).values.tolist() for day in worst},
        }
    (Path(__file__).parent / "site").mkdir(exist_ok=True)
    (Path(__file__).parent / "site" / "data.json").write_text(json.dumps({"built": dt.date.today().isoformat(), "pools": out}))
    print({n: (len(p["days"]), round(p["tvl"])) for n, p in out.items()})


def selfcheck():
    e = lambda *a: dt.datetime(*a, tzinfo=ET)
    assert session(e(2026, 12, 7, 9, 45)) == "open 9:30-10"
    assert session(e(2026, 12, 5, 12, 0)) == "weekend" and session(e(2026, 12, 4, 21, 0)) == "weekend"
    assert session(e(2026, 12, 6, 20, 30)) == "overnight" and session(e(2026, 12, 8, 5, 0)) == "pre 4-9:30"
    assert session(e(2026, 11, 26, 12, 0)) == "holiday" and session(e(2026, 11, 27, 14, 0)) == "post"
    # LP sold a share at 100, price then rose to 101: LP lost 1% before the protocol cut
    assert abs(1 * (100 - 101) / 100 + 0.01) < 1e-12
    wk = dict(trading_days(dt.date(2026, 9, 7), dt.date(2026, 9, 11)))  # Labor Day Monday
    assert dt.date(2026, 9, 7) not in wk and wk[dt.date(2026, 9, 8)] and not wk[dt.date(2026, 9, 9)]


if __name__ == "__main__":
    selfcheck()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "analyze"
    if cmd == "fees":
        for n, p in POOLS.items():
            print(n, fees(p))
    elif cmd == "fetch":
        for n, p in POOLS.items():
            fetch(n, p)
    elif cmd == "fetch-monday":
        for n, p in POOLS.items():
            fetch_premarket(n, p)
    elif cmd == "monday":
        monday()
    elif cmd == "site":
        site()
    else:
        analyze()
