"""Main-server giveaways. Private state survives Render restarts."""
import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from pathlib import Path

import discord
from discord import ui
from discord.ext import tasks

log = logging.getLogger("evoke.giveaways")
BANNER = Path(__file__).with_name("giveaways.webp")
PREFIX = "EVOKE-GIVEAWAY "
active = {}
lock = asyncio.Lock()
store = None
usage = "Use `$giveaway 1d 1 Prize name | Optional description` or run `$giveaway` for a form."


def allowed(member, staff):
    return member.id == member.guild.owner_id or any(role.id == staff for role in member.roles)


def settings(duration, count, title, description):
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhdw])", duration.strip().lower())
    if not match:
        raise ValueError("Use a duration like 30m, 6h, 7d or 2w.")
    seconds = int(match[1]) * dict(m=60, h=3600, d=86400, w=604800)[match[2]]
    if seconds > 366 * 86400 or not re.fullmatch(r"[1-9]|1[0-9]|20", count.strip()):
        raise ValueError("Choose up to 366 days and 1–20 winners.")
    if not 1 <= len(title.strip()) <= 150 or len(description) > 600:
        raise ValueError("Enter a prize up to 150 characters and a description up to 600 characters.")
    return dict(title=title.strip(), description=description.strip() or "Here you go!",
                end=int(time.time()) + seconds, count=int(count), seed=secrets.token_hex(24))


def winners(data):
    # A private random seed makes retries produce the same draw.
    def rank(uid):
        return hashlib.sha256(f"{data['seed']}:{uid}".encode()).digest()
    return sorted(data["entries"], key=rank)[:data["count"]]


def display(data, ended=False):
    end = data["end"]
    lines = [data["description"], "", f"{'Ended' if ended else 'Ends'}: <t:{end}:R> (<t:{end}:f>)",
             f"Hosted by: <@{data['host']}>", f"Entries: {len(data['entries'])}"]
    if ended:
        result = ", ".join(f"<@{uid}>" for uid in winners(data)) or "No entries"
        lines.append(f"Winners: {result}")
    else:
        lines.append(f"Winners: {data['count']}")
    embed = discord.Embed(title=data["title"], description="\n".join(lines), color=0x0866FF)
    embed.set_image(url="attachment://giveaways.webp")
    view = ui.View(timeout=None)
    view.add_item(ui.Button(label="Ended" if ended else "Enter", emoji="🎉",
                            custom_id="gw:enter", disabled=ended, style=discord.ButtonStyle.secondary))
    return dict(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())


async def restore(storage):
    global store
    async with lock:
        if store is not None:
            return
        pending = {}
        async for record in storage.history(limit=None, oldest_first=True):
            if record.author.id != storage.guild.me.id or not record.content.startswith(PREFIX):
                continue
            event = json.loads(record.content[len(PREFIX):])
            mid = event["id"]
            if "seed" in event:
                pending[mid] = dict(event, entries=set(), dirty=True)
            elif "user" in event and mid in pending:
                pending[mid]["entries"].add(event["user"])
            elif event.get("closed"):
                pending.pop(mid, None)
        active.update(pending)
        store = storage
        if not refresh.is_running():
            refresh.start()
        log.info("Giveaways ready in %s, active=%s", storage.guild.id, len(active))


async def save(event, nonce):
    await store.send(PREFIX + json.dumps(event, ensure_ascii=False), silent=True, nonce=nonce,
                     allowed_mentions=discord.AllowedMentions.none())


async def launch(channel, host, key, data):
    async with lock:
        if store is None:
            raise ValueError("Giveaway storage is starting. Try again shortly.")
        data.update(host=host, channel=channel.id, entries=set())
        post = await channel.send(**display(data), file=discord.File(BANNER), nonce=f"gw:{key}")
        data["id"] = post.id
        try:
            await save({k: v for k, v in data.items() if k != "entries"}, f"gs:{post.id}")
        except discord.HTTPException:
            await post.delete()
            raise
        active[post.id] = data


@tasks.loop(seconds=5)
async def refresh():
    for mid in list(active):
        async with lock:
            data = active.get(mid)
            if not data:
                continue
            ended = time.time() >= data["end"]
            if not ended and not data.get("dirty"):
                continue
            try:
                channel = store.guild.get_channel_or_thread(data["channel"])
                if channel is None:
                    channel = await store.guild.fetch_channel(data["channel"])
                await channel.get_partial_message(mid).edit(**display(data, ended))
                data["dirty"] = False
            except discord.NotFound:
                ended = True
            except discord.HTTPException:
                log.exception("Failed to refresh giveaway %s", mid)
                continue
            if ended:
                try:
                    await save(dict(id=mid, closed=True), f"gc:{mid}")
                except discord.HTTPException:
                    log.exception("Failed to archive giveaway %s", mid)
                else:
                    active.pop(mid, None)


async def command(msg, staff):
    if not allowed(msg.author, staff):
        return await msg.channel.send("Only staff or the server owner can host giveaways.", delete_after=15)
    parts = msg.content.strip().split(maxsplit=3)
    if len(parts) == 1:
        view = ui.View(timeout=None)
        view.add_item(ui.Button(label="Create giveaway", style=discord.ButtonStyle.primary,
                                custom_id=f"gw:open:{msg.author.id}"))
        return await msg.channel.send(usage, view=view, delete_after=300, nonce=f"gf:{msg.id}")
    try:
        if len(parts) != 4:
            raise ValueError(usage)
        title, _, desc = parts[3].partition("|")
        await launch(msg.channel, msg.author.id, msg.id, settings(parts[1], parts[2], title, desc))
    except ValueError as error:
        await msg.channel.send(str(error), delete_after=30)


async def enter(i):
    async with lock:
        mid = i.message.id
        data = active.get(mid)
        if store is None:
            return "Giveaways are starting. Please try again shortly."
        if not data or time.time() >= data["end"]:
            return "This giveaway has ended."
        if i.user.id in data["entries"]:
            return "You already entered this giveaway."
        nonce = hashlib.blake2s(f"{mid}/{i.user.id}".encode(), digest_size=12).hexdigest()
        await save(dict(id=mid, user=i.user.id), nonce)
        data["entries"].add(i.user.id)
        data["dirty"] = True
        return "🎉 You're entered!"


async def interaction(i, cid, staff):
    if cid == "gw:enter":
        await i.response.defer(ephemeral=True, thinking=True)
        result = await enter(i)
    elif not allowed(i.user, staff) or cid.split(":")[-1] != str(i.user.id):
        return await i.response.send_message("Only the original host can use this form.", ephemeral=True)
    elif cid.startswith("gw:open:"):
        modal = ui.Modal(title="Create giveaway", custom_id=f"gw:save:{i.user.id}")
        for key, label, limit in [("title", "Prize", 150), ("duration", "Duration (30m, 6h, 7d or 2w)", 7),
                                  ("count", "Number of winners (1–20)", 2), ("description", "Description", 600)]:
            modal.add_item(ui.Label(text=label, component=ui.TextInput(custom_id=key, max_length=limit,
                           required=key != "description", default="1" if key == "count" else None)))
        return await i.response.send_modal(modal)
    else:
        await i.response.defer(ephemeral=True, thinking=True)
        values = {r["component"]["custom_id"]: r["component"].get("value") or "" for r in i.data["components"]}
        try:
            await launch(i.channel, i.user.id, i.id, settings(**values))
            result = "Giveaway posted."
        except ValueError as error:
            result = str(error)
    await i.followup.send(result, ephemeral=True)
