import asyncio
import logging
import random
import re
import weakref
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands
from discord.ext import commands
from pymongo import ReturnDocument

from views.giveaway import (
    GiveawayModal,
    GiveawayView,
    LeaveView,
    OpenFormView,
    ParticipantsView,
    mention_list,
    to_timestamp,
)

logger = logging.getLogger("CreedBot")

GIVEAWAY_ROLE = "Giveaways"
MIN_DURATION = 60
MAX_DURATION = 30 * 86400
MAX_WINNERS = 20
REFRESH_DELAY = 3  # seconds; groups entry count updates to stay clear of rate limits
NO_MENTIONS = discord.AllowedMentions.none()
CANNOT_CREATE = f"You need the **{GIVEAWAY_ROLE}** role or Manage Server to create giveaways."

# Every accepted unit starts with a different letter, which is how it is looked up
UNIT_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
_DURATION_PART = (
    r"(\d+)\s*(weeks?|wks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])"
)
_DURATION_SEPARATOR = r"(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*)"
DURATION_PART_REGEX = re.compile(_DURATION_PART, re.IGNORECASE)
DURATION_REGEX = re.compile(
    rf"{_DURATION_PART}(?:{_DURATION_SEPARATOR}{_DURATION_PART})*", re.IGNORECASE
)


def parse_duration(text: str) -> int:
    """Parse '1d12h', '2 hours', '1 day, 6 hours and 30 mins' etc. into seconds.

    Separate from the reminder parser on purpose: reminders only take short units.
    Raises ValueError with a user-facing message.
    """
    text = text.strip()
    if not DURATION_REGEX.fullmatch(text):
        raise ValueError("Invalid duration. Use something like `30m`, `1d12h`, `2 hours` or `1 day 6 hours`.")
    return sum(
        int(amount) * UNIT_SECONDS[unit[0].lower()]
        for amount, unit in DURATION_PART_REGEX.findall(text)
    )


def can_create(member) -> bool:
    return member.guild_permissions.manage_guild or any(
        role.name.casefold() == GIVEAWAY_ROLE.casefold() for role in member.roles
    )


def can_manage(member, doc: dict) -> bool:
    return member.id == doc["host_id"] or member.guild_permissions.manage_guild


def parse_giveaway_id(text: str):
    """Accept a giveaway ID or a link to the giveaway message. Returns None if invalid."""
    match = re.search(r"(?:^|/)(\d{15,20})/?$", text.strip())
    return int(match.group(1)) if match else None


def parse_form(values: dict) -> dict:
    """Validate the raw form values. Raises ValueError with a user-facing message."""
    duration = parse_duration(values["duration"])
    if not MIN_DURATION <= duration <= MAX_DURATION:
        raise ValueError("Duration must be between 1 minute and 30 days.")
    try:
        winner_count = int(values["winners"])
    except ValueError:
        raise ValueError("Number of winners must be a whole number.") from None
    if not 1 <= winner_count <= MAX_WINNERS:
        raise ValueError(f"Number of winners must be between 1 and {MAX_WINNERS}.")
    prize = values["prize"].strip()
    if not prize:
        raise ValueError("Prize cannot be empty.")
    return {
        "duration": duration,
        "winner_count": winner_count,
        "prize": prize,
        "description": values["description"].strip() or None,
    }


class Giveaway(commands.Cog):
    """Create and manage giveaways.

    A giveaway's status goes active -> drawing -> ended, or active -> cancelled.
    Entries are only accepted while active, so they are frozen once drawing starts.
    """

    def __init__(self, client):
        self.client = client
        self.wake = asyncio.Event()
        self.draw_lock = asyncio.Lock()  # one draw, cancel or reroll at a time
        self.render_locks = weakref.WeakValueDictionary()
        self.pending_refreshes = {}  # giveaway id -> task
        self.scheduler_task = None
        self.persistent_view = None

    @property
    def giveaways(self):
        return self.client.db.giveaways

    async def cog_load(self):
        self.persistent_view = GiveawayView(self)
        self.client.add_view(self.persistent_view)
        self.scheduler_task = asyncio.create_task(self.run_scheduler())

    def cog_unload(self):
        self.scheduler_task.cancel()
        for task in self.pending_refreshes.values():
            task.cancel()
        self.persistent_view.stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """The blocklist in on_message does not cover slash commands or buttons."""
        if interaction.user.id in self.client.blocklist:
            await interaction.response.send_message("You cannot use this bot.", ephemeral=True)
            return False
        return True

    # ------------------------------------------------------------------
    # Scheduler
    # ------------------------------------------------------------------

    async def run_scheduler(self):
        """Ends giveaways on time, including those that expired while offline."""
        await self.client.wait_until_ready()
        try:
            unannounced = [d async for d in self.giveaways.find({"status": "ended", "announced": False})]
            for doc in unannounced:
                await self.announce_result(doc)
        except Exception as e:
            logger.error("Failed to announce pending giveaway results", exc_info=e)

        while True:
            try:
                self.wake.clear()
                # "drawing" is included to retry a draw that was interrupted
                doc = await self.giveaways.find_one(
                    {"status": {"$in": ["active", "drawing"]}}, sort=[("ends_at", 1)]
                )
                if doc is None:
                    await self.wake.wait()
                    continue

                delay = doc["ends_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
                if delay.total_seconds() > 0:
                    try:
                        await asyncio.wait_for(self.wake.wait(), timeout=delay.total_seconds())
                    except asyncio.TimeoutError:
                        pass
                    continue

                await self.finish(doc["_id"])
            except Exception as e:
                logger.error("Error in giveaway scheduler loop", exc_info=e)
                await asyncio.sleep(5)

    # ------------------------------------------------------------------
    # Drawing and announcing
    # ------------------------------------------------------------------

    async def pick_winners(self, doc: dict, count: int, exclude=()) -> list:
        """Randomly pick up to `count` entrants who are still in the server."""
        excluded = set(exclude)
        candidates = [user_id for user_id in doc["entries"] if user_id not in excluded]
        random.SystemRandom().shuffle(candidates)
        guild = self.client.get_guild(doc["guild_id"])

        winners = []
        for user_id in candidates:
            if len(winners) == count:
                break
            if guild and not guild.get_member(user_id):
                try:
                    await guild.fetch_member(user_id)
                except discord.NotFound:
                    continue  # left the server
                except discord.HTTPException:
                    pass  # could not tell, so give them the benefit of the doubt
            winners.append(user_id)
        return winners

    async def finish(self, giveaway_id: int, early: bool = False):
        """Draw and announce the winners. Returns None if it was not running."""
        async with self.draw_lock:
            changes = {"status": "drawing"}
            if early:
                changes["ends_at"] = datetime.now(timezone.utc)
            doc = await self.giveaways.find_one_and_update(
                {"_id": giveaway_id, "status": {"$in": ["active", "drawing"]}},
                {"$set": changes},
                return_document=ReturnDocument.AFTER,
            )
            if doc is None:
                return None
            winners = await self.pick_winners(doc, doc["winner_count"])
            doc = await self.giveaways.find_one_and_update(
                {"_id": giveaway_id},
                {"$set": {"status": "ended", "winners": winners, "announced": False}},
                return_document=ReturnDocument.AFTER,
            )
        logger.info("Giveaway %s ended with %d entries. Winners: %s", giveaway_id, len(doc["entries"]), winners)
        await self.announce_result(doc)
        return doc

    async def announce_result(self, doc: dict):
        await self.render(doc["_id"])
        if doc["winners"]:
            text = f"🎉 Congratulations {mention_list(doc['winners'])}! You won **{doc['prize']}**!"
        else:
            text = f"The giveaway for **{doc['prize']}** has ended with no eligible entries, so nobody won."
        try:
            await self.announce(doc, text, doc["winners"])
        except (discord.Forbidden, discord.NotFound) as e:
            # Retrying cannot help here; the winners stay in the database
            logger.warning("Cannot announce giveaway %s: %s", doc["_id"], e)
        except discord.HTTPException as e:
            logger.error("Failed to announce giveaway %s; will retry on restart", doc["_id"], exc_info=e)
            return
        await self.giveaways.update_one({"_id": doc["_id"]}, {"$set": {"announced": True}})

    async def get_channel(self, doc: dict):
        return self.client.get_channel(doc["channel_id"]) or await self.client.fetch_channel(doc["channel_id"])

    async def announce(self, doc: dict, text: str, user_ids: list):
        """Post in the giveaway's channel, pinging only the given users."""
        channel = await self.get_channel(doc)
        url = f"https://discord.com/channels/{doc['guild_id']}/{doc['channel_id']}/{doc['_id']}"
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="View giveaway", url=url))
        await channel.send(
            text,
            view=view,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(user_id) for user_id in user_ids]
            ),
        )

    # ------------------------------------------------------------------
    # Giveaway message
    # ------------------------------------------------------------------

    def build_view(self, doc: dict) -> GiveawayView:
        view = GiveawayView(self, doc)
        # Stopped views are not tracked by discord.py, so clicks always go to the
        # persistent view and finished giveaways do not pile up in memory.
        view.stop()
        return view

    async def render(self, giveaway_id: int):
        """Redraw the giveaway message from the database.

        Locked and re-read each time, so a late entry count update can never
        overwrite the ended state.
        """
        lock = self.render_locks.get(giveaway_id)
        if lock is None:
            lock = self.render_locks[giveaway_id] = asyncio.Lock()
        async with lock:
            doc = await self.giveaways.find_one({"_id": giveaway_id})
            if doc is None:
                return
            try:
                channel = await self.get_channel(doc)
                await channel.get_partial_message(giveaway_id).edit(
                    view=self.build_view(doc), allowed_mentions=NO_MENTIONS
                )
            except discord.HTTPException as e:
                logger.warning("Could not update giveaway message %s: %s", giveaway_id, e)

    def schedule_refresh(self, giveaway_id: int):
        """Update the entry count soon, merging bursts of clicks into one edit."""
        if giveaway_id in self.pending_refreshes:
            return

        async def refresh():
            try:
                await asyncio.sleep(REFRESH_DELAY)
            finally:
                self.pending_refreshes.pop(giveaway_id, None)
            await self.render(giveaway_id)

        self.pending_refreshes[giveaway_id] = asyncio.create_task(refresh())

    # ------------------------------------------------------------------
    # Button handlers
    # ------------------------------------------------------------------

    async def handle_enter(self, interaction: discord.Interaction):
        giveaway_id, user_id = interaction.message.id, interaction.user.id
        result = await self.giveaways.update_one(
            {
                "_id": giveaway_id,
                "status": "active",
                "ends_at": {"$gt": datetime.now(timezone.utc)},
                "entries": {"$ne": user_id},
            },
            {"$push": {"entries": user_id}},
        )
        if result.modified_count:
            await interaction.response.send_message("🎉 You have entered the giveaway. Good luck!", ephemeral=True)
            self.schedule_refresh(giveaway_id)
            return

        doc = await self.giveaways.find_one({"_id": giveaway_id})
        if doc and doc["status"] == "active" and user_id in doc["entries"]:
            await interaction.response.send_message(
                "You have already entered this giveaway. Do you want to leave?",
                view=LeaveView(self, giveaway_id),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message("This giveaway is no longer running.", ephemeral=True)

    async def remove_entry(self, giveaway_id: int, user_id: int) -> bool:
        result = await self.giveaways.update_one(
            {"_id": giveaway_id, "status": "active", "entries": user_id},
            {"$pull": {"entries": user_id}},
        )
        if result.modified_count:
            self.schedule_refresh(giveaway_id)
        return bool(result.modified_count)

    async def handle_participants(self, interaction: discord.Interaction):
        doc = await self.giveaways.find_one({"_id": interaction.message.id})
        if not doc or not doc["entries"]:
            await interaction.response.send_message("Nobody has entered this giveaway.", ephemeral=True)
            return
        view = ParticipantsView(doc["entries"])
        if view.last_page:
            await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=view.embed(), ephemeral=True)

    # ------------------------------------------------------------------
    # Creating
    # ------------------------------------------------------------------

    async def create_giveaway(self, interaction: discord.Interaction, values: dict, launcher=None):
        """Handle a submitted form."""
        redtick = self.client.emotes.get("redtick", "❌")
        if not can_create(interaction.user):
            await interaction.response.send_message(
                f"{redtick} You no longer have permission to create giveaways.", ephemeral=True
            )
            return
        try:
            form = parse_form(values)
        except ValueError as e:
            await interaction.response.send_message(
                f"{redtick} {e}",
                view=OpenFormView(self, interaction.user.id, "Edit and try again", values, launcher),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        message = None
        try:
            # The ID is the message's ID, so the message has to exist first
            placeholder = discord.ui.LayoutView()
            placeholder.add_item(discord.ui.TextDisplay("🎁 Starting a giveaway..."))
            message = await interaction.channel.send(view=placeholder)

            now = datetime.now(timezone.utc)
            doc = {
                "_id": message.id,
                "guild_id": interaction.guild_id,
                "channel_id": message.channel.id,
                "host_id": interaction.user.id,
                "prize": form["prize"],
                "description": form["description"],
                "winner_count": form["winner_count"],
                "created_at": now,
                "ends_at": now + timedelta(seconds=form["duration"]),
                "status": "active",
                "entries": [],
                "winners": [],
                "rerolls": [],
                "announced": False,
            }
            await self.giveaways.insert_one(doc)
            await message.edit(view=self.build_view(doc), allowed_mentions=NO_MENTIONS)
        except Exception as e:
            if isinstance(e, discord.Forbidden):
                reason = "I don't have permission to send messages in this channel."
            else:
                reason = "Something went wrong while creating the giveaway. Please try again."
                logger.error("Failed to create giveaway", exc_info=e)
            if message:
                try:
                    await self.giveaways.delete_one({"_id": message.id})
                    await message.delete()
                except Exception as cleanup_error:
                    logger.error("Failed to clean up giveaway %s", message.id, exc_info=cleanup_error)
            await interaction.followup.send(f"{redtick} {reason}", ephemeral=True)
            return

        self.wake.set()
        logger.info("Giveaway %s created by %s (%s) in channel %s", message.id, interaction.user, interaction.user.id, message.channel.id)
        await interaction.followup.send(
            f"{self.client.emotes.get('greentick', '✅')} **Giveaway created!** It ends <t:{to_timestamp(doc['ends_at'])}:R>.\n"
            f"**ID:** `{message.id}` (use this with `greroll`, `gend` and `gcancel`)",
            ephemeral=True,
        )
        if launcher:
            try:
                await launcher.delete()
            except discord.HTTPException:
                pass

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def fail(self, ctx, text: str):
        await ctx.send(f"{self.client.emotes.get('redtick', '❌')} {text}", ephemeral=True)

    async def confirm(self, ctx, doc: dict, text: str):
        """Confirm success, unless the result is already visible right here."""
        if ctx.interaction or ctx.channel.id != doc["channel_id"]:
            await ctx.send(f"{self.client.emotes.get('greentick', '✅')} {text}", ephemeral=True)

    async def find_managed(self, ctx, giveaway_id: str):
        """Fetch a giveaway the user may manage, or explain why not and return None."""
        parsed = parse_giveaway_id(giveaway_id)
        doc = parsed and await self.giveaways.find_one({"_id": parsed, "guild_id": ctx.guild.id})
        if not doc:
            await self.fail(ctx, "No giveaway with that ID was found in this server.")
            return None
        if not can_manage(ctx.author, doc):
            await self.fail(ctx, "Only the giveaway's host or someone with Manage Server can do that.")
            return None
        return doc

    async def open_form(self, interaction: discord.Interaction):
        """Open the giveaway form for a slash command."""
        if not can_create(interaction.user):
            await interaction.response.send_message(
                f"{self.client.emotes.get('redtick', '❌')} {CANNOT_CREATE}", ephemeral=True
            )
            return
        await interaction.response.send_modal(GiveawayModal(self))

    @commands.hybrid_command(name="gcreate", aliases=["gstart"])
    @commands.guild_only()
    async def gcreate(self, ctx):
        """Create a giveaway. Needs the Giveaways role or Manage Server."""
        if ctx.interaction:
            await self.open_form(ctx.interaction)
            return
        if not can_create(ctx.author):
            await self.fail(ctx, CANNOT_CREATE)
            return
        # Discord only lets a form open from an interaction, so offer a button
        view = OpenFormView(self, ctx.author.id, "Create giveaway")
        view.launcher = await ctx.send("Click below to set up your giveaway.", view=view, delete_after=300)

    # Aliases only apply to prefix commands, so /gstart is registered separately
    @app_commands.command(name="gstart")
    @app_commands.guild_only()
    async def gstart(self, interaction: discord.Interaction):
        """Create a giveaway. Same as /gcreate."""
        await self.open_form(interaction)

    @commands.hybrid_command(name="greroll")
    @commands.guild_only()
    @app_commands.describe(
        giveaway_id="The ID shown on the giveaway",
        winners="How many new winners to draw (default: same as the giveaway)",
    )
    async def greroll(self, ctx, giveaway_id: str, winners: commands.Range[int, 1, MAX_WINNERS] = None):
        """Draw new winners for an ended giveaway. Previous winners are excluded."""
        await ctx.defer(ephemeral=True)
        doc = await self.find_managed(ctx, giveaway_id)
        if not doc:
            return

        async with self.draw_lock:
            doc = await self.giveaways.find_one({"_id": doc["_id"]})
            if doc["status"] != "ended":
                await self.fail(ctx, "Only giveaways that have ended can be rerolled.")
                return
            previous = set(doc["winners"]).union(*(r["winners"] for r in doc["rerolls"]))
            count = winners or doc["winner_count"]
            new_winners = await self.pick_winners(doc, count, exclude=previous)
            if not new_winners:
                await self.fail(ctx, "There are no eligible participants left to draw from.")
                return
            await self.giveaways.update_one(
                {"_id": doc["_id"]},
                {"$push": {"rerolls": {
                    "winners": new_winners,
                    "by": ctx.author.id,
                    "at": datetime.now(timezone.utc),
                }}},
            )
        logger.info("Giveaway %s rerolled by %s (%s). Winners: %s", doc["_id"], ctx.author, ctx.author.id, new_winners)

        text = f"🎉 **Reroll!** Congratulations {mention_list(new_winners)}! You won **{doc['prize']}**!"
        if len(new_winners) < count:
            text += f"\n-# Only {len(new_winners)} of {count} could be drawn, as no other eligible participants were left."
        try:
            await self.announce(doc, text, new_winners)
        except discord.HTTPException as e:
            logger.warning("Cannot announce reroll of giveaway %s: %s", doc["_id"], e)
            await self.fail(ctx, f"I drew {mention_list(new_winners)} but could not post in <#{doc['channel_id']}>.")
            return
        await self.confirm(ctx, doc, f"Drew {len(new_winners)} new winner(s).")

    @commands.hybrid_command(name="gend")
    @commands.guild_only()
    @app_commands.describe(giveaway_id="The ID shown on the giveaway")
    async def gend(self, ctx, giveaway_id: str):
        """End a running giveaway now and draw its winners."""
        await ctx.defer(ephemeral=True)
        doc = await self.find_managed(ctx, giveaway_id)
        if not doc:
            return
        if doc["status"] != "active" or not await self.finish(doc["_id"], early=True):
            await self.fail(ctx, "That giveaway is no longer running.")
            return
        await self.confirm(ctx, doc, "Giveaway ended.")

    @commands.hybrid_command(name="gcancel")
    @commands.guild_only()
    @app_commands.describe(giveaway_id="The ID shown on the giveaway")
    async def gcancel(self, ctx, giveaway_id: str):
        """Cancel a running giveaway without drawing winners."""
        await ctx.defer(ephemeral=True)
        doc = await self.find_managed(ctx, giveaway_id)
        if not doc:
            return
        async with self.draw_lock:
            result = await self.giveaways.update_one(
                {"_id": doc["_id"], "status": "active"}, {"$set": {"status": "cancelled"}}
            )
        if not result.modified_count:
            await self.fail(ctx, "That giveaway is no longer running.")
            return
        logger.info("Giveaway %s cancelled by %s (%s)", doc["_id"], ctx.author, ctx.author.id)
        await self.render(doc["_id"])
        await ctx.send(
            f"{self.client.emotes.get('greentick', '✅')} Giveaway for **{doc['prize']}** cancelled.",
            ephemeral=True, allowed_mentions=NO_MENTIONS,
        )


async def setup(client):
    await client.add_cog(Giveaway(client))
