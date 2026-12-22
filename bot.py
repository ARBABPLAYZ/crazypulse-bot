import asyncio
import os
import re
import sqlite3
import traceback

import discord
from discord import app_commands
from discord.ext import commands

# The bot token comes from the TOKEN variable (Railway -> Variables tab).
TOKEN = os.environ.get("TOKEN")
MAX_SLOTS = 5                # reaction role slots (a 10-slot paid tier can be added later)
MAX_MROLES = 20              # mutual role slots
MAX_TEXT = 250               # maximum characters of the panel text
DEFAULT_TEXT = "React with an emoji below to get a role. Remove your reaction to lose it."

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

class MyBot(commands.Bot):
    async def setup_hook(self):
        self.add_view(PanelView())    # keeps the Edit button on the panel working after restarts
        self.add_view(SetupView())    # keeps the reaction role setup buttons working
        self.add_view(MSetupView())   # keeps the mutual role setup buttons working
        await self.tree.sync()        # register slash commands

bot = MyBot(command_prefix="!", intents=intents)

# ---------- Database ----------
# Uses the Railway Volume (mounted at /data) when it exists, so data survives redeploys.
DB_PATH = "/data/bot.db" if os.path.isdir("/data") else "bot.db"
db = sqlite3.connect(DB_PATH)
db.execute("""CREATE TABLE IF NOT EXISTS rr_panel (
    guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER, description TEXT)""")
db.execute("""CREATE TABLE IF NOT EXISTS rr_slots2 (
    guild_id INTEGER, slot INTEGER, emoji TEXT, role_id INTEGER,
    PRIMARY KEY (guild_id, slot))""")
db.execute("""CREATE TABLE IF NOT EXISTS mroles (
    guild_id INTEGER, slot INTEGER, superior_id INTEGER, other_id INTEGER,
    PRIMARY KEY (guild_id, slot))""")
db.commit()

def is_admin(interaction: discord.Interaction):
    return interaction.user.guild_permissions.administrator

class BaseModal(discord.ui.Modal):
    async def on_error(self, interaction: discord.Interaction, error: Exception):
        traceback.print_exception(type(error), error, error.__traceback__)
        message = "Something went wrong. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass

# =====================================================
#                  REACTION ROLES
# =====================================================
PANEL_TITLE = "Reaction Roles"
SLOT_LINE = re.compile(r"^(?P<emoji>.+?)\s+→\s+<@&(?P<role>\d+)>\s*$")
not_panels = set()   # message ids already checked that are not panels

def get_panel(guild_id):
    return db.execute(
        "SELECT channel_id, message_id, description FROM rr_panel WHERE guild_id=?",
        (guild_id,)).fetchone()

def get_slots(guild_id):
    return db.execute(
        "SELECT slot, emoji, role_id FROM rr_slots2 WHERE guild_id=? ORDER BY slot",
        (guild_id,)).fetchall()

def panel_embed(guild, text):
    lines = []
    for slot, emoji, role_id in get_slots(guild.id):
        role = guild.get_role(role_id)
        lines.append(f"{emoji}  →  {role.mention if role else 'Deleted role'}")
    desc = text or DEFAULT_TEXT
    if lines:
        desc += "\n\n" + "\n".join(lines)
    return discord.Embed(title=PANEL_TITLE, description=desc, color=discord.Color.red())

def setup_embed(guild):
    panel = get_panel(guild.id)
    text = (panel[2] if panel and panel[2] else DEFAULT_TEXT)
    saved = {slot: (emoji, role_id) for slot, emoji, role_id in get_slots(guild.id)}
    lines = []
    for n in range(1, MAX_SLOTS + 1):
        if n in saved:
            emoji, role_id = saved[n]
            role = guild.get_role(role_id)
            role_text = role.mention if role else "⚠️ Deleted role"
            lines.append(f"✅ **Slot {n}:** {emoji} → {role_text}")
        else:
            lines.append(f"❌ **Slot {n}:** Empty")
    desc = (f"**Panel text:**\n{text}\n\n" + "\n".join(lines) +
            "\n\nUse the buttons below. Press **Done** when you are finished.")
    return discord.Embed(title="Reaction Roles Setup", description=desc,
                         color=discord.Color.blurple())

async def fetch_panel(guild):
    panel = get_panel(guild.id)
    if not panel:
        return None
    channel = guild.get_channel(panel[0])
    if channel is None:
        return None
    try:
        return await channel.fetch_message(panel[1])
    except (discord.NotFound, discord.Forbidden):
        return None

async def refresh_panel(guild):
    """Re-draw the panel message with the current text and slots."""
    message = await fetch_panel(guild)
    panel = get_panel(guild.id)
    if message and panel:
        await message.edit(embed=panel_embed(guild, panel[2]))
    return message

# ---------- Rebuilding the settings from the panel message ----------
def parse_panel(message):
    """Read the text and the emoji -> role lines back out of a panel message."""
    if message.author.id != bot.user.id or not message.embeds:
        return None
    embed = message.embeds[0]
    if embed.title != PANEL_TITLE:
        return None
    text_lines, slots = [], []
    for line in (embed.description or "").split("\n"):
        match = SLOT_LINE.match(line.strip())
        if match:
            slots.append((match.group("emoji").strip(), int(match.group("role"))))
        else:
            text_lines.append(line)
    return "\n".join(text_lines).strip(), slots

def restore_panel(guild, message):
    """Save the panel's settings to the database again (used if the database was wiped)."""
    parsed = parse_panel(message)
    if parsed is None:
        return False
    text, slots = parsed
    db.execute("INSERT OR REPLACE INTO rr_panel VALUES (?,?,?,?)",
               (guild.id, message.channel.id, message.id, text or DEFAULT_TEXT))
    db.execute("DELETE FROM rr_slots2 WHERE guild_id=?", (guild.id,))
    for number, (emoji, role_id) in enumerate(slots[:MAX_SLOTS], start=1):
        db.execute("INSERT OR REPLACE INTO rr_slots2 VALUES (?,?,?,?)",
                   (guild.id, number, emoji, role_id))
    db.commit()
    print(f"Restored the reaction role panel in {guild.name} from its message.")
    return True

# ---------- Check (diagnostics) ----------
async def diagnose(guild):
    me = guild.me
    lines = [f"**Database:** `{DB_PATH}`"]
    lines.append(("✅" if me.guild_permissions.manage_roles else "❌") +
                 " I have the **Manage Roles** permission")
    message = await fetch_panel(guild) if get_panel(guild.id) else None
    lines.append(("✅" if message else "❌") + " Panel message found")
    slots = get_slots(guild.id)
    lines.append(("✅" if slots else "❌") + f" {len(slots)} slot(s) saved")
    for slot, emoji, role_id in slots:
        role = guild.get_role(role_id)
        if role is None:
            lines.append(f"❌ Slot {slot} {emoji}: the role was deleted")
        elif role.managed:
            lines.append(f"❌ Slot {slot} {emoji}: {role.mention} is a bot role, I can't give it")
        elif role >= me.top_role:
            lines.append(f"❌ Slot {slot} {emoji}: {role.mention} is above my role. "
                         "Move my role higher in Server Settings → Roles.")
        else:
            lines.append(f"✅ Slot {slot} {emoji}: I can give {role.mention}")
    return "\n".join(lines)

# ---------- Buttons ----------
async def open_setup(interaction: discord.Interaction):
    """The Edit button on the panel opens the private setup message."""
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can edit this.", ephemeral=True)
    guild = interaction.guild
    if not get_panel(guild.id):
        # The settings were lost (for example after a redeploy): rebuild them from this panel.
        if not (interaction.message and restore_panel(guild, interaction.message)):
            return await interaction.response.send_message(
                "Please run `/rsetup` first.", ephemeral=True)
    await interaction.response.send_message(
        embed=setup_embed(guild), view=SetupView(guild), ephemeral=True)

async def edit_text_clicked(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    panel = get_panel(interaction.guild_id)
    current = panel[2] if panel and panel[2] else DEFAULT_TEXT
    await interaction.response.send_modal(TextModal(current))

async def check_clicked(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    report = await diagnose(interaction.guild)
    await interaction.followup.send(
        embed=discord.Embed(title="Reaction roles check", description=report,
                            color=discord.Color.blurple()),
        ephemeral=True)

async def done_clicked(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    embed = discord.Embed(
        title="Reaction Roles Setup",
        description=("Setup saved. Members can now react on the panel to get their roles.\n"
                     "Press **Edit** on the panel any time to change it."),
        color=discord.Color.green())
    await interaction.response.edit_message(embed=embed, view=None)

def make_slot_clicked(slot: int):
    async def clicked(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message(
                "Only administrators can use this.", ephemeral=True)
        await interaction.response.send_modal(SlotModal(slot, interaction.guild))
    return clicked

class PanelView(discord.ui.View):
    """Sits under the public panel message. Only administrators can use the button."""
    def __init__(self):
        super().__init__(timeout=None)
        button = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary,
                                   custom_id="rr_panel_edit")
        button.callback = open_setup
        self.add_item(button)

class SetupView(discord.ui.View):
    """The private setup message: edit the text, fill the slots, check, press Done."""
    def __init__(self, guild=None):
        super().__init__(timeout=None)
        filled = {slot for slot, _, _ in get_slots(guild.id)} if guild else set()
        text_button = discord.ui.Button(label="Edit text", style=discord.ButtonStyle.secondary,
                                        custom_id="rr_text", row=0)
        text_button.callback = edit_text_clicked
        check_button = discord.ui.Button(label="Check", style=discord.ButtonStyle.secondary,
                                         custom_id="rr_check", row=0)
        check_button.callback = check_clicked
        done_button = discord.ui.Button(label="Done", style=discord.ButtonStyle.primary,
                                        custom_id="rr_done", row=0)
        done_button.callback = done_clicked
        self.add_item(text_button)
        self.add_item(check_button)
        self.add_item(done_button)
        for n in range(1, MAX_SLOTS + 1):
            style = discord.ButtonStyle.success if n in filled else discord.ButtonStyle.secondary
            button = discord.ui.Button(label=f"Slot {n}", style=style,
                                       custom_id=f"rr_slot_{n}", row=1)
            button.callback = make_slot_clicked(n)
            self.add_item(button)

# ---------- Forms ----------
class TextModal(BaseModal):
    def __init__(self, current: str):
        super().__init__(title="Panel text")
        self.text = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=MAX_TEXT,
            required=False, default=current)
        self.add_item(discord.ui.Label(text=f"Text (max {MAX_TEXT} characters)",
                                       component=self.text))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild = interaction.guild
        new_text = (self.text.value or "").strip() or DEFAULT_TEXT
        db.execute("UPDATE rr_panel SET description=? WHERE guild_id=?", (new_text, guild.id))
        db.commit()
        await refresh_panel(guild)
        await interaction.edit_original_response(
            embed=setup_embed(guild), view=SetupView(guild))

class SlotModal(BaseModal):
    def __init__(self, slot: int, guild: discord.Guild):
        super().__init__(title=f"Slot {slot}")
        self.slot = slot
        row = db.execute("SELECT emoji, role_id FROM rr_slots2 WHERE guild_id=? AND slot=?",
                         (guild.id, slot)).fetchone()
        self.emoji = discord.ui.TextInput(
            placeholder="Example: 🎮   (leave empty to clear this slot)",
            required=False, max_length=64, default=row[0] if row else None)
        role_options = {}
        current_role = guild.get_role(row[1]) if row else None
        if current_role:
            role_options["default_values"] = [current_role]
        self.role = discord.ui.RoleSelect(
            placeholder="Choose a role", min_values=0, max_values=1,
            required=False, **role_options)
        self.add_item(discord.ui.Label(text="Emoji", component=self.emoji))
        self.add_item(discord.ui.Label(text="Role", component=self.role))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild = interaction.guild
        emoji_text = (self.emoji.value or "").strip()
        role = self.role.values[0] if self.role.values else None

        panel = await fetch_panel(guild)
        if panel is None:
            return await interaction.followup.send(
                "Panel message not found. Run `/rsetup` again.", ephemeral=True)
        old = db.execute("SELECT emoji FROM rr_slots2 WHERE guild_id=? AND slot=?",
                         (guild.id, self.slot)).fetchone()

        if not emoji_text and role is None:
            # Both empty: clear the slot.
            if old:
                try:
                    await panel.clear_reaction(discord.PartialEmoji.from_str(old[0]))
                except discord.HTTPException:
                    pass
                db.execute("DELETE FROM rr_slots2 WHERE guild_id=? AND slot=?",
                           (guild.id, self.slot))
                db.commit()
        elif not emoji_text or role is None:
            return await interaction.followup.send(
                "Fill in both the emoji and the role, or leave both empty to clear the slot.",
                ephemeral=True)
        else:
            pe = discord.PartialEmoji.from_str(emoji_text)
            key = str(pe)
            if role.is_default() or role.managed or role >= guild.me.top_role:
                return await interaction.followup.send(
                    f"I can't give {role.mention}. Move my bot role above it.", ephemeral=True)
            dup = db.execute(
                "SELECT slot FROM rr_slots2 WHERE guild_id=? AND emoji=? AND slot!=?",
                (guild.id, key, self.slot)).fetchone()
            if dup:
                return await interaction.followup.send(
                    f"{key} is already used in slot {dup[0]}.", ephemeral=True)
            try:
                await panel.add_reaction(pe)
            except discord.HTTPException:
                return await interaction.followup.send(
                    "That is not a valid emoji, or I can't use it.", ephemeral=True)
            if old and old[0] != key:
                try:
                    await panel.clear_reaction(discord.PartialEmoji.from_str(old[0]))
                except discord.HTTPException:
                    pass
            db.execute("INSERT OR REPLACE INTO rr_slots2 VALUES (?,?,?,?)",
                       (guild.id, self.slot, key, role.id))
            db.commit()

        await refresh_panel(guild)
        await interaction.edit_original_response(
            embed=setup_embed(guild), view=SetupView(guild))

# ---------- /rsetup ----------
@bot.tree.command(name="rsetup", description="Set up reaction roles in this channel")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def rsetup(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        return await interaction.response.send_message(
            "Please use this command in a normal text channel.", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    old_panel = get_panel(guild.id)
    text = old_panel[2] if old_panel and old_panel[2] else DEFAULT_TEXT
    old_message = await fetch_panel(guild) if old_panel else None

    try:
        message = await channel.send(embed=panel_embed(guild, text), view=PanelView())
    except discord.Forbidden:
        return await interaction.followup.send(
            "I can't send messages in this channel. Check my permissions.", ephemeral=True)
    if old_message:
        try:
            await old_message.delete()
        except discord.HTTPException:
            pass

    db.execute("INSERT OR REPLACE INTO rr_panel VALUES (?,?,?,?)",
               (guild.id, channel.id, message.id, text))
    db.commit()
    for _, emoji, _ in get_slots(guild.id):   # re-add the emojis of existing slots
        try:
            await message.add_reaction(discord.PartialEmoji.from_str(emoji))
        except discord.HTTPException:
            pass
    await interaction.followup.send(
        embed=setup_embed(guild), view=SetupView(guild), ephemeral=True)

# ---------- Give / remove role on reaction ----------
async def handle_reaction(payload: discord.RawReactionActionEvent, add: bool):
    if payload.guild_id is None or payload.user_id == bot.user.id:
        return
    guild = bot.get_guild(payload.guild_id)
    if guild is None:
        return

    panel = get_panel(guild.id)
    if panel is None:
        # The database has no panel (for example it was wiped by a redeploy).
        # If this reaction is on one of my own panels, rebuild the settings from it.
        if add and payload.message_author_id != bot.user.id:
            return
        if payload.message_id in not_panels:
            return
        channel = bot.get_channel(payload.channel_id)
        if channel is None or not hasattr(channel, "fetch_message"):
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException:
            return
        if not restore_panel(guild, message):
            if len(not_panels) > 2000:
                not_panels.clear()
            not_panels.add(payload.message_id)
            return
        panel = get_panel(guild.id)

    if panel[1] != payload.message_id:
        return
    row = db.execute("SELECT role_id FROM rr_slots2 WHERE guild_id=? AND emoji=?",
                     (guild.id, str(payload.emoji))).fetchone()
    if not row:
        print(f"[reaction roles] no slot is set for the emoji {payload.emoji}")
        return
    role = guild.get_role(row[0])
    if role is None:
        print(f"[reaction roles] the role for {payload.emoji} no longer exists")
        return
    member = guild.get_member(payload.user_id)
    if member is None:
        try:
            member = await guild.fetch_member(payload.user_id)
        except discord.NotFound:
            return
    if member.bot:
        return
    try:
        if add:
            await member.add_roles(role, reason="Reaction role")
        else:
            await member.remove_roles(role, reason="Reaction role")
    except discord.Forbidden:
        print(f"[reaction roles] I am not allowed to change the role {role.name}. "
              "Check that my role is above it and that I have Manage Roles.")
    except discord.HTTPException as error:
        print(f"[reaction roles] could not change the role {role.name}: {error}")

@bot.event
async def on_raw_reaction_add(payload):
    await handle_reaction(payload, True)

@bot.event
async def on_raw_reaction_remove(payload):
    await handle_reaction(payload, False)

# =====================================================
#                   MUTUAL ROLES
# =====================================================
def get_graph(guild_id, skip_slot=None):
    """Map each superior role id to the set of role ids it directly removes."""
    graph = {}
    rows = db.execute("SELECT slot, superior_id, other_id FROM mroles WHERE guild_id=?",
                      (guild_id,)).fetchall()
    for slot, superior_id, other_id in rows:
        if slot != skip_slot:
            graph.setdefault(superior_id, set()).add(other_id)
    return graph

def descendants(graph, role_id):
    """Every role that a role removes, directly or through the chain."""
    seen, stack = set(), [role_id]
    while stack:
        for nxt in graph.get(stack.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen

async def fix_member(member, graph):
    """Remove every role this member should not keep. Returns 1 if anything was removed."""
    held = {r.id for r in member.roles}
    to_remove = set()
    for role_id in held:
        to_remove |= descendants(graph, role_id)
    to_remove &= held
    roles = [member.guild.get_role(rid) for rid in to_remove]
    roles = [r for r in roles if r]
    if not roles:
        return 0
    try:
        await member.remove_roles(*roles, reason="Mutual role conflict")
        return 1
    except discord.HTTPException:
        return 0

async def sweep_guild(guild):
    """Fix every member who currently holds conflicting roles. Returns how many were fixed."""
    graph = get_graph(guild.id)
    members = set()
    for role_id in graph:
        role = guild.get_role(role_id)
        if role:
            members.update(role.members)
    fixed = 0
    for member in members:
        fixed += await fix_member(member, graph)
    return fixed

async def startup_sweep():
    for guild in bot.guilds:
        await sweep_guild(guild)

def msetup_embed(guild):
    rows = db.execute("SELECT slot, superior_id, other_id FROM mroles WHERE guild_id=?",
                      (guild.id,)).fetchall()
    saved = {slot: (a, b) for slot, a, b in rows}
    lines = []
    for n in range(1, MAX_MROLES + 1):
        if n in saved:
            a_id, b_id = saved[n]
            role_a = guild.get_role(a_id)
            role_b = guild.get_role(b_id)
            a_text = role_a.mention if role_a else "⚠️ Deleted role"
            b_text = role_b.mention if role_b else "⚠️ Deleted role"
            lines.append(f"✅ **Slot {n}:** {a_text} > {b_text}")
        else:
            lines.append(f"❌ **Slot {n}:** Empty")
    desc = ("Press a slot button to choose **Role A** (superior) and **Role B**.\n"
            "If a member has Role A, Role B is removed automatically. Pairs link up in a "
            "chain: if A > B and B > C, then Role A also removes Role C.\n\n"
            + "\n".join(lines) + "\n\nPress **Done** when you are finished.")
    return discord.Embed(
        title=f"Mutual Roles Setup: {len(saved)}/{MAX_MROLES} set",
        description=desc,
        color=discord.Color.green() if len(saved) == MAX_MROLES else discord.Color.blurple())

async def msetup_done_clicked(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    embed = discord.Embed(
        title="Mutual Roles Setup",
        description="Setup saved. Run `/msetup` any time to change it.",
        color=discord.Color.green())
    await interaction.response.edit_message(embed=embed, view=None)

def make_mslot_clicked(slot: int):
    async def clicked(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message(
                "Only administrators can use this.", ephemeral=True)
        await interaction.response.send_modal(MSlotModal(slot, interaction.guild))
    return clicked

class MSetupView(discord.ui.View):
    """The private mutual roles message: 20 slot buttons and Done."""
    def __init__(self, guild=None):
        super().__init__(timeout=None)
        rows = db.execute("SELECT slot FROM mroles WHERE guild_id=?",
                          (guild.id,)).fetchall() if guild else []
        filled = {r[0] for r in rows}
        for n in range(1, MAX_MROLES + 1):
            style = discord.ButtonStyle.success if n in filled else discord.ButtonStyle.secondary
            button = discord.ui.Button(label=f"Slot {n}", style=style,
                                       custom_id=f"mr_slot_{n}", row=(n - 1) // 5)
            button.callback = make_mslot_clicked(n)
            self.add_item(button)
        done_button = discord.ui.Button(label="Done", style=discord.ButtonStyle.primary,
                                        custom_id="mr_done", row=4)
        done_button.callback = msetup_done_clicked
        self.add_item(done_button)

class MSlotModal(BaseModal):
    def __init__(self, slot: int, guild: discord.Guild):
        super().__init__(title=f"Mutual roles: slot {slot}")
        self.slot = slot
        row = db.execute("SELECT superior_id, other_id FROM mroles WHERE guild_id=? AND slot=?",
                         (guild.id, slot)).fetchone()
        current_a = guild.get_role(row[0]) if row else None
        current_b = guild.get_role(row[1]) if row else None
        a_options = {"default_values": [current_a]} if current_a else {}
        b_options = {"default_values": [current_b]} if current_b else {}
        self.role_a = discord.ui.RoleSelect(
            placeholder="Choose Role A", min_values=0, max_values=1,
            required=False, **a_options)
        self.role_b = discord.ui.RoleSelect(
            placeholder="Choose Role B", min_values=0, max_values=1,
            required=False, **b_options)
        self.add_item(discord.ui.Label(
            text="Role A (the superior role)",
            description="If a member has this role, Role B is removed.",
            component=self.role_a))
        self.add_item(discord.ui.Label(
            text="Role B (removed when Role A is present)",
            component=self.role_b))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild = interaction.guild
        role_a = self.role_a.values[0] if self.role_a.values else None
        role_b = self.role_b.values[0] if self.role_b.values else None
        fixed = 0

        if role_a is None and role_b is None:
            # Both empty: clear the slot.
            db.execute("DELETE FROM mroles WHERE guild_id=? AND slot=?", (guild.id, self.slot))
            db.commit()
        elif role_a is None or role_b is None:
            return await interaction.followup.send(
                "Choose both Role A and Role B, or leave both empty to clear the slot.",
                ephemeral=True)
        else:
            if role_a.id == role_b.id:
                return await interaction.followup.send(
                    "Choose two different roles.", ephemeral=True)
            if role_a.is_default() or role_b.is_default():
                return await interaction.followup.send(
                    "You can't use @everyone here.", ephemeral=True)
            if role_b.managed or role_b >= guild.me.top_role:
                return await interaction.followup.send(
                    f"I can't manage {role_b.mention}. Move my bot role above it.",
                    ephemeral=True)
            # A loop (A > B and B > A) would remove both roles, so it is not allowed.
            graph = get_graph(guild.id, skip_slot=self.slot)
            if role_a.id in descendants(graph, role_b.id):
                return await interaction.followup.send(
                    "That would create a loop between the roles. Choose a different pair.",
                    ephemeral=True)
            db.execute("INSERT OR REPLACE INTO mroles VALUES (?,?,?,?)",
                       (guild.id, self.slot, role_a.id, role_b.id))
            db.commit()
            fixed = await sweep_guild(guild)

        await interaction.edit_original_response(
            embed=msetup_embed(guild), view=MSetupView(guild))
        if fixed:
            await interaction.followup.send(
                f"Fixed **{fixed}** member(s) who had conflicting roles.", ephemeral=True)

# ---------- /msetup ----------
@bot.tree.command(name="msetup", description="Set up mutual roles")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def msetup(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    await interaction.response.send_message(
        embed=msetup_embed(interaction.guild), view=MSetupView(interaction.guild),
        ephemeral=True)

# ---------- Live check: whenever a member's roles change ----------
@bot.listen("on_member_update")
async def mutual_roles_check(before: discord.Member, after: discord.Member):
    if before.roles == after.roles:
        return
    graph = get_graph(after.guild.id)
    if graph:
        await fix_member(after, graph)

# ---------- When the bot starts ----------
swept = False

@bot.event
async def on_ready():
    global swept
    print(f"Logged in as {bot.user}")
    print(f"Database: {DB_PATH}")
    if not swept:
        swept = True
        asyncio.create_task(startup_sweep())

if not TOKEN:
    raise SystemExit("The TOKEN variable is missing. Add it in Railway -> Variables.")
bot.run(TOKEN)
