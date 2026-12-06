import asyncio
import html
import os
import secrets
import sqlite3
import time
import urllib.parse

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands, tasks

# The bot token comes from the TOKEN variable (Railway -> Variables tab).
TOKEN = os.environ.get("TOKEN")
MAX_SLOTS = 15               # reaction role slots
MAX_MROLES = 20              # mutual role slots

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

class MyBot(commands.Bot):
    async def setup_hook(self):
        await self.tree.sync()      # register slash commands
        await start_web_server()    # web server used by /link
        refresh_links.start()       # re-check subscribers every 6 hours

bot = MyBot(command_prefix="!", intents=intents)

# ---------- Database ----------
# Uses the Railway Volume (mounted at /data) when it exists, so data survives redeploys.
DB_PATH = "/data/bot.db" if os.path.isdir("/data") else "bot.db"
db = sqlite3.connect(DB_PATH)
db.execute("""CREATE TABLE IF NOT EXISTS rr_setup (
    guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER)""")
db.execute("""CREATE TABLE IF NOT EXISTS rr_slots (
    guild_id INTEGER, slot INTEGER, emoji TEXT, role_id INTEGER,
    PRIMARY KEY (guild_id, slot))""")
db.execute("CREATE TABLE IF NOT EXISTS mroles_setup (guild_id INTEGER PRIMARY KEY)")
db.execute("""CREATE TABLE IF NOT EXISTS mroles (
    guild_id INTEGER, slot INTEGER, superior_id INTEGER, other_id INTEGER,
    PRIMARY KEY (guild_id, slot))""")
db.commit()

def get_setup(guild_id):
    return db.execute("SELECT channel_id, message_id FROM rr_setup WHERE guild_id=?",
                      (guild_id,)).fetchone()

def get_slots(guild_id):
    return db.execute("SELECT slot, emoji, role_id FROM rr_slots WHERE guild_id=? ORDER BY slot",
                      (guild_id,)).fetchall()

def is_admin(interaction: discord.Interaction):
    return interaction.user.guild_permissions.administrator

# =====================================================
#                  REACTION ROLES
# =====================================================
def build_embed(guild):
    lines = []
    for slot, emoji, role_id in get_slots(guild.id):
        role = guild.get_role(role_id)
        lines.append(f"{emoji}  →  {role.mention if role else 'Deleted role'}")
    desc = "React below to get a role. Remove your reaction to lose it.\n\n"
    desc += "\n".join(lines) if lines else "No roles set yet."
    return discord.Embed(title="Reaction Roles", description=desc, color=discord.Color.red())

async def fetch_panel(guild):
    setup = get_setup(guild.id)
    if not setup:
        return None
    channel = guild.get_channel(setup[0])
    if channel is None:
        return None
    try:
        return await channel.fetch_message(setup[1])
    except discord.NotFound:
        return None

async def do_setup(guild, channel: discord.TextChannel):
    msg = await channel.send(embed=build_embed(guild))
    db.execute("INSERT OR REPLACE INTO rr_setup VALUES (?,?,?)", (guild.id, channel.id, msg.id))
    db.commit()
    for _, emoji, _ in get_slots(guild.id):   # re-add the emojis of existing slots
        try:
            await msg.add_reaction(discord.PartialEmoji.from_str(emoji))
        except discord.HTTPException:
            pass
    return msg

# ---------- /setup ----------
@bot.tree.command(name="setup", description="Set the reaction roles channel")
@app_commands.describe(channel="Channel for the reaction roles panel")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def setup_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        await do_setup(interaction.guild, channel)
    except discord.Forbidden:
        return await interaction.followup.send(
            "I can't send messages in that channel. Check my permissions.", ephemeral=True)
    await interaction.followup.send(
        f"Setup done in {channel.mention}. Now use `/slot1` to `/slot{MAX_SLOTS}` in that channel.",
        ephemeral=True)

# ---------- !setup #channel ----------
@bot.command(name="setup")
@commands.has_permissions(administrator=True)
@commands.guild_only()
async def setup_prefix(ctx, channel: discord.TextChannel = None):
    if channel is None:
        return await ctx.send("Usage: `!setup #channel`")
    try:
        await do_setup(ctx.guild, channel)
    except discord.Forbidden:
        return await ctx.send("I can't send messages in that channel. Check my permissions.")
    await ctx.send(f"Setup done in {channel.mention}. Now use `/slot1` to `/slot{MAX_SLOTS}` in that channel.")

# ---------- /slot1 ... /slot15 ----------
def make_slot_command(slot: int):
    @bot.tree.command(name=f"slot{slot}", description=f"Reaction role slot {slot}")
    @app_commands.describe(emoji="Emoji to react with", role="Role to give")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def cmd(interaction: discord.Interaction, emoji: str, role: discord.Role):
        if not is_admin(interaction):
            return await interaction.response.send_message(
                "Only administrators can use this.", ephemeral=True)
        setup = get_setup(interaction.guild_id)
        if not setup:
            return await interaction.response.send_message(
                "Please run `/setup` first.", ephemeral=True)
        if interaction.channel_id != setup[0]:
            return await interaction.response.send_message(
                f"You can only use this command in <#{setup[0]}>.", ephemeral=True)

        pe = discord.PartialEmoji.from_str(emoji.strip())
        key = str(pe)

        if role.is_default() or role.managed or role >= interaction.guild.me.top_role:
            return await interaction.response.send_message(
                f"I can't give {role.mention}. Move my bot role above it.", ephemeral=True)

        dup = db.execute("SELECT slot FROM rr_slots WHERE guild_id=? AND emoji=? AND slot!=?",
                         (interaction.guild_id, key, slot)).fetchone()
        if dup:
            return await interaction.response.send_message(
                f"{key} is already used in slot {dup[0]}.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        panel = await fetch_panel(interaction.guild)
        if panel is None:
            return await interaction.followup.send(
                "Panel message not found. Run `/setup` again.", ephemeral=True)

        old = db.execute("SELECT emoji FROM rr_slots WHERE guild_id=? AND slot=?",
                         (interaction.guild_id, slot)).fetchone()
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

        db.execute("INSERT OR REPLACE INTO rr_slots VALUES (?,?,?,?)",
                   (interaction.guild_id, slot, key, role.id))
        db.commit()
        await panel.edit(embed=build_embed(interaction.guild))
        await interaction.followup.send(f"Slot {slot} saved: {key} → {role.mention}", ephemeral=True)

for i in range(1, MAX_SLOTS + 1):
    make_slot_command(i)

# ---------- Give / remove role on reaction ----------
async def handle_reaction(payload: discord.RawReactionActionEvent, add: bool):
    if payload.guild_id is None or payload.user_id == bot.user.id:
        return
    setup = get_setup(payload.guild_id)
    if not setup or setup[1] != payload.message_id:
        return
    row = db.execute("SELECT role_id FROM rr_slots WHERE guild_id=? AND emoji=?",
                     (payload.guild_id, str(payload.emoji))).fetchone()
    if not row:
        return
    guild = bot.get_guild(payload.guild_id)
    role = guild.get_role(row[0])
    if role is None:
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
        pass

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

# ---------- /msetup ----------
@bot.tree.command(name="msetup", description="Start mutual roles setup")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def msetup(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    db.execute("INSERT OR IGNORE INTO mroles_setup VALUES (?)", (interaction.guild_id,))
    db.commit()
    embed = discord.Embed(
        title="Mutual Roles Setup",
        description=(
            f"You can now set up to **{MAX_MROLES}** mutual role pairs using "
            f"`/mrole1` to `/mrole{MAX_MROLES}`.\n\n"
            "In each command, choose two roles:\n"
            "• **Role A** (superior)\n• **Role B**\n\n"
            "If a member has Role A, Role B is removed automatically. "
            "Pairs link up in a chain: if A > B and B > C, then Role A also removes Role C. "
            "When you save a slot, members who already have conflicting roles are fixed too. "
            "Each pair uses 1 slot."),
        color=discord.Color.blurple())
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ---------- /mrole1 ... /mrole20 ----------
def make_mrole_command(slot: int):
    @bot.tree.command(name=f"mrole{slot}", description=f"Mutual role pair #{slot}")
    @app_commands.describe(role_a="Superior role", role_b="Role removed when Role A is present")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def cmd(interaction: discord.Interaction, role_a: discord.Role, role_b: discord.Role):
        if not is_admin(interaction):
            return await interaction.response.send_message(
                "Only administrators can use this.", ephemeral=True)
        done = db.execute("SELECT 1 FROM mroles_setup WHERE guild_id=?",
                          (interaction.guild_id,)).fetchone()
        if not done:
            return await interaction.response.send_message(
                "Please run `/msetup` first.", ephemeral=True)
        if role_a.id == role_b.id:
            return await interaction.response.send_message(
                "Choose two different roles.", ephemeral=True)
        if role_a.is_default() or role_b.is_default():
            return await interaction.response.send_message(
                "You can't use @everyone here.", ephemeral=True)
        if role_b.managed or role_b >= interaction.guild.me.top_role:
            return await interaction.response.send_message(
                f"I can't manage {role_b.mention}. Move my bot role above it.", ephemeral=True)

        # A loop (A > B and B > A) would remove both roles, so it is not allowed.
        graph = get_graph(interaction.guild_id, skip_slot=slot)
        if role_a.id in descendants(graph, role_b.id):
            return await interaction.response.send_message(
                "That would create a loop between the roles. Choose a different pair.",
                ephemeral=True)

        db.execute("INSERT OR REPLACE INTO mroles VALUES (?,?,?,?)",
                   (interaction.guild_id, slot, role_a.id, role_b.id))
        db.commit()

        await interaction.response.defer(ephemeral=True)
        fixed = await sweep_guild(interaction.guild)
        await interaction.followup.send(
            f"Slot {slot} saved: {role_a.mention} > {role_b.mention}\n"
            f"Fixed **{fixed}** member(s) who had conflicting roles.",
            ephemeral=True)

for i in range(1, MAX_MROLES + 1):
    make_mrole_command(i)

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

# =====================================================
#                  STATUS PANELS
# =====================================================

# ---------- /slotpanel (reaction roles) ----------
@bot.tree.command(name="slotpanel", description="Show all reaction role slots")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def slotpanel(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    saved = {slot: (emoji, role_id) for slot, emoji, role_id in get_slots(interaction.guild_id)}
    lines = []
    for n in range(1, MAX_SLOTS + 1):
        if n in saved:
            emoji, role_id = saved[n]
            role = interaction.guild.get_role(role_id)
            role_text = role.mention if role else "⚠️ Deleted role"
            lines.append(f"✅ **Slot {n}:** {emoji} → {role_text}")
        else:
            lines.append(f"❌ **Slot {n}:** Empty")
    done = len(saved)
    embed = discord.Embed(
        title=f"Reaction Roles: {done}/{MAX_SLOTS} set",
        description="\n".join(lines),
        color=discord.Color.green() if done == MAX_SLOTS else discord.Color.orange())
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ---------- /mpanel (mutual roles) ----------
@bot.tree.command(name="mpanel", description="Show all mutual role slots")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def mpanel(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    rows = db.execute("SELECT slot, superior_id, other_id FROM mroles WHERE guild_id=?",
                      (interaction.guild_id,)).fetchall()
    saved = {slot: (a, b) for slot, a, b in rows}
    lines = []
    for n in range(1, MAX_MROLES + 1):
        if n in saved:
            a_id, b_id = saved[n]
            role_a = interaction.guild.get_role(a_id)
            role_b = interaction.guild.get_role(b_id)
            a_text = role_a.mention if role_a else "⚠️ Deleted role"
            b_text = role_b.mention if role_b else "⚠️ Deleted role"
            lines.append(f"✅ **Slot {n}:** {a_text} > {b_text}")
        else:
            lines.append(f"❌ **Slot {n}:** Empty")
    done = len(saved)
    embed = discord.Embed(
        title=f"Mutual Roles: {done}/{MAX_MROLES} set",
        description="\n".join(lines),
        color=discord.Color.green() if done == MAX_MROLES else discord.Color.orange())
    await interaction.response.send_message(embed=embed, ephemeral=True)

# =====================================================
#               YOUTUBE ROLES (SETUP)
# =====================================================
MAX_MEDIA = 4

db.execute("CREATE TABLE IF NOT EXISTS yt_setup (guild_id INTEGER PRIMARY KEY)")
db.execute("""CREATE TABLE IF NOT EXISTS yt_tiers (
    guild_id INTEGER, slot INTEGER, subs INTEGER, role_id INTEGER,
    PRIMARY KEY (guild_id, slot))""")
db.commit()

def tiers_text(guild):
    rows = db.execute("SELECT slot, subs, role_id FROM yt_tiers WHERE guild_id=? ORDER BY subs",
                      (guild.id,)).fetchall()
    if not rows:
        return "No tiers set yet."
    lines = []
    for i, (slot, subs, role_id) in enumerate(rows):
        role = guild.get_role(role_id)
        role_text = role.mention if role else "⚠️ Deleted role"
        if i + 1 < len(rows):
            rng = f"{subs:,} to {rows[i + 1][1] - 1:,} subs"
        else:
            rng = f"{subs:,}+ subs"
        lines.append(f"**Slot {slot}:** {rng} → {role_text}")
    return "\n".join(lines)

# ---------- /ytverify ----------
@bot.tree.command(name="ytverify", description="Start YouTube roles setup")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def ytverify(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Only administrators can use this.", ephemeral=True)
    db.execute("INSERT OR IGNORE INTO yt_setup VALUES (?)", (interaction.guild_id,))
    db.commit()
    embed = discord.Embed(
        title="YouTube Roles Setup",
        description=(
            f"You can now set up to **{MAX_MEDIA}** subscriber tiers using "
            f"`/media1` to `/media{MAX_MEDIA}`.\n\n"
            "In each command:\n"
            "• Type the **number of subscribers** (numbers only)\n"
            "• Pick a **role** from the list\n\n"
            "A member gets the role of the highest tier their subscriber count reaches. "
            "Example: if slot 1 is 250 and slot 2 is 1000, members with 250 to 999 "
            "subscribers get the slot 1 role."),
        color=discord.Color.red())
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ---------- /media1 ... /media4 ----------
def make_media_command(slot: int):
    @bot.tree.command(name=f"media{slot}", description=f"YouTube subscriber tier #{slot}")
    @app_commands.describe(subs="Number of subscribers (numbers only)", role="Role for this tier")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def cmd(interaction: discord.Interaction,
                  subs: app_commands.Range[int, 1, 1_000_000_000],
                  role: discord.Role):
        if not is_admin(interaction):
            return await interaction.response.send_message(
                "Only administrators can use this.", ephemeral=True)
        done = db.execute("SELECT 1 FROM yt_setup WHERE guild_id=?",
                          (interaction.guild_id,)).fetchone()
        if not done:
            return await interaction.response.send_message(
                "Please run `/ytverify` first.", ephemeral=True)
        if role.is_default() or role.managed or role >= interaction.guild.me.top_role:
            return await interaction.response.send_message(
                f"I can't give {role.mention}. Move my bot role above it.", ephemeral=True)
        dup_subs = db.execute(
            "SELECT slot FROM yt_tiers WHERE guild_id=? AND subs=? AND slot!=?",
            (interaction.guild_id, subs, slot)).fetchone()
        if dup_subs:
            return await interaction.response.send_message(
                f"{subs:,} is already used in slot {dup_subs[0]}.", ephemeral=True)
        dup_role = db.execute(
            "SELECT slot FROM yt_tiers WHERE guild_id=? AND role_id=? AND slot!=?",
            (interaction.guild_id, role.id, slot)).fetchone()
        if dup_role:
            return await interaction.response.send_message(
                f"{role.mention} is already used in slot {dup_role[0]}.", ephemeral=True)

        db.execute("INSERT OR REPLACE INTO yt_tiers VALUES (?,?,?,?)",
                   (interaction.guild_id, slot, subs, role.id))
        db.commit()
        await interaction.response.send_message(
            f"Slot {slot} saved.\n\n{tiers_text(interaction.guild)}", ephemeral=True)

for i in range(1, MAX_MEDIA + 1):
    make_media_command(i)

# =====================================================
#            YOUTUBE: /link and /unlink
# =====================================================

# ----- These come from environment variables (Railway -> Variables tab). -----
# Never write the real values in this file or upload them to GitHub.
CLIENT_ID = os.environ.get("CLIENT_ID", "YOUR_CLIENT_ID")
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "YOUR_CLIENT_SECRET")
REDIRECT_URI = os.environ.get("REDIRECT_URI", "https://YOUR-DOMAIN/callback")
YT_API_KEY = os.environ.get("YT_API_KEY", "YOUR_YOUTUBE_API_KEY")
WEB_PORT = int(os.environ.get("PORT", 8080))
# ---------------------------------------------------------------------------

DISCORD_API = "https://discord.com/api/v10"

db.execute("""CREATE TABLE IF NOT EXISTS yt_links (
    guild_id INTEGER, user_id INTEGER, channel_id TEXT, channel_title TEXT,
    subs INTEGER, awarded_subs INTEGER,
    PRIMARY KEY (guild_id, user_id))""")
db.execute("CREATE UNIQUE INDEX IF NOT EXISTS yt_links_channel ON yt_links (guild_id, channel_id)")
db.commit()

pending = {}   # state -> {guild_id, user_id, expires, interaction}

# ---------- YouTube API ----------
async def fetch_channel_stats(session, ids):
    params = {"part": "snippet,statistics", "id": ",".join(ids),
              "key": YT_API_KEY, "maxResults": 50}
    async with session.get("https://www.googleapis.com/youtube/v3/channels", params=params) as r:
        if r.status != 200:
            return {}
        data = await r.json()
    out = {}
    for item in data.get("items", []):
        st = item.get("statistics", {})
        subs = None if st.get("hiddenSubscriberCount") else int(st.get("subscriberCount", 0))
        out[item["id"]] = {"subs": subs, "title": item["snippet"]["title"]}
    return out

# ---------- Tier logic ----------
def get_tiers(guild_id):
    return db.execute("SELECT subs, role_id FROM yt_tiers WHERE guild_id=? ORDER BY subs",
                      (guild_id,)).fetchall()

def current_tier_role(guild, subs):
    role = None
    for threshold, role_id in get_tiers(guild.id):
        if threshold <= subs and guild.get_role(role_id):
            role = guild.get_role(role_id)
    return role

async def apply_tiers(guild, member, subs):
    tiers = get_tiers(guild.id)
    tier_roles = {rid: guild.get_role(rid) for _, rid in tiers if guild.get_role(rid)}
    eligible = None
    for threshold, rid in tiers:
        if threshold <= subs and rid in tier_roles:
            eligible = (threshold, rid)
    held = [r for r in member.roles if r.id in tier_roles]
    row = db.execute("SELECT awarded_subs FROM yt_links WHERE guild_id=? AND user_id=?",
                     (guild.id, member.id)).fetchone()
    awarded = row[0] if row else None
    status, role, new_awarded = "none", None, None
    try:
        if eligible is None:
            if held:
                await member.remove_roles(*held, reason="YouTube tiers")
        else:
            threshold, rid = eligible
            role = tier_roles[rid]
            if role in held:
                status, new_awarded = "kept", threshold
            elif awarded is None or threshold > awarded or held:
                await member.add_roles(role, reason="YouTube tiers")
                status, new_awarded = "given", threshold
            else:   # a moderator removed the role: don't give it again until the next tier
                status, new_awarded = "skipped", awarded
            extra = [r for r in held if r.id != rid]
            if extra:
                await member.remove_roles(*extra, reason="YouTube tiers")
    except discord.Forbidden:
        return "no_permission", role
    db.execute("UPDATE yt_links SET subs=?, awarded_subs=? WHERE guild_id=? AND user_id=?",
               (subs, new_awarded, guild.id, member.id))
    db.commit()
    return status, role

def link_message(guild, title, subs, status, role):
    base = f"Linked **{title}** ({subs:,} subscribers)."
    if status == "given":
        return f"{base} You received **{role.name}**."
    if status == "kept":
        return f"{base} You have the **{role.name}** role."
    if status == "skipped":
        return (f"{base} Your **{role.name}** role was removed by a moderator, "
                "so you will get the next tier when you reach it.")
    if status == "none":
        tiers = get_tiers(guild.id)
        need = tiers[0][0] if tiers else 0
        return f"{base} You need at least {need:,} subscribers to get a role."
    return f"{base} I couldn't update your role. Ask an admin to move my role higher."

# ---------- OAuth: find the YouTube channel from Discord connections ----------
async def finish_link(pend, code):
    guild = bot.get_guild(pend["guild_id"])
    if guild is None:
        return False, "Server not found."
    async with aiohttp.ClientSession() as session:
        token_data = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                      "grant_type": "authorization_code", "code": code,
                      "redirect_uri": REDIRECT_URI}
        async with session.post(DISCORD_API + "/oauth2/token", data=token_data) as r:
            if r.status != 200:
                return False, "Discord login failed. Run /link again."
            token = (await r.json())["access_token"]
        headers = {"Authorization": f"Bearer {token}"}   # the token is never saved
        async with session.get(DISCORD_API + "/users/@me", headers=headers) as r:
            if r.status != 200:
                return False, "Could not read your Discord account."
            me = await r.json()
        if int(me["id"]) != pend["user_id"]:
            return False, "This link was made for a different Discord account."
        async with session.get(DISCORD_API + "/users/@me/connections", headers=headers) as r:
            if r.status != 200:
                return False, "Could not read your connections."
            conns = await r.json()
        ids = [c["id"] for c in conns if c.get("type") == "youtube" and c.get("verified")]
        if not ids:
            return False, ("No verified YouTube account found. Connect one in "
                           "Settings → Connections, then run /link again.")
        stats = await fetch_channel_stats(session, ids[:50])

    if not stats:
        return False, "I couldn't read YouTube right now. Try again later."
    visible = {cid: s for cid, s in stats.items() if s["subs"] is not None}
    if not visible:
        return False, "I can't see your subscriber count. Make it public on YouTube and try again."
    channel_id, info = max(visible.items(), key=lambda kv: kv[1]["subs"])

    owner = db.execute(
        "SELECT user_id FROM yt_links WHERE guild_id=? AND channel_id=? AND user_id!=?",
        (guild.id, channel_id, pend["user_id"])).fetchone()
    if owner:
        return False, "This channel is already linked to another account."

    try:
        member = guild.get_member(pend["user_id"]) or await guild.fetch_member(pend["user_id"])
    except discord.NotFound:
        return False, "You are not in the server."

    db.execute("""INSERT OR REPLACE INTO yt_links
                  (guild_id, user_id, channel_id, channel_title, subs, awarded_subs)
                  VALUES (?,?,?,?,?,NULL)""",
               (guild.id, member.id, channel_id, info["title"], info["subs"]))
    db.commit()
    status, role = await apply_tiers(guild, member, info["subs"])
    return True, link_message(guild, info["title"], info["subs"], status, role)

def result_page(title, msg, ok):
    color = "#2ecc71" if ok else "#e74c3c"
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title)}</title></head>
<body style="font-family:sans-serif;background:#1e1f22;color:#fff;display:flex;align-items:center;
justify-content:center;height:100vh;margin:0"><div style="max-width:420px;text-align:center;padding:24px">
<h2 style="color:{color}">{html.escape(title)}</h2><p>{html.escape(msg.replace("**", ""))}</p>
<p style="opacity:.7">You can close this tab and return to Discord.</p></div></body></html>"""
    return web.Response(text=body, content_type="text/html")

async def oauth_callback(request):
    if request.query.get("error"):
        return result_page("Cancelled", "You did not allow access.", False)
    code = request.query.get("code")
    state = request.query.get("state")
    pend = pending.pop(state, None) if state else None
    if not code or not pend or pend["expires"] < time.time():
        return result_page("Link expired", "Run /link again in Discord.", False)
    ok, text = await finish_link(pend, code)
    try:
        await pend["interaction"].edit_original_response(
            embed=discord.Embed(title="YouTube linked" if ok else "Link failed",
                                description=text,
                                color=discord.Color.green() if ok else discord.Color.red()),
            view=None)
    except discord.HTTPException:
        pass
    return result_page("YouTube linked" if ok else "Link failed", text, ok)

async def index(request):
    return web.Response(text="Bot is running.")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/callback", oauth_callback)
    app.router.add_get("/", index)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
    except OSError as e:
        print(f"Web server could not start on port {WEB_PORT}: {e}")

# ---------- /link ----------
@bot.tree.command(name="link", description="Link your YouTube channel")
@app_commands.guild_only()
async def link_cmd(interaction: discord.Interaction):
    ready = db.execute("SELECT 1 FROM yt_setup WHERE guild_id=?", (interaction.guild_id,)).fetchone()
    if not ready or not get_tiers(interaction.guild_id):
        return await interaction.response.send_message(
            "YouTube roles are not set up yet.", ephemeral=True)
    if "YOUR_" in CLIENT_SECRET or "YOUR-DOMAIN" in REDIRECT_URI:
        return await interaction.response.send_message(
            "YouTube linking is not configured yet. Ask an admin.", ephemeral=True)

    row = db.execute("SELECT channel_title, subs FROM yt_links WHERE guild_id=? AND user_id=?",
                     (interaction.guild_id, interaction.user.id)).fetchone()
    if row:
        role = current_tier_role(interaction.guild, row[1])
        embed = discord.Embed(
            title="YouTube already linked",
            description=(f"Your YouTube channel **{row[0]}** is already linked.\n"
                         f"Subscribers: {row[1]:,}\n"
                         f"Your role: {role.mention if role else 'None'}\n\n"
                         "Use `/unlink` to remove it."),
            color=discord.Color.blurple())
        return await interaction.response.send_message(embed=embed, ephemeral=True)

    now = time.time()
    for k in [k for k, v in pending.items() if v["expires"] < now]:
        pending.pop(k, None)
    state = secrets.token_urlsafe(24)
    pending[state] = {"guild_id": interaction.guild_id, "user_id": interaction.user.id,
                      "expires": now + 600, "interaction": interaction}
    url = "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode({
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code",
        "scope": "identify connections", "state": state, "prompt": "consent"})
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Authorize", style=discord.ButtonStyle.link, url=url))
    embed = discord.Embed(
        title="Link your YouTube channel",
        description=("Click **Authorize** and allow me to see your connected accounts.\n"
                     "I only use your verified YouTube channel to read its subscriber count.\n\n"
                     "First connect YouTube in Discord: Settings → Connections.\n"
                     "This link expires in 10 minutes."),
        color=discord.Color.red())
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

# ---------- /unlink ----------
@bot.tree.command(name="unlink", description="Unlink your YouTube channel")
@app_commands.guild_only()
async def unlink_cmd(interaction: discord.Interaction):
    row = db.execute("SELECT 1 FROM yt_links WHERE guild_id=? AND user_id=?",
                     (interaction.guild_id, interaction.user.id)).fetchone()
    if not row:
        return await interaction.response.send_message(
            "You don't have a linked YouTube channel.", ephemeral=True)
    tier_ids = {rid for _, rid in get_tiers(interaction.guild_id)}
    to_remove = [r for r in interaction.user.roles if r.id in tier_ids]
    try:
        if to_remove:
            await interaction.user.remove_roles(*to_remove, reason="YouTube unlink")
    except discord.Forbidden:
        pass
    db.execute("DELETE FROM yt_links WHERE guild_id=? AND user_id=?",
               (interaction.guild_id, interaction.user.id))
    db.commit()
    await interaction.response.send_message(
        "Your YouTube channel has been unlinked and your YouTube role was removed. "
        "Run `/link` to link again.\n"
        "To also remove Discord access, go to Settings → Authorized Apps.",
        ephemeral=True)

# ---------- Re-check subscribers every 6 hours ----------
@tasks.loop(hours=6)
async def refresh_links():
    rows = db.execute("SELECT guild_id, user_id, channel_id FROM yt_links").fetchall()
    ids = list({r[2] for r in rows})
    stats = {}
    async with aiohttp.ClientSession() as session:
        for i in range(0, len(ids), 50):
            stats.update(await fetch_channel_stats(session, ids[i:i + 50]))
    for guild_id, user_id, channel_id in rows:
        info = stats.get(channel_id)
        if not info or info["subs"] is None:
            continue
        guild = bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member:
            await apply_tiers(guild, member, info["subs"])

@refresh_links.before_loop
async def before_refresh():
    await bot.wait_until_ready()

if not TOKEN:
    raise SystemExit("The TOKEN variable is missing. Add it in Railway -> Variables.")
bot.run(TOKEN)
