# New-coin paper bot (Solana / BNB / Ethereum)

Virtual-money bot. It never touches a wallet or private key.

## Run on any server (Ubuntu VPS example)

    sudo apt install -y python3 python3-pip tmux
    pip install -r requirements.txt
    tmux new -s bot
    python3 bot.py
    # detach: Ctrl+B then D   | re-attach: tmux attach -t bot

Check results any time:

    python3 bot.py --stats

Files created next to bot.py: state.json (open positions, balance), trades.csv (every closed trade), bot.log.

## What it does

1. Scans DexScreener's newest tokens on Solana, BSC, Ethereum every 60 seconds.
2. Keeps only: market cap >= $100k, liquidity >= $20k, liquidity >= 5% of market cap,
   age 30 min to 48 h, real volume and buy/sell balance, not already pumped.
3. Runs a security check (GoPlus for BSC/ETH, RugCheck for Solana). No data = skip.
4. Buys $10 virtual (max 3 open at once), with 3% slippage + 0.5% fee assumed on each side.
5. Exits on: +30% take-profit, -10% stop-loss, trailing stop (-8% from peak after +15%),
   12 h time stop, or liquidity falling by half.
6. Stops opening new trades for the day after $20 of losses.

## Change settings

Create config.json with only the values you want to change, for example:

    {"trade_size_usd": 5, "take_profit_pct": 40, "chains": ["solana"]}

## Important

- Paper results are better than real results: real trades can fail, slip more, or hit honeypots
  that the checkers miss. Judge the bot only after 5-7 days of paper data.
- Never put a seed phrase or private key into this project, a config file, or a chat.
- Live trading is deliberately not included.
