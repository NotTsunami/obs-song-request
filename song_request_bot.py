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
    SongBot,
    SongBotConfig,
    create_reward,
    forget_spotify_tokens,
    forget_twitch_tokens,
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
        twitch_reward_id=env("TWITCH_REWARD_ID", required=require_reward),
        spotify_client_id=env("SPOTIFY_CLIENT_ID"),
        spotify_client_secret=env("SPOTIFY_CLIENT_SECRET"),
        spotify_playlist_id=env("SPOTIFY_PLAYLIST_ID"),
        spotify_redirect_uri=os.environ.get(
            "SPOTIFY_REDIRECT_URI",
            "http://127.0.0.1:8888/callback",
        ).strip(),
        legacy_twitch_token_cache=Path(".cache-twitch.json"),
        legacy_spotify_token_cache=Path(".cache-spotify.json"),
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


async def create_and_print_reward(title: str, cost: int) -> None:
    try:
        reward = await create_reward(config_from_env(require_reward=False), title, cost)
    except Exception as exc:
        sys.exit(
            "Could not create reward: %s\n"
            "If the title is already taken, delete/rename the old reward or pass "
            "a different --title." % exc
        )

    print("\nCreated reward %r (cost %s)." % (reward.title, reward.cost))
    print("Set this TWITCH_REWARD_ID in OBS or .env:\n")
    print("  TWITCH_REWARD_ID=%s\n" % reward.id)


def main() -> None:
    parser = argparse.ArgumentParser(description="Twitch song request bot for Spotify")
    parser.add_argument("--list-rewards", action="store_true")
    parser.add_argument("--create-reward", action="store_true")
    parser.add_argument("--title", default="Song Request")
    parser.add_argument("--cost", type=int, default=500)
    parser.add_argument(
        "--forget",
        choices=("twitch", "spotify"),
        help="delete the saved Twitch or Spotify sign-in from the OS credential store",
    )
    args = parser.parse_args()

    try:
        if args.forget:
            forget = forget_twitch_tokens if args.forget == "twitch" else forget_spotify_tokens
            name = args.forget.capitalize()
            removed = forget(config_from_env(require_reward=False))
            print("Saved %s sign-in removed." % name if removed else "No saved %s sign-in found." % name)
        elif args.list_rewards:
            asyncio.run(print_rewards())
        elif args.create_reward:
            asyncio.run(create_and_print_reward(args.title, args.cost))
        else:
            asyncio.run(run_cli_bot())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
