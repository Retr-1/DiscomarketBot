import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("BOT_OWNER_ID", "0"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "discomarket.sqlite3")
DAILY_REWARD_CENTS = int(Decimal(os.getenv("DAILY_REWARD_EUR", "100")) * 100)
GUILD_ID = int(os.getenv("DISCORD_GUILD_ID") or "0")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def today_key() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def parse_eur(value: str) -> int:
    try:
        amount = Decimal(value.replace(",", ".")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, AttributeError):
        raise ValueError("Use a valid EUR amount, for example `10` or `10.50`.")
    if amount <= 0:
        raise ValueError("Amount must be greater than 0.")
    return int(amount * 100)


def eur(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f} EUR"


def split_proportionally(total: int, weights: dict[int, int]) -> dict[int, int]:
    if total <= 0 or not weights:
        return {user_id: 0 for user_id in weights}

    weight_total = sum(weights.values())
    payouts: dict[int, int] = {}
    remainders: list[tuple[int, int]] = []

    allocated = 0
    for user_id, weight in weights.items():
        raw = total * weight
        payout = raw // weight_total
        payouts[user_id] = payout
        allocated += payout
        remainders.append((raw % weight_total, user_id))

    for _, user_id in sorted(remainders, reverse=True)[: total - allocated]:
        payouts[user_id] += 1

    return payouts


@dataclass(frozen=True)
class Market:
    id: int
    guild_id: int
    creator_id: int
    question: str
    outcome_a: str
    outcome_b: str
    status: str


class Store:
    def __init__(self, path: str):
        self.path = path
        self.init()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def init(self) -> None:
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS wallets (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    balance_cents INTEGER NOT NULL DEFAULT 0,
                    last_claim_date TEXT,
                    PRIMARY KEY (guild_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS market_close_permissions (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    can_close INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS markets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    creator_id INTEGER NOT NULL,
                    question TEXT NOT NULL,
                    outcome_a TEXT NOT NULL,
                    outcome_b TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    winning_outcome INTEGER,
                    created_at TEXT NOT NULL,
                    closed_at TEXT,
                    closed_by INTEGER
                );

                CREATE TABLE IF NOT EXISTS bets (
                    market_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    outcome INTEGER NOT NULL CHECK(outcome IN (1, 2)),
                    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (market_id) REFERENCES markets(id)
                );
                """
            )

    def ensure_wallet(self, db: sqlite3.Connection, guild_id: int, user_id: int) -> None:
        db.execute(
            "INSERT OR IGNORE INTO wallets (guild_id, user_id, balance_cents) VALUES (?, ?, 0)",
            (guild_id, user_id),
        )

    def claim_daily(self, guild_id: int, user_id: int) -> tuple[bool, int, str | None]:
        claim_date = today_key()
        with self.connect() as db:
            self.ensure_wallet(db, guild_id, user_id)
            wallet = db.execute(
                "SELECT balance_cents, last_claim_date FROM wallets WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            if wallet["last_claim_date"] == claim_date:
                return False, wallet["balance_cents"], claim_date

            balance = wallet["balance_cents"] + DAILY_REWARD_CENTS
            db.execute(
                "UPDATE wallets SET balance_cents = ?, last_claim_date = ? WHERE guild_id = ? AND user_id = ?",
                (balance, claim_date, guild_id, user_id),
            )
            return True, balance, claim_date

    def balance(self, guild_id: int, user_id: int) -> int:
        with self.connect() as db:
            self.ensure_wallet(db, guild_id, user_id)
            row = db.execute(
                "SELECT balance_cents FROM wallets WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            return row["balance_cents"]

    def leaderboard(self, guild_id: int, limit: int = 10) -> list[sqlite3.Row]:
        with self.connect() as db:
            return list(
                db.execute(
                    """
                    SELECT user_id, balance_cents
                    FROM wallets
                    WHERE guild_id = ?
                    ORDER BY balance_cents DESC, user_id ASC
                    LIMIT ?
                    """,
                    (guild_id, limit),
                )
            )

    def create_market(self, guild_id: int, creator_id: int, question: str, outcome_a: str, outcome_b: str) -> int:
        with self.connect() as db:
            cursor = db.execute(
                """
                INSERT INTO markets (guild_id, creator_id, question, outcome_a, outcome_b, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, creator_id, question.strip(), outcome_a.strip(), outcome_b.strip(), now_iso()),
            )
            return cursor.lastrowid

    def get_market(self, guild_id: int, market_id: int) -> Market | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM markets WHERE guild_id = ? AND id = ?",
                (guild_id, market_id),
            ).fetchone()
            return self.row_to_market(row) if row else None

    def list_open_markets(self, guild_id: int, limit: int = 10) -> list[sqlite3.Row]:
        with self.connect() as db:
            return list(
                db.execute(
                    """
                    SELECT
                        m.*,
                        COALESCE(SUM(CASE WHEN b.outcome = 1 THEN b.amount_cents ELSE 0 END), 0) AS outcome_a_cents,
                        COALESCE(SUM(CASE WHEN b.outcome = 2 THEN b.amount_cents ELSE 0 END), 0) AS outcome_b_cents
                    FROM markets m
                    LEFT JOIN bets b ON b.market_id = m.id
                    WHERE m.guild_id = ? AND m.status IN ('open', 'locked')
                    GROUP BY m.id
                    ORDER BY m.id DESC
                    LIMIT ?
                    """,
                    (guild_id, limit),
                )
            )

    def user_bets(self, guild_id: int, user_id: int) -> list[sqlite3.Row]:
        with self.connect() as db:
            return list(
                db.execute(
                    """
                    SELECT
                        m.id AS market_id,
                        m.question,
                        m.outcome_a,
                        m.outcome_b,
                        m.status,
                        b.outcome,
                        SUM(b.amount_cents) AS amount_cents
                    FROM bets b
                    JOIN markets m ON m.id = b.market_id AND m.guild_id = b.guild_id
                    WHERE b.guild_id = ? AND b.user_id = ?
                    GROUP BY m.id, b.outcome
                    ORDER BY m.status = 'open' DESC, m.status = 'locked' DESC, m.id DESC, b.outcome ASC
                    """,
                    (guild_id, user_id),
                )
            )

    def market_totals(self, guild_id: int, market_id: int) -> tuple[int, int]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT outcome, COALESCE(SUM(amount_cents), 0) AS total
                FROM bets
                WHERE guild_id = ? AND market_id = ?
                GROUP BY outcome
                """,
                (guild_id, market_id),
            ).fetchall()
        totals = {1: 0, 2: 0}
        for row in rows:
            totals[row["outcome"]] = row["total"]
        return totals[1], totals[2]

    def place_bet(self, guild_id: int, user_id: int, market_id: int, outcome: int, amount_cents: int) -> int:
        with self.connect() as db:
            self.ensure_wallet(db, guild_id, user_id)
            market = db.execute(
                "SELECT status FROM markets WHERE guild_id = ? AND id = ?",
                (guild_id, market_id),
            ).fetchone()
            if not market:
                raise ValueError("That market does not exist on this server.")
            if market["status"] != "open":
                raise ValueError("That market is not accepting new bets.")

            wallet = db.execute(
                "SELECT balance_cents FROM wallets WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            if wallet["balance_cents"] < amount_cents:
                raise ValueError(f"You only have {eur(wallet['balance_cents'])}.")

            cursor = db.execute(
                """
                UPDATE wallets
                SET balance_cents = balance_cents - ?
                WHERE guild_id = ? AND user_id = ? AND balance_cents >= ?
                """,
                (amount_cents, guild_id, user_id, amount_cents),
            )
            if cursor.rowcount != 1:
                wallet = db.execute(
                    "SELECT balance_cents FROM wallets WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                raise ValueError(f"You only have {eur(wallet['balance_cents'])}.")

            db.execute(
                """
                INSERT INTO bets (market_id, guild_id, user_id, outcome, amount_cents, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (market_id, guild_id, user_id, outcome, amount_cents, now_iso()),
            )
            return wallet["balance_cents"] - amount_cents

    def can_close_markets(self, guild_id: int, user_id: int) -> bool:
        if user_id == OWNER_ID:
            return True
        with self.connect() as db:
            row = db.execute(
                "SELECT can_close FROM market_close_permissions WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            return bool(row and row["can_close"])

    def set_close_permission(self, guild_id: int, user_id: int, enabled: bool) -> None:
        with self.connect() as db:
            db.execute(
                """
                INSERT INTO market_close_permissions (guild_id, user_id, can_close)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET can_close = excluded.can_close
                """,
                (guild_id, user_id, 1 if enabled else 0),
            )

    def list_close_permissions(self, guild_id: int) -> list[sqlite3.Row]:
        with self.connect() as db:
            return list(
                db.execute(
                    """
                    SELECT user_id, can_close
                    FROM market_close_permissions
                    WHERE guild_id = ? AND can_close = 1
                    ORDER BY user_id
                    """,
                    (guild_id,),
                )
            )

    def lock_market(self, guild_id: int, market_id: int, locked_by: int) -> None:
        with self.connect() as db:
            market = db.execute(
                "SELECT status FROM markets WHERE guild_id = ? AND id = ?",
                (guild_id, market_id),
            ).fetchone()
            if not market:
                raise ValueError("That market does not exist on this server.")
            if market["status"] == "locked":
                raise ValueError("That market is already locked.")
            if market["status"] != "open":
                raise ValueError("That market is already resolved or unresolved.")

            db.execute(
                """
                UPDATE markets
                SET status = 'locked', closed_by = ?
                WHERE guild_id = ? AND id = ?
                """,
                (locked_by, guild_id, market_id),
            )

    def close_market(self, guild_id: int, market_id: int, winning_outcome: int, closed_by: int) -> dict[str, int]:
        losing_outcome = 2 if winning_outcome == 1 else 1
        with self.connect() as db:
            market = db.execute(
                "SELECT status FROM markets WHERE guild_id = ? AND id = ?",
                (guild_id, market_id),
            ).fetchone()
            if not market:
                raise ValueError("That market does not exist on this server.")
            if market["status"] not in ("open", "locked"):
                raise ValueError("That market is already resolved or unresolved.")

            rows = db.execute(
                """
                SELECT user_id, outcome, SUM(amount_cents) AS amount
                FROM bets
                WHERE guild_id = ? AND market_id = ?
                GROUP BY user_id, outcome
                """,
                (guild_id, market_id),
            ).fetchall()

            winning_stakes: dict[int, int] = {}
            losing_stakes: dict[int, int] = {}
            losing_total = 0
            winning_total = 0
            for row in rows:
                amount = row["amount"]
                if row["outcome"] == winning_outcome:
                    winning_stakes[row["user_id"]] = winning_stakes.get(row["user_id"], 0) + amount
                    winning_total += amount
                elif row["outcome"] == losing_outcome:
                    losing_stakes[row["user_id"]] = losing_stakes.get(row["user_id"], 0) + amount
                    losing_total += amount

            profit_pool = min(losing_total, winning_total)
            leftover_pool = losing_total - profit_pool
            profits = split_proportionally(profit_pool, winning_stakes)
            refunds = split_proportionally(leftover_pool, losing_stakes)

            for user_id, stake in winning_stakes.items():
                payout = stake + profits[user_id]
                db.execute(
                    "UPDATE wallets SET balance_cents = balance_cents + ? WHERE guild_id = ? AND user_id = ?",
                    (payout, guild_id, user_id),
                )

            for user_id, refund in refunds.items():
                if refund <= 0:
                    continue
                db.execute(
                    "UPDATE wallets SET balance_cents = balance_cents + ? WHERE guild_id = ? AND user_id = ?",
                    (refund, guild_id, user_id),
                )

            db.execute(
                """
                UPDATE markets
                SET status = 'closed', winning_outcome = ?, closed_at = ?, closed_by = ?
                WHERE guild_id = ? AND id = ?
                """,
                (winning_outcome, now_iso(), closed_by, guild_id, market_id),
            )

            return {
                "winning_total": winning_total,
                "losing_total": losing_total,
                "profit_pool": profit_pool,
                "leftover_pool": leftover_pool,
                "winner_count": len(winning_stakes),
            }

    def unresolve_market(self, guild_id: int, market_id: int, closed_by: int) -> dict[str, int]:
        with self.connect() as db:
            market = db.execute(
                "SELECT status FROM markets WHERE guild_id = ? AND id = ?",
                (guild_id, market_id),
            ).fetchone()
            if not market:
                raise ValueError("That market does not exist on this server.")
            if market["status"] not in ("open", "locked"):
                raise ValueError("That market is already resolved or unresolved.")

            rows = db.execute(
                """
                SELECT user_id, SUM(amount_cents) AS amount
                FROM bets
                WHERE guild_id = ? AND market_id = ?
                GROUP BY user_id
                """,
                (guild_id, market_id),
            ).fetchall()

            refund_total = 0
            for row in rows:
                refund = row["amount"]
                refund_total += refund
                db.execute(
                    "UPDATE wallets SET balance_cents = balance_cents + ? WHERE guild_id = ? AND user_id = ?",
                    (refund, guild_id, row["user_id"]),
                )

            db.execute(
                """
                UPDATE markets
                SET status = 'unresolved', winning_outcome = NULL, closed_at = ?, closed_by = ?
                WHERE guild_id = ? AND id = ?
                """,
                (now_iso(), closed_by, guild_id, market_id),
            )

            return {
                "refund_total": refund_total,
                "refunded_user_count": len(rows),
            }

    def row_to_market(self, row: sqlite3.Row) -> Market:
        return Market(
            id=row["id"],
            guild_id=row["guild_id"],
            creator_id=row["creator_id"],
            question=row["question"],
            outcome_a=row["outcome_a"],
            outcome_b=row["outcome_b"],
            status=row["status"],
        )


intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
store = Store(DATABASE_PATH)


def require_guild(interaction: discord.Interaction) -> int:
    if interaction.guild_id is None:
        raise app_commands.AppCommandError("Use this command inside a server.")
    return interaction.guild_id


def outcome_label(market: Market, outcome: int) -> str:
    return market.outcome_a if outcome == 1 else market.outcome_b


async def send_error(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


@bot.event
async def on_ready() -> None:
    if GUILD_ID:
        guilds = [discord.Object(id=GUILD_ID)]
    else:
        guilds = list(bot.guilds)

    if guilds:
        for guild in guilds:
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            names = ", ".join(command.name for command in synced)
            print(f"Synced {len(synced)} slash commands to guild {guild.id}: {names}")
    else:
        synced = await bot.tree.sync()
        names = ", ".join(command.name for command in synced)
        print(f"Synced {len(synced)} global slash commands: {names}")

    print(f"Logged in as {bot.user}")


TUTORIAL_TEXT = (
    "**DiscomarketBot commands**\n"
    "`/claim_daily` - claim your daily wallet reward.\n"
    "`/balance [user]` - show your balance, or another user's balance.\n"
    "`/leaderboard` - show the top 10 wealthiest users on this server.\n"
    "`/create_market question outcome_a outcome_b` - create a two-outcome market.\n"
    "`/bet market_id outcome amount_eur` - bet on outcome `1` or `2`.\n"
    "`/bets` - privately show your bets.\n"
    "`/markets` - list open and locked markets.\n"
    "`/market market_id` - show one market's totals.\n"
    "`/lock_market market_id` - stop new bets without resolving the market.\n"
    "`/close_market market_id winning_outcome` - settle a market if you have permission.\n"
    "`/unresolve_market market_id` - refund all bets and mark a market unresolved.\n"
    "`/settings` - show daily reward and close permissions.\n"
    "`/set_close_permission user enabled` - owner-only permission management.\n\n"
    "**Settlement**\n"
    "Winners get their stake back and can profit at most their stake. "
    "Profit comes from the losing side. If the losing side overpays the capped winner profit, "
    "leftover money is refunded proportionally to losing bettors."
)


@bot.tree.command(name="tutorial", description="Show bot commands and market rules.")
async def tutorial(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(TUTORIAL_TEXT, ephemeral=True)


@bot.command(name="tutorial")
async def tutorial_prefix(ctx: commands.Context) -> None:
    await ctx.send(TUTORIAL_TEXT)


@bot.tree.command(description="Claim your daily wallet reward.")
async def claim_daily(interaction: discord.Interaction) -> None:
    guild_id = require_guild(interaction)
    claimed, balance, claim_date = store.claim_daily(guild_id, interaction.user.id)
    if claimed:
        await interaction.response.send_message(
            f"Claimed {eur(DAILY_REWARD_CENTS)}. Your balance is now {eur(balance)}.",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message(
            f"You already claimed today's reward ({claim_date} UTC). Balance: {eur(balance)}.",
            ephemeral=True,
        )


@bot.tree.command(description="Show a wallet balance.")
async def balance(interaction: discord.Interaction, user: discord.User | None = None) -> None:
    guild_id = require_guild(interaction)
    target = user or interaction.user
    amount = store.balance(guild_id, target.id)
    await interaction.response.send_message(f"{target.mention} has {eur(amount)}.")


@bot.tree.command(description="Show the top 10 wealthiest users on this server.")
async def leaderboard(interaction: discord.Interaction) -> None:
    guild_id = require_guild(interaction)
    rows = store.leaderboard(guild_id)
    if not rows:
        await interaction.response.send_message("No wallet balances yet. Use `/claim_daily` to get started.")
        return

    lines = ["**Wealth leaderboard**"]
    for index, row in enumerate(rows, start=1):
        lines.append(f"{index}. <@{row['user_id']}> - {eur(row['balance_cents'])}")

    await interaction.response.send_message("\n".join(lines))


@bot.tree.command(description="Create a two-outcome prediction market.")
async def create_market(
    interaction: discord.Interaction,
    question: str,
    outcome_a: str,
    outcome_b: str,
) -> None:
    guild_id = require_guild(interaction)
    if len(question.strip()) < 5:
        await send_error(interaction, "Question is too short.")
        return
    if not outcome_a.strip() or not outcome_b.strip() or outcome_a.strip() == outcome_b.strip():
        await send_error(interaction, "Use two different non-empty outcomes.")
        return

    market_id = store.create_market(guild_id, interaction.user.id, question, outcome_a, outcome_b)
    await interaction.response.send_message(
        f"Market #{market_id} created: **{question}**\n"
        f"1. {outcome_a}\n"
        f"2. {outcome_b}"
    )


@bot.tree.command(description="Bet virtual EUR on a market outcome.")
async def bet(interaction: discord.Interaction, market_id: int, outcome: app_commands.Range[int, 1, 2], amount_eur: str) -> None:
    guild_id = require_guild(interaction)
    try:
        amount_cents = parse_eur(amount_eur)
        balance_after = store.place_bet(guild_id, interaction.user.id, market_id, outcome, amount_cents)
        market = store.get_market(guild_id, market_id)
    except ValueError as exc:
        await send_error(interaction, str(exc))
        return

    await interaction.response.send_message(
        f"You bet {eur(amount_cents)} on **{outcome_label(market, outcome)}** "
        f"in market #{market_id}. Balance: {eur(balance_after)}.",
        ephemeral=True,
    )


@bot.tree.command(description="List open and locked markets.")
async def markets(interaction: discord.Interaction) -> None:
    guild_id = require_guild(interaction)
    rows = store.list_open_markets(guild_id)
    if not rows:
        await interaction.response.send_message("No open or locked markets yet.")
        return

    lines = []
    for row in rows:
        status = "" if row["status"] == "open" else f" [{row['status']}]"
        lines.append(
            f"#{row['id']}{status} **{row['question']}** | "
            f"1: {row['outcome_a']} ({eur(row['outcome_a_cents'])}) | "
            f"2: {row['outcome_b']} ({eur(row['outcome_b_cents'])})"
        )
    await interaction.response.send_message("\n".join(lines))


@bot.tree.command(description="Show your bets privately.")
async def bets(interaction: discord.Interaction) -> None:
    guild_id = require_guild(interaction)
    rows = store.user_bets(guild_id, interaction.user.id)
    if not rows:
        await interaction.response.send_message("You have not placed any bets on this server yet.", ephemeral=True)
        return

    lines = ["**Your bets**"]
    for row in rows:
        outcome_name = row["outcome_a"] if row["outcome"] == 1 else row["outcome_b"]
        line = (
            f"#{row['market_id']} [{row['status']}] **{row['question']}** | "
            f"{row['outcome']}: {outcome_name} - {eur(row['amount_cents'])}"
        )
        if sum(len(item) + 1 for item in lines) + len(line) > 1850:
            lines.append("More bets not shown because Discord message length is limited.")
            break
        lines.append(line)

    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(description="Show market details.")
async def market(interaction: discord.Interaction, market_id: int) -> None:
    guild_id = require_guild(interaction)
    item = store.get_market(guild_id, market_id)
    if not item:
        await send_error(interaction, "That market does not exist on this server.")
        return

    total_a, total_b = store.market_totals(guild_id, market_id)
    await interaction.response.send_message(
        f"Market #{item.id} ({item.status}): **{item.question}**\n"
        f"1. {item.outcome_a}: {eur(total_a)}\n"
        f"2. {item.outcome_b}: {eur(total_b)}"
    )


@bot.tree.command(description="Lock a market so no new bets can be placed.")
async def lock_market(interaction: discord.Interaction, market_id: int) -> None:
    guild_id = require_guild(interaction)
    if not store.can_close_markets(guild_id, interaction.user.id):
        await send_error(interaction, "You do not have permission to lock markets.")
        return

    try:
        market_item = store.get_market(guild_id, market_id)
        if not market_item:
            raise ValueError("That market does not exist on this server.")
        store.lock_market(guild_id, market_id, interaction.user.id)
    except ValueError as exc:
        await send_error(interaction, str(exc))
        return

    await interaction.response.send_message(
        f"Market #{market_id} locked: **{market_item.question}**. No new bets can be placed."
    )


@bot.tree.command(description="Close and settle a market.")
async def close_market(
    interaction: discord.Interaction,
    market_id: int,
    winning_outcome: app_commands.Range[int, 1, 2],
) -> None:
    guild_id = require_guild(interaction)
    if not store.can_close_markets(guild_id, interaction.user.id):
        await send_error(interaction, "You do not have permission to close markets.")
        return

    try:
        market_item = store.get_market(guild_id, market_id)
        if not market_item:
            raise ValueError("That market does not exist on this server.")
        summary = store.close_market(guild_id, market_id, winning_outcome, interaction.user.id)
    except ValueError as exc:
        await send_error(interaction, str(exc))
        return

    await interaction.response.send_message(
        f"Market #{market_id} closed. Winning outcome: **{outcome_label(market_item, winning_outcome)}**.\n"
        f"Winners: {summary['winner_count']} | Winning stakes: {eur(summary['winning_total'])} | "
        f"Losing pool: {eur(summary['losing_total'])} | Paid profit: {eur(summary['profit_pool'])} | "
        f"Refunded leftover: {eur(summary['leftover_pool'])}"
    )


@bot.tree.command(description="Mark a market unresolved and refund all bets.")
async def unresolve_market(interaction: discord.Interaction, market_id: int) -> None:
    guild_id = require_guild(interaction)
    if not store.can_close_markets(guild_id, interaction.user.id):
        await send_error(interaction, "You do not have permission to close markets.")
        return

    try:
        market_item = store.get_market(guild_id, market_id)
        if not market_item:
            raise ValueError("That market does not exist on this server.")
        summary = store.unresolve_market(guild_id, market_id, interaction.user.id)
    except ValueError as exc:
        await send_error(interaction, str(exc))
        return

    await interaction.response.send_message(
        f"Market #{market_id} marked unresolved: **{market_item.question}**. "
        f"Refunded {eur(summary['refund_total'])} to {summary['refunded_user_count']} users."
    )


@bot.tree.command(description="Owner-only: allow or remove a user's market closing permission.")
async def set_close_permission(interaction: discord.Interaction, user: discord.User, enabled: bool) -> None:
    guild_id = require_guild(interaction)
    if interaction.user.id != OWNER_ID:
        await send_error(interaction, "Only the bot owner can change close permissions.")
        return

    store.set_close_permission(guild_id, user.id, enabled)
    state = "can now close" if enabled else "can no longer close"
    await interaction.response.send_message(f"{user.mention} {state} markets.", ephemeral=True)


@bot.tree.command(description="Show server market settings.")
async def settings(interaction: discord.Interaction) -> None:
    guild_id = require_guild(interaction)
    closers = store.list_close_permissions(guild_id)
    allowed = ", ".join(f"<@{row['user_id']}>" for row in closers) or "No extra users"
    await interaction.response.send_message(
        f"Market closing: owner always allowed; everyone else disabled by default.\n"
        f"Allowed closers: {allowed}\n"
        f"Daily reward: {eur(DAILY_REWARD_CENTS)}"
    )


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    await send_error(interaction, str(error))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
    if OWNER_ID == 0:
        raise SystemExit("BOT_OWNER_ID is missing. Add your Discord user ID to .env.")
    bot.run(TOKEN)
