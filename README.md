# DiscomarketBot

A Polymarket-like Discord bot with virtual EUR wallets, daily rewards, two-outcome markets, betting, and owner-controlled per-user market settlement permissions.

## Setup

1. Create a Discord application and bot at <https://discord.com/developers/applications>.
2. Copy `.env.example` to `.env` and fill in:
   - `DISCORD_TOKEN`
   - `BOT_OWNER_ID` with your Discord user ID
   - optional: `DISCORD_GUILD_ID` with your server ID for instant command syncing while testing
3. Install dependencies:

```powershell
pip install -r requirements.txt
```

4. Run the bot:

```powershell
python bot.py
```

## Commands

- `/tutorial` - show bot commands and market rules.
- `/claim_daily` - claim the daily 100 EUR reward once per UTC day.
- `/balance [user]` - show a wallet balance.
- `/leaderboard` - show the top 10 wealthiest users on the server.
- `/create_market question outcome_a outcome_b` - create a two-outcome market.
- `/bet market_id outcome amount_eur` - bet on outcome `1` or `2`.
- `/markets` - list open markets in the server.
- `/market market_id` - show market details.
- `/lock_market market_id` - stop new bets without resolving the market.
- `/close_market market_id winning_outcome` - settle a market with winning outcome `1` or `2`.
- `/unresolve_market market_id` - mark a market unresolved and refund all bets.
- `/set_close_permission user enabled` - owner-only. Allows or removes one user's ability to close markets. Everyone is disabled by default except the owner.
- `/settings` - show server settings.

## Settlement Rules

Bets are deducted from wallets immediately. Locked markets do not accept new bets, but can still be resolved or marked unresolved later. When a market resolves:

- Winning users receive their original stake back.
- Winners can profit at most as much as they bet.
- Profit is paid from the losing side.
- If the losing side cannot cover all winner profit, the losing pool is split proportionally by winner bet size.
- If the losing side has more than enough to cover capped winner profit, the leftover losing pool is returned proportionally to losing bettors by bet size.
- Losing bets receive no refund unless there is leftover after winner profit is paid.
- If a market is unresolved, every bettor receives their full stake back.






