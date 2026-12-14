# Python standard libraries
import asyncio
import os
import shlex
import shutil
from tempfile import TemporaryDirectory

# Third-party libraries
import aiofiles
import discord
from aiohttp import ClientSession
from pymongo import MongoClient

# Local modules
from config import config

FETCH_ATTEMPTS = 3
FETCH_DELAY = 2  # seconds between attempts

async def _get_json(session, url, **kwargs):
    '''GET url and decode JSON; returns None on any network/decode error.'''
    try:
        async with session.get(url, **kwargs) as response:
            return await response.json(content_type=None)
    except Exception as e:
        print(f"request failed: {url=} {e!r}")
        return None

async def _fetch_tweet(session, tweet_id):
    '''
    FxTwitter (3x) -> VxTwitter (3x) -> twitterapi.io (1x)
    Always returns FxTwitter-shaped data, or None if every source failed.
    '''

    # 1. FxTwitter (native shape)
    print(f"Trying FxTwitter: {tweet_id=}")
    for i in range(1, FETCH_ATTEMPTS + 1):
        data = await _get_json(session, f"https://api.fxtwitter.com/2/status/{tweet_id}")

        if data and data.get('code') == 200 and 'status' in data:
            return data

        print(f"FxTwitter retry {tweet_id=}, code={data and data.get('code')}, {i}/{FETCH_ATTEMPTS}")
        if i < FETCH_ATTEMPTS:
            await asyncio.sleep(FETCH_DELAY)

    # 2. VxTwitter
    print(f"FxTwitter failed, falling back to VxTwitter: {tweet_id=}")
    for i in range(1, FETCH_ATTEMPTS + 1):
        data = await _get_json(session, f"https://api.vxtwitter.com/2/status/{tweet_id}")

        if data and data.get('tweetID'):
            media = data.get('media_extended') or []
            return {
                'code': 200,
                'author': {
                    'id': data.get('user_id'),  # usually missing
                    'name': data['user_name'],
                    'screen_name': data['user_screen_name'],
                    'avatar_url': data['user_profile_image_url']
                },
                'status': {
                    'text': data['text'],
                    'media': {
                        'videos': [
                            {'type': m['type'], 'url': m['url']}  # 'video' | 'gif'
                            for m in media if m['type'] in ('video', 'gif')
                        ],
                        'photos': [
                            {'url': m['url']}
                            for m in media if m['type'] == 'image'
                        ]
                    }
                }
            }

        print(f"VxTwitter retry {tweet_id=}, {i}/{FETCH_ATTEMPTS}")
        if i < FETCH_ATTEMPTS:
            await asyncio.sleep(FETCH_DELAY)

    # 3. twitterapi.io (single attempt)
    print(f"VxTwitter failed, falling back to twitterapi.io: {tweet_id=}")
    data = await _get_json(
        session,
        f"https://api.twitterapi.io/twitter/tweets?tweet_ids={tweet_id}",
        headers={'X-API-Key': config['twitterapi']['key']}
    )

    if data and data.get('status') == 'success' and data.get('tweets'):
        tweet = data['tweets'][0]
        author = tweet['author']
        media = (tweet.get('extendedEntities') or {}).get('media', [])

        videos = []
        for m in media:
            if m['type'] not in ('video', 'animated_gif'):
                continue
            mp4s = [
                v for v in m.get('video_info', {}).get('variants', [])
                if v.get('content_type') == 'video/mp4'
            ]
            if mp4s:
                best = max(mp4s, key=lambda v: v.get('bitrate') or 0)
                videos.append({
                    'type': 'gif' if m['type'] == 'animated_gif' else 'video',
                    'url': best['url']
                })

        return {
            'code': 200,
            'author': {
                'id': author.get('id'),
                'name': author['name'],
                'screen_name': author['userName'],
                'avatar_url': author['profilePicture']
            },
            'status': {
                'text': tweet['text'],
                'media': {
                    'videos': videos,
                    'photos': [
                        {'url': m['media_url_https']}
                        for m in media if m['type'] == 'photo'
                    ]
                }
            }
        }

    print(f"twitterapi.io failed: {tweet_id=}, {data=}")
    return None

async def twitter(**kwargs):
    '''
    Handler for twitter.com
    '''

    # Tweet ID from URL
    is_vx = bool(kwargs['match'].group(1))
    tweet_path = kwargs['match'].group(2)
    tweet_id = tweet_path.split('/')[-1]

    async with ClientSession() as session:
        tweet_data = await _fetch_tweet(session, tweet_id)

        if not tweet_data:
            print(f"all APIs failed: {tweet_id=}")
            return None, None

        author = tweet_data['author']
        conditions = [{'twitter_screen_name': author['screen_name']}]
        if author.get('id'):
            conditions.append({'twitter_id': author['id']})

        if MongoClient(config['mongo']['uri'])['sourcebot']['ai_profiles'].find_one({'$or': conditions}):
            print(f"found: {author.get('id')=} {author['screen_name']=}")
            messgage: discord.Message = kwargs['message']
            await asyncio.sleep(2)
            await messgage.edit(suppress=True)
            await messgage.add_reaction('<:ai:1486104620471160964>')
            return None, None

        if 'status' not in tweet_data or 'media' not in tweet_data['status']:
            print(f"skipping {tweet_id=}, {tweet_data=}")
            return None, None

        media = tweet_data['status']['media']
        files = []

        if 'videos' in media:
            for index, video in enumerate(media['videos']):
                if video['type'] == 'gif':
                    with TemporaryDirectory() as tmpdir:
                        async with aiofiles.open(f"{tmpdir}/{tweet_id}-{index}.mp4", "wb") as file, session.get(video['url']) as response:
                            await file.write(await response.read())

                        args = shlex.split(
                            f"ffmpeg -loglevel fatal -hide_banner -y -i {tweet_id}-{index}.mp4 "
                            "-vf 'scale=480:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse' -loop 0 "
                            f"{tweet_id}-{index}.gif"
                        )

                        ffmpeg = await asyncio.create_subprocess_exec(*args, cwd=os.path.abspath(tmpdir))
                        await ffmpeg.wait()

                        shutil.move(f"{tmpdir}/{tweet_id}-{index}.gif", f"{config['media']['path']}/tweet-{tweet_id}-{index}.gif")
                        files.append(f"{config['media']['path']}/tweet-{tweet_id}-{index}.gif")

                else:
                    path = f"{config['media']['path']}/tweet-{tweet_id}-{index}.mp4"
                    if not os.path.exists(path):
                        async with session.get(video['url']) as response, aiofiles.open(path, "wb") as file:
                            await file.write(await response.read())
                    files.append(path)

        if 'photos' in media:
            for index, photo in enumerate(media['photos']):
                path = f"{config['media']['path']}/tweet-{tweet_id}-{index}.png"
                if not os.path.exists(path):
                    async with session.get(photo['url']) as response, aiofiles.open(path, "wb") as file:
                        await file.write(await response.read())
                files.append(path)

        if files:
            embed = None
            if tweet_data['status']['text']:
                embed = discord.Embed(
                    description=tweet_data['status']['text'],
                    color=discord.Color(0x1DA0F2)
                )
                embed.set_author(
                    name=f"{tweet_data['author']['name']} (@{tweet_data['author']['screen_name']})",
                    icon_url=tweet_data['author']['avatar_url'],
                    url=f"https://x.com/{tweet_data['author']['screen_name']}"
                )
                messgage: discord.Message = kwargs['message']
                if not isinstance(messgage.channel, discord.DMChannel):
                    await messgage.edit(suppress=True)
            return files, embed

        return None, None