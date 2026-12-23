"""Evoke Systems | Discord support and roster applications."""
import asyncio
from contextvars import ContextVar
from functools import wraps
import importlib.util
import json
from uuid import uuid4
from collections import deque
from time import monotonic
import hashlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import io
import logging
import os
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / ".packages"))

import discord
from aiohttp import web
from discord import ui
from discord.ext import tasks
from moderation import ALIASES as MODERATION_ALIASES, PERMISSION as MODERATION_COMMANDS, handle_command
import activity_stats
import partners
import voice_rooms

GUILD_ID = 1580430209990004758
TICKET_CATEGORY = 1585173771021713418
STAFF = 1582937862939218091
FORMER_STAFF = 1575213997555327067
WELCOME = 1582599132458262534
RULES_CHANNEL = 1575010445922795664
PARTNER_CHANNEL = 1577507665259528206
VOICE_PANEL_CHANNEL = 1577507675393228870
SUPPORT_PANEL_CHANNEL = 1577507659978903692
CAREERS_PANEL_CHANNEL = 1577507661384126634
REQUIREMENTS_PANEL_CHANNEL = 1577507658586398861
TRANSCRIPTS_CHANNEL = 1577507696222146620
JOIN_ROLE = 1577507620233674792
SUPPORT = "support"
REQUIREMENTS = "requirements"
CENTRAL_TIME = ZoneInfo("America/Chicago")
SUPPORT_MENU_REOPENS = datetime(2026, 12, 2, 12, tzinfo=CENTRAL_TIME)


def scheduled_banner(day):
    special_days = {(1, 1): "new-year.png", (7, 4): "fourth-of-july.png"}
    special_months = {10: "halloween.png", 11: "thanksgiving.png", 12: "christmas.jpg"}
    name = special_days.get((day.month, day.day)) or special_months.get(day.month)
    return ROOT / "banners" / name if name else ROOT / "rose.webp"


active_banner = scheduled_banner(datetime.now(CENTRAL_TIME).date())
profile_banner = None
refreshed_banner_panels = set()
TICKET_BUTTONS = "evoke-ticket:v2:"
log = logging.getLogger("evoke")
ticket_lock = asyncio.Lock()
publish_lock = asyncio.Lock()
client: discord.Client


def button(label, action, style=discord.ButtonStyle.secondary):
    prefix = TICKET_BUTTONS if action in ('close', 'delete', 'delete-partial') else guild_prefix()
    return ui.Button(label=label, custom_id=prefix + action, style=style)


def panel(*items, banner=None):
    banner = banner or active_banner
    gallery = ui.MediaGallery(discord.MediaGalleryItem(
        media=f"attachment://{banner.name}", description="Evoke Esports banner"))
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(gallery, *(ui.TextDisplay(item) if isinstance(item, str)
                                         else item for item in items)))
    return view


REQUESTS = {
    "support": ("General Support", "🎧", ["What do you need help with?", "What have you tried?"]),
    "player": ("Player Applications", "🎮", ["Epic username and tracker link", "Target roster and current PR", "Best recent tournament results"]),
    "creator": ("Creator Applications", "📸", ["Main channel or social profile link", "Follower count and typical views", "What content would you make for Evoke?"]),
    "business": ("Business Inquiries", "💼", ["Name and organization", "What are you proposing?", "Preferred timeline or contact method"]),
    "design": ("Designer Application", "🎨", ["Design specialty", "Portfolio or work samples", "Experience and weekly availability"]),
    "staff": ("Staff Application", "🪪", ["What rank are you applying for?", "Why do you wanna work here @ Evoke Esports?"]),
    "creative": ("Creative Application", "🎬", ["Creative specialty", "Reel, portfolio, or sample projects", "Pitch a project you would make for Evoke"]),
}


SITE = "https://evokeesportsllc.netlify.app/"
ASSET_PACK = "https://drive.google.com/drive/folders/1oH17QZZkOfqHIEzoUJnMW-WXg9tDupE3?usp=sharing"
POSITIONS = {
    "trial-moderator": ("Trial Moderator", "Entry level. Little or no moderation experience is required."),
    "moderator": ("Moderator", "Established experience moderating a community."),
    "senior-moderator": ("Senior Moderator", "A strong, proven record of Discord moderation."),
    "administration": ("Administration", "Extensive experience in esports communities or organizations."),
    "senior-administration": ("Senior Administration", "Verified management experience in esports."),
    "management": ("Management", "Verified experience in a senior leadership role at an esports organization."),
}
BASE_REQUESTS = tuple(REQUESTS)
for key, (position, _) in POSITIONS.items():
    REQUESTS[key] = (position + " Application", "🪪", [
        "Why do you want this position at Evoke?",
        "What experience or skills would you bring?",
        "How would you resolve a member dispute?",
        "Your time zone and weekly availability",
    ])


# Earlier workers ignore these component IDs during a rolling deployment.
TICKET_INPUT = "evoke-intake:v3:"


def staff_selector():
    return ui.ActionRow(ui.Select(custom_id=TICKET_INPUT + "staff-position",
        placeholder="Select a staff position", options=[
            discord.SelectOption(label=name, value=key) for key, (name, _) in POSITIONS.items()]))


def support_menu_paused():
    return datetime.now(CENTRAL_TIME) < SUPPORT_MENU_REOPENS


def request_menu():
    options = [discord.SelectOption(label=name, value=key, emoji=emoji)
               for key, (name, emoji, _) in REQUESTS.items() if key in BASE_REQUESTS]
    paused = current_guild.get() == GUILD_ID and support_menu_paused()
    placeholder = "Reopens Dec 2 at noon Central" if paused else "Choose a ticket category"
    return ui.Select(custom_id=TICKET_INPUT + "choose", placeholder=placeholder, options=options, disabled=paused)


def request_form(key):
    name, _, fields = REQUESTS[key]
    modal = ui.Modal(title=name, custom_id=TICKET_INPUT + "form:" + key)
    for n, label in enumerate(fields):
        entry = ui.TextInput(custom_id=f"answer-{n}", style=discord.TextStyle.paragraph,
                             max_length=600, required=not label.endswith("(optional)"))
        modal.add_item(ui.Label(text=label, component=entry))
    return modal


def form_answers(i, key):
    fields = REQUESTS[key][2]
    inputs = [row.get("component", {}) for row in i.data.get("components", [])]
    values = {item["custom_id"]: item.get("value", "").strip() for item in inputs if item.get("type") == 4}
    return [(label, values.get(f"answer-{n}", "")) for n, label in enumerate(fields)]


CAREERS = "careers"
REVIEWERS = 1577507619063468133
ACCEPTANCE_ROLES = (1577507613774450780, 1577507612055048282)
REVIEW_LOG = 1577507691549696111
QUESTIONS = [
    "What staff experience do you have?",
    "Why do you want to join Evoke staff?",
    "Why should Evoke trust you as a staff member?",
    "How active are you, and in which time zone?",
    "Two members are arguing. What do you do?",
    "How do you handle a ticket you can’t answer?",
]
application_lock = asyncio.Lock()


def career_form(second=False):
    modal = ui.Modal(title="Trial Staff · Scenarios" if second else "Trial Staff · About you",
                     custom_id=guild_prefix() + ("career:finish" if second else "career:start"))
    for n in (range(4, 6) if second else range(4)):
        modal.add_item(ui.Label(text=QUESTIONS[n], component=ui.TextInput(
            custom_id=f"q{n}", style=discord.TextStyle.paragraph, max_length=480, required=True)))
    return modal


def career_answers(i, indices):
    fields = {row["component"]["custom_id"]: row["component"].get("value", "").strip()
              for row in i.data.get("components", []) if row.get("component", {}).get("type") == 4}
    answers = []
    for n in indices:
        answer = fields.get(f"q{n}", "")
        if not answer or len(answer) > 480:
            raise ValueError("Please complete each question in the form.")
        answers.append(f"**{n + 1}. {QUESTIONS[n]}**\n{answer}")
    return answers


def application_panel(owner, answers, status, reviewer=0):
    items = ["# Trial Staff application", f"**Applicant** <@{owner}> · **Status** {status}", *answers]
    if status == "Draft":
        items.append(ui.ActionRow(button("Continue application", "career:continue", discord.ButtonStyle.primary)))
    elif status == "Awaiting review":
        items.append(f"<@&{guild_setting('REVIEWERS')}> · Use this channel for follow-up questions.")
        items.append(ui.ActionRow(button("Accept", "career:Accepted", discord.ButtonStyle.success),
                                  button("Deny", "career:Denied", discord.ButtonStyle.danger)))
    else:
        items.append(f"**Reviewed by** <@{reviewer}>")
    return panel(*items)


async def career_start(i):
    if i.guild_id != current_guild.get():
        return "Open the Careers panel to apply."
    answers = career_answers(i, range(4))
    guild = i.guild
    role = guild.get_role(guild_setting('REVIEWERS'))
    if not role:
        return "The reviewer role is unavailable. Please contact Evoke staff."
    prefix = f"evoke-career/{i.user.id}/"
    for ch in await guild.fetch_channels():
        if isinstance(ch, discord.TextChannel) and (ch.topic or "").startswith(prefix):
            state = ch.topic.split("/")[2]
            if state in ("draft", "pending"):
                return f"Continue your application in {ch.mention}."
    allow = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True,
                                       attach_files=True)
    ch = await guild.create_text_channel(f"application-{i.user.id}", category=i.channel.category,
        topic=prefix + "draft", overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False),
                                            guild.me: allow, i.user: allow, role: allow})
    try:
        msg = await ch.send(view=application_panel(i.user.id, answers, "Draft"), file=upload())
        await ch.edit(topic=prefix + f"draft/{msg.id}")
    except discord.HTTPException:
        await ch.delete(reason="Could not initialize application")
        raise
    return f"Your first four answers are saved. Open {ch.mention} and choose **Continue application**."


def acceptance_role_error(guild, roles):
    if not guild.me.guild_permissions.manage_roles:
        return "Give Evoke Systems the Manage Roles permission."
    for role in roles:
        if role is None:
            return "An acceptance role is missing from the server."
        if not role.is_assignable():
            return f"Check that Evoke Systems is above the assignable role {role.mention} in Server Settings."
    return None


async def grant_accepted_roles(guild, owner, reviewer):
    try:
        member = await guild.fetch_member(owner)
    except discord.NotFound:
        return "The applicant is no longer in this server."
    current = {role.id for role in member.roles}
    missing = [guild.get_role(role_id) for role_id in guild_setting('ACCEPTANCE_ROLES') if role_id not in current]
    if missing:
        if any(role and privileged_role(role) for role in missing) and not trusted_operator(guild, reviewer):
            return "Only the server owner or bot creator can grant a privileged acceptance role."
        error = acceptance_role_error(guild, missing)
        if error:
            return error
        try:
            await member.add_roles(*missing, reason=f"Evoke Careers acceptance by {reviewer}", atomic=True)
        except discord.Forbidden:
            return "Discord blocked the grant. Check Manage Roles, the role order, and whether Evoke Systems can manage this member."
    return None


async def private_review_channel(guild):
    destination = guild_setting('REVIEW_LOG')
    if not destination:
        raise ValueError('Staff applications are not configured for this server.')
    channel = await guild.fetch_channel(destination)
    if not isinstance(channel, discord.TextChannel) or channel.permissions_for(guild.default_role).view_channel:
        raise ValueError("The application review destination must be a private text channel.")
    return channel


async def career_action(i, action):
    if action == "start":
        return await career_start(i)
    ch = await i.guild.fetch_channel(i.channel_id)
    parts = (getattr(ch, "topic", "") or "").split("/")
    if len(parts) < 4 or parts[0] != "evoke-career":
        return "Open the application in its private channel."
    owner, state, message_id = int(parts[1]), parts[2], int(parts[3])
    msg = await ch.fetch_message(message_id)
    fields = [x.content for x in msg.components[0].children if isinstance(x, discord.TextDisplay)
              and any(x.content.startswith(f"**{n}. ") for n in range(1, 7))]
    prefix = f"evoke-career/{owner}/"
    if action == "finish":
        if i.user.id != owner or state != "draft":
            return "Only the applicant can finish a draft."
        answers = fields[:4] + career_answers(i, range(4, 6))
        await msg.edit(view=application_panel(owner, answers, "Awaiting review"),
                       allowed_mentions=discord.AllowedMentions.none())
        await ch.edit(topic=prefix + f"pending/{message_id}")
        return "Application submitted. Reviewers can reply in this channel."
    if action not in ("Accepted", "Denied") or not any(r.id == guild_setting('REVIEWERS') for r in i.user.roles):
        return "Only the designated Evoke reviewer role can decide applications."
    if i.user.id == owner:
        return "Another reviewer must decide your application."
    if state not in ("pending", "reviewing"):
        return "This application already has a decision or is still a draft."
    if len(fields) != 6:
        return "The application is missing answers. Please contact staff."
    reviewer = i.user.id
    if state == "reviewing":
        action, reviewer = parts[4], int(parts[5])
    else:
        await ch.edit(topic=prefix + f"reviewing/{message_id}/{action}/{reviewer}")
    archive = await private_review_channel(i.guild)
    if not isinstance(archive, discord.TextChannel) or archive.guild.id != current_guild.get():
        return "Staff should check the reviewed-applications channel."
    if action == "Accepted":
        error = await grant_accepted_roles(i.guild, owner, reviewer)
        if error:
            return f"Acceptance is waiting for the roles. {error} Click Accept again to retry."
    # Recover the existing archive if a previous attempt stopped before finishing.
    marker = f"Application {ch.id}"
    logged = None
    if state == "reviewing":
        async for entry in archive.history(limit=None, after=ch.created_at):
            if entry.author.id == client.user.id and marker in list(t for cmp in entry.components for t in component_text(cmp)):
                logged = entry
                break
    if logged is None:
        record = application_panel(owner, fields, action, reviewer)
        record.children[0].add_item(ui.TextDisplay(marker))
        logged = await archive.send(view=record, file=upload())
    # Commit the outcome before optional notification so competing clicks cannot change it.
    await ch.edit(topic=prefix + f"{action}/{message_id}/{logged.id}")
    notice = f"Your Trial Staff application to **Evoke Esports** was **{action.lower()}**."
    if action == "Accepted":
        notice += " Your staff roles have been assigned."
    try:
        user = await client.fetch_user(owner)
        await user.send(view=panel("# Evoke Careers", notice, f"Application channel: {ch.mention}"), file=upload())
        delivery = "DM delivered."
    except discord.HTTPException:
        delivery = "DM could not be delivered. The applicant can see the decision here."
    final = application_panel(owner, fields, action, reviewer)
    final.children[0].add_item(ui.TextDisplay(delivery))
    await msg.edit(view=final)
    return f"Application {action.lower()} and archived. {delivery}"


# Application state lives in the bot's DM and review messages so drafts survive restarts.
dm_review_lock = asyncio.Lock()


def dm_buttons(message):
    return [item.custom_id for top in message.components for row in getattr(top, "children", [])
            for item in getattr(row, "children", []) if getattr(item, "custom_id", None)]


def saved_answers(message):
    return [item.content for item in message.components[0].children if isinstance(item, discord.TextDisplay)
            and any(item.content.startswith(f"**{n}. ") for n in range(1, 7))]


async def send_dm_application(i):
    dm = await i.user.create_dm()
    async with dm_review_lock:
        async for msg in dm.history(limit=None):
            ids = dm_buttons(msg) if msg.author.id == client.user.id else []
            if any(x in (guild_prefix() + "applydm:first", guild_prefix() + "applydm:second") for x in ids) or (any(x.startswith(guild_prefix() + "applydm:") for x in ids) and any(
                t == "# Trial Staff application submitted" for cmp in msg.components for t in component_text(cmp)
            )):
                return f"Your application is already in your DMs. [Open application]({msg.jump_url})"
            if msg.author.id == client.user.id and current_guild.get() == GUILD_ID and any(
                t == "# Trial Staff decision" for cmp in msg.components for t in component_text(cmp)
            ):
                break
        msg = await dm.send(view=panel("# Evoke Careers", "## Apply for Trial Staff",
                            "Start with four questions about yourself. Then answer two staff scenarios and submit.",
                            ui.ActionRow(button("Start application", "applydm:first", discord.ButtonStyle.primary))), file=upload())
    return f"I sent your application by DM. [Open application]({msg.jump_url})"


def review_view(owner, draft, answers, state="Pending", reviewer=None):
    suffix = f":{owner}:{draft}"
    items = ["# Trial Staff application", f"**Applicant** <@{owner}> · **Status** {state}",
             f"Application {draft}", *answers]
    actions = []
    if state == "Pending":
        actions.extend([button("Accept", "reviewdm:Accepted" + suffix, discord.ButtonStyle.success),
                        button("Deny", "reviewdm:Denied" + suffix, discord.ButtonStyle.danger)])
    elif state == "Assigning roles":
        actions.append(button("Retry acceptance", f"reviewdm:retry{suffix}:{reviewer}"))
    if reviewer:
        items.append(f"**Reviewed by** <@{reviewer}>")
    actions.append(button("Message applicant", "reviewdm:contact" + suffix))
    return panel(*items, ui.ActionRow(*actions))


def chat_form(action):
    modal = ui.Modal(title="Application message", custom_id=guild_prefix() + action)
    modal.add_item(ui.Label(text="Your message", component=ui.TextInput(custom_id="body",
                           style=discord.TextStyle.paragraph, required=True, max_length=1500)))
    return modal


async def dm_application_action(i, action):
    parts = action.split(":")
    verb = parts[1]
    if verb in ("first", "second"):
        modal = career_form(second=verb == "second")
        modal.custom_id = guild_prefix() + f"applydm:save-{verb}:{i.message.id}"
        await i.response.send_modal(modal)
        return
    if verb == "reply":
        await i.response.send_modal(chat_form(f"applydm:send-reply:{parts[2]}"))
        return
    await i.response.defer(thinking=True)
    async with dm_review_lock:
        guild = client.get_guild(current_guild.get())
        if verb == "send-reply":
            queue = await private_review_channel(guild)
            review = await queue.fetch_message(int(parts[2]))
            if not any(x.startswith(guild_prefix() + f"reviewdm:contact:{i.user.id}:") for x in dm_buttons(review)):
                raise ValueError("This application belongs to another member.")
            body = i.data["components"][0]["component"]["value"]
            await review.reply(view=panel("## Applicant reply", f"<@{i.user.id}>", body), file=upload(), mention_author=False)
            result = "Your reply was sent to the reviewers."
        else:
            msg = await i.channel.fetch_message(int(parts[2]))
            stage = {"save-first": "first", "save-second": "second"}.get(verb)
            if not stage or msg.author.id != client.user.id or guild_prefix() + "applydm:" + stage not in dm_buttons(msg):
                raise ValueError("This step has already been completed.")
            if stage == "first":
                answers = career_answers(i, range(4))
                await msg.edit(view=panel("# Evoke Careers", *answers,
                    ui.ActionRow(button("Answer scenarios & submit", "applydm:second", discord.ButtonStyle.primary))))
                result = f"Your first four answers are saved. [Continue with the two scenarios]({msg.jump_url})."
            else:
                answers = saved_answers(msg) + career_answers(i, range(4, 6))
                if len(answers) != 6:
                    raise ValueError("Your draft is missing answers. Please contact Evoke staff.")
                queue = await private_review_channel(guild)
                existing = None
                async for entry in queue.history(limit=None, after=msg.created_at):
                    if entry.author.id == client.user.id and guild_prefix() + f"reviewdm:contact:{i.user.id}:{msg.id}" in dm_buttons(entry):
                        existing = entry
                        break
                review = existing or await queue.send(view=review_view(i.user.id, msg.id, answers), file=upload())
                await msg.edit(view=panel("# Trial Staff application submitted", *answers,
                    "The Evoke reviewers have your application. Your decision will arrive here.",
                    ui.ActionRow(button("Message reviewers", f"applydm:reply:{review.id}"))))
                result = "Your application has been submitted to Evoke staff."
    await i.edit_original_response(content=result)


async def review_dm_action(i, action):
    if i.channel_id != guild_setting('REVIEW_LOG') or not any(role.id == guild_setting('REVIEWERS') for role in i.user.roles):
        await i.response.send_message("Only Evoke application reviewers can do that.", ephemeral=True)
        return
    _, verb, owner_id, draft_id, *extra = action.split(":")
    owner, draft = int(owner_id), int(draft_id)
    if verb == "contact":
        await i.response.send_modal(chat_form(f"reviewdm:send:{owner}:{draft}:{i.message.id}"))
        return
    await i.response.defer(thinking=True, ephemeral=True)
    async with dm_review_lock:
        if verb == "send":
            message = await i.channel.fetch_message(int(extra[0]))
            if guild_prefix() + f"reviewdm:contact:{owner}:{draft}" not in dm_buttons(message):
                raise ValueError("The application could not be verified.")
            body = i.data["components"][0]["component"]["value"]
            user = await client.fetch_user(owner)
            await user.send(view=panel("# Message from Evoke Careers", body,
                ui.ActionRow(button("Reply to reviewers", f"applydm:reply:{message.id}"))), file=upload())
            result = "Message delivered."
        else:
            message = await i.channel.fetch_message(i.message.id)
            if guild_prefix() + action not in dm_buttons(message) or verb not in ("Accepted", "Denied", "retry"):
                raise ValueError("This application already has a decision.")
            if i.user.id == owner:
                raise ValueError("Another reviewer must decide your application.")
            answers = saved_answers(message)
            reviewer = int(extra[0]) if verb == "retry" else i.user.id
            outcome = "Accepted" if verb == "retry" else verb
            if outcome == "Accepted":
                if verb != "retry":
                    await message.edit(view=review_view(owner, draft, answers, "Assigning roles", reviewer))
                error = await grant_accepted_roles(i.guild, owner, reviewer)
                if error:
                    raise ValueError(error + " Use Retry acceptance when ready.")
            await message.edit(view=review_view(owner, draft, answers, outcome, reviewer))
            notice = f"Your Trial Staff application to **Evoke Esports** was **{outcome.lower()}**."
            if outcome == "Accepted":
                notice += " Your staff roles have been assigned."
            try:
                user = await client.fetch_user(owner)
                dm = await user.create_dm()
                await dm.send(view=panel("# Trial Staff decision", notice), file=upload())
                result = f"{outcome}. Decision delivered by DM."
            except discord.HTTPException:
                result = f"{outcome}. Discord could not deliver the applicant’s DM."
            final = review_view(owner, draft, answers, outcome, reviewer)
            final.children[0].add_item(ui.TextDisplay(result))
            await message.edit(view=final)
    await i.edit_original_response(content=result)


SOCIALS = "socials"
SOCIALS_CHANNEL = 1577507657240289481
GUIDELINES = "guidelines"
PANEL_TITLES = {SUPPORT: "# Evoke Support", REQUIREMENTS: "# Join Evoke", CAREERS: "# Staff Applications",
                SOCIALS: "# Evoke Esports — Official Links", GUIDELINES: "# Evoke Guidelines",
                "merch": "# Official Merchandise", "assets": "# Official Assets",
                "staffreq": "# Staff Team Requirements"}


panel_locations = {}
PANEL_COMMANDS = {
    ".merch": "merch", ".merchandise": "merch", ".assets": "assets",
    ".staffrequirements": "staffreq", ".staffreqs": "staffreq", ".staffapplications": CAREERS,
    ".ticketpanel": SUPPORT, ".applicationpanel": CAREERS, ".careerpanel": CAREERS,
    ".requirementspanel": REQUIREMENTS, ".socialspanel": SOCIALS,
    ".rulespanel": GUIDELINES, ".guidelinespanel": GUIDELINES,
    ".sponsors": "partners", ".sponsorpanel": "partners",
    ".partnerpanel": "partners", ".vcpanel": "voice",
    ".tickets": SUPPORT, ".careers": CAREERS, ".requirements": REQUIREMENTS,
    ".socials": SOCIALS, ".rules": GUIDELINES, ".guidelines": GUIDELINES,
    ".partners": "partners", ".voice": "voice",
}


async def post_panel_command(message):
    command = message.content.strip().lower()
    destination = PANEL_COMMANDS.get(command)
    if destination is None:
        return False
    guild = message.guild
    if not (trusted_operator(guild, message.author.id) or any(r.id == guild_setting('STAFF') for r in message.author.roles)):
        await message.reply("Only Evoke staff or members with Manage Server can post panels.", nonce=f"rp:{message.id}", mention_author=False)
        return True
    target_id = {
        GUIDELINES: guild_setting('RULES_CHANNEL'), SOCIALS: guild_setting('SOCIALS_CHANNEL'), SUPPORT: guild_setting('SUPPORT_PANEL_CHANNEL'),
        CAREERS: guild_setting('CAREERS_PANEL_CHANNEL'), REQUIREMENTS: guild_setting('REQUIREMENTS_PANEL_CHANNEL'),
        "partners": guild_setting('PARTNER_CHANNEL'), "voice": guild_setting('VOICE_PANEL_CHANNEL'),
    }.get(destination)
    channel = (guild.get_channel(target_id) if target_id else None) or message.channel
    if not isinstance(channel, discord.TextChannel):
        await message.reply("Run this command in a server text channel.", nonce=f"rp:{message.id}", mention_author=False)
        return True
    async with publish_lock:
        if destination in ("partners", "voice"):
            await setup_directory_panel(destination, channel)
            if guild.id == GUILD_ID and panel_locations.get(destination) != channel.id:
                await private_storage().send(f"EVOKE-PANEL {destination} {channel.id}")
                panel_locations[destination] = channel.id
        else:
            await publish_public_panel(channel, destination, nonce=f"pn:{message.id}")
    return True


async def publish_public_panel(channel, destination, *, nonce=None, refresh_only=False):
    view = public_panel(destination)
    titles = {PANEL_TITLES[destination]}
    if destination == SOCIALS:
        titles.add("# Evoke Socials")
    if destination == CAREERS:
        titles.add("# Evoke Careers")
    async for existing in channel.history(limit=100 if nonce or destination == SOCIALS else None):
        if existing.author.id == client.user.id and any(
                text in titles for c in existing.components for text in component_text(c)):
            await existing.edit(view=view, attachments=[upload()])
            return existing
    if refresh_only:
        return None
    return await channel.send(view=view, file=upload(), nonce=nonce)


async def setup_directory_panel(kind, channel):
    storage = await guild_feature_storage(channel.guild)
    if kind == "partners":
        feature = guild_feature(partners)
        feature.CHANNEL = channel.id
        await feature.setup(channel.guild, storage, panel, upload)
    else:
        feature = guild_feature(voice_rooms)
        feature.PANEL = channel.id
        feature.DEST = channel.category_id
        await feature.setup(client, channel.guild, storage, upload)


def public_panel(channel):
    support_location = "the Evoke Support panel"
    if channel == "merch":
        return panel(PANEL_TITLES[channel], "**Evoke Esports Merchandise**\nRep the organization with official gear.",
                     f"Shop our latest jersey and merch drops here\n→ {SITE}",
                     ui.MediaGallery(discord.MediaGalleryItem(media=SITE + "images/jersey-front.webp",
                                                               description="Official Evoke jersey, front view")),
                     "More designs and limited drops coming soon.",
                     ui.ActionRow(ui.Button(label="Shop Evoke", url="https://evoke-esports-shop.fourthwall.com/")))
    if channel == "assets":
        return panel(PANEL_TITLES[channel], "**Evoke Esports Brand Assets**\nLooking for official logos, banners, or graphics?",
                     "Download the official asset pack below. Please use these assets responsibly and only for official or approved content.",
                     ui.ActionRow(ui.Button(label="Open asset pack", url=ASSET_PACK)))
    if channel == "staffreq":
        lines = "\n\n".join(f"**{name}**\n{experience}" for name, experience in reversed(list(POSITIONS.values())))
        guild = client.get_guild(GUILD_ID)
        support = guild.get_channel(guild_setting("SUPPORT_PANEL_CHANNEL")) if guild else None
        target = support.mention if support else "📥┃ticket・support"
        return panel(PANEL_TITLES[channel], "**Evoke Esports Staff Team**\nWe’re looking for dedicated people to help our community grow.",
                     lines, "**Important note**\nThese are baseline expectations. We consider your activity, availability, attitude and the quality of your answers alongside your experience.",
                     f"**Next steps**\n1. Open the ticket panel in {target}.\n2. Select **Staff Application**.\n3. Enter the rank you’re applying for.\n4. Explain why you want to work at Evoke and submit your private ticket.")
    if channel == SOCIALS:
        return panel(PANEL_TITLES[SOCIALS], "Stay connected with everything Evoke.",
                     ui.ActionRow(ui.Button(label="Website", url=SITE),
                                  ui.Button(label="Discord", url="https://discord.gg/evokeesports"),
                                  ui.Button(label="Twitter / X", url="https://x.com/EvokeEsportsLLC"),
                                  ui.Button(label="TikTok", url="https://www.tiktok.com/@myxtjsyrshrzr"),
                                  ui.Button(label="YouTube", url="https://www.youtube.com/@evokeesportsllc")))
    if channel == GUIDELINES:
        return panel(PANEL_TITLES[GUIDELINES],
                     "These rules apply in Discord, in competition, and wherever you represent Evoke.",
                     ui.Separator(),
                     "### 1 · Respect & conduct\nTreat members, staff, players, and sponsors with respect. "
                     "Harassment, bullying, discrimination, and stirring up drama are prohibited. "
                     "Keep conversations mature and appropriate. English is our primary language.",
                     "### 2 · Competitive integrity\nPlay fairly in every tournament, scrim, and event. "
                     "Cheating, exploiting bugs, illegal teaming, account sharing, boosting, and other unfair advantages are prohibited. Follow each event’s rules.",
                     "### 3 · Content & promotion\nKeep posts, jokes, and memes appropriate. "
                     "Keep NSFW, illegal, and excessively graphic content out of the server. Avoid spam, mass tagging, and unsolicited ads. "
                     "Get staff permission before promoting another organization or server.",
                     "### 4 · Voice & text channels\nUse each channel for its intended purpose. "
                     "Keep voice chat clear of yelling, disruptive soundboards, and deliberate interruptions.",
                     ui.Separator(),
                     "### 5 · Privacy & security\nKeep personal information private, including your own. "
                     "Doxxing, threats, scams, and attempts to compromise another member’s account are prohibited. Report suspicious activity to staff immediately.",
                     "### 6 · Moderation\nFollow directions from staff and team leaders, and respect warnings and moderation decisions. "
                     "Violations can lead to a warning, loss of roles, or removal from the server. Serious or repeated violations may result in a permanent ban.",
                     "### 7 · Represent Evoke\nSupport your teammates, help others improve, and show good sportsmanship wherever you play. Have fun competing together.",
                     ui.Separator(), f"**Need to report a concern?** Open a private ticket in {support_location} and choose **General Support**. You can report concerns about members or staff.")
    if channel == CAREERS:
        return panel(PANEL_TITLES[CAREERS], "Select the position you would like to apply for.\nRead the **Staff Requirements** channel before applying.", staff_selector())
    if channel == SUPPORT:
        return panel("# Evoke Support", "Choose a category below and fill out its form. Your answers go into a private ticket with Evoke staff.",
                     ui.ActionRow(request_menu()))
    return panel(PANEL_TITLES[REQUIREMENTS], "## Official rank requirements",
                 "**Evoke┃Pro** · 25,000+ PR\n"
                 "**Evoke┃Semi-Pro** · 10,000 – 24,999 PR\n"
                 "**Evoke┃Future 2.0** · 5,000 – 9,999 PR\n"
                 "**Evoke┃Academy** · 2,500 – 4,999 PR\n"
                 "**Evoke┃Future Academy** · 250 – 2,499 PR\n"
                 "**VOID┃Grinder+** · 0 – 249 PR",
                 guild_setting("REQUIREMENTS_DESCRIPTION") or "Open a support ticket and select **Player Applications** to apply.")


def ticket_panel(owner, role, key, answers):
    details = [f"**{label}**\n{discord.utils.escape_markdown(answer) or '—'}" for label, answer in answers]
    name = REQUESTS[key][0] if key else "Evoke Support"
    return panel(f"# {name}", f"{role.mention} · New ticket",
                 f"**Opened by** <@{owner}>\n**Status** Waiting for staff",
                 *details, ui.ActionRow(button("Claim ticket", "claim"),
                                        button("Close ticket", "close", discord.ButtonStyle.danger)))


def topic(owner, claimant=0, status="open"):
    return f"evoke-ticket/{owner}/{claimant}/{status}"


def ticket_data(channel):
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != current_guild.get():
        return None
    parts = (channel.topic or "").split("/")
    if len(parts) == 4 and parts[0] == "evoke-ticket" and all(x.isdecimal() for x in parts[1:3]):
        return int(parts[1]), int(parts[2]), parts[3]


def upload():
    return discord.File(active_banner, filename=active_banner.name)


async def open_ticket(i, key=None):
    category_id = guild_setting("TICKET_CATEGORY")
    category = i.guild.get_channel(category_id)
    if not isinstance(category, discord.CategoryChannel):
        return "The configured ticket category is unavailable. Please let Evoke staff know."
    transcripts = i.guild.get_channel(guild_setting("TRANSCRIPTS_CHANNEL"))
    if not isinstance(transcripts, discord.TextChannel) or transcripts.permissions_for(i.guild.default_role).view_channel:
        return "Configure a private transcript channel before opening tickets."
    role = i.guild.get_role(guild_setting('STAFF'))
    if i.guild_id != current_guild.get() or role is None:
        log.error("Cannot open ticket: staff role %s available=%s in guild %s", guild_setting('STAFF'), role is not None, i.guild_id)
        return "The configured ticket staff role is unavailable. Please contact Evoke staff."
    async with ticket_lock:
        try:
            channels = await i.guild.fetch_channels()
        except (discord.InvalidData, discord.HTTPException):
            # Use gateway state if Discord cannot return the channel list.
            log.warning("Using cached channels for ticket duplicate check")
            channels = i.guild.text_channels
        for channel in channels:
            data = ticket_data(channel)
            if data and data[0] == i.user.id and data[2] == "open":
                return f"Your open ticket is {channel.mention}."
        answers = form_answers(i, key) if key else []
        if any(not answer and not label.endswith("(optional)") for label, answer in answers):
            return "Please reopen the form and fill out each required field."
        allow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                           attach_files=True)
        overwrites = {i.guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      i.user: allow, role: allow, i.guild.me: allow}
        channel = await i.guild.create_text_channel(f"{key or 'support'}-{i.user.id}", category=category,
                                                    overwrites=overwrites, topic=topic(i.user.id))
        try:
            await channel.send(view=ticket_panel(i.user.id, role, key, answers), file=upload(),
                               allowed_mentions=discord.AllowedMentions(roles=[role], users=False, everyone=False))
        except discord.HTTPException:
            await channel.delete(reason="Ticket panel failed to publish")
            raise
        log.info("Opened %s ticket %s in category %s", key, channel.id, category.id)
        return f"Your ticket is ready in {channel.mention}."


def component_text(component):
    text = getattr(component, "content", None)
    if text:
        yield text
    for child in getattr(component, "children", []):
        yield from component_text(child)


async def save_transcript(channel, reason, allow_partial=False):
    guild = channel.guild
    staff = guild.get_role(guild_setting('STAFF'))
    if staff is None:
        raise RuntimeError("Ticket staff role is unavailable.")
    transcript_id = guild_setting("TRANSCRIPTS_CHANNEL")
    if not transcript_id:
        raise RuntimeError("Configure ticket transcripts before closing tickets.")
    destination = await guild.fetch_channel(transcript_id)
    if not isinstance(destination, discord.TextChannel) or destination.id == channel.id:
        raise RuntimeError("Transcript destination must be a separate text channel.")
    if destination.permissions_for(guild.default_role).view_channel:
        raise RuntimeError("The transcript archive must be private.")
    if not channel.permissions_for(channel.guild.me).read_message_history:
        raise RuntimeError("Missing Read Message History in the ticket.")
    body = io.BytesIO()
    body.write(f"Evoke Support | #{channel.name} ({channel.id})\n{channel.topic}\n{reason}\n\n".encode())
    count = 0
    unavailable = 0
    async for msg in channel.history(limit=None, oldest_first=True):
        lines = [f"[{msg.created_at.isoformat()}] {msg.author} ({msg.author.id})", msg.content]
        for component in msg.components:
            lines.extend(component_text(component))
        for embed in msg.embeds:
            lines.extend(filter(None, [embed.title, embed.description]))
            lines.extend(f"{f.name}: {f.value}" for f in embed.fields)
        lines.extend(f"Attachment: {a.filename} {a.url}" for a in msg.attachments)
        lines.extend(f"Sticker: {s.name}" for s in msg.stickers)
        if not any(lines[1:]):
            if msg.type in (discord.MessageType.default, discord.MessageType.reply) and not msg.author.bot:
                unavailable += 1
                lines.append(f"[Message {msg.id}: content unavailable]")
            else:
                lines.append(f"[{msg.type.name}]")
        body.write(("\n".join(line for line in lines if line) + "\n\n").encode("utf-8"))
        count += 1
    if unavailable and not allow_partial:
        return unavailable
    if unavailable:
        body.write(f"\nPartial transcript: {unavailable} entries have unavailable content.\n".encode())
    body.seek(0)
    size = min(channel.guild.filesize_limit, 8 * 1024 * 1024)
    part = 0
    while body.tell() < body.getbuffer().nbytes:
        part += 1
        chunk = body.read(size)
        # Keep every part valid UTF-8.
        if body.tell() < body.getbuffer().nbytes:
            valid = chunk.decode("utf-8", errors="ignore").encode()
            body.seek(len(valid) - len(chunk), 1)
            chunk = valid
        await destination.send(f"{'Partial ticket transcript' if unavailable else 'Ticket transcript'} • #{channel.name} • {count} messages • part {part}",
                               file=discord.File(io.BytesIO(chunk), filename=f"ticket-{channel.id}-{part}.txt"))


async def manage_ticket(i, action):
    async with ticket_lock:
        channel = await i.guild.fetch_channel(i.channel_id)
        data = ticket_data(channel)
        if not data or data[2] != "open":
            return "This ticket is already closed or unavailable."
        owner, claimant, _ = data
        staff = any(role.id == guild_setting('STAFF') for role in i.user.roles)
        if not staff and (action == "claim" or i.user.id != owner):
            return "Only Evoke staff can do that."
        if action == "claim":
            if claimant and claimant != i.user.id:
                return f"This ticket was claimed by <@{claimant}>."
            await channel.edit(topic=topic(owner, i.user.id))
            view = ui.LayoutView.from_message(i.message)
            for item in view.walk_children():
                if isinstance(item, ui.TextDisplay) and item.content.startswith(f"**Opened by** <@{owner}>\n"):
                    item.content = f"**Opened by** <@{owner}>\n**Status** Claimed by <@{i.user.id}>"
                    break
            await i.message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
            return "You claimed this ticket."
        if action in ("close", "confirm"):  # Older confirmations promised an archive.
            await i.edit_original_response(view=confirmation(), attachments=[upload()])
            return None
        if action in ("delete", "delete-partial"):
            await i.edit_original_response(content="Saving the transcript before deleting this ticket…")
            missing = await save_transcript(channel, f"Closed by {i.user.id}", allow_partial=action == "delete-partial")
            if missing:
                warning = panel("## Some message content is unavailable",
                                f"Discord returned {missing} entries without readable content. You can leave the ticket open or save the available messages, authors, and timestamps before deleting it.",
                                ui.ActionRow(button("Save partial transcript & close", "delete-partial", discord.ButtonStyle.danger)))
                await i.edit_original_response(content=None, view=warning, attachments=[upload()])
                return None
            await channel.delete(reason=f"Evoke ticket closed by {i.user.id}")
            return None


def confirmation():
    return panel("## Close ticket?", "Confirming saves a transcript for staff and permanently deletes this channel.", ui.ActionRow(button("Delete ticket", "delete", discord.ButtonStyle.danger)))


async def submit_ticket(i, key):
    # Acknowledge before creating a channel. Retry only the private status edit.
    try:
        await i.response.send_message("Request received. I’ll link your private ticket here.", ephemeral=True)
    except discord.HTTPException as error:
        if error.code in (40060, 10062):
            log.warning("Ticket interaction %s already handled or expired (%s)", i.id, error.code)
            return
        raise
    try:
        result = await open_ticket(i, key)
    except Exception as error:
        log.exception("Ticket submission failed in %s", i.channel_id)
        if isinstance(error, discord.HTTPException) and error.status == 429:
            result = "Discord is rate limiting tickets. Please wait a minute and try again."
        else:
            result = "Could not open the ticket. Ask staff to check channel permissions and logs."
    for attempt in range(3):
        try:
            await i.edit_original_response(content=result)
            log.info("Ticket request %s status delivered", i.id)
            return
        except discord.HTTPException as error:
            if error.status != 429 or attempt == 2:
                log.warning("Ticket status edit failed, HTTP %s", error.status)
                return
            delay = error.response.headers.get("Retry-After", "")
            await asyncio.sleep(max(5 * (attempt + 1), float(delay) if delay.replace(".", "", 1).isdigit() else 0))


async def on_interaction(i):
    cid = (i.data or {}).get("custom_id", "")
    if cid.startswith((SETUP_PREFIX, GLOBALBAN_PREFIX, SERVERS_PREFIX)):
        try:
            if cid.startswith(SERVERS_PREFIX):
                await servers_interaction(i, cid[len(SERVERS_PREFIX):])
            elif cid.startswith(SETUP_PREFIX):
                await setup_interaction(i, cid[len(SETUP_PREFIX):])
            else:
                await confirm_globalban(i, cid[len(GLOBALBAN_PREFIX):])
        except (discord.HTTPException, RuntimeError):
            log.exception("Evoke control failed in guild %s", i.guild_id)
            if i.response.is_done():
                await i.edit_original_response(content="Evoke could not complete this action.")
            else:
                await i.response.send_message("Evoke could not complete this action.", ephemeral=True)
        return
    if cid in ("evoke-raid:on", "evoke-raid:off"):
        await set_raid_protection(i, cid.rsplit(":", 1)[1])
        return
    if i.guild_id == current_guild.get() and cid.startswith("partner:"):
        await guild_feature(partners).handle(i, guild_setting('STAFF'), panel)
        return
    if i.guild_id == current_guild.get() and cid.startswith("evc:"):
        await guild_feature(voice_rooms).handle(i)
        return
    if i.guild_id == GUILD_ID and cid.startswith("evstats:"):
        await activity_stats.interaction(i)
        return
    if cid.startswith(TICKET_BUTTONS):
        if i.guild_id != current_guild.get():
            return
        action = cid[len(TICKET_BUTTONS):]
        if action == "close":
            data = ticket_data(i.channel)
            authorized = data and (i.user.id == data[0] or any(r.id == guild_setting('STAFF') for r in i.user.roles))
            if not authorized:
                await i.response.send_message("Only the opener or Evoke staff can close this ticket.", ephemeral=True)
                return
            await i.response.send_message(view=confirmation(), file=upload(), ephemeral=True)
            return
        if action in ("delete", "delete-partial"):
            await i.response.send_message("Preparing your ticket transcript…", ephemeral=True)
            try:
                result = await manage_ticket(i, action)
                if result:
                    await i.edit_original_response(content=result)
            except (RuntimeError, discord.HTTPException):
                log.exception("Ticket closure failed in %s", i.channel_id)
                await i.followup.send("Closure could not finish. Check transcript and channel permissions.", ephemeral=True)
            return
        return
    if cid.startswith(TICKET_INPUT) and i.guild_id == GUILD_ID:
        action = cid[len(TICKET_INPUT):]
    elif cid.startswith(guild_prefix()):
        action = cid[len(guild_prefix()):]
    else:
        return
    if i.guild_id == GUILD_ID and action == "choose" and support_menu_paused():
        await i.response.send_message("The Support Tickets menu reopens at noon Central on December 2.", ephemeral=True)
        return
    if i.guild_id == GUILD_ID and action == "career:apply":
        view = ui.LayoutView(timeout=None)
        view.add_item(ui.Container(ui.TextDisplay("# Staff Applications"),
            ui.TextDisplay("Select the position you would like to apply for. Read the **Staff Requirements** channel before applying."),
            staff_selector()))
        await i.response.send_message(view=view, ephemeral=True)
        return
    if i.guild_id == GUILD_ID and action == "staff-position":
        choices = i.data.get("values", [])
        if len(choices) == 1 and choices[0] in POSITIONS:
            await i.response.send_modal(request_form(choices[0]))
        else:
            await i.response.send_message("Please choose a listed position.", ephemeral=True)
        return
    in_dm = i.guild_id is None and action.startswith("applydm:")
    in_review = i.guild_id == current_guild.get() and action.startswith("reviewdm:")
    if in_dm or in_review:
        try:
            if in_dm:
                await dm_application_action(i, action)
            else:
                await review_dm_action(i, action)
        except (ValueError, discord.HTTPException) as error:
            log.warning("Careers action %s failed: %s", action, type(error).__name__)
            feedback = str(error) if isinstance(error, ValueError) else "Discord could not complete this action. Check DM privacy and the bot’s channel permissions, then retry."
            if i.response.is_done():
                await i.followup.send(feedback, ephemeral=bool(i.guild_id))
            else:
                await i.response.send_message(feedback, ephemeral=bool(i.guild_id))
        return
    if i.guild_id != current_guild.get():
        return
    if cid == guild_prefix() + "career:continue":
        if not (getattr(i.channel, "topic", "") or "").startswith(f"evoke-career/{i.user.id}/draft/"):
            await i.response.send_message("Only the applicant can continue a draft.", ephemeral=True)
            return
        await i.response.send_modal(career_form(second=True))
        return
    if action == "choose":
        choices = i.data.get("values", [])
        if choices and choices[0] in REQUESTS:
            await i.response.send_modal(request_form(choices[0]))
            # Re-render the shared menu with no default selection.
            await i.message.edit(view=public_panel(SUPPORT))
        return
    if action.startswith("form:") and action[5:] in REQUESTS and i.type == discord.InteractionType.modal_submit:
        return await submit_ticket(i, action[5:])
    if action == "open":
        return await submit_ticket(i, None)
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        action = cid[len(guild_prefix()):]
        if action.startswith("career:"):
            async with application_lock:
                result = await career_action(i, action.split(":", 1)[1])
        else:
            result = await manage_ticket(i, action)
        if result:
            await i.followup.send(result, ephemeral=True)
    except ValueError as error:
        await i.followup.send(str(error), ephemeral=True)
    except RuntimeError as error:
        log.exception("Ticket action could not finish in %s", i.channel_id)
        await i.followup.send(f"The ticket remains open. {error}", ephemeral=True)
    except discord.HTTPException:
        log.exception("Discord rejected %s in %s", cid, i.channel_id)
        await i.followup.send("Discord could not finish that action. Staff can check the bot permissions and service logs.",
                              ephemeral=True)


async def update_open_ticket_access():
    guild = client.get_guild(current_guild.get())
    staff = guild.get_role(guild_setting('STAFF')) if guild else None
    if staff is None:
        log.error("Evoke staff role %s is unavailable", guild_setting('STAFF'))
        return
    former = guild.get_role(FORMER_STAFF)
    access = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                         read_message_history=True, attach_files=True)
    async with ticket_lock:
        for channel in guild.text_channels:
            data = ticket_data(channel)
            archive = channel.id == guild_setting('TRANSCRIPTS_CHANNEL') and not channel.permissions_for(guild.default_role).view_channel
            if not archive and (not data or data[2] != "open"):
                continue
            try:
                if archive:
                    current = channel.overwrites_for(staff)
                    if current.view_channel is not True or current.read_message_history is not True:
                        current.update(view_channel=True, read_message_history=True)
                        await channel.set_permissions(staff, overwrite=current, reason="Update transcript staff role")
                    if former and former in channel.overwrites:
                        await channel.set_permissions(former, overwrite=None, reason="Replace former transcript staff role")
                    continue
                async for message in channel.history(limit=None, oldest_first=True):
                    if message.author.id != client.user.id:
                        continue
                    ids = dm_buttons(message)
                    if TICKET_BUTTONS + "close" in ids:
                        break
                    if guild_prefix() + "close" in ids:
                        view = ui.LayoutView.from_message(message)
                        for item in view.walk_children():
                            if getattr(item, "custom_id", None) == guild_prefix() + "close":
                                item.custom_id = TICKET_BUTTONS + "close"
                        await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
                        log.info("Updated close control in ticket %s", channel.id)
                        break
                current = channel.overwrites_for(staff)
                if any(getattr(current, key) is not True for key, value in access if value is True):
                    current.update(**{key: True for key, value in access if value is True})
                    await channel.set_permissions(staff, overwrite=current, reason="Update Evoke staff role")
                if former and former in channel.overwrites:
                    await channel.set_permissions(former, overwrite=None, reason="Replace former Evoke staff role")
            except discord.HTTPException:
                log.exception("Could not update staff access for ticket %s", channel.id)


@tasks.loop(seconds=30)
async def rotate_presence():
    await client.wait_until_ready()
    if rotate_presence.current_loop % 2 == 0:
        guilds = tuple(g for g in client.guilds if g.id in EVOKE_GUILDS)
        if not guilds:
            return
        count = 0
        for guild in guilds:
            members = guild.member_count
            if members is None or guild.unavailable or not client.intents.members:
                try:
                    snapshot = await client.fetch_guild(guild.id, with_counts=True)
                    members = snapshot.approximate_member_count
                except discord.HTTPException:
                    log.warning("Could not refresh member count for guild %s", guild.id)
                    return
            if members is None:
                return
            count += members
        if rotate_presence.current_loop == 0:
            log.info("Combined presence count: %s members across %s servers", count, len(guilds))
        activity = discord.Activity(type=discord.ActivityType.watching,
                                    name=f"over {count:,} {'member' if count == 1 else 'members'}")
    else:
        activity = discord.CustomActivity(name="discord.gg/evokeesports")
    await client.change_presence(activity=activity)
    if rotate_presence.current_loop < 2:
        log.info("Presence sent: %s", activity.name)


@tasks.loop(seconds=30)
async def collect_activity():
    await client.wait_until_ready()
    guild = client.get_guild(current_guild.get())
    if not guild or guild.unavailable:
        activity_stats.voice_reset()
        return
    try:
        await activity_stats.initialize(guild)
        activity_stats.sync_voice(guild)
        activity_stats.prune(discord.utils.utcnow().date())
        await activity_stats.checkpoint()
    except (discord.HTTPException, RuntimeError):
        log.exception("Activity collection could not complete")


async def on_voice_state_update(member, before, after):
    if member.guild.id == current_guild.get():
        await audit_voice(member, before, after)
        if member.guild.id == GUILD_ID:
            activity_stats.voice_event(member, before, after)
        await guild_feature(voice_rooms).voice_event(member, before, after)


async def on_disconnect():
    activity_stats.voice_reset()


@tasks.loop(minutes=1)
async def rotate_banners():
    global active_banner, profile_banner
    await client.wait_until_ready()
    guild = client.get_guild(current_guild.get())
    if guild is None:
        return
    async with publish_lock:
        selected = scheduled_banner(datetime.now(CENTRAL_TIME).date())
        if selected != active_banner:
            active_banner = selected
            refreshed_banner_panels.clear()

        if profile_banner != selected:
            try:
                logo_name = selected.name if selected.parent.name == "banners" else "rose.webp"
                logo = ROOT / "logos" / logo_name
                await client.user.edit(banner=selected.read_bytes(), avatar=logo.read_bytes())
            except (discord.HTTPException, OSError):
                log.exception("Could not apply Evoke profile banner %s", selected.name)
            else:
                profile_banner = selected
                log.info("Evoke profile banner and avatar ready: %s / %s", selected.name, logo.name)

        destinations = {
            GUIDELINES: guild_setting('RULES_CHANNEL'), SOCIALS: guild_setting('SOCIALS_CHANNEL'), SUPPORT: guild_setting('SUPPORT_PANEL_CHANNEL'),
            CAREERS: guild_setting('CAREERS_PANEL_CHANNEL'), REQUIREMENTS: guild_setting('REQUIREMENTS_PANEL_CHANNEL'),
            "partners": guild_setting('PARTNER_CHANNEL'), "voice": guild_setting('VOICE_PANEL_CHANNEL'),
        }
        for kind, channel_id in destinations.items():
            refresh_key = (kind, support_menu_paused()) if kind == SUPPORT else kind
            if refresh_key in refreshed_banner_panels:
                continue
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                if kind in ("partners", "voice"):
                    await setup_directory_panel(kind, channel)
                else:
                    await publish_public_panel(channel, kind)
            except (discord.HTTPException, RuntimeError, ValueError, OSError):
                log.exception("Could not apply %s to %s panel", selected.name, kind)
            else:
                refreshed_banner_panels.add(refresh_key)
                if kind == SUPPORT:
                    log.info("Support Tickets dropdown disabled=%s", refresh_key[1])
                log.info("Evoke banner %s ready for %s", selected.name, kind)


async def on_ready():
    await load_guild_settings()
    if not rotate_banners.is_running():
        rotate_banners.start()
    if not collect_activity.is_running():
        collect_activity.start()
    if not rotate_presence.is_running():
        rotate_presence.start()
    async with publish_lock:
        guild = client.get_guild(current_guild.get())
        if guild and guild.me:
            category = guild.get_channel(guild_setting('TICKET_CATEGORY'))
            log.info("Ticket category %s available=%s manage_channels=%s", guild_setting('TICKET_CATEGORY'),
                     isinstance(category, discord.CategoryChannel),
                     bool(category and category.permissions_for(guild.me).manage_channels))
            join_role = guild.get_role(guild_setting('JOIN_ROLE'))
            log.info("Join role %s assignable=%s", guild_setting('JOIN_ROLE'),
                     bool(join_role and guild.me.guild_permissions.manage_roles and join_role.is_assignable()))
            target = guild.get_channel(guild_setting('WELCOME'))
            log.info("Welcome configuration: member_events=%s send=%s fallback_join_messages=%s",
                     client.intents.members, bool(target and target.permissions_for(guild.me).send_messages),
                     bool(guild.system_channel and guild.system_channel_flags.join_notifications and guild.system_channel.permissions_for(guild.me).view_channel))
            staff = guild.get_role(guild_setting('STAFF'))
            log.info("Bypass role %s available=%s", RAID_BYPASS_ROLE, bool(guild.get_role(RAID_BYPASS_ROLE)))
            log.info("Command scope guild=%s staff=%s", guild.id, bool(staff))
            transcripts = guild.get_channel(guild_setting('TRANSCRIPTS_CHANNEL'))
            if isinstance(transcripts, discord.TextChannel):
                perms = transcripts.permissions_for(guild.me)
                log.info("Ticket configuration staff=%s archive_attachments=%s",
                         bool(staff), perms.attach_files)
            error = acceptance_role_error(guild, [guild.get_role(r) for r in guild_setting('ACCEPTANCE_ROLES')])
            if error:
                log.warning("Careers role configuration: %s", error)
            else:
                log.info("Careers acceptance roles are assignable")
        if guild:
            await raid_protection_active(guild)
            await update_open_ticket_access()
            if activity_stats.ready.is_set():
                async for record in activity_stats.storage.history(limit=None, oldest_first=True):
                    fields = record.content.split()
                    if (record.author.id == client.user.id and len(fields) == 3 and fields[0] == "EVOKE-PANEL"
                            and fields[1] in ("partners", "voice") and fields[2].isdecimal()):
                        panel_locations[fields[1]] = int(fields[2])
            rules_channel = guild.get_channel(guild_setting('RULES_CHANNEL'))
            if rules_channel:
                try:
                    rules_message = await publish_public_panel(rules_channel, GUIDELINES)
                    log.info("Rules panel ready %s", rules_message.jump_url)
                except discord.HTTPException:
                    log.exception("Rules panel setup failed")
            try:
                socials_channel = guild.get_channel(guild_setting('SOCIALS_CHANNEL'))
                if isinstance(socials_channel, discord.TextChannel):
                    socials_message = await publish_public_panel(socials_channel, SOCIALS)
                    log.info("Socials panel ready %s", socials_message.jump_url)
                else:
                    for candidate in guild.text_channels:
                        if "social" not in candidate.name.casefold():
                            continue
                        permissions = candidate.permissions_for(guild.me)
                        if permissions.view_channel and permissions.read_message_history:
                            refreshed = await publish_public_panel(candidate, SOCIALS, refresh_only=True)
                            if refreshed:
                                log.info("Refreshed existing socials panel in %s", candidate.id)
            except discord.HTTPException:
                log.exception("Could not publish socials in %s", guild_setting('SOCIALS_CHANNEL'))
            for kind, channel_id in ((SUPPORT, guild_setting('SUPPORT_PANEL_CHANNEL')), (CAREERS, guild_setting('CAREERS_PANEL_CHANNEL')),
                                     (REQUIREMENTS, guild_setting('REQUIREMENTS_PANEL_CHANNEL'))):
                channel = guild.get_channel(channel_id)
                if not isinstance(channel, discord.TextChannel):
                    log.warning("Panel destination %s unavailable for %s", channel_id, kind)
                    continue
                try:
                    message = await publish_public_panel(channel, kind)
                    log.info("%s panel ready %s", kind.capitalize(), message.jump_url)
                except discord.HTTPException:
                    log.exception("Could not publish %s in %s", kind, channel_id)
            for name, channel_id in (("application review", guild_setting('REVIEW_LOG')), ("transcripts", guild_setting('TRANSCRIPTS_CHANNEL'))):
                destination = guild.get_channel(channel_id)
                if isinstance(destination, discord.TextChannel):
                    log.info("Evoke %s destination %s private=%s send=%s", name, channel_id,
                             not destination.permissions_for(guild.default_role).view_channel,
                             destination.permissions_for(guild.me).send_messages)
                else:
                    log.warning("Evoke %s destination %s unavailable", name, channel_id)
            if guild.get_channel(guild_setting('PARTNER_CHANNEL')):
                panel_locations["partners"] = guild_setting('PARTNER_CHANNEL')
            if guild.get_channel(guild_setting("VOICE_PANEL_CHANNEL")):
                panel_locations["voice"] = guild_setting("VOICE_PANEL_CHANNEL")
            for kind, channel_id in panel_locations.items():
                channel = guild.get_channel(channel_id)
                if channel:
                    try:
                        await setup_directory_panel(kind, channel)
                        log.info("%s panel ready in %s", kind, channel.id)
                    except (discord.HTTPException, RuntimeError, ValueError):
                        log.exception("Could not restore %s panel", kind)
            log.info("Evoke panel commands ready in %s; reviewer=%s review_channel=%s", guild.id,
                     bool(guild.get_role(guild_setting('REVIEWERS'))), bool(guild.get_channel(guild_setting('REVIEW_LOG'))))
        else:
            log.warning("Evoke Systems %s is not connected to guild %s", client.user.id, current_guild.get())
    audit_channel = client.get_channel(guild_setting('AUDIT_CHANNEL'))
    if isinstance(audit_channel, discord.TextChannel) and audit_channel.guild.id == current_guild.get():
        audit_log.info("Audit destination %s public=%s send=%s", guild_setting('AUDIT_CHANNEL'),
                       audit_channel.permissions_for(audit_channel.guild.default_role).view_channel,
                       audit_channel.permissions_for(audit_channel.guild.me).send_messages)
    else:
        audit_log.warning("Audit channel %s unavailable", guild_setting('AUDIT_CHANNEL'))
    guild = client.get_guild(current_guild.get())
    if guild and guild.me:
        audit_log.info("Discord audit-log permission=%s", guild.me.guild_permissions.view_audit_log)
    log.info("Connected as %s", client.user)


def welcome_payload(member, count):
    # Snapshot once so a midnight change cannot mismatch the attachment and gallery.
    banner = scheduled_banner(datetime.now(CENTRAL_TIME).date())
    return dict(view=welcome_panel(member, count, banner=banner),
                file=discord.File(banner, filename=banner.name))


def welcome_panel(member, count, *, banner=None):
    buttons = [ui.Button(label="Website", url=SITE)]
    rules = member.guild.get_channel(guild_setting("RULES_CHANNEL"))
    if rules:
        buttons.append(ui.Button(label="Server Rules", url=rules.jump_url))
    if count is not None:
        buttons.append(ui.Button(label=f"Members: {count:,}", disabled=True, custom_id="evoke:member-count"))
    return panel("# Welcome to Evoke Esports",
                 f"Welcome {member.mention} to **Evoke Esports** — Built to Be Different.",
                 "We’re an organization focused on competition, development, and community. Whether you’re here to compete, improve, or just hang out, you’re in the right place.",
                 "**Get Started**\n• Read the rules & info channels\n• Grab your roles\n• Check out our teams & requirements\n• Join the conversation",
                 f"We’re glad you’re here. Let’s build something different together.\n\n{SITE}",
                 ui.ActionRow(*buttons), banner=banner)


async def greet(member, count):
    channel = member.guild.get_channel(guild_setting('WELCOME'))
    if not isinstance(channel, discord.TextChannel):
        if not guild_setting("WELCOME"):
            return
        log.error("Welcome channel %s unavailable", guild_setting('WELCOME'))
        return
    joined = member.joined_at.isoformat() if member.joined_at else "recent"
    nonce = hashlib.blake2s(f"welcome/{member.guild.id}/{member.id}/{joined}".encode(), digest_size=12).hexdigest()
    await channel.send(**welcome_payload(member, count), nonce=nonce,
                       allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False))


async def clean_recent_welcomes(guild):
    channel = guild.get_channel(guild_setting('WELCOME'))
    if not isinstance(channel, discord.TextChannel):
        return
    cutoff = discord.utils.utcnow() - timedelta(hours=1)
    seen_times = {}
    members = {}
    removed = 0
    try:
        async for msg in channel.history(limit=None, after=cutoff, oldest_first=True):
            if msg.author.id != client.user.id:
                continue
            lines = [line for cmp in msg.components for line in component_text(cmp)]
            prefix = "Welcome <@"
            line = next((s for s in lines if s.startswith(prefix)), "")
            raw_id, sep, tail = line[len(prefix):].partition("> to **Evoke Esports™**!")
            if not sep or not raw_id.isdecimal():
                continue
            uid = int(raw_id)
            if uid in seen_times and uid not in members:
                try:
                    members[uid] = await guild.fetch_member(uid)
                except discord.NotFound:
                    members[uid] = None
            if uid in seen_times:
                member = members[uid]
                if member and member.joined_at and seen_times[uid] >= member.joined_at:
                    await msg.delete()
                    removed += 1
                    continue
            seen_times[uid] = msg.created_at
        log.info("Removed %d duplicate welcome messages", removed)
    except discord.HTTPException:
        log.exception("Could not check recent welcome messages")


raid_joins = deque(maxlen=100)
raid_messages = deque(maxlen=2000)
raid_kicks = set()
raid_protection_settings = {}
raid_setting_lock = asyncio.Lock()
RAID_SETTING_PREFIX = "EVOKE-RAID-PROTECTION "
RAID_BYPASS_USERS = frozenset({1152730210907725834, 1055305963944562698})
RAID_BYPASS_ROLE = 1583984653100908754
RAID_DM_RECIPIENT = 1152730210907725834
raid_timeouts = set()
PRIVILEGED_ROLE_FLAGS = ("administrator", "manage_guild", "manage_roles", "manage_channels",
                         "ban_members", "kick_members", "manage_webhooks")
DESTRUCTIVE_AUDIT_ACTIONS = {"channel_delete", "role_delete", "kick", "ban", "unban", "bot_add", "webhook_delete"}


def trusted_operator(guild, user_id):
    return user_id in (guild.owner_id, client.creator_id)


def privileged_role(role):
    return any(getattr(role.permissions, flag) for flag in PRIVILEGED_ROLE_FLAGS)


def track_raid_event(events, key, seconds):
    now = monotonic()
    while events and now - events[0][0] >= seconds:
        events.popleft()
    events.append((now, key))
    return sum(event_key == key for _, event_key in events)


def raid_exempt(member):
    return member.id == member.guild.owner_id or has_bypass_access(member)


def has_bypass_access(member):
    return member.id in RAID_BYPASS_USERS or any(role.id == RAID_BYPASS_ROLE for role in member.roles)


async def report_raid(guild_id, title, details):
    async def send_dm():
        try:
            recipient = client.get_user(RAID_DM_RECIPIENT) or await client.fetch_user(RAID_DM_RECIPIENT)
            guild = client.get_guild(guild_id)
            summary = audit_display_text(guild, details) if guild else discord.utils.escape_mentions(details)
            await recipient.send(f"**{title} · Evoke Systems**\n{summary}",
                                 allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not DM raid alert to %s", RAID_DM_RECIPIENT)

    await asyncio.gather(audit_event(guild_id, title, details), send_dm())


async def contain_raid_member(member, reason):
    if (member.bot or raid_exempt(member)
            or member.id in raid_timeouts or member.is_timed_out()):
        return
    raid_timeouts.add(member.id)
    try:
        if member.guild.me.guild_permissions.moderate_members:
            await member.timeout(timedelta(minutes=10), reason=f"Evoke raid protection: {reason}")
            result = "Timed out for 10 minutes."
        else:
            result = "Timeout unavailable (missing Moderate Members)."
    except discord.HTTPException:
        result = "Discord denied the timeout. Review the member and bot role hierarchy."
    finally:
        raid_timeouts.discard(member.id)
    await report_raid(member.guild.id, "Raid protection", f"<@{member.id}> · {reason}\n{result}")


async def load_raid_setting(guild):
    if guild.id in raid_protection_settings:
        return
    async with raid_setting_lock:
        if guild.id in raid_protection_settings:
            return
        await load_guild_settings()
        if not activity_stats.ready.is_set() or activity_stats.storage is None:
            raid_protection_settings[guild.id] = guild.id == GUILD_ID
            return
        prefix = f"{RAID_SETTING_PREFIX}{guild.id} "
        enabled = guild.id == GUILD_ID
        async for record in activity_stats.storage.history(limit=None):
            if record.author.id != client.user.id:
                continue
            if record.content in (prefix + "on", prefix + "off") or (
                guild.id == GUILD_ID and record.content in (RAID_SETTING_PREFIX + "on", RAID_SETTING_PREFIX + "off")
            ):
                enabled = record.content.endswith(" on")
                break
        raid_protection_settings[guild.id] = enabled
        log.info("Raid protection setting loaded: guild=%s enabled=%s", guild.id, enabled)


async def raid_protection_active(guild):
    try:
        await load_raid_setting(guild)
    except (discord.HTTPException, RuntimeError):
        log.exception("Could not load raid protection for %s", guild.id)
    return raid_protection_settings.get(guild.id, guild.id == GUILD_ID)


def raid_protection_panel():
    status = "On" if raid_protection_settings.get(current_guild.get(), current_guild.get() == GUILD_ID) else "Off"
    return panel("# Raid Protection", f"**Status:** {status}", ui.ActionRow(
        ui.Button(label="Turn On", custom_id="evoke-raid:on", style=discord.ButtonStyle.success),
        ui.Button(label="Turn Off", custom_id="evoke-raid:off", style=discord.ButtonStyle.danger),
    ))


async def set_raid_protection(interaction, action):
    if interaction.guild_id not in EVOKE_GUILDS or interaction.user.id not in RAID_BYPASS_USERS:
        await interaction.response.send_message("You cannot change Evoke raid protection.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await load_raid_setting(interaction.guild)
        async with raid_setting_lock:
            enabled = action == "on"
            changed = enabled != raid_protection_settings[interaction.guild_id]
            if changed:
                await private_storage().send(f"{RAID_SETTING_PREFIX}{interaction.guild_id} {action}",
                    nonce=f"raid:{interaction.id}", allowed_mentions=discord.AllowedMentions.none(), silent=True)
                raid_protection_settings[interaction.guild_id] = enabled
            try:
                await interaction.message.edit(view=raid_protection_panel(), attachments=[upload()])
            except discord.HTTPException:
                log.exception("Could not refresh the raid protection panel")
        await interaction.edit_original_response(content=f"Raid protection is {action}.")
        if changed:
            await audit_event(interaction.guild_id, "Raid protection setting changed",
                              f"<@{interaction.user.id}> turned raid protection {action}.")
    except (discord.HTTPException, RuntimeError):
        log.exception("Could not update raid protection")
        await interaction.edit_original_response(content="Could not save or confirm the raid protection setting.")


async def protect_join(member):
    if not await raid_protection_active(member.guild):
        return
    if member.bot or raid_exempt(member):
        return
    recent_joins = track_raid_event(raid_joins, member.guild.id, 15)
    if recent_joins == 6:
        await report_raid(member.guild.id, "Join surge", "Six members joined within 15 seconds.")
    if recent_joins >= 6 and discord.utils.utcnow() - member.created_at < timedelta(days=3):
        await contain_raid_member(member, "New account joined during a join surge")


async def protect_message(message):
    if not await raid_protection_active(message.guild):
        return False
    member = message.author
    if not isinstance(member, discord.Member) or member.bot or raid_exempt(member):
        return False
    if track_raid_event(raid_messages, (member.guild.id, member.id), 8) < 9:
        return False
    await contain_raid_member(member, "Nine or more messages in eight seconds")
    return True


async def protect_audit_action(entry):
    if not await raid_protection_active(entry.guild):
        return
    actor_id = entry.user_id
    action = entry.action.name
    if actor_id in (None, entry.guild.owner_id, client.user.id) or actor_id in RAID_BYPASS_USERS:
        return
    if action == "member_update":
        before, after = dict(entry.before), dict(entry.after)
        timeout = after.get("timed_out_until", after.get("communication_disabled_until"))
        previous = before.get("timed_out_until", before.get("communication_disabled_until"))
        if timeout is None or timeout == previous:
            return
        action = "timeout"
    elif action == "member_role_update":
        added_roles = (entry.after.roles if hasattr(entry.after, "roles") else ())
        added = (entry.guild.get_role(role.id) or role for role in added_roles)
        if not any(privileged_role(role) for role in added if isinstance(role, discord.Role)):
            return
        action = "privileged_role_grant"
    elif action not in DESTRUCTIVE_AUDIT_ACTIONS:
        return
    incident = (entry.guild.id, actor_id)
    if incident in raid_kicks:
        return
    raid_kicks.add(incident)
    try:
        try:
            member = await entry.guild.fetch_member(actor_id)
        except discord.NotFound:
            result = "Actor is no longer in the server."
        except discord.HTTPException:
            result = "Could not verify the actor's current roles. No kick was attempted."
        else:
            if raid_exempt(member):
                return
            try:
                await member.kick(reason=f"Evoke raid protection: {action} (audit {entry.id})")
            except discord.Forbidden:
                result = "Kick denied by Discord permissions or role hierarchy."
            except discord.HTTPException:
                result = "Discord did not complete the kick."
            else:
                result = "Actor kicked."
        target_id = getattr(audit_entry_target(entry), "id", None)
        details = (f"<@{actor_id}> · {action.replace('_', ' ')}\n"
                   f"Target ID: {target_id or 'Unavailable'} · Audit entry: {entry.id}\n{result}")
        await report_raid(entry.guild.id, "Raid protection", details)
    finally:
        raid_kicks.discard(incident)


async def assign_join_role(member):
    guild = member.guild
    role = guild.get_role(guild_setting('JOIN_ROLE'))
    if role is None:
        log.error("Join role %s is missing", guild_setting('JOIN_ROLE'))
        return
    if role in member.roles or privileged_role(role):
        return
    try:
        await member.add_roles(role, reason="Evoke member joined")
    except discord.HTTPException:
        log.exception("Could not assign join role %s to member %s", guild_setting('JOIN_ROLE'), member.id)


async def on_member_join(member):
    if member.guild.id == current_guild.get():
        await protect_join(member)
    await audit_event(member.guild.id, "Member joined", f"<@{member.id}> · `{member.id}`")
    if member.guild.id == current_guild.get():
        if member.guild.get_role(guild_setting('JOIN_ROLE')):
            await assign_join_role(member)
        await greet(member, member.guild.member_count)


processed_commands = {}


def is_text_command(content):
    normalized = content.strip().lower()
    if normalized in ('.help', '.cmds', '.commands', '.showcase', '.welcome'):
        return True
    if normalized in PANEL_COMMANDS or normalized in (".addsponsor", ".addpartner", ".raidprotect", ".setup", ".servers", ".addserver"):
        return True
    parts = normalized.split(maxsplit=1)
    if not parts:
        return False
    if parts[0] in (".say", ".globalban", ".unglobalban"):
        return True
    if not content.startswith("."):
        return False
    name = normalized[1:].partition(" ")[0]
    command = MODERATION_ALIASES.get(name, name)
    return command in MODERATION_COMMANDS or command in ("afk", "modcommands")


async def claim_text_command(message):
    storage = activity_stats.storage
    if not activity_stats.ready.is_set() or storage is None:
        return True  # Keep local deduplication during storage outages.
    if storage.permissions_for(storage.guild.default_role).view_channel:
        return True
    claim = f"EVOKE-COMMAND {uuid4().hex}"
    # Overlapping Render workers must get the same receipt for this Discord event.
    route = discord.http.Route("POST", "/channels/{channel_id}/messages", channel_id=storage.id)
    try:
        receipt = await client.http.request(route, json={
            "content": claim, "nonce": f"cmd:{message.id}", "enforce_nonce": True,
            "flags": 4096,  # Suppress notifications.
        })
    except (discord.Forbidden, discord.NotFound):
        log.warning("Command coordination unavailable, using local deduplication")
        return True
    if receipt["content"] != claim:
        log.info("Skipped duplicate command %s", message.id)
        return False
    await storage.get_partial_message(int(receipt["id"])).delete(delay=300)
    return True


async def dispatch_text_command(message):
    name = message.content.strip().lower()
    if name in ('.help', '.cmds', '.commands', '.showcase'):
        await message.channel.send('**Evoke commands**\n' + ', '.join(sorted(set(PANEL_COMMANDS) - {".partners", ".partnerpanel"})) + '\n.setup, .servers, .addserver, .addsponsor, .raidprotect, .say, .welcome, .modcommands, .globalban, .unglobalban', nonce=f"help:{message.id}")
        return
    if name == '.welcome':
        if trusted_operator(message.guild, message.author.id) or any(r.id == guild_setting('STAFF') for r in message.author.roles):
            await message.channel.send(**welcome_payload(message.author, message.guild.member_count), nonce=f"wc:{message.id}")
        else:
            await message.reply('Staff only.', mention_author=False)
        return
    if await post_panel_command(message):
        return
    command = message.content.strip().split(maxsplit=1)
    if command[0].lower() in (".globalban", ".unglobalban"):
        await globalban_command(message, command, unban=command[0].lower() == ".unglobalban")
        return
    if message.content.strip().lower() == ".addserver":
        if not trusted_operator(message.guild, message.author.id):
            await message.reply("Only the server owner or bot creator can add servers.",
                                nonce=f"rp:{message.id}", mention_author=False)
            return
        view = ui.View(timeout=None)
        view.add_item(ui.Button(label="Add Server", style=discord.ButtonStyle.primary,
                                custom_id=f"{SERVERS_PREFIX}add:{message.author.id}"))
        await message.channel.send("Open the form to add a server to the Evoke directory.",
                                   view=view, nonce=f"as:{message.id}", delete_after=300)
        return
    if message.content.strip().lower() == ".servers":
        await publish_servers_panel(message)
        return
    if message.content.strip().lower() == ".setup":
        if not trusted_operator(message.guild, message.author.id):
            await message.reply("Only the server owner or bot creator can use .setup.", mention_author=False)
            return
        await publish_setup_panel(message)
        return
    if message.content.strip().lower() == ".raidprotect":
        if message.author.id not in RAID_BYPASS_USERS:
            await message.reply("You cannot use .raidprotect.", nonce=f"rp:{message.id}", mention_author=False)
            return
        await load_raid_setting(message.guild)
        await message.channel.send(view=raid_protection_panel(), file=upload(), nonce=f"raid:{message.id}")
        return
    if command[0].lower() == ".say":
        if not (trusted_operator(message.guild, message.author.id)
                or any(role.id == guild_setting('STAFF') for role in message.author.roles)):
            await message.reply("Only Evoke staff, the server owner, or the bot creator can use .say.",
                                nonce=f"rp:{message.id}", mention_author=False)
        elif len(command) == 1:
            await message.reply("Usage: `.say <message>`", nonce=f"rp:{message.id}", mention_author=False)
        else:
            await message.channel.send(command[1], nonce=str(message.id),
                                       allowed_mentions=discord.AllowedMentions.none())
    elif message.content.strip().lower() in (".addsponsor", ".addpartner"):
        await guild_feature(partners).command(message, guild_setting('STAFF'))
    else:
        await handle_command(message, trusted=has_bypass_access(message.author),
                             protected_ids={message.guild.owner_id, client.creator_id})


async def on_message(message):
    guild_message = message.guild and message.guild.id == current_guild.get() and not message.author.bot
    activity_command = guild_message and message.content.lower().split(maxsplit=1)[:1] in ([".u"], ["s?u"])
    recognized = guild_message and (activity_command or is_text_command(message.content))
    if recognized:
        now = monotonic()
        while processed_commands:
            oldest = next(iter(processed_commands))
            if now - processed_commands[oldest] < 300 and len(processed_commands) < 4096:
                break
            processed_commands.pop(oldest)
        if message.id in processed_commands:
            return
        processed_commands[message.id] = now
        if not await claim_text_command(message):
            return

    blocked = guild_message and await protect_message(message)
    await audit_message(message)
    if blocked:
        return
    if guild_message:
        if message.guild.id == GUILD_ID:
            await activity_stats.message_event(message)
        if recognized and not activity_command:
            try:
                await dispatch_text_command(message)
                log.info("Handled command in guild=%s channel=%s", message.guild.id, message.channel.id)
            except (discord.HTTPException, RuntimeError, ValueError):
                log.exception("Command failed in %s", message.channel.id)
                await message.reply("The command could not finish. Check my permissions and try again.",
                                    nonce=f"rp:{message.id}", mention_author=False)
                return
            try:
                await message.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                log.warning("Could not delete command %s in channel %s", message.id, message.channel.id)
            return
    if (not client.intents.members and message.guild and message.guild.get_channel(guild_setting('WELCOME'))
            and message.type == discord.MessageType.new_member):
        member = message.author if isinstance(message.author, discord.Member) else await message.guild.fetch_member(message.author.id)
        if message.guild.get_role(guild_setting('JOIN_ROLE')):
            await assign_join_role(member)
        snapshot = await client.fetch_guild(message.guild.id, with_counts=True)
        await greet(member, snapshot.approximate_member_count)


async def health(request):
    return web.Response(text="Evoke Systems online" if client.is_ready() else "Connecting to Discord",
                        status=200 if client.is_ready() else 503)


AUDIT_CHANNEL = 1577507692866572389
audit_log = logging.getLogger("evoke.audit")


def audit_display_text(guild, text):
    def member_link(match):
        member_id = int(match.group(1))
        user = guild.get_member(member_id) or client.get_user(member_id)
        name = user.name if user else str(member_id)
        label = discord.utils.escape_markdown(name).replace("[", r"\[").replace("]", r"\]")
        return f"[@{label}](https://discord.com/users/{member_id})"

    text = re.sub(r"<@!?(\d+)>", member_link, text)
    return discord.utils.escape_mentions(text)


async def audit_event(guild_id, title, details):
    if guild_id != current_guild.get():
        return
    channel = client.get_channel(guild_setting('AUDIT_CHANNEL'))
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild_id:
        return
    if channel.permissions_for(channel.guild.default_role).view_channel:
        return
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(f"## {title}"), ui.TextDisplay(audit_display_text(channel.guild, details)[:3700]),
                               ui.TextDisplay(f"-# <t:{int(discord.utils.utcnow().timestamp())}:F>")))
    try:
        await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none(), silent=True)
    except discord.HTTPException:
        audit_log.exception("Could not deliver %s to audit channel", title)


def audit_content_visible(message):
    channel = message.channel
    return (not (isinstance(channel, discord.Thread) and channel.is_private())
            and channel.permissions_for(message.guild.default_role).view_channel)


def audit_content(message):
    if not audit_content_visible(message):
        return "Content hidden for restricted channels."
    content = discord.utils.escape_markdown(message.content[:700]) or "(No text)"
    return f"{content}\nAttachments: {len(message.attachments)}"


async def audit_message(message):
    if message.guild and message.guild.id == current_guild.get() and not message.author.bot and message.channel.id != guild_setting('AUDIT_CHANNEL'):
        await audit_event(message.guild.id, "Message sent",
                          f"<@{message.author.id}> in {message.channel.mention}\n"
                          f"[Open message]({message.jump_url})\n{audit_content(message)}")


async def on_raw_message_delete(event):
    if event.guild_id != current_guild.get() or event.channel_id == guild_setting('AUDIT_CHANNEL'):
        return
    msg = event.cached_message
    if msg and msg.author.bot:
        return
    details = f"Channel <#{event.channel_id}> · Message `{event.message_id}`"
    if msg:
        details += f"\nAuthor <@{msg.author.id}>\n{audit_content(msg)}"
    await audit_event(event.guild_id, "Message deleted", details)


async def on_raw_bulk_message_delete(event):
    if event.guild_id in EVOKE_GUILDS and event.channel_id != guild_setting('AUDIT_CHANNEL'):
        await audit_event(event.guild_id, "Messages bulk deleted",
                          f"{len(event.message_ids)} messages removed from <#{event.channel_id}>.")


async def on_raw_message_edit(event):
    if event.guild_id != current_guild.get() or event.channel_id == guild_setting('AUDIT_CHANNEL'):
        return
    author = event.data.get("author") or {}
    before = event.cached_message
    if "edited_timestamp" not in event.data or author.get("bot") or (before and before.author.bot):
        return
    details = f"Channel <#{event.channel_id}> · [Open message](https://discord.com/channels/{current_guild.get()}/{event.channel_id}/{event.message_id})"
    if before:
        details += f"\nAuthor <@{before.author.id}>"
        if audit_content_visible(before):
            details += f"\n**Before**\n{audit_content(before)}"
            if "content" in event.data:
                details += "\n**After**\n" + discord.utils.escape_markdown(event.data["content"][:700])
    member_id = before.author.id if before else int(author["id"]) if author.get("id") else None
    if member_id and not before:
        details += f"\nAuthor <@{member_id}>"
    await audit_event(event.guild_id, "Message edited", details)


async def on_member_remove(member):
    await audit_event(member.guild.id, "Member left", f"<@{member.id}> · `{member.id}`")


async def on_member_update(before, after):
    if after.guild.id != current_guild.get():
        return
    added = sorted(set(after.roles) - set(before.roles), key=lambda role: role.id)
    removed = sorted(set(before.roles) - set(after.roles), key=lambda role: role.id)
    changes = []
    if added:
        changes.append("Added " + ", ".join(role.mention for role in added))
    if removed:
        changes.append("Removed " + ", ".join(role.mention for role in removed))
    if before.nick != after.nick:
        changes.append("Nickname changed.")
    if before.timed_out_until != after.timed_out_until:
        changes.append("Timeout updated." if after.timed_out_until else "Timeout removed.")
    if changes:
        await audit_event(after.guild.id, "Member updated", f"<@{after.id}>\n" + "\n".join(changes))


def audit_change_value(value):
    if value is None:
        return "None"
    if isinstance(value, (list, tuple)):
        if len(value) > 8:
            return ", ".join(audit_change_value(item) for item in value[:8]) + f" (+{len(value) - 8} more)"
        return ", ".join(audit_change_value(item) for item in value) or "None"
    identifier = getattr(value, "id", None)
    if identifier:
        return f"`{identifier}`"
    raw = getattr(value, "value", value)
    return discord.utils.escape_markdown(str(raw)[:150])


def audit_entry_target(entry):
    try:
        return entry.target
    except (TypeError, ValueError):
        return None


async def on_audit_log_entry_create(entry):
    if entry.guild.id != current_guild.get():
        return
    await protect_audit_action(entry)
    action = entry.action.name
    before, after = dict(entry.before), dict(entry.after)
    target = audit_entry_target(entry)
    actor_id = entry.user_id
    title = action.replace("_", " ").title()
    if (isinstance(target, discord.CategoryChannel)
            or any(fields.get("type") == discord.ChannelType.category for fields in (before, after))):
        if action.startswith("channel_"):
            title = title.replace("Channel", "Category", 1)

    details = [f"**Actor:** <@{actor_id}>" if actor_id else "**Actor:** Unavailable"]
    target_id = getattr(target, "id", None)
    if target_id:
        if action == "member_role_update" or action in ("member_update", "kick", "ban", "unban", "bot_add"):
            details.append(f"**Member:** <@{target_id}> (`{target_id}`)")
        else:
            details.append(f"**Target ID:** `{target_id}`")

    if "roles" in before or "roles" in after:
        for fields, label in ((before, "Roles removed"), (after, "Roles added")):
            roles = fields.get("roles")
            if roles:
                mentions = ", ".join(f"<@&{role.id}>" for role in roles[:25])
                details.append(f"**{label}:** {mentions}" + (f" (+{len(roles) - 25} more)" if len(roles) > 25 else ""))

    fields_to_log = {
        "name": "Name", "nick": "Nickname", "type": "Type", "position": "Position",
        "category": "Category", "parent_id": "Parent category ID", "permissions": "Permission bits",
        "overwrites": "Permission overwrites", "allow": "Allowed permission bits",
        "deny": "Denied permission bits", "timed_out_until": "Timeout until",
        "communication_disabled_until": "Timeout until", "mute": "Server mute", "deaf": "Server deafen",
        "slowmode_delay": "Slowmode (seconds)", "nsfw": "Age restricted", "hoist": "Displayed separately",
        "mentionable": "Mentionable", "color": "Color", "archived": "Archived", "locked": "Locked",
        "user_limit": "Voice user limit", "bitrate": "Bitrate",
    }
    for key, label in fields_to_log.items():
        if key in before or key in after:
            details.append(f"**{label}:** {audit_change_value(before.get(key))} → {audit_change_value(after.get(key))}")
    extra_channel = getattr(entry.extra, "channel", None)
    if extra_channel:
        details.append(f"**Channel:** <#{extra_channel.id}>")
    count = getattr(entry.extra, "count", None)
    if count is not None:
        details.append(f"**Count:** {count}")
    details.append(f"-# Audit entry `{entry.id}`")
    await audit_event(entry.guild.id, f"Audit · {title}", "\n".join(details))


async def on_guild_role_create(role):
    await audit_event(role.guild.id, "Role created", f"{role.mention} · `{role.id}`")


async def on_guild_role_delete(role):
    await audit_event(role.guild.id, "Role deleted", f"{discord.utils.escape_markdown(role.name)} · `{role.id}`")


async def on_guild_role_update(before, after):
    await audit_event(after.guild.id, "Role updated", f"{after.mention} · `{after.id}`")


async def on_guild_channel_create(channel):
    await audit_event(channel.guild.id, "Channel created", f"<#{channel.id}> · `{channel.id}`")


async def on_guild_channel_delete(channel):
    await audit_event(channel.guild.id, "Channel deleted", f"Channel ID `{channel.id}`")


async def on_guild_channel_update(before, after):
    await audit_event(after.guild.id, "Channel updated", f"<#{after.id}> · `{after.id}`")


async def on_member_ban(guild, user):
    await audit_event(guild.id, "Member banned", f"<@{user.id}> · `{user.id}`")


async def on_member_unban(guild, user):
    await audit_event(guild.id, "Member unbanned", f"<@{user.id}> · `{user.id}`")


async def audit_voice(member, before, after):
    changes = []
    if before.channel != after.channel:
        previous = before.channel.mention if before.channel else "Disconnected"
        current = after.channel.mention if after.channel else "Disconnected"
        changes.append(f"{previous} → {current}")
    for field, label in (("self_mute", "Self mute"), ("self_deaf", "Self deafen"), ("mute", "Server mute"),
                         ("deaf", "Server deafen"), ("self_stream", "Stream"), ("self_video", "Camera")):
        if getattr(before, field) != getattr(after, field):
            changes.append(f"{label} {'on' if getattr(after, field) else 'off'}")
    if changes:
        await audit_event(member.guild.id, "Voice activity", f"<@{member.id}>\n" + "\n".join(changes))


async def membercount(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Use this command in the Evoke server.", ephemeral=True)
        return

    count = guild.member_count
    boosts = guild.premium_subscription_count
    tier = guild.premium_tier
    if count is None or boosts is None:
        await interaction.response.defer()
        try:
            snapshot = await interaction.client.fetch_guild(guild.id, with_counts=True)
        except discord.HTTPException:
            log.warning("Could not refresh member stats for guild %s", guild.id)
        else:
            if count is None:
                count = snapshot.approximate_member_count
            boosts = snapshot.premium_subscription_count
            tier = snapshot.premium_tier

    member_value = f"{count:,}" if count is not None else "Unavailable"
    boost_value = f"{boosts:,} (Level {tier})" if boosts is not None else "Unavailable"
    view = ui.LayoutView()
    view.add_item(ui.Container(ui.TextDisplay(
        f"👥 **Members:** {member_value}\n🎮 **Server Boosts:** {boost_value}"
    )))
    if interaction.response.is_done():
        await interaction.edit_original_response(view=view)
    else:
        await interaction.response.send_message(view=view)


class EvokeClient(discord.Client):
    creator_id = None

    async def setup_hook(self):
        info = await self.application_info()
        self.creator_id = info.team.owner_id if info.team else info.owner.id
        log.info("Raid protection enabled; bot creator resolved=%s", bool(self.creator_id))
        tree = discord.app_commands.CommandTree(self)
        guilds = [discord.Object(id=guild_id) for guild_id in sorted(EVOKE_GUILDS)]
        tree.command(name="membercount", description="Show the server member count and boost level.",
                     guilds=guilds)(membercount)
        for guild in guilds:
            try:
                commands = await tree.sync(guild=guild)
            except discord.HTTPException:
                log.exception("Could not register /membercount in guild %s", guild.id)
            else:
                log.info("Registered slash commands in guild %s: %s",
                         guild.id, ", ".join(command.name for command in commands))


EVOKE_GUILDS = {GUILD_ID}
current_guild = ContextVar("current_guild", default=GUILD_ID)
guild_overrides = {}
guild_feature_instances = {}
settings_loaded = False
settings_lock = asyncio.Lock()
SETUP_SECTIONS = {
    "tickets": (("SUPPORT_PANEL_CHANNEL", "Support panel channel"), ("TICKET_CATEGORY", "Ticket category"),
                ("TRANSCRIPTS_CHANNEL", "Private transcripts channel"), ("STAFF", "Staff role")),
    "panels": (("PARTNER_CHANNEL", "Sponsor panel channel"), ("VOICE_PANEL_CHANNEL", "Voice panel channel"),
               ("RULES_CHANNEL", "Rules channel"), ("SOCIALS_CHANNEL", "Socials channel")),
    "requirements": (("REQUIREMENTS_PANEL_CHANNEL", "Requirements panel channel"),
                     ("REQUIREMENTS_DESCRIPTION", "Description (blank uses the default)")),
    "careers": (("CAREERS_PANEL_CHANNEL", "Careers panel channel"), ("REVIEW_LOG", "Private review channel"),
                ("REVIEWERS", "Reviewer role"), ("ACCEPTANCE_ROLES", "Accepted role IDs, comma separated")),
    "welcome": (("WELCOME", "Welcome channel"), ("JOIN_ROLE", "Join role"),
                ("AUDIT_CHANNEL", "Private audit logs channel")),
}
ROLE_FIELDS = {"STAFF", "JOIN_ROLE", "REVIEWERS", "ACCEPTANCE_ROLES"}
PRIVATE_FIELDS = {"REVIEW_LOG", "TRANSCRIPTS_CHANNEL", "AUDIT_CHANNEL"}
SERVERS_PREFIX = "evoke-servers:"
SERVER_RECORD_PREFIX = f"EVOKE-SERVER-{GUILD_ID} "
evoke_servers = {}


def servers_panel():
    links = "\n".join(f"• [{discord.utils.escape_markdown(name)}](https://discord.gg/{invite})"
                      for name, invite in evoke_servers.values())
    guild = client.get_guild(GUILD_ID)
    name = discord.utils.escape_markdown(guild.name) if guild else "Evoke"
    main = f"• [{name}](https://discord.com/channels/{GUILD_ID})"
    return panel("# Evoke Servers", "\n".join(filter(None, (main, links))))


async def publish_servers_panel(message):
    async with publish_lock:
        async for existing in message.channel.history(limit=100):
            if existing.author.id == client.user.id and any(
                "# Evoke Servers" in component_text(component) for component in existing.components
            ):
                await existing.edit(view=servers_panel(), attachments=[upload()],
                                    allowed_mentions=discord.AllowedMentions.none())
                return
        await message.channel.send(view=servers_panel(), file=upload(), nonce=f"sv:{message.id}",
                                   allowed_mentions=discord.AllowedMentions.none())


async def servers_interaction(i, action):
    if i.guild_id not in EVOKE_GUILDS or not trusted_operator(i.guild, i.user.id):
        await i.response.send_message("Only the server owner or bot creator can edit this directory.", ephemeral=True)
        return
    if action == "add":
        await i.response.send_message("Use `.addserver` to add a server.", ephemeral=True)
        return
    if action == f"add:{i.user.id}":
        modal = ui.Modal(title="Add an Evoke server", custom_id=f"{SERVERS_PREFIX}save:{i.user.id}")
        modal.add_item(ui.Label(text="Server name", component=ui.TextInput(custom_id="name", max_length=75)))
        modal.add_item(ui.Label(text="Discord invite", component=ui.TextInput(custom_id="invite", max_length=130)))
        await i.response.send_modal(modal)
        return
    if action != f"save:{i.user.id}":
        await i.response.send_message("Use your own .addserver prompt to open the form.", ephemeral=True)
        return
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        fields = {row["component"]["custom_id"]: row["component"]["value"].strip()
                  for row in i.data["components"]}
        name = fields["name"]
        if not name or any(char in name for char in "[]\n\r"):
            raise ValueError("Enter a server name without brackets or line breaks.")
        invite = partners.parse_invite(fields["invite"])
        async with settings_lock:
            if name.casefold() not in evoke_servers and len(evoke_servers) >= 20:
                raise ValueError("The directory supports up to 20 servers.")
            await private_storage().send(SERVER_RECORD_PREFIX + json.dumps([name, invite]),
                                              nonce=f"es:{i.id}", silent=True)
            evoke_servers[name.casefold()] = (name, invite)
    except (ValueError, KeyError) as error:
        await i.edit_original_response(content=str(error))
        return
    await i.edit_original_response(content="Server saved. Use `.servers` to post or refresh the directory.")


SETUP_PREFIX = "evoke-setup:"
GLOBALBAN_PREFIX = "evoke-globalban:"


def guild_prefix():
    return f"evoke:{current_guild.get()}:"


def guild_setting(key):
    guild_id = current_guild.get()
    if key == "REQUIREMENTS_DESCRIPTION":
        return guild_overrides.get(guild_id, {}).get(key, "")
    fallback = globals()[key] if guild_id == GUILD_ID else (() if key == "ACCEPTANCE_ROLES" else 0)
    return guild_overrides.get(guild_id, {}).get(key, fallback)


def private_storage():
    if not activity_stats.ready.is_set() or activity_stats.storage is None:
        raise RuntimeError("Private storage unavailable")
    return activity_stats.storage


async def load_guild_settings():
    global settings_loaded
    if settings_loaded:
        return
    async with settings_lock:
        if settings_loaded:
            return
        home = client.get_guild(GUILD_ID)
        if home is None:
            log.warning("Main Evoke server unavailable; using local guild defaults.")
            settings_loaded = True
            return
        try:
            await activity_stats.initialize(home)
        except (discord.HTTPException, RuntimeError):
            log.exception("Private storage unavailable, using server defaults")
            settings_loaded = True
            return
        async for msg in activity_stats.storage.history(limit=None, oldest_first=True):
            if msg.author.id != client.user.id:
                continue
            if msg.content.startswith(SERVER_RECORD_PREFIX):
                name, invite = json.loads(msg.content[len(SERVER_RECORD_PREFIX):])
                evoke_servers[name.casefold()] = (name, invite)
                continue
            if not msg.content.startswith("EVOKE-SETUP "):
                continue
            _, guild_id, payload = msg.content.split(" ", 2)
            if guild_id.isdecimal() and int(guild_id) in EVOKE_GUILDS:
                guild_overrides[int(guild_id)] = {**guild_overrides.get(int(guild_id), {}), **json.loads(payload)}
        # Retire the previous saved category while preserving future .setup selections.
        config = guild_overrides.get(GUILD_ID, {})
        if config.get("TICKET_CATEGORY") in (1583982350226694334, 1577507649090748558):
            config["TICKET_CATEGORY"] = TICKET_CATEGORY
        settings_loaded = True


def guild_feature(module):
    guild_id = current_guild.get()
    if guild_id == GUILD_ID:
        return module
    key = (module.__name__, guild_id)
    if key not in guild_feature_instances:
        spec = importlib.util.spec_from_file_location(f"{module.__name__}_{guild_id}", module.__file__)
        feature = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(feature)
        guild_feature_instances[key] = feature
    return guild_feature_instances[key]


async def guild_feature_storage(guild):
    if guild.id == GUILD_ID:
        await activity_stats.initialize(guild)
        return activity_stats.storage
    storage = discord.utils.get(guild.text_channels, name="evoke-private-state")
    if storage is None:
        storage = await guild.create_text_channel("evoke-private-state", overwrites={
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True),
        }, reason="Evoke sponsor and voice state")
    if storage.permissions_for(guild.default_role).view_channel:
        raise ValueError("Evoke state storage must be private.")
    return storage


def setup_panel():
    items = ["# Evoke Server Setup", "Choose a section to set this server's channels and roles. "
             "After saving, use **Publish panels** to post or refresh its configured panels."]
    for fields in SETUP_SECTIONS.values():
        items.append("\n".join(f"**{label}** · "
                     + (("Custom" if guild_setting(key) else "Default") if key == "REQUIREMENTS_DESCRIPTION" else
                        ", ".join(f"<@&{role}>" for role in guild_setting(key)) or "Not set"
                        if key == "ACCEPTANCE_ROLES" else
                        (f"<@&{guild_setting(key)}>" if key in ROLE_FIELDS else f"<#{guild_setting(key)}>")
                        if guild_setting(key) else "Not set")
                     for key, label in fields))
    items.append(ui.ActionRow(*(ui.Button(label=label, custom_id=SETUP_PREFIX + key)
        for key, label in (("tickets", "Tickets"), ("panels", "Panels"), ("careers", "Careers"),
                           ("welcome", "Welcome & Logs"), ("requirements", "Requirements")))))
    items.append(ui.ActionRow(ui.Button(label="Publish panels", custom_id=SETUP_PREFIX + "publish")))
    return panel(*items)


def setup_value(guild, key, raw):
    if key == "REQUIREMENTS_DESCRIPTION":
        if len(raw) > 1200:
            raise ValueError("The Requirements description can contain up to 1,200 characters.")
        return raw
    values = [item.strip() for item in raw.split(",")] if raw else []
    if key != "ACCEPTANCE_ROLES" and len(values) > 1:
        raise ValueError("Enter one Discord ID for each setting.")
    if len(values) > 10 or any(not item.isdecimal() or not 16 <= len(item) <= 20 for item in values):
        raise ValueError("Enter numeric Discord IDs from this server.")
    ids = [int(item) for item in values]
    for identifier in ids:
        if key in ROLE_FIELDS:
            role = guild.get_role(identifier)
            if role is None or role.is_default() or role.managed:
                raise ValueError(f"Role {identifier} cannot be configured.")
            if key in ("JOIN_ROLE", "ACCEPTANCE_ROLES") and not role.is_assignable():
                raise ValueError(f"The bot cannot assign role {identifier}.")
            if key == "JOIN_ROLE" and privileged_role(role):
                raise ValueError("The join role cannot grant dangerous permissions.")
        else:
            channel = guild.get_channel(identifier)
            expected = discord.CategoryChannel if key == "TICKET_CATEGORY" else discord.TextChannel
            if not isinstance(channel, expected):
                raise ValueError(f"Channel or category {identifier} is unavailable in this server.")
            if key in PRIVATE_FIELDS and channel.permissions_for(guild.default_role).view_channel:
                raise ValueError(f"Channel {identifier} must be private.")
    return ids if key == "ACCEPTANCE_ROLES" else (ids[0] if ids else 0)


async def publish_configured_panels(guild):
    destinations = {GUIDELINES: "RULES_CHANNEL", SOCIALS: "SOCIALS_CHANNEL", SUPPORT: "SUPPORT_PANEL_CHANNEL",
                    CAREERS: "CAREERS_PANEL_CHANNEL", REQUIREMENTS: "REQUIREMENTS_PANEL_CHANNEL",
                    "partners": "PARTNER_CHANNEL", "voice": "VOICE_PANEL_CHANNEL"}
    published, failed = [], []
    async with publish_lock:
        for kind, setting in destinations.items():
            channel = guild.get_channel(guild_setting(setting))
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                if kind in ("partners", "voice"):
                    await setup_directory_panel(kind, channel)
                else:
                    await publish_public_panel(channel, kind, nonce=f"ep:{channel.id}")
            except (discord.HTTPException, RuntimeError, ValueError):
                log.exception("Could not publish %s in guild %s", kind, guild.id)
                failed.append(kind)
            else:
                published.append(kind)
    return published, failed


async def refresh_setup_panel(message):
    await message.edit(view=setup_panel(), attachments=[upload()],
                       allowed_mentions=discord.AllowedMentions.none())


async def publish_setup_panel(command):
    async with publish_lock:
        async for existing in command.channel.history(limit=100):
            if existing.author.id == client.user.id and SETUP_PREFIX + "publish" in dm_buttons(existing):
                await refresh_setup_panel(existing)
                return
        await command.channel.send(view=setup_panel(), file=upload(), nonce=f"sp:{command.id}",
                                   allowed_mentions=discord.AllowedMentions.none())


async def setup_interaction(i, action):
    if i.guild is None or i.guild_id not in EVOKE_GUILDS or not trusted_operator(i.guild, i.user.id):
        await i.response.send_message("Only the server owner or bot creator can configure this server.", ephemeral=True)
        return
    if (i.message and i.message.author.id == client.user.id
            and SETUP_PREFIX + "requirements" not in dm_buttons(i.message)):
        await i.response.defer(ephemeral=True, thinking=True)
        await refresh_setup_panel(i.message)
        await i.edit_original_response(content="Setup panel updated. Select **Requirements** to edit the description.")
        return
    section = action.removeprefix("save:")
    if action == "publish":
        await i.response.defer(ephemeral=True, thinking=True)
        published, failed = await publish_configured_panels(i.guild)
        await i.edit_original_response(content="Published: " + (", ".join(published) or "none")
                                       + (f"\nFailed: {', '.join(failed)}" if failed else ""))
    elif section in SETUP_SECTIONS and action == section:
        modal = ui.Modal(title="Evoke " + section.title(), custom_id=SETUP_PREFIX + "save:" + section)
        for key, label in SETUP_SECTIONS[section]:
            value = guild_setting(key)
            default = ", ".join(map(str, value)) if isinstance(value, (list, tuple)) else str(value or "")
            description = key == "REQUIREMENTS_DESCRIPTION"
            modal.add_item(ui.Label(text=label, component=ui.TextInput(
                custom_id=key, default=default or None, required=False,
                style=discord.TextStyle.paragraph if description else discord.TextStyle.short,
                max_length=1200 if description else 230)))
        await i.response.send_modal(modal)
    elif section in SETUP_SECTIONS:
        try:
            inputs = {row["component"]["custom_id"]: row["component"]["value"].strip()
                      for row in i.data["components"]}
            updated = {key: setup_value(i.guild, key, inputs[key]) for key, _ in SETUP_SECTIONS[section]}
        except (KeyError, ValueError) as error:
            await i.response.send_message(str(error), ephemeral=True)
            return
        await i.response.defer(ephemeral=True, thinking=True)
        async with settings_lock:
            config = {**guild_overrides.get(i.guild_id, {}), **updated}
            record = f"EVOKE-SETUP {i.guild_id} {json.dumps(config, ensure_ascii=False)}"
            if len(record.encode("utf-16-le")) // 2 > 2000:
                await i.edit_original_response(content="The setup is too long to save. Shorten the Requirements description and retry.")
                return
            await private_storage().send(record, nonce=f"cfg:{i.id}", silent=True)
            guild_overrides[i.guild_id] = config
        if i.message:
            try:
                await i.message.edit(view=setup_panel(), attachments=[upload()])
            except discord.HTTPException:
                log.exception("Could not refresh Evoke setup panel")
        await i.edit_original_response(content="Saved. Use **Publish panels** to apply channel changes to panels.")


async def globalban_command(message, parts, *, unban=False):
    command = '.unglobalban' if unban else '.globalban'
    if message.author.id not in RAID_BYPASS_USERS:
        await message.reply(f"Only the two designated Evoke operators can use {command}.", mention_author=False)
        return
    target = re.fullmatch(r"(?:<@!?(\d{16,20})>|(\d{16,20}))", parts[1]) if len(parts) == 2 else None
    if not target:
        await message.reply(f"Usage: `{command} <user ID or mention>`", mention_author=False)
        return
    user_id = int(target.group(1) or target.group(2))
    if not unban and user_id in RAID_BYPASS_USERS | {client.user.id, client.creator_id, *(guild.owner_id for guild in client.guilds if guild.id in EVOKE_GUILDS)}:
        await message.reply("That account is protected from global bans.", mention_author=False)
        return
    cutoff = int(discord.utils.utcnow().timestamp()) + 300
    label = "global unban" if unban else "global ban"
    verb = "Unban" if unban else "Ban"
    mode = "unban:" if unban else ""
    view = panel(f"# Confirm {label}",
                 f"{verb} user `{user_id}` in this server? "
                 "This confirmation expires after five minutes.",
                 ui.ActionRow(ui.Button(label=f"Confirm {label}", style=discord.ButtonStyle.danger,
                     custom_id=f"{GLOBALBAN_PREFIX}{mode}{message.author.id}:{user_id}:{cutoff}")))
    await message.channel.send(view=view, file=upload(), nonce=f"gb:{message.id}",
                               allowed_mentions=discord.AllowedMentions.none())


async def confirm_globalban(i, action):
    unban = action.startswith("unban:")
    fields = action.removeprefix("unban:").split(":")
    label = "Global unban" if unban else "Global ban"
    if (i.guild_id not in EVOKE_GUILDS or i.user.id not in RAID_BYPASS_USERS
            or len(fields) != 3 or not all(field.isdecimal() for field in fields)
            or int(fields[0]) != i.user.id or int(fields[2]) < discord.utils.utcnow().timestamp()):
        await i.response.send_message("This confirmation is unavailable or expired.", ephemeral=True)
        return
    target_id = int(fields[1])
    if not unban and target_id in RAID_BYPASS_USERS | {client.user.id, client.creator_id, *(guild.owner_id for guild in client.guilds if guild.id in EVOKE_GUILDS)}:
        await i.response.send_message("That account is protected from global bans.", ephemeral=True)
        return
    await i.response.defer(ephemeral=True, thinking=True)
    claim = uuid4().hex
    receipt = await private_storage().send(claim, nonce=f"gban:{i.message.id}", silent=True)
    if receipt.content != claim:
        await i.edit_original_response(content=f"This {label.lower()} was already submitted.")
        return
    await receipt.delete(delay=300)
    results = []
    for guild in tuple(g for g in client.guilds if g.id in EVOKE_GUILDS):
        try:
            target = discord.Object(id=target_id)
            reason = f"Evoke {label.lower()} confirmed by {i.user.id}"
            if unban:
                await guild.unban(target, reason=reason)
            else:
                await guild.ban(target, delete_message_seconds=0, reason=reason)
        except discord.NotFound as error:
            result = "No active ban" if unban and error.code == 10026 else f"Failed (Discord code {error.code})"
        except discord.Forbidden:
            result = "Denied by Discord permissions or role hierarchy"
        except discord.HTTPException as error:
            result = f"Failed (HTTP {error.status}, code {error.code})"
        else:
            result = "Ban removed" if unban else "Ban applied"
        results.append(f"`{guild.id}` · {discord.utils.escape_markdown(guild.name)} · {result}")
    report = f"{label} for `{target_id}`\n" + "\n".join(results)
    if len(report) <= 2000:
        await i.edit_original_response(content=report, allowed_mentions=discord.AllowedMentions.none())
    else:
        await i.edit_original_response(content=f"{label} results for `{target_id}`.",
            attachments=[discord.File(io.BytesIO(report.encode()), filename="global-moderation-results.txt")])
    await audit_event(i.guild_id, label, f"<@{i.user.id}>\n{report}")


def scoped_event(event):
    @wraps(event)
    async def wrapped(*args):
        first = args[0] if args else None
        guild = getattr(first, "guild", None)
        if isinstance(first, discord.Guild):
            guild = first
        guild_id = getattr(first, "guild_id", None) or getattr(guild, "id", None)
        if guild_id is None and isinstance(first, discord.Interaction):
            cid = (first.data or {}).get("custom_id", "")
            prefix = re.match(r"evoke:(\d+):", cid)
            if prefix:
                guild_id = int(prefix[1])
        if guild_id is not None and guild_id not in EVOKE_GUILDS:
            return
        token = current_guild.set(guild_id or GUILD_ID)
        try:
            if guild_id is not None and not settings_loaded:
                await load_guild_settings()
            return await event(*args)
        finally:
            current_guild.reset(token)
    return wrapped


async def main():
    global client
    token = os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_TOKEN in the Render service environment.")
    async with discord.Client(intents=discord.Intents.none()) as probe:
        await probe.login(token)
        flags = probe.application_flags
        member_events = flags.gateway_guild_members or flags.gateway_guild_members_limited
        content_access = flags.gateway_message_content or flags.gateway_message_content_limited
    log.info("Discord message content access: %s", content_access)
    intents = discord.Intents(guilds=True, members=member_events, guild_messages=True, voice_states=True,
                             message_content=content_access, moderation=True)
    client = EvokeClient(intents=intents, allowed_mentions=discord.AllowedMentions.none(),
                            chunk_guilds_at_startup=False)
    for event in (on_interaction, on_ready, on_member_join, on_message, on_voice_state_update, on_disconnect,
                  on_raw_message_edit, on_raw_message_delete, on_raw_bulk_message_delete,
                  on_member_remove, on_member_update, on_member_ban, on_member_unban,
                  on_guild_role_create, on_guild_role_delete, on_guild_role_update,
                  on_guild_channel_create, on_guild_channel_delete, on_guild_channel_update,
                  on_audit_log_entry_create):
        client.event(scoped_event(event))
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    try:
        async with client:
            await client.start(token)
    finally:
        collect_activity.cancel()
        rotate_presence.cancel()
        rotate_banners.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
