"""Narrow adapters for the PC's default media session."""

from __future__ import annotations

import asyncio
import shutil
import sys
from dataclasses import dataclass
from typing import Protocol

PC_PLAYER = "Duet PC media"
ACTION_FLAGS = {"Play": "canPlay", "Pause": "canPause", "Next": "canGoNext"}
_ACTIONS = frozenset((*ACTION_FLAGS, "PlayPause"))


@dataclass(frozen=True)
class Playback:
    playing: bool
    can_play: bool
    can_pause: bool
    can_next: bool

    def packet_body(self) -> dict:
        return {
            "player": PC_PLAYER,
            "isPlaying": self.playing,
            "canPlay": self.can_play,
            "canPause": self.can_pause,
            "canGoNext": self.can_next,
        }


class MediaBridge(Protocol):
    @property
    def available(self) -> bool: ...

    async def status(self) -> Playback | None: ...

    async def control(self, action: str) -> None: ...


class _Unavailable:
    available = False

    async def status(self) -> None:
        return None

    async def control(self, action: str) -> None:
        pass


class _Playerctl:
    available = True
    _commands = {
        "Play": "play",
        "Pause": "pause",
        "Next": "next",
        "PlayPause": "play-pause",
    }

    def __init__(self, executable: str) -> None:
        self._executable = executable

    async def _run(self, command: str) -> bytes:
        process = await asyncio.create_subprocess_exec(
            self._executable,
            command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=2)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        return stdout.strip() if process.returncode == 0 else b""

    async def status(self) -> Playback | None:
        status = await self._run("status")
        if status in (b"Playing", b"Paused", b"Stopped"):
            return Playback(status == b"Playing", True, True, True)
        return None

    async def control(self, action: str) -> None:
        command = self._commands.get(action)
        if command is not None:
            await self._run(command)


class _WindowsMedia:
    available = True

    def __init__(self, manager_type, playing_status) -> None:
        self._manager_type = manager_type
        self._playing_status = playing_status

    async def _session(self):
        manager = await self._manager_type.request_async()
        return manager.get_current_session()

    async def status(self) -> Playback | None:
        session = await self._session()
        if session is None:
            return None
        info = session.get_playback_info()
        if info is None or info.controls is None:
            return None
        return Playback(
            info.playback_status == self._playing_status,
            info.controls.is_play_enabled,
            info.controls.is_pause_enabled,
            info.controls.is_next_enabled,
        )

    async def control(self, action: str) -> None:
        if action not in _ACTIONS:
            return
        session = await self._session()
        if session is not None:
            methods = {
                "Play": session.try_play_async,
                "Pause": session.try_pause_async,
                "Next": session.try_skip_next_async,
                "PlayPause": session.try_toggle_play_pause_async,
            }
            await methods[action]()


def media_bridge() -> MediaBridge:
    if sys.platform == "win32":
        try:
            from winrt.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionManager as Manager,
            )
            from winrt.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
            )
        except ImportError:
            return _Unavailable()
        return _WindowsMedia(Manager, Status.PLAYING)
    if sys.platform.startswith("linux"):
        executable = shutil.which("playerctl")
        if executable is not None:
            return _Playerctl(executable)
    return _Unavailable()
