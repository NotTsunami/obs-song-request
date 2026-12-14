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
from typing import Optional

try:
    import obspython as obs
except ImportError:  # Allows import checks outside OBS.
    obs = None

try:
    import keyring
except ImportError:
    keyring = None

from song_request_core import (
    SHOWER_REWARD_COST,
    SHOWER_REWARD_TITLE,
    SongBot,
    SongBotConfig,
    create_reward,
    create_shower_reward,
    list_rewards,
)


SERVICE_NAME = "obs-twitch-spotify-song-request"
SCRIPT_VERSION = "1.1.1"
CREDENTIAL_KEYS = (
    "twitch_client_id",
    "twitch_client_secret",
    "spotify_client_id",
    "spotify_client_secret",
)

_runner = None
_settings = None
_frontend_callback_registered = False
_log_timer_registered = False
_log_queue = queue.SimpleQueue()


def _script_dir() -> Path:
    return Path(__file__).resolve().parent


def _cache_dir() -> Path:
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


def _obs_log(level: str, message: str) -> None:
    if obs is None:
        _emit_obs_log(level, message)
        return
    _log_queue.put((level, message))


def _flush_log_queue() -> None:
    while True:
        try:
            level, message = _log_queue.get_nowait()
        except queue.Empty:
            return
        _emit_obs_log(level, message)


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
    if keyring is None:
        return ""
    try:
        return keyring.get_password(SERVICE_NAME, name) or ""
    except Exception as exc:
        _obs_log("error", "Could not read %s from credential store: %s" % (name, exc))
        return ""


def _store_secret(name: str, value: str) -> None:
    if keyring is None:
        _obs_log("error", "Python package 'keyring' is not installed; cannot store %s." % name)
        return
    try:
        keyring.set_password(SERVICE_NAME, name, value)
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
    cache = _cache_dir()
    return SongBotConfig(
        twitch_client_id=_get_secret("twitch_client_id"),
        twitch_client_secret=_get_secret("twitch_client_secret"),
        twitch_broadcaster_login=_get_setting("twitch_broadcaster_login"),
        twitch_reward_id=_get_setting("twitch_reward_id"),
        twitch_shower_reward_id=_get_setting("twitch_shower_reward_id"),
        spotify_client_id=_get_secret("spotify_client_id"),
        spotify_client_secret=_get_secret("spotify_client_secret"),
        spotify_playlist_id=_get_setting("spotify_playlist_id"),
        spotify_redirect_uri=_get_setting(
            "spotify_redirect_uri",
            "http://127.0.0.1:8888/callback",
        ),
        twitch_token_cache=cache / ".cache-twitch.json",
        spotify_token_cache=cache / ".cache-spotify.json",
    )


def _build_config_without_reward() -> SongBotConfig:
    config = _build_config()
    if not config.configured_rewards():
        config.twitch_reward_id = "not-needed"
    return config


class ObsSongBotRunner:
    def __init__(self) -> None:
        self.thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.lock = threading.Lock()

    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self) -> None:
        with self.lock:
            if self.is_running():
                return
            if keyring is None:
                _obs_log("error", "Install the 'keyring' package in OBS Python before starting.")
                return

            try:
                config = _build_config()
                config.validate(require_reward=True)
            except Exception as exc:
                _obs_log("error", "Cannot start song request bot: %s" % exc)
                return

            self.stop_event.clear()
            self.thread = threading.Thread(
                target=self._run,
                args=(config,),
                name="obs-song-request-bot",
                daemon=True,
            )
            self.thread.start()
            _obs_log("info", "Starting song request bot.")

    def stop(self) -> None:
        with self.lock:
            if not self.is_running():
                return
            _obs_log("info", "Stopping song request bot.")
            self.stop_event.set()

    def restart(self) -> None:
        self.stop()
        timer = threading.Timer(1.0, self.start)
        timer.daemon = True
        timer.start()

    def _run(self, config: SongBotConfig) -> None:
        logger = logging.getLogger("obs-songbot")
        bot = SongBot(config, logger=logger, log_callback=_obs_log)
        try:
            asyncio.run(bot.run_until_stopped(self.stop_event))
        except Exception as exc:
            _obs_log("error", "Song request bot stopped with error: %s" % exc)


def _should_run_now() -> bool:
    if not _get_bool("enabled"):
        return False
    if not _get_bool("run_only_while_streaming"):
        return True
    if obs is None:
        return False
    return bool(obs.obs_frontend_streaming_active())


def _sync_runner_state(restart: bool = False) -> None:
    global _runner
    if _runner is None:
        _runner = ObsSongBotRunner()

    if _should_run_now():
        if restart and _runner.is_running():
            _runner.restart()
        else:
            _runner.start()
    else:
        _runner.stop()


def _frontend_event(event) -> None:
    if obs is None:
        return
    if event in (
        obs.OBS_FRONTEND_EVENT_STREAMING_STARTED,
        obs.OBS_FRONTEND_EVENT_STREAMING_STOPPED,
        obs.OBS_FRONTEND_EVENT_EXIT,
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
    obs.obs_data_set_default_string(settings, "shower_reward_title", SHOWER_REWARD_TITLE)
    obs.obs_data_set_default_int(settings, "shower_reward_cost", SHOWER_REWARD_COST)


def _list_rewards_button(props, prop):
    def worker() -> None:
        try:
            config = _build_config_without_reward()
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
    def worker() -> None:
        try:
            config = _build_config_without_reward()
            title = _get_setting("reward_title", "Song Request").strip() or "Song Request"
            cost = int(obs.obs_data_get_int(_settings, "reward_cost"))
            reward = asyncio.run(create_reward(config, title, cost))
            obs.obs_data_set_string(_settings, "twitch_reward_id", reward.id)
            _obs_log(
                "info",
                "Created Twitch reward %r. Reward ID: %s" % (reward.title, reward.id),
            )
            _obs_log("info", "The OBS Twitch reward ID setting was updated.")
        except Exception as exc:
            _obs_log("error", "Could not create Twitch reward: %s" % exc)

    threading.Thread(target=worker, name="obs-songbot-create-reward", daemon=True).start()
    return True


def _create_shower_reward_button(props, prop):
    def worker() -> None:
        try:
            config = _build_config_without_reward()
            title = (
                _get_setting("shower_reward_title", SHOWER_REWARD_TITLE).strip()
                or SHOWER_REWARD_TITLE
            )
            cost = int(obs.obs_data_get_int(_settings, "shower_reward_cost"))
            reward = asyncio.run(create_shower_reward(config, title, cost))
            obs.obs_data_set_string(_settings, "twitch_shower_reward_id", reward.id)
            _obs_log(
                "info",
                "Created Twitch reward %r. Reward ID: %s" % (reward.title, reward.id),
            )
            _obs_log("info", "The OBS Shower reward ID setting was updated.")
        except Exception as exc:
            _obs_log("error", "Could not create Twitch %s reward: %s" % (SHOWER_REWARD_TITLE, exc))

    threading.Thread(target=worker, name="obs-songbot-create-shower-reward", daemon=True).start()
    return True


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
        "twitch_shower_reward_id",
        "Twitch %s reward ID" % SHOWER_REWARD_TITLE,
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
    obs.obs_properties_add_path(
        props,
        "cache_dir",
        "Token cache directory",
        obs.OBS_PATH_DIRECTORY,
        "",
        None,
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
    obs.obs_properties_add_text(
        props,
        "shower_reward_title",
        "New %s reward title" % SHOWER_REWARD_TITLE,
        obs.OBS_TEXT_DEFAULT,
    )
    obs.obs_properties_add_int(
        props,
        "shower_reward_cost",
        "New %s reward cost" % SHOWER_REWARD_TITLE,
        1,
        1000000,
        1,
    )
    obs.obs_properties_add_button(
        props,
        "create_shower_reward",
        "Create app-owned %s reward" % SHOWER_REWARD_TITLE,
        _create_shower_reward_button,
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
    global _settings, _runner, _frontend_callback_registered, _log_timer_registered
    _emit_obs_log("info", "Loaded obs_song_request.py version %s from %s" % (SCRIPT_VERSION, _script_dir()))
    _settings = settings
    _runner = ObsSongBotRunner()
    if obs is not None and not _frontend_callback_registered:
        obs.obs_frontend_add_event_callback(_frontend_event)
        _frontend_callback_registered = True
    if obs is not None and not _log_timer_registered:
        obs.timer_add(_flush_log_queue, 100)
        _log_timer_registered = True


def script_save(settings):
    _capture_and_clear_secrets(settings)


def script_unload():
    global _runner, _frontend_callback_registered, _log_timer_registered
    if _runner is not None:
        _runner.stop()
    _flush_log_queue()
    if obs is not None and _log_timer_registered:
        obs.timer_remove(_flush_log_queue)
        _log_timer_registered = False
    if obs is not None and _frontend_callback_registered:
        obs.obs_frontend_remove_event_callback(_frontend_event)
        _frontend_callback_registered = False
