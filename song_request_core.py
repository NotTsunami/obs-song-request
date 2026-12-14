from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple

from spotipy import Spotify
from spotipy.cache_handler import CacheHandler
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError, start_local_http_server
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
# How long a browser sign-in (Twitch or Spotify) may wait for the user.
SIGN_IN_TIMEOUT_SECONDS = 300

# OS credential store (Windows Credential Manager via keyring). Shared with the
# OBS script, which stores the app client IDs/secrets under the same service.
KEYRING_SERVICE = "obs-twitch-spotify-song-request"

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
    # Twitch/Spotify sign-in tokens live in the OS credential store. These are
    # only the old plain-text cache locations, read once to migrate them into
    # the credential store and then deleted.
    legacy_twitch_token_cache: Optional[Path] = None
    legacy_spotify_token_cache: Optional[Path] = None

    def validate(self, require_reward: bool = True) -> None:
        # Names match the OBS script's setting labels.
        required = {
            "Twitch client ID": self.twitch_client_id,
            "Twitch client secret": self.twitch_client_secret,
            "Twitch broadcaster login": self.twitch_broadcaster_login,
            "Spotify client ID": self.spotify_client_id,
            "Spotify client secret": self.spotify_client_secret,
            "Spotify playlist ID": self.spotify_playlist_id,
        }
        if require_reward:
            required["Twitch reward ID"] = self.twitch_reward_id

        missing = [name for name, value in required.items() if not value.strip()]
        if missing:
            raise RuntimeError("Missing required setting(s): " + ", ".join(missing))


def extract_track_id(text: str) -> Optional[str]:
    match = TRACK_RE.search(text)
    return match.group(1) if match else None


def _keyring():
    try:
        import keyring
    except ImportError:
        raise RuntimeError(
            "Python package 'keyring' is not installed; it is needed to store "
            "sign-in tokens in the OS credential store."
        ) from None
    return keyring


# Tokens are only valid for the app that issued them, so key by client ID.
def _twitch_token_key(client_id: str) -> str:
    return "twitch_tokens:%s" % client_id


def _spotify_token_key(client_id: str) -> str:
    return "spotify_tokens:%s" % client_id


def _forget(key: str, legacy: Optional[Path]) -> bool:
    keyring = _keyring()
    from keyring.errors import PasswordDeleteError

    removed = False
    try:
        keyring.delete_password(KEYRING_SERVICE, key)
        removed = True
    except PasswordDeleteError:
        pass
    if legacy is not None and legacy.exists():
        legacy.unlink()
        removed = True
    return removed


def forget_twitch_tokens(config: SongBotConfig) -> bool:
    """Delete the saved Twitch sign-in (and any legacy cache file). Returns
    True if anything was removed."""
    return _forget(_twitch_token_key(config.twitch_client_id), config.legacy_twitch_token_cache)


def forget_spotify_tokens(config: SongBotConfig) -> bool:
    """Delete the saved Spotify sign-in (and any legacy cache file). Returns
    True if anything was removed."""
    return _forget(_spotify_token_key(config.spotify_client_id), config.legacy_spotify_token_cache)


class KeyringSpotifyCacheHandler(CacheHandler):
    """spotipy token cache in the OS credential store instead of a plain-text
    JSON file. Migrates an existing legacy cache file on first read."""

    def __init__(self, client_id: str, legacy_file: Optional[Path], log: Callable[..., None]):
        self.key = _spotify_token_key(client_id)
        self.legacy_file = legacy_file
        self.log = log

    def get_cached_token(self):
        try:
            raw = _keyring().get_password(KEYRING_SERVICE, self.key)
        except RuntimeError:
            raise
        except Exception as exc:
            self.log("warning", "Could not read Spotify tokens from credential store: %s", exc)
            return None
        if raw:
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return None
        return self._migrate_legacy()

    def save_token_to_cache(self, token_info) -> None:
        self._save(token_info)

    def _save(self, token_info) -> bool:
        try:
            _keyring().set_password(
                KEYRING_SERVICE, self.key, json.dumps(token_info, separators=(",", ":"))
            )
            return True
        except Exception as exc:
            self.log("error", "Could not save Spotify tokens to credential store: %s", exc)
            return False

    def _migrate_legacy(self):
        cache = self.legacy_file
        if cache is None or not cache.exists():
            return None
        try:
            token_info = json.loads(cache.read_text())
        except OSError:
            return None
        except json.JSONDecodeError:
            token_info = None
        if token_info is not None and not self._save(token_info):
            return token_info  # keep the file; storing it securely failed
        try:
            cache.unlink()
            self.log("info", "Moved Spotify tokens from %s into the OS credential store.", cache)
        except OSError as exc:
            self.log("warning", "Could not delete old token file %s: %s", cache, exc)
        return token_info


class CancellableSpotifyOAuth(SpotifyOAuth):
    """SpotifyOAuth whose browser sign-in can be cancelled and times out.

    spotipy waits for the redirect with a single blocking handle_request() and
    no timeout, so closing the browser left the bot thread stuck forever and
    stopping the bot could not interrupt it. This polls instead, checking
    cancel_event, and closes the listening socket when done.
    """

    def __init__(self, *args, cancel_event: Optional[threading.Event] = None, **kwargs):
        # Random state so the redirect can be checked (spotipy sends none by default).
        kwargs.setdefault("state", secrets.token_urlsafe(16))
        super().__init__(*args, **kwargs)
        self.cancel_event = cancel_event or threading.Event()

    def _get_auth_response_local_server(self, redirect_port):
        server = start_local_http_server(redirect_port)
        server.timeout = 0.5  # handle_request() returns after this with no request
        try:
            self._open_auth_url()
            deadline = time.monotonic() + SIGN_IN_TIMEOUT_SECONDS
            # Loop because the browser may send unrelated requests (favicon.ico).
            while server.auth_code is None and server.error is None:
                if self.cancel_event.is_set():
                    raise SpotifyOauthError("Spotify sign-in cancelled")
                if time.monotonic() > deadline:
                    raise SpotifyOauthError(
                        "Spotify sign-in timed out after %d seconds" % SIGN_IN_TIMEOUT_SECONDS
                    )
                server.handle_request()
        finally:
            server.server_close()

        if server.error is not None:
            raise server.error
        if self.state is not None and server.state != self.state:
            raise SpotifyOauthError("Spotify sign-in response had the wrong state")
        return server.auth_code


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

    @staticmethod
    def _parse_twitch_tokens(raw: Optional[str]) -> Optional[Tuple[str, str]]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data["token"], data["refresh_token"]
        except (json.JSONDecodeError, KeyError, TypeError):
            return None

    def load_twitch_tokens(self) -> Optional[Tuple[str, str]]:
        key = _twitch_token_key(self.config.twitch_client_id)
        try:
            tokens = self._parse_twitch_tokens(_keyring().get_password(KEYRING_SERVICE, key))
        except RuntimeError:
            raise
        except Exception as exc:
            self._log("warning", "Could not read Twitch tokens from credential store: %s", exc)
            return None
        return tokens or self._migrate_legacy_twitch_tokens()

    def _migrate_legacy_twitch_tokens(self) -> Optional[Tuple[str, str]]:
        """Move tokens from the old plain-text .cache-twitch.json into the
        credential store, then delete the file."""
        cache = self.config.legacy_twitch_token_cache
        if cache is None or not cache.exists():
            return None
        try:
            tokens = self._parse_twitch_tokens(cache.read_text())
        except OSError:
            return None
        if tokens is not None and not self.save_twitch_tokens(*tokens):
            return tokens  # keep the file; storing it securely failed
        try:
            cache.unlink()
            self._log("info", "Moved Twitch tokens from %s into the OS credential store.", cache)
        except OSError as exc:
            self._log("warning", "Could not delete old token file %s: %s", cache, exc)
        return tokens

    def save_twitch_tokens(self, token: str, refresh_token: str) -> bool:
        try:
            _keyring().set_password(
                KEYRING_SERVICE,
                _twitch_token_key(self.config.twitch_client_id),
                json.dumps({"token": token, "refresh_token": refresh_token}),
            )
            return True
        except Exception as exc:
            self._log("error", "Could not save Twitch tokens to credential store: %s", exc)
            return False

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
            try:
                token, refresh = await asyncio.wait_for(
                    auth.authenticate(), SIGN_IN_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    "Twitch sign-in timed out after %d seconds" % SIGN_IN_TIMEOUT_SECONDS
                ) from None
            finally:
                # On cancel/timeout, shut down twitchAPI's local callback server
                # so it does not keep port 17563 bound. A no-op after success.
                auth.stop()
            await twitch.set_user_authentication(token, TWITCH_SCOPES, refresh)
            self.save_twitch_tokens(token, refresh)

        return twitch

    async def setup_spotify(self, cancel_event: Optional[threading.Event] = None) -> None:
        self._log("info", "Authenticating with Spotify...")
        auth = CancellableSpotifyOAuth(
            client_id=self.config.spotify_client_id,
            client_secret=self.config.spotify_client_secret,
            redirect_uri=self.config.spotify_redirect_uri,
            scope=SPOTIFY_SCOPES,
            cache_handler=KeyringSpotifyCacheHandler(
                self.config.spotify_client_id,
                self.config.legacy_spotify_token_cache,
                self._log,
            ),
            open_browser=True,
            cancel_event=cancel_event,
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
        self._log("warning", "Fix: click 'Create app-owned Twitch reward' in the OBS script settings.")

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
                "Twitch authorization is no longer valid (%s). Restart the bot "
                "to sign in again." % exc
            ) from exc
        except Exception as exc:
            self._log("warning", "Twitch token validation failed (%s); will retry", exc)
            return False
        self._log("debug", "Twitch token validated")
        return True

    async def _setup(self, stop_event: threading.Event) -> None:
        await self.setup_spotify(cancel_event=stop_event)
        await self.setup_twitch()  # validates the Twitch token on startup

    async def run_until_stopped(self, stop_event: threading.Event) -> None:
        self.config.validate(require_reward=True)
        try:
            # Setup can wait minutes on browser sign-ins; run it as a task so a
            # stop request cancels it instead of waiting for the user.
            setup = asyncio.ensure_future(self._setup(stop_event))
            while not setup.done():
                if stop_event.is_set():
                    setup.cancel()
                    try:
                        await setup
                    except (asyncio.CancelledError, Exception):
                        pass
                    self._log("info", "Startup cancelled.")
                    return
                await asyncio.wait({setup}, timeout=0.25)
            setup.result()  # re-raise setup errors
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
