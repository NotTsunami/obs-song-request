"""
Command-line entry point for the Twitch Channel Points -> Spotify song request bot.

OBS users should load obs_song_request.py in Tools -> Scripts. This CLI is kept for
creating/listing Twitch rewards and for running the bot outside OBS when needed.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from dotenv import load_dotenv

from song_request_core import (
    SHOWER_REWARD_COST,
    SHOWER_REWARD_TITLE,
    SongBot,
    SongBotConfig,
    create_reward,
    create_shower_reward,
    list_rewards,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("twitchAPI").setLevel(logging.WARNING)


def env(name: str, required: bool = True) -> str:
    value = os.environ.get(name, "").strip()
    if required and not value:
        sys.exit("Missing required environment variable: %s" % name)
    return value


def config_from_env(require_reward: bool = True) -> SongBotConfig:
    load_dotenv()
    config = SongBotConfig(
        twitch_client_id=env("TWITCH_CLIENT_ID"),
        twitch_client_secret=env("TWITCH_CLIENT_SECRET"),
        twitch_broadcaster_login=env("TWITCH_BROADCASTER_LOGIN"),
        twitch_reward_id=env("TWITCH_REWARD_ID", required=False),
        twitch_shower_reward_id=env("TWITCH_SHOWER_REWARD_ID", required=False),
        spotify_client_id=env("SPOTIFY_CLIENT_ID"),
        spotify_client_secret=env("SPOTIFY_CLIENT_SECRET"),
        spotify_playlist_id=env("SPOTIFY_PLAYLIST_ID"),
        spotify_redirect_uri=os.environ.get(
            "SPOTIFY_REDIRECT_URI",
            "http://127.0.0.1:8888/callback",
        ).strip(),
        twitch_token_cache=Path(".cache-twitch.json"),
        spotify_token_cache=Path(".cache-spotify.json"),
    )
    config.validate(require_reward=require_reward)
    return config


async def run_cli_bot() -> None:
    bot = SongBot(config_from_env(require_reward=True))
    stop_event = threading.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await bot.run_until_stopped(stop_event)


async def print_rewards() -> None:
    rewards = await list_rewards(config_from_env(require_reward=False))
    if not rewards:
        print("\n(no custom rewards found)")
        return

    print("\nCustom rewards:\n")
    for reward in rewards:
        print("  %r" % reward.title)
        print("    id:                    %s" % reward.id)
        print("    cost:                  %s" % reward.cost)
        print("    requires viewer input: %s" % reward.is_user_input_required)
        print()


async def create_and_print_reward(title: str, cost: int, shower: bool = False) -> None:
    config = config_from_env(require_reward=False)
    factory = create_shower_reward if shower else create_reward
    env_name = "TWITCH_SHOWER_REWARD_ID" if shower else "TWITCH_REWARD_ID"

    try:
        reward = await factory(config, title, cost)
    except Exception as exc:
        sys.exit(
            "Could not create reward: %s\n"
            "If the title is already taken, delete/rename the old reward or pass "
            "a different --title." % exc
        )

    print("\nCreated reward %r (cost %s)." % (reward.title, reward.cost))
    print("Set this %s in OBS or .env:\n" % env_name)
    print("  %s=%s\n" % (env_name, reward.id))


def main() -> None:
    parser = argparse.ArgumentParser(description="Twitch song request bot for Spotify")
    parser.add_argument("--list-rewards", action="store_true")
    parser.add_argument("--create-reward", action="store_true")
    parser.add_argument(
        "--create-shower-reward",
        action="store_true",
        help="Create the fixed-track %r reward (no viewer input)." % SHOWER_REWARD_TITLE,
    )
    parser.add_argument("--title", default=None)
    parser.add_argument("--cost", type=int, default=None)
    args = parser.parse_args()

    try:
        if args.list_rewards:
            asyncio.run(print_rewards())
        elif args.create_reward:
            asyncio.run(
                create_and_print_reward(
                    args.title or "Song Request",
                    args.cost if args.cost is not None else 500,
                )
            )
        elif args.create_shower_reward:
            asyncio.run(
                create_and_print_reward(
                    args.title or SHOWER_REWARD_TITLE,
                    args.cost if args.cost is not None else SHOWER_REWARD_COST,
                    shower=True,
                )
            )
        else:
            asyncio.run(run_cli_bot())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
