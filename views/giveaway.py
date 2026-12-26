import discord
from datetime import datetime, timezone
from discord import SeparatorSpacing, ui

GIVEAWAY_COLOR = 0x5865F2
ENDED_COLOR = 0x4E5058
PARTICIPANTS_PER_PAGE = 20


def to_timestamp(value: datetime) -> int:
    """Unix timestamp of a datetime. MongoDB returns naive datetimes, which are UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


def mention_list(user_ids) -> str:
    return ", ".join(f"<@{user_id}>" for user_id in user_ids)


class GiveawayView(ui.LayoutView):
    """The public giveaway message.

    The buttons have fixed custom_ids and look the giveaway up by message ID, so one
    instance registered with client.add_view() serves every giveaway, even after a
    restart. Build that instance without a doc.
    """

    def __init__(self, cog, doc: dict = None):
        super().__init__(timeout=None)
        self.cog = cog

        enter = ui.Button(
            label="Enter",
            emoji="🎉",
            style=discord.ButtonStyle.success,
            custom_id="giveaway:enter",
            disabled=doc is not None and doc["status"] != "active",
        )
        enter.callback = cog.handle_enter
        participants = ui.Button(
            label="Participants",
            emoji="👥",
            style=discord.ButtonStyle.secondary,
            custom_id="giveaway:participants",
        )
        participants.callback = cog.handle_participants
        buttons = ui.ActionRow(enter, participants)

        if doc is None:
            self.add_item(buttons)
            return

        header = f"## 🎁 {doc['prize']}"
        if doc.get("description"):
            header += f"\n{doc['description']}"

        self.add_item(ui.Container(
            ui.TextDisplay(header),
            ui.Separator(spacing=SeparatorSpacing.small),
            ui.TextDisplay(self._details(doc)),
            ui.Separator(spacing=SeparatorSpacing.small),
            buttons,
            ui.TextDisplay(f"-# Giveaway ID: `{doc['_id']}`"),
            accent_color=GIVEAWAY_COLOR if doc["status"] == "active" else ENDED_COLOR,
        ))

    @staticmethod
    def _details(doc: dict) -> str:
        timestamp = to_timestamp(doc["ends_at"])
        status = doc["status"]
        if status == "active":
            time_line = f"**Ends:** <t:{timestamp}:R> (<t:{timestamp}:f>)"
        elif status == "cancelled":
            time_line = "**Cancelled**"
        else:
            time_line = f"**Ended:** <t:{timestamp}:R> (<t:{timestamp}:f>)"

        lines = [
            time_line,
            f"**Hosted by:** <@{doc['host_id']}>",
            f"**Entries:** {len(doc['entries']):,}",
            f"**Winners:** {doc['winner_count']}",
        ]
        if status == "ended":
            lines.append(f"**Won by:** {mention_list(doc['winners']) or 'No eligible entries'}")
        return "\n".join(lines)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.cog.interaction_check(interaction)


class GiveawayModal(ui.Modal, title="Create a Giveaway"):
    """Giveaway form. `values` pre-fills it when the user retries after a mistake."""

    def __init__(self, cog, values: dict = None, launcher: discord.Message = None):
        super().__init__(timeout=900)
        self.cog = cog
        self.launcher = launcher
        values = values or {}

        self.duration = ui.TextInput(
            label="Duration", placeholder="e.g. 30m, 1d12h, 2 hours (1 minute to 30 days)",
            default=values.get("duration"), max_length=50,
        )
        self.winners = ui.TextInput(
            label="Number of winners", placeholder="1 to 20",
            default=values.get("winners", "1"), max_length=2,
        )
        self.prize = ui.TextInput(
            label="Prize", default=values.get("prize"), max_length=200,
        )
        self.description = ui.TextInput(
            label="Description (optional)", style=discord.TextStyle.paragraph,
            default=values.get("description"), required=False, max_length=1000,
        )
        for item in (self.duration, self.winners, self.prize, self.description):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        values = {
            "duration": self.duration.value,
            "winners": self.winners.value,
            "prize": self.prize.value,
            "description": self.description.value,
        }
        await self.cog.create_giveaway(interaction, values, self.launcher)


class OpenFormView(ui.View):
    """A button that opens the giveaway form, for !gcreate and for retrying."""

    def __init__(self, cog, author_id: int, label: str, values: dict = None,
                 launcher: discord.Message = None):
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.values = values
        self.launcher = launcher
        self.open_form.label = label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This form is not for you.", ephemeral=True)
            return False
        return True

    @ui.button(emoji="🎁", style=discord.ButtonStyle.primary)
    async def open_form(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(
            GiveawayModal(self.cog, self.values, self.launcher)
        )


class LeaveView(ui.View):
    """Ephemeral prompt shown when someone who already entered clicks Enter again."""

    def __init__(self, cog, giveaway_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.giveaway_id = giveaway_id

    @ui.button(label="Leave giveaway", style=discord.ButtonStyle.danger)
    async def leave(self, interaction: discord.Interaction, button: ui.Button):
        left = await self.cog.remove_entry(self.giveaway_id, interaction.user.id)
        text = "You have left the giveaway." if left else "You are no longer in this giveaway, or it has ended."
        await interaction.response.edit_message(content=text, view=None)
        self.stop()

    @ui.button(label="Stay", style=discord.ButtonStyle.secondary)
    async def stay(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.edit_message(content="You are still entered. Good luck!", view=None)
        self.stop()


class ParticipantsView(ui.View):
    """Ephemeral, paginated list of entrants."""

    def __init__(self, entries: list):
        super().__init__(timeout=300)
        self.entries = entries
        self.page = 0
        self.last_page = (len(entries) - 1) // PARTICIPANTS_PER_PAGE
        self._refresh_buttons()

    def _refresh_buttons(self):
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= self.last_page

    def embed(self) -> discord.Embed:
        start = self.page * PARTICIPANTS_PER_PAGE
        rows = self.entries[start:start + PARTICIPANTS_PER_PAGE]
        embed = discord.Embed(
            title=f"Participants ({len(self.entries):,})",
            description="\n".join(f"{i}. <@{user_id}>" for i, user_id in enumerate(rows, start + 1)),
            color=GIVEAWAY_COLOR,
        )
        embed.set_footer(text=f"Page {self.page + 1} of {self.last_page + 1}")
        return embed

    async def _turn(self, interaction: discord.Interaction, step: int):
        self.page += step
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: ui.Button):
        await self._turn(interaction, -1)

    @ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: ui.Button):
        await self._turn(interaction, 1)
