from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple

from spotipy import Spotify, SpotifyException
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError
from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionAddEvent
from twitchAPI.oauth import UserAuthenticator
from twitchAPI.twitch import Twitch
from twitchAPI.type import AuthScope, CustomRewardRedemptionStatus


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

TRACK_URL_RE = re.compile(
    r"^https?://open\.spotify\.com/(?:intl-[a-z-]+/)?track/([a-zA-Z0-9]{22})(?:\?.*)?$"
)
TRACK_URI_RE = re.compile(r"^spotify:track:([a-zA-Z0-9]{22})$")

# "Shower" is a fixed-track redeem: it takes no viewer input and always queues
# the same song.
SHOWER_REWARD_TITLE = "Shower"
SHOWER_REWARD_COST = 500
SHOWER_REWARD_PROMPT = "Queue the shower song."
SHOWER_TRACK_URL = (
    "https://open.spotify.com/track/3DmW6y7wTEYHJZlLo1r6XJ"
    "?si=75bceba92337411d"
)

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
    twitch_shower_reward_id: str = ""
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
        missing = [name for name, value in required.items() if not value.strip()]
        if missing:
            raise RuntimeError("Missing required setting(s): " + ", ".join(missing))

        if require_reward and not self.configured_rewards():
            raise RuntimeError(
                "Missing required setting(s): TWITCH_REWARD_ID and/or "
                "TWITCH_SHOWER_REWARD_ID (at least one reward must be set)"
            )

    def configured_rewards(self) -> dict:
        """Map of reward id -> human label, for every reward that is set."""
        rewards = {}
        if self.twitch_reward_id.strip():
            rewards[self.twitch_reward_id.strip()] = "song request"
        if self.twitch_shower_reward_id.strip():
            rewards[self.twitch_shower_reward_id.strip()] = SHOWER_REWARD_TITLE
        return rewards


def extract_track_id(text: str) -> Optional[str]:
    text = text.strip()
    for pattern in (TRACK_URL_RE, TRACK_URI_RE):
        match = pattern.match(text)
        if match:
            return match.group(1)
    return None


SHOWER_TRACK_ID = extract_track_id(SHOWER_TRACK_URL)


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

        async def on_refresh(token: str, refresh: str):
            self.save_twitch_tokens(token, refresh)

        twitch.user_auth_refresh_callback = on_refresh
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
        try:
            me = self.spotify.current_user()
        except SpotifyOauthError as exc:
            if getattr(exc, "error", None) != "invalid_grant":
                raise
            # The cached refresh token was revoked or expired. spotipy does not
            # fall back to a fresh login on its own, so drop the cache and
            # reauthorize through the browser.
            self._log(
                "warning",
                "Cached Spotify token rejected (%s); re-authenticating",
                getattr(exc, "error_description", None) or exc,
            )
            self.config.spotify_token_cache.unlink(missing_ok=True)
            me = self.spotify.current_user()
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

        if self.config.twitch_reward_id.strip():
            await self.eventsub.listen_channel_points_custom_reward_redemption_add(
                broadcaster_user_id=self.broadcaster_id,
                callback=self.on_redemption,
                reward_id=self.config.twitch_reward_id.strip(),
            )
            self._log(
                "info",
                "Listening for song requests on reward %s",
                self.config.twitch_reward_id.strip(),
            )

        if self.config.twitch_shower_reward_id.strip():
            await self.eventsub.listen_channel_points_custom_reward_redemption_add(
                broadcaster_user_id=self.broadcaster_id,
                callback=self.on_shower_redemption,
                reward_id=self.config.twitch_shower_reward_id.strip(),
            )
            self._log(
                "info",
                "Listening for %s redeems on reward %s",
                SHOWER_REWARD_TITLE,
                self.config.twitch_shower_reward_id.strip(),
            )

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
        manageable = {reward.id for reward in items}

        for reward_id, label in self.config.configured_rewards().items():
            if reward_id in manageable:
                self._log(
                    "info",
                    "Reward %s (%s) is app-manageable; status updates will work.",
                    reward_id,
                    label,
                )
                continue

            self._log(
                "warning",
                "Reward %s (%s) is NOT manageable by this app's Client ID.",
                reward_id,
                label,
            )
            self._log("warning", "Songs may queue, but redemptions cannot be marked fulfilled/canceled.")
            self._log(
                "warning",
                "Fix: run python song_request_bot.py %s and update the reward ID.",
                "--create-shower-reward" if label == SHOWER_REWARD_TITLE else "--create-reward",
            )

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

        await self.queue_track(data, track_id, viewer)

    async def on_shower_redemption(
        self,
        event: ChannelPointsCustomRewardRedemptionAddEvent,
    ) -> None:
        data = event.event
        viewer = data.user_name
        self._log("info", "%s redeemed by %s", SHOWER_REWARD_TITLE, viewer)

        if SHOWER_TRACK_ID is None:
            self._log("error", "Shower track URL is not a valid Spotify track link; refunding")
            await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
            return

        # The shower song is queued on demand only; it is deliberately kept out
        # of the request playlist so repeat redeems do not pile up in it.
        await self.queue_track(data, SHOWER_TRACK_ID, viewer, add_to_playlist=False)

    async def queue_track(
        self,
        data,
        track_id: str,
        viewer: str,
        add_to_playlist: bool = True,
    ) -> None:
        try:
            track = self.spotify.track(track_id)
        except SpotifyOauthError as exc:
            self._log(
                "error",
                "Spotify authorization failed (%s); refunding. Restart the bot to reauthorize.",
                getattr(exc, "error_description", None) or exc,
            )
            await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
            return
        except SpotifyException as exc:
            self._log("error", "Spotify track lookup failed (%s); refunding", exc)
            await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
            return

        uri = "spotify:track:%s" % track_id
        artists = ", ".join(artist["name"] for artist in track["artists"])
        label = "%s - %s" % (track["name"], artists)

        if add_to_playlist:
            try:
                self.spotify.playlist_add_items(self.config.spotify_playlist_id, [uri])
            except SpotifyException as exc:
                self._log("error", "Playlist add failed (%s); refunding", exc)
                await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
                return

        try:
            self.spotify.add_to_queue(uri)
        except SpotifyException as exc:
            self._log("error", "Queue failed (%s); is Spotify playing on an active device?", exc)
            if add_to_playlist:
                await self.set_status(data, CustomRewardRedemptionStatus.FULFILLED)
                self._log("info", "ADDED TO PLAYLIST (queue failed): %s [%s]", label, viewer)
            else:
                await self.set_status(data, CustomRewardRedemptionStatus.CANCELED)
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
            await self.twitch.close()

    async def run_until_stopped(self, stop_event: threading.Event) -> None:
        self.config.validate(require_reward=True)
        try:
            await self.setup_spotify()
            await self.setup_twitch()
            self._log("info", "Song request bot is running.")
            while not stop_event.is_set():
                await asyncio.sleep(0.5)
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


async def create_reward(
    config: SongBotConfig,
    title: str,
    cost: int,
    prompt: str = "Paste a Spotify track link to add it to the queue.",
    is_user_input_required: bool = True,
):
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
            prompt=prompt,
            is_user_input_required=is_user_input_required,
            is_enabled=True,
        )
    finally:
        await twitch.close()


async def create_shower_reward(
    config: SongBotConfig,
    title: str = SHOWER_REWARD_TITLE,
    cost: int = SHOWER_REWARD_COST,
):
    """Create the fixed-track Shower reward, which takes no viewer input."""
    return await create_reward(
        config,
        title=title,
        cost=cost,
        prompt=SHOWER_REWARD_PROMPT,
        is_user_input_required=False,
    )
