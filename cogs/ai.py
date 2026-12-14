# Python standard libraries
import asyncio
import re
from datetime import datetime

# Third-party libraries
import discord
from aiohttp import ClientSession
from discord.ext import commands
from discord.ext.commands import has_permissions
from pymongo import MongoClient

# Local modules
from config import config

TWITTER_RESERVED = {
    'home', 'explore', 'i', 'search', 'settings', 'notifications', 'messages',
    'intent', 'share', 'hashtag', 'compose', 'login', 'signup', 'tos', 'privacy',
}
SOURCEY_EMOTE = "<:sourcebot:1443368717588103291>"

class Ai(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.ai_col = MongoClient(config['mongo']['uri'])['sourcebot']['ai_profiles']

        tw = r"(?<![\w-])(?:(?:www|mobile)\.)?(?:twitter|x)\.com"
        end = r"/?(?=[\s?#>)]|$)"  # profile link must end here (no further path)

        # Posts
        self.twitter_post_pattern = re.compile(tw + r"/\w+/status/(\w+)")
        self.bsky_post_pattern = re.compile(r"https?://bsky\.app/profile/([\w.:-]+)/post/\w+")

        # Profiles
        self.twitter_profile_pattern = re.compile(tw + r"/(\w+)" + end)
        self.bsky_profile_pattern = re.compile(r"https?://bsky\.app/profile/([\w.:-]+)" + end)

    async def _fetch_json(self, url: str):
        async with ClientSession() as session:
            async with session.get(url) as response:
                return await response.json()

    async def _fetch_fxtwitter(self, url: str, retries: int = 5):
        """Fetch from fxtwitter, retrying with backoff on transient failures.
        Returns the JSON on success (code 200), otherwise None."""
        async with ClientSession() as session:
            for i in range(1, retries + 1):
                try:
                    async with session.get(url) as response:
                        data = await response.json()
                except Exception as e:  # network error, bad JSON, etc.
                    data = {'code': None}
                    print(f"fxtwitter error on {url}: {e!r} ({i}/{retries})")

                code = data.get('code')
                if code == 200:
                    return data

                print(f"retrying {url}, code={code}, {i}/{retries}")
                if i < retries:
                    await asyncio.sleep(i * 2)
        return None

    async def _add_twitter(self, ctx, kind: str, value: str):
        """kind is 'post' (value = tweet id) or 'profile' (value = screen name)."""
        if kind == 'post':
            data = await self._fetch_fxtwitter(f"https://api.fxtwitter.com/2/status/{value}")
            # v2 nests under 'status'; fall back to the flat shape just in case
            author = (data.get('status') or data).get('author') if data else None
        else:
            data = await self._fetch_fxtwitter(f"https://api.fxtwitter.com/2/profile/{value}")
            author = data.get('user') if data else None

        if not author:
            print(data)
            await ctx.respond(f"{SOURCEY_EMOTE} Couldn't fetch that Twitter/X account.")
            return

        if self.ai_col.find_one({'twitter_id': author['id']}):
            await ctx.respond(f"{SOURCEY_EMOTE} This user is already in the confirmed AI list.")
            return

        self.ai_col.insert_one({
            'twitter_screen_name': author['screen_name'],
            'twitter_id': author['id'],
            'discord_name': ctx.author.name,
            'discord_id': ctx.author.id,
            'ban_time': datetime.now()
        })

        await ctx.respond(
            f"{SOURCEY_EMOTE} Added <https://x.com/{author['screen_name']}> (ID: {author['id']}) to confirmed AI list."
        )

    async def _add_bsky(self, ctx, actor: str):
        profile = await self._fetch_json(
            f"https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor={actor}"
        )

        if 'did' not in profile:
            await ctx.respond(f"{SOURCEY_EMOTE} Couldn't fetch that Bluesky account.")
            return

        if self.ai_col.find_one({'bsky_did': profile['did']}):
            await ctx.respond(f"{SOURCEY_EMOTE} This user is already in the confirmed AI list.")
            return

        self.ai_col.insert_one({
            'bsky_handle': profile['handle'],
            'bsky_did': profile['did'],
            'discord_name': ctx.author.name,
            'discord_id': ctx.author.id,
            'ban_time': datetime.now()
        })

        await ctx.respond(
            f"{SOURCEY_EMOTE} Added <https://bsky.app/profile/{profile['handle']}> (DID: {profile['did']}) to confirmed AI list."
        )

    @commands.message_command(name="Confirmed AI?")
    @has_permissions(manage_messages=True)
    async def _save_ai_profile(self, ctx: discord.ApplicationContext, message: discord.Message):
        text = message.content

        # Collect unique targets as (platform, kind, value)
        targets = set()

        for tweet_id in self.twitter_post_pattern.findall(text):
            targets.add(('twitter', 'post', tweet_id))

        for name in self.twitter_profile_pattern.findall(text):
            if name.lower() not in TWITTER_RESERVED:
                targets.add(('twitter', 'profile', name))

        for actor in self.bsky_post_pattern.findall(text):
            targets.add(('bsky', 'post', actor))

        for actor in self.bsky_profile_pattern.findall(text):
            targets.add(('bsky', 'profile', actor))

        if not targets:
            await ctx.respond(f"{SOURCEY_EMOTE} Found 0 twitter/bsky links.")
            return

        if len(targets) > 1:
            await ctx.respond(f"{SOURCEY_EMOTE} Found more than 1 twitter/bsky link.")
            return

        await ctx.defer()

        platform, kind, value = next(iter(targets))
        if platform == 'twitter':
            await self._add_twitter(ctx, kind, value)
        else:
            await self._add_bsky(ctx, value)

def setup(bot):
    bot.add_cog(Ai(bot))