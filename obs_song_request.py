"""
OBS Python script wrapper for the Twitch -> Spotify song request bot.

Load this file in OBS via Tools -> Scripts. Paste Twitch/Spotify application
credentials into the OBS fields once; the script stores them in the OS credential
store through keyring and clears the OBS fields.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from pathlib import Path
from typing import Callable, Dict, Optional

try:
    import obspython as obs
except ImportError:  # Allows import checks outside OBS.
    obs = None

try:
    import keyring
except ImportError:
    keyring = None

from song_request_core import (
    KEYRING_SERVICE,
    SongBot,
    SongBotConfig,
    create_reward,
    forget_spotify_tokens,
    forget_twitch_tokens,
    list_rewards,
)


SERVICE_NAME = KEYRING_SERVICE
SCRIPT_VERSION = "1.0.0"
# OBS calls script_update on every keystroke in a settings field, so the bot
# waits this long before starting; a further change during the wait restarts
# the countdown instead of launching a bot per keystroke.
START_DELAY_SECONDS = 1.5
SHUTDOWN_TIMEOUT_SECONDS = 5.0
CREDENTIAL_KEYS = (
    "twitch_client_id",
    "twitch_client_secret",
    "spotify_client_id",
    "spotify_client_secret",
)

_runner = None
_settings = None
_frontend_callback_registered = False
_tick_timer_registered = False
# Work posted from background threads, run on OBS's timer thread: script_log
# and obs_data writes should not be called from our worker threads.
_main_queue: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
# keyring reads hit Windows Credential Manager; cache them for the session.
_secret_cache: Dict[str, str] = {}


def _script_dir() -> Path:
    return Path(__file__).resolve().parent


def _legacy_cache_dir() -> Path:
    # Older versions wrote plain-text token files here (the old "Token cache
    # directory" setting). Only read to migrate them into the credential store.
    path = _get_setting("cache_dir").strip()
    if path:
        return Path(path).expanduser()
    return _script_dir()


def _emit_obs_log(level: str, message: str) -> None:
    if obs is None:
        print("[%s] %s" % (level.upper(), message))
        return

    obs_level = {
        "error": obs.LOG_ERROR,
        "warning": obs.LOG_WARNING,
        "info": obs.LOG_INFO,
        "debug": obs.LOG_DEBUG,
    }.get(level, obs.LOG_INFO)
    obs.script_log(obs_level, message)


def _run_on_main(action: Callable[[], None]) -> None:
    if obs is None:
        action()
        return
    _main_queue.put(action)


def _obs_log(level: str, message: str) -> None:
    _run_on_main(lambda: _emit_obs_log(level, message))


def _drain_main_queue() -> None:
    while not _main_queue.empty():
        try:
            action = _main_queue.get_nowait()
        except queue.Empty:
            return
        try:
            action()
        except Exception as exc:
            _emit_obs_log("error", "Song request script error: %s" % exc)


def _get_setting(name: str, default: str = "") -> str:
    if obs is None or _settings is None:
        return default
    value = obs.obs_data_get_string(_settings, name)
    return value if value is not None else default


def _get_bool(name: str) -> bool:
    if obs is None or _settings is None:
        return False
    return bool(obs.obs_data_get_bool(_settings, name))


def _get_secret(name: str) -> str:
    if name in _secret_cache:
        return _secret_cache[name]
    if keyring is None:
        return ""
    try:
        value = keyring.get_password(SERVICE_NAME, name) or ""
    except Exception as exc:
        _obs_log("error", "Could not read %s from credential store: %s" % (name, exc))
        return ""
    _secret_cache[name] = value
    return value


def _store_secret(name: str, value: str) -> None:
    if keyring is None:
        _obs_log("error", "Python package 'keyring' is not installed; cannot store %s." % name)
        return
    try:
        keyring.set_password(SERVICE_NAME, name, value)
        _secret_cache[name] = value
        _obs_log("info", "Stored %s in the OS credential store." % name)
    except Exception as exc:
        _obs_log("error", "Could not store %s in credential store: %s" % (name, exc))


def _capture_and_clear_secrets(settings) -> None:
    if obs is None:
        return
    changed = False
    for name in CREDENTIAL_KEYS:
        value = obs.obs_data_get_string(settings, name).strip()
        if value:
            _store_secret(name, value)
            obs.obs_data_set_string(settings, name, "")
            changed = True
    if changed:
        _obs_log("info", "Credential fields were cleared from OBS settings after storage.")


def _build_config() -> SongBotConfig:
    cache = _legacy_cache_dir()
    return SongBotConfig(
        twitch_client_id=_get_secret("twitch_client_id"),
        twitch_client_secret=_get_secret("twitch_client_secret"),
        twitch_broadcaster_login=_get_setting("twitch_broadcaster_login"),
        twitch_reward_id=_get_setting("twitch_reward_id"),
        spotify_client_id=_get_secret("spotify_client_id"),
        spotify_client_secret=_get_secret("spotify_client_secret"),
        spotify_playlist_id=_get_setting("spotify_playlist_id"),
        spotify_redirect_uri=_get_setting(
            "spotify_redirect_uri",
            "http://127.0.0.1:8888/callback",
        ),
        legacy_twitch_token_cache=cache / ".cache-twitch.json",
        legacy_spotify_token_cache=cache / ".cache-spotify.json",
    )


class ObsSongBotRunner:
    """Owns the bot thread.

    ensure() is called from OBS's UI and timer threads and never blocks: to stop
    or restart it only signals the running bot, and the bot thread starts its
    replacement (if one is still wanted) once it has shut down. This avoids the
    race where a quick stop/start found the old thread still alive and did
    nothing, leaving the bot off while it was enabled.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._config: Optional[SongBotConfig] = None  # config of current thread
        self._desired: Optional[SongBotConfig] = None  # None means stopped

    def ensure(self, config: Optional[SongBotConfig]) -> None:
        """Run the bot with config (restarting it if config changed), or stop it
        when config is None."""
        with self._lock:
            self._desired = config
            if self._thread is not None and self._thread.is_alive():
                if config == self._config and not self._stop_event.is_set():
                    return
                if not self._stop_event.is_set():
                    if config is None:
                        _obs_log("info", "Stopping song request bot.")
                    else:
                        _obs_log("info", "Settings changed; restarting song request bot.")
                    self._stop_event.set()
                return
            self._launch_locked()

    def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Stop the bot and wait for it, so it is not torn down mid-request when
        the script unloads or OBS exits."""
        with self._lock:
            self._desired = None
            self._stop_event.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _launch_locked(self) -> None:
        if self._desired is None:
            return
        self._config = self._desired
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            args=(self._config, self._stop_event),
            name="obs-song-request-bot",
            daemon=True,
        )
        self._thread.start()

    def _run(self, config: SongBotConfig, stop_event: threading.Event) -> None:
        try:
            if stop_event.wait(START_DELAY_SECONDS):
                return
            if keyring is None:
                _obs_log("error", "Install the 'keyring' package in OBS Python before starting.")
                return
            _obs_log("info", "Starting song request bot.")
            bot = SongBot(config, logger=logging.getLogger("obs-songbot"), log_callback=_obs_log)
            asyncio.run(bot.run_until_stopped(stop_event))
        except Exception as exc:
            _obs_log("error", "Song request bot stopped with error: %s" % exc)
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                    # Stopped on request: start the replacement, if any. A bot
                    # that died on its own is retried on the next settings
                    # change or stream start, not in a tight loop.
                    if stop_event.is_set():
                        self._launch_locked()


def _should_run_now() -> bool:
    if not _get_bool("enabled"):
        return False
    if not _get_bool("run_only_while_streaming"):
        return True
    if obs is None:
        return False
    return bool(obs.obs_frontend_streaming_active())


def _sync_runner_state() -> None:
    if _runner is None:
        return
    _runner.ensure(_build_config() if _should_run_now() else None)


def _frontend_event(event) -> None:
    if obs is None:
        return
    if event == obs.OBS_FRONTEND_EVENT_EXIT:
        if _runner is not None:
            _runner.ensure(None)
    elif event in (
        obs.OBS_FRONTEND_EVENT_STREAMING_STARTED,
        obs.OBS_FRONTEND_EVENT_STREAMING_STOPPED,
    ):
        _sync_runner_state()


def script_description():
    return (
        "Twitch Channel Points -> Spotify song request bot.\n\n"
        "Credentials are stored with the OS credential store via keyring, not in "
        "OBS scene/config JSON. Install dependencies into the same Python runtime "
        "configured in OBS."
    )


def script_defaults(settings):
    obs.obs_data_set_default_bool(settings, "enabled", False)
    obs.obs_data_set_default_bool(settings, "run_only_while_streaming", True)
    obs.obs_data_set_default_string(settings, "spotify_redirect_uri", "http://127.0.0.1:8888/callback")
    obs.obs_data_set_default_string(settings, "cache_dir", str(_script_dir()))
    obs.obs_data_set_default_string(settings, "reward_title", "Song Request")
    obs.obs_data_set_default_int(settings, "reward_cost", 500)


def _list_rewards_button(props, prop):
    # Read settings here, on the OBS UI thread, not in the worker.
    config = _build_config()

    def worker() -> None:
        try:
            rewards = asyncio.run(list_rewards(config))
        except Exception as exc:
            _obs_log("error", "Could not list Twitch rewards: %s" % exc)
            return

        if not rewards:
            _obs_log("info", "No Twitch custom rewards found.")
            return
        for reward in rewards:
            _obs_log(
                "info",
                "Reward %r id=%s cost=%s input_required=%s"
                % (reward.title, reward.id, reward.cost, reward.is_user_input_required),
            )

    threading.Thread(target=worker, name="obs-songbot-list-rewards", daemon=True).start()
    return True


def _create_reward_button(props, prop):
    # Read settings here, on the OBS UI thread, not in the worker.
    config = _build_config()
    title = _get_setting("reward_title", "Song Request").strip() or "Song Request"
    cost = int(obs.obs_data_get_int(_settings, "reward_cost"))

    def apply_reward_id(reward_id: str) -> None:
        if _settings is None:
            return
        obs.obs_data_set_string(_settings, "twitch_reward_id", reward_id)
        _emit_obs_log(
            "info",
            "The OBS Twitch reward ID setting was updated "
            "(reopen the Scripts window to see it).",
        )
        # A running bot is still listening on the old reward; restart it.
        _sync_runner_state()

    def worker() -> None:
        try:
            reward = asyncio.run(create_reward(config, title, cost))
        except Exception as exc:
            _obs_log("error", "Could not create Twitch reward: %s" % exc)
            return
        _obs_log(
            "info",
            "Created Twitch reward %r. Reward ID: %s" % (reward.title, reward.id),
        )
        _run_on_main(lambda: apply_reward_id(reward.id))

    threading.Thread(target=worker, name="obs-songbot-create-reward", daemon=True).start()
    return True


def _forget_sign_in(name: str, client_id: str, forget) -> None:
    if not client_id:
        _obs_log("error", "Store the %s client ID first; saved sign-ins are kept per client ID." % name)
        return
    try:
        removed = forget(_build_config())
    except Exception as exc:
        _obs_log("error", "Could not remove saved %s sign-in: %s" % (name, exc))
        return
    if removed:
        _obs_log("info", "Saved %s sign-in removed. The next start opens the browser to sign in." % name)
    else:
        _obs_log("info", "No saved %s sign-in found." % name)


def _forget_twitch_button(props, prop):
    _forget_sign_in("Twitch", _get_secret("twitch_client_id"), forget_twitch_tokens)
    return False


def _forget_spotify_button(props, prop):
    _forget_sign_in("Spotify", _get_secret("spotify_client_id"), forget_spotify_tokens)
    return False


def script_properties():
    props = obs.obs_properties_create()

    obs.obs_properties_add_bool(props, "enabled", "Enable song request bot")
    obs.obs_properties_add_bool(props, "run_only_while_streaming", "Run only while streaming")

    obs.obs_properties_add_text(
        props,
        "twitch_broadcaster_login",
        "Twitch broadcaster login",
        obs.OBS_TEXT_DEFAULT,
    )
    obs.obs_properties_add_text(
        props,
        "twitch_reward_id",
        "Twitch reward ID",
        obs.OBS_TEXT_DEFAULT,
    )
    obs.obs_properties_add_text(
        props,
        "spotify_playlist_id",
        "Spotify playlist ID",
        obs.OBS_TEXT_DEFAULT,
    )
    obs.obs_properties_add_text(
        props,
        "spotify_redirect_uri",
        "Spotify redirect URI",
        obs.OBS_TEXT_DEFAULT,
    )
    obs.obs_properties_add_text(
        props,
        "reward_title",
        "New reward title",
        obs.OBS_TEXT_DEFAULT,
    )
    obs.obs_properties_add_int(
        props,
        "reward_cost",
        "New reward cost",
        1,
        1000000,
        1,
    )
    obs.obs_properties_add_button(
        props,
        "list_rewards",
        "List Twitch rewards in OBS log",
        _list_rewards_button,
    )
    obs.obs_properties_add_button(
        props,
        "create_reward",
        "Create app-owned Twitch reward",
        _create_reward_button,
    )
    obs.obs_properties_add_button(
        props,
        "forget_twitch",
        "Forget Twitch sign-in",
        _forget_twitch_button,
    )
    obs.obs_properties_add_button(
        props,
        "forget_spotify",
        "Forget Spotify sign-in",
        _forget_spotify_button,
    )

    obs.obs_properties_add_text(
        props,
        "twitch_client_id",
        "Twitch client ID (paste to store)",
        obs.OBS_TEXT_PASSWORD,
    )
    obs.obs_properties_add_text(
        props,
        "twitch_client_secret",
        "Twitch client secret (paste to store)",
        obs.OBS_TEXT_PASSWORD,
    )
    obs.obs_properties_add_text(
        props,
        "spotify_client_id",
        "Spotify client ID (paste to store)",
        obs.OBS_TEXT_PASSWORD,
    )
    obs.obs_properties_add_text(
        props,
        "spotify_client_secret",
        "Spotify client secret (paste to store)",
        obs.OBS_TEXT_PASSWORD,
    )

    return props


def script_update(settings):
    global _settings
    _settings = settings
    _capture_and_clear_secrets(settings)
    _sync_runner_state()


def script_load(settings):
    global _settings, _runner, _frontend_callback_registered, _tick_timer_registered
    _emit_obs_log("info", "Loaded obs_song_request.py version %s from %s" % (SCRIPT_VERSION, _script_dir()))
    _settings = settings
    _runner = ObsSongBotRunner()
    if obs is not None and not _frontend_callback_registered:
        obs.obs_frontend_add_event_callback(_frontend_event)
        _frontend_callback_registered = True
    if obs is not None and not _tick_timer_registered:
        obs.timer_add(_drain_main_queue, 100)
        _tick_timer_registered = True


def script_save(settings):
    _capture_and_clear_secrets(settings)


def script_unload():
    global _runner, _settings, _frontend_callback_registered, _tick_timer_registered
    runner, _runner = _runner, None
    if runner is not None:
        runner.shutdown()
    if obs is not None and _tick_timer_registered:
        obs.timer_remove(_drain_main_queue)
        _tick_timer_registered = False
    if obs is not None and _frontend_callback_registered:
        obs.obs_frontend_remove_event_callback(_frontend_event)
        _frontend_callback_registered = False
    _drain_main_queue()
    _settings = None
