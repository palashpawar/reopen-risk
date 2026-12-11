# Reopen Risk

**Live:** https://reopen-risk.vercel.app · Built for Long Tail, the CoinGecko API hackathon on Solana (Trading & Financial Markets track).

Tokenized stocks like NVDAx trade on Solana around the clock, but the real stock market doesn't. When news breaks over a weekend, the first people to trade on it in Monday's pre-market are trading against the pool's liquidity providers. I wanted to know how much that costs LPs. So I pulled every swap in the NVDAx, TSLAx and SPYx Raydium pools during US pre-market hours since each pool launched, and measured LP profit trade by trade.

![NVDAx: cumulative LP profit in week-start vs Tue–Fri pre-market](docs/nvdax-dark.png)

## What I found

I started with a simple idea. If Monday pre-market is reliably bad for LPs, they should pull liquidity every Sunday night. Before looking at the full history, I wrote down what "reliably" would mean. The week-start pre-market had to lose money in at least 70% of weeks, its 90% confidence interval had to sit below zero, and Tuesday–Friday pre-market had to be roughly flat.

That rule failed. Week-start pre-market lost money in 55% of weeks for NVDAx and 48% for TSLAx. What the data does show is a fat tail.

- NVDAx LPs lost $33.6k in week-start pre-markets since May 1. $32.2k of it came on one morning, Nov 23. NVDA had dropped 14% the Friday before, and NVDAx went from about $136 to $167 in the hour before the open. One swap alone cost LPs $5.8k.
- TSLAx LPs lost $15.5k, and $12.0k of that was Dec 7.
- SPYx barely moved (−$728).
- Tuesday–Friday pre-market made money in all three pools.

So this tool doesn't tell you when to pull out. It tells you what staying in through the reopen has cost per dollar of liquidity, on average and in the bad weeks, and it links each of the worst losses to the actual trades on Solscan.

![Exposure calculator and the worst week-starts for TSLAx](docs/exposure.png)

## How CoinGecko API is used

All trade and price data comes from the CoinGecko API's on-chain endpoints (Analyst plan).

- `GET /onchain/networks/solana/pools/{pool}/trades/range` gives every swap in each pre-market window (4:00–10:30 ET, so there's room for the 15-minute markout) on every US trading day since launch. That's 1.48M swaps across 572 windows. I use each swap's direction, token amounts (for the fill price), USD volume and transaction hash.
- `GET /onchain/networks/solana/pools/{pool}/ohlcv/minute` gives minute candles. I use them for the price 15 minutes after each fill.
- `GET /onchain/networks/solana/pools/{pool}` gives the pool's current `reserve_in_usd`, which the exposure calculator uses to scale the pool's numbers down to your position.

The API key lives in `.env` and is only used by `validate.py` when building the data. The site is static and never sees it.

## How Solana is used

The three pools are Raydium CLMM pools on Solana (NVDAx/USDC, TSLAx/USDC, SPYx/USDC), and every number on the site comes from their on-chain swaps.

The fee split is read straight from the chain. `validate.py` calls `getAccountInfo` on each pool, checks it's owned by the Raydium CLMM program, follows it to its AmmConfig account and decodes the trade fee and the protocol and fund cuts. All three pools charge 10 bps per swap and LPs keep 84% of it (8.4 bps). That number goes into every P&L figure.

The costliest trades on each bad morning link to their Solana transactions on Solscan, so anyone can check them.

![TSLAx in light mode](docs/tslax-light.png)

## How LP profit is measured

For each swap, the LPs took the other side at the fill price. I mark that position to the price 15 minutes later:

profit = side × (fill − price 15 min later) ÷ fill − protocol cut

Side is +1 when the trader bought (so the LPs sold) and −1 when the trader sold. Fill prices come from the token amounts, so they already include the fee. "Week-start" is the first trading day after the weekend, which is Tuesday after a Monday holiday.

Candle closes are last-trade prices, so they bounce between the bid and the ask. To make sure that wasn't driving the result, I also scored everything against the midpoint of the latest buy and sell fills. The two measures agree to within a few bps.

There are limits to this. A 15-minute markout isn't an LP's booked P&L, because it ignores hedging, rebalancing and where a position's range sits. The calculator assumes your liquidity gets the same share of trades as its share of the pool's TVL, which isn't exactly true in a concentrated-liquidity pool. And almost all of the loss is from October onward, so the last-12-weeks column matters more than the since-launch one.

## Run it yourself

To just look at the site, you don't need a key. The data is already in `site/data.json`:

```bash
python3 -m http.server -d site 8000   # then open http://localhost:8000
```

To rebuild the data yourself, you need Python 3.10+ with numpy and pandas, and a CoinGecko API key on the Analyst plan or higher (`trades/range` needs it).

```bash
pip install numpy pandas
cp .env.example .env               # then paste your key after COINGECKO_API_KEY=
python3 validate.py fetch-monday   # pre-market swaps and candles back to launch, into data/ (about 15 min)
python3 validate.py monday         # the pre-registered test, prints PASS or FAIL
python3 validate.py site           # writes site/data.json
python3 -m http.server -d site 8000
```

`python3 validate.py fetch` and `python3 validate.py analyze` are the first study I ran (30 days of LP profit by market session). That's what pointed me at the Monday pre-market.

Data: [Powered by CoinGecko API](https://www.coingecko.com/en/api/). This is a research tool, not investment advice.
