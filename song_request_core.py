from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple

from spotipy import Spotify
from spotipy.oauth2 import SpotifyOAuth
from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionAddEvent
from twitchAPI.oauth import UserAuthenticator
from twitchAPI.twitch import Twitch
from twitchAPI.type import (
    AuthScope,
    CustomRewardRedemptionStatus,
    InvalidRefreshTokenException,
    UnauthorizedException,
)


TWITCH_SCOPES = [
    AuthScope.CHANNEL_READ_REDEMPTIONS,
    AuthScope.CHANNEL_MANAGE_REDEMPTIONS,
]
SPOTIFY_SCOPES = (
    "user-modify-playback-state "
    "playlist-modify-public "
    "playlist-modify-private "
    "user-read-playback-state"
)

# Matches an open.spotify.com track link or a spotify:track: URI anywhere in the
# viewer's text, so "play this https://open.spotify.com/track/<id>?si=..." works.
TRACK_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?track/|spotify:track:)([A-Za-z0-9]{22})(?![A-Za-z0-9])"
)

# Twitch requires apps holding an OAuth session to call /validate on startup and
# hourly: https://dev.twitch.tv/docs/authentication/validate-tokens/
# twitchAPI validates in set_user_authentication (startup) but never again.
TWITCH_VALIDATE_INTERVAL_SECONDS = 3600
TWITCH_VALIDATE_RETRY_SECONDS = 60

LogCallback = Callable[[str, str], None]


@dataclass
class SongBotConfig:
    twitch_client_id: str
    twitch_client_secret: str
    twitch_broadcaster_login: str
    twitch_reward_id: str
    spotify_client_id: str
    spotify_client_secret: str
    spotify_playlist_id: str
    spotify_redirect_uri: str = "http://127.0.0.1:8888/callback"
    twitch_token_cache: Path = Path(".cache-twitch.json")
    spotify_token_cache: Path = Path(".cache-spotify.json")

    def validate(self, require_reward: bool = True) -> None:
        required = {
            "TWITCH_CLIENT_ID": self.twitch_client_id,
            "TWITCH_CLIENT_SECRET": self.twitch_client_secret,
            "TWITCH_BROADCASTER_LOGIN": self.twitch_broadcaster_login,
            "SPOTIFY_CLIENT_ID": self.spotify_client_id,
            "SPOTIFY_CLIENT_SECRET": self.spotify_client_secret,
            "SPOTIFY_PLAYLIST_ID": self.spotify_playlist_id,
        }
        if require_reward:
            required["TWITCH_REWARD_ID"] = self.twitch_reward_id

        missing = [name for name, value in required.items() if not value.strip()]
        if missing:
            raise RuntimeError("Missing required setting(s): " + ", ".join(missing))


def extract_track_id(text: str) -> Optional[str]:
    match = TRACK_RE.search(text)
    return match.group(1) if match else None


async def first(async_gen):
    async for item in async_gen:
        return item
    return None


class SongBot:
    def __init__(
        self,
        config: SongBotConfig,
        logger: Optional[logging.Logger] = None,
        log_callback: Optional[LogCallback] = None,
    ) -> None:
        self.config = config
        self.log = logger or logging.getLogger("songbot")
        self.log_callback = log_callback
        self.twitch: Optional[Twitch] = None
        self.eventsub: Optional[EventSubWebsocket] = None
        self.spotify: Optional[Spotify] = None
        self.broadcaster_id: Optional[str] = None

    def _log(self, level: str, message: str, *args) -> None:
        text = message % args if args else message
        getattr(self.log, level)(text)
        if self.log_callback:
            self.log_callback(level, text)

    def load_twitch_tokens(self) -> Optional[Tuple[str, str]]:
        cache = self.config.twitch_token_cache
        if not cache.exists():
            return None
        try:
            data = json.loads(cache.read_text())
            return data["token"], data["refresh_token"]
        except (json.JSONDecodeError, KeyError, OSError):
            return None

    def save_twitch_tokens(self, token: str, refresh_token: str) -> None:
        cache = self.config.twitch_token_cache
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"token": token, "refresh_token": refresh_token}))

    async def authenticate_twitch(self) -> Twitch:
        twitch = await Twitch(
            self.config.twitch_client_id,
            self.config.twitch_client_secret,
        )

        async def on_refresh(token: str, refresh: str):
            self.save_twitch_tokens(token, refresh)

        # Must be set before set_user_authentication: it refreshes an expired
        # cached token itself, and that refresh would otherwise not be saved.
        twitch.user_auth_refresh_callback = on_refresh

        cached = self.load_twitch_tokens()
        if cached is not None:
            try:
                await twitch.set_user_authentication(cached[0], TWITCH_SCOPES, cached[1])
                self._log("info", "Reusing cached Twitch token")
            except Exception as exc:
                self._log("info", "Cached Twitch token invalid (%s); re-authenticating", exc)
                cached = None

        if cached is None:
            self._log("info", "Opening browser for Twitch authentication...")
            auth = UserAuthenticator(twitch, TWITCH_SCOPES, force_verify=False)
            token, refresh = await auth.authenticate()
            await twitch.set_user_authentication(token, TWITCH_SCOPES, refresh)
            self.save_twitch_tokens(token, refresh)

        return twitch

    async def setup_spotify(self) -> None:
        self._log("info", "Authenticating with Spotify...")
        self.config.spotify_token_cache.parent.mkdir(parents=True, exist_ok=True)
        auth = SpotifyOAuth(

            client_id=self.config.spotify_client_id,
            client_secret=self.config.spotify_client_secret,
            redirect_uri=self.config.spotify_redirect_uri,
            scope=SPOTIFY_SCOPES,
            cache_path=str(self.config.spotify_token_cache),
            open_browser=True,
        )
        self.spotify = Spotify(auth_manager=auth)
        # spotipy is blocking (requests); keep it off the event loop.
        me = await asyncio.to_thread(self.spotify.current_user)
        self._log("info", "Spotify connected as %s", me.get("display_name") or me["id"])

    async def setup_twitch(self) -> None:
        self.twitch = await self.authenticate_twitch()
        user = await first(
            self.twitch.get_users(logins=[self.config.twitch_broadcaster_login])
        )
        if user is None:
            raise RuntimeError(
                "Twitch user '%s' not found" % self.config.twitch_broadcaster_login
            )

        self.broadcaster_id = user.id
        self._log("info", "Twitch connected as %s (id %s)", user.display_name, user.id)
        await self.verify_reward_manageable()

        self.eventsub = EventSubWebsocket(self.twitch)
        self.eventsub.start()
        await self.eventsub.listen_channel_points_custom_reward_redemption_add(
            broadcaster_user_id=self.broadcaster_id,
            callback=self.on_redemption,
            reward_id=self.config.twitch_reward_id,
        )
        self._log("info", "Listening for redemptions on reward %s", self.config.twitch_reward_id)

    async def verify_reward_manageable(self) -> None:
        try:
            rewards = await self.twitch.get_custom_reward(
                broadcaster_id=self.broadcaster_id,
                only_manageable_rewards=True,
            )
        except Exception as exc:
            self._log("warning", "Could not verify reward ownership (%s); continuing", exc)
            return

        items = getattr(rewards, "data", rewards)
        if self.config.twitch_reward_id in {reward.id for reward in items}:
            self._log(
                "info",
                "Reward %s is app-manageable; status updates will work.",
                self.config.twitch_reward_id,
            )
            return

        self._log("warning", "Reward %s is NOT manageable by this app's Client ID.", self.config.twitch_reward_id)
        self._log("warning", "Songs may queue, but redemptions cannot be marked fulfilled/canceled.")
        self._log("warning", "Fix: run python song_request_bot.py --create-reward and update TWITCH_REWARD_ID.")

    async def on_redemption(
        self,
        event: ChannelPointsCustomRewardRedemptionAddEvent,
    ) -> None:
        data = event.event
        viewer = data.user_name
        user_input = (data.user_input or "").strip()
        self._log("info", "Redemption from %s: %r", viewer, user_input)

        track_id = extract_track_id(user_input)
        if track_id is None:
            self._log("warning", "Not a valid Spotify track URL; refunding")
            await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
            return

        # spotipy calls block, and this callback runs on the EventSub websocket's
        # event loop, so run them in a worker thread. Catch Exception, not just
        # SpotifyException: network errors (requests.ConnectionError, timeouts)
        # would otherwise leave the redemption stuck unfulfilled.
        try:
            track = await asyncio.to_thread(self.spotify.track, track_id)
        except Exception as exc:
            self._log("error", "Spotify track lookup failed (%s); refunding", exc)
            await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
            return

        uri = "spotify:track:%s" % track_id
        artists = ", ".join(artist["name"] for artist in track["artists"])
        label = "%s - %s" % (track["name"], artists)

        try:
            await asyncio.to_thread(
                self.spotify.playlist_add_items, self.config.spotify_playlist_id, [uri]
            )
        except Exception as exc:
            self._log("error", "Playlist add failed (%s); refunding", exc)
            await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
            return

        try:
            await asyncio.to_thread(self.spotify.add_to_queue, uri)
        except Exception as exc:
            self._log("error", "Queue failed (%s); is Spotify playing on an active device?", exc)
            await self.set_status(data, CustomRewardRedemptionStatus.FULFILLED)
            self._log("info", "ADDED TO PLAYLIST (queue failed): %s [%s]", label, viewer)
            return

        await self.set_status(data, CustomRewardRedemptionStatus.FULFILLED)
        self._log("info", "SUCCESS: %s [%s]", label, viewer)

    async def set_status(self, data, status: CustomRewardRedemptionStatus) -> None:
        try:
            await self.twitch.update_redemption_status(
                broadcaster_id=self.broadcaster_id,
                reward_id=data.reward.id,
                redemption_ids=[data.id],
                status=status,
            )
        except Exception as exc:
            self._log("error", "Could not update redemption status: %s", exc)

    async def shutdown(self) -> None:
        self._log("info", "Shutting down...")
        if self.eventsub:
            try:
                await self.eventsub.stop()
            except Exception:
                pass
        if self.twitch:
            try:
                await self.twitch.close()
            except Exception:
                pass

    async def validate_twitch_token(self) -> bool:
        """Hourly /validate call required by Twitch. Refreshes the token if it is
        no longer valid (the refresh callback saves it). Returns False on a
        transient failure so the caller retries sooner; raises if the user's
        authorization is gone (e.g. revoked at twitch.tv/settings/connections)."""
        try:
            await self.twitch.get_refreshed_user_auth_token()
        except (InvalidRefreshTokenException, UnauthorizedException) as exc:
            raise RuntimeError(
                "Twitch authorization is no longer valid (%s). Delete the Twitch "
                "token cache and restart the bot to sign in again." % exc
            ) from exc
        except Exception as exc:
            self._log("warning", "Twitch token validation failed (%s); will retry", exc)
            return False
        self._log("debug", "Twitch token validated")
        return True

    async def run_until_stopped(self, stop_event: threading.Event) -> None:
        self.config.validate(require_reward=True)
        try:
            await self.setup_spotify()
            await self.setup_twitch()  # validates the Twitch token on startup
            self._log("info", "Song request bot is running.")
            next_validate = time.monotonic() + TWITCH_VALIDATE_INTERVAL_SECONDS
            while not stop_event.is_set():
                await asyncio.sleep(0.5)
                if time.monotonic() >= next_validate:
                    ok = await self.validate_twitch_token()
                    next_validate = time.monotonic() + (
                        TWITCH_VALIDATE_INTERVAL_SECONDS if ok else TWITCH_VALIDATE_RETRY_SECONDS
                    )
        finally:
            await self.shutdown()


async def list_rewards(config: SongBotConfig) -> Iterable:
    config.validate(require_reward=False)
    bot = SongBot(config)
    twitch = await bot.authenticate_twitch()
    try:
        user = await first(twitch.get_users(logins=[config.twitch_broadcaster_login]))
        if user is None:
            raise RuntimeError("Twitch user '%s' not found" % config.twitch_broadcaster_login)
        rewards = await twitch.get_custom_reward(broadcaster_id=user.id)
        return getattr(rewards, "data", rewards)
    finally:
        await twitch.close()


async def create_reward(config: SongBotConfig, title: str, cost: int):
    config.validate(require_reward=False)
    bot = SongBot(config)
    twitch = await bot.authenticate_twitch()
    try:
        user = await first(twitch.get_users(logins=[config.twitch_broadcaster_login]))
        if user is None:
            raise RuntimeError("Twitch user '%s' not found" % config.twitch_broadcaster_login)
        return await twitch.create_custom_reward(
            broadcaster_id=user.id,
            title=title,
            cost=cost,
            prompt="Paste a Spotify track link to add it to the queue.",
            is_user_input_required=True,
            is_enabled=True,
        )
    finally:
        await twitch.close()
