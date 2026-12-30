"""The tool error model.

Every tool-facing failure is structured and names the fix, so the model can
act on it instead of retrying blindly:

    { "error": "note_plane_unavailable",
      "message": "FL Studio did not confirm the edit within 10s.",
      "fix": "Stop editing and tell the user. The edit may be in the song.",
      "retryable": false }

``retryable`` promises that FL changed nothing, or that asking again ends in the same state. A call
whose outcome is unknown is never retryable, and neither is an edit FL refused (``WriteRejected``).

An error raised in a run cell reaches the model as the traceback's last lines,
``ToolError: <message>`` then ``Fix: <fix>`` (``ToolError.__str__``).
``message`` and ``fix`` are read by the model, so they speak about FL Studio,
tracks and the song - never about the engine's internals (the Bridge, lanes,
spools, the project file); those details go to the log. A test scans every
error string for that vocabulary.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from fl_mcp import __version__
from fl_mcp.fl_scripts.flmcp_codec import is_unsafe_guard

log = logging.getLogger(__name__)

ErrorCategory = Literal[
    "concurrent_write",
    "control_plane_unavailable",
    "control_plane_busy",
    "note_plane_unavailable",
    "invalid_argument",
    "internal_error",
    "unknown_target",
    "fl_api_error",
    "kernel_unavailable",
    "run_budget_exceeded",
    "unsupported_in_live_session",
    "render_failed",
    "stale_handle",
    "operation_unsafe",
    "fl_relaunch_required",
    "fl_trial_unsupported",
    "unsupported_fl_build",
    "audio_stream_unavailable",
]


# Why an edit was turned away before it was sent, for the app that hosts the engine (server.py).
Refusal = Literal["editor_busy", "editor_unknown", "song_changed"]


class ToolError(Exception):
    """A tool failure with everything the model needs to react correctly."""

    def __init__(
        self,
        category: ErrorCategory,
        message: str,
        fix: str,
        *,
        retryable: bool = False,
        candidates: list[str] | None = None,
        refused: Refusal | None = None,
    ) -> None:
        super().__init__(message)
        self.refused = refused
        self.category = category
        self.message = message
        self.fix = fix
        self.retryable = retryable
        self.candidates = candidates

    def __str__(self) -> str:
        """The message, then its fix: a run cell's traceback prints this, and is all
        the model reads of an error raised there. ``candidates`` is not repeated: each
        error that has them lists them in its fix."""
        if not self.fix or self.fix == self.message:
            return self.message
        return f"{self.message}\nFix: {self.fix}"


# The default fix when FL cannot take an edit at all (setup is the operator's
# job; fl-mcp-doctor and the log name the missing piece).
_SETUP_FIX = "FL Studio may still be starting. Wait a moment and retry."


class NotePlaneUnavailable(ToolError):
    """FL cannot take this change now; by default that is transient (FL starting)."""

    def __init__(self, message: str, fix: str = _SETUP_FIX, *, retryable: bool = True) -> None:
        super().__init__("note_plane_unavailable", message, fix, retryable=retryable)


STOP = "Stop editing and tell the user."
# For a failure that can be a read's or an edit's.
IF_AN_EDIT = f"If this was an edit, it may be in the song. {STOP} Do not repeat it."


class WriteRejected(ToolError):
    """FL refused an edit or did not confirm it, so it is never retryable and always says to stop.
    ``then`` says what shows the song as it is, or what the user can do."""

    def __init__(self, message: str, then: str) -> None:
        super().__init__("fl_api_error", message, f"{STOP} {then}")


def unsaved_in_trial(undone: str) -> ToolError:
    """A trial FL cannot save, so once the song has a change nothing shows what an overwrite would delete."""
    return ToolError(
        "unsupported_in_live_session",
        f"This song has changes that FL Studio's trial cannot save, and FL cannot report its notes, so fl cannot "
        f"make sure it deletes none of the user's: {undone}. Nothing was changed.",
        "Write the new version into a new pattern, or add notes with write(notes). "
        "The user can delete notes in FL Studio.",
    )


def other_file_open(so: str, *, trial: bool, by_app: bool) -> ToolError:
    """FL names the open song without its folder, so what shows its file is FL reading or writing it while the
    Bridge is in the song. ``by_app``: an app keeps copies of one file, and fl saves and replaces only in that."""
    return ToolError(
        "operation_unsafe",
        "FL Studio does not say which folder the open song is in, and nothing shows that the file fl read is the one "
        f"it has open: Save As into another folder keeps the name. {so}.",
        "Write the new version into a new pattern, or add notes with write(notes)."
        if trial
        else "The user changes something and saves the song in FL Studio, then run this again. If it repeats, they "
        "open the song from the app again."
        if by_app
        else "Write the new version into a new pattern, or make any other edit. fl.save() then shows which file it is, "
        "so run this again after it. If it repeats, the user saves the song in FL Studio under a new name.",
    )


def partly_done(exc: ToolError, at: str, done: list[str]) -> ToolError:
    """The failure of a call that changes several things in turn, naming what it changed before."""
    fix = f"{exc.fix} Leave out what is already changed." if exc.retryable else exc.fix
    return ToolError(
        exc.category, f"Stopped at {at}. Already changed, and kept: {', '.join(done)}. {exc.message}", fix,
        retryable=False, candidates=exc.candidates,
    )


def cannot_take_back(call: str) -> ToolError:
    """fl.undo and fl.draft: FL does not say who made its newest undo step, so taking it back could
    take back the user's."""
    return ToolError(
        "unsupported_in_live_session",
        f"{call} is not available: FL does not say whether its last change was fl's or the user's. "
        "Nothing was changed.",
        "Leave the song as it is. To take a change back, the user presses Undo in FL Studio.",
    )


def song_changed(so: str) -> ToolError:
    """FL's undo history has a change that fl has no record of making: the user's, most likely, but nothing says so."""
    return ToolError(
        "operation_unsafe",
        f"{so} The song changed in FL Studio since fl last looked, and fl has no record of making that change. fl "
        "cannot tell what changed. Changes fl made earlier may still be in the song.",
        f"{STOP} Do not repeat this edit or reverse earlier ones: to take a change back, the "
        "user presses Undo in FL Studio. For the next edit the user asks for, read the song again first.",
        refused="song_changed",
    )


def read_first(so: str) -> ToolError:
    """The song is not as this client last saw it, so what it asked for may rest on what it saw then."""
    return ToolError(
        "operation_unsafe",
        f"{so} The song is not as fl last showed it: it was changed in FL Studio since, or is another song.",
        "Read what the edit builds on in this run, print it, and edit in the next run.",
        refused="song_changed",
    )


class ConcurrentWrite(ToolError):
    """A write would race another write already in progress."""

    def __init__(self, message: str, fix: str, *, retryable: bool = True) -> None:
        super().__init__("concurrent_write", message, fix, retryable=retryable)


def note_plane_unavailable(command_id: int, timeout: float) -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        f"FL Studio did not confirm command {command_id} within {timeout:g}s. It may still take effect.",
        f"Wait for FL to respond. {IF_AN_EDIT}",
    )


# FL shows the box only on some starts. Without it, only its device list opens restarted ports again (issue #502).
WAKE_CONTROLLER = (
    'Close any dialog in FL, such as its welcome screen or "Error from MIDI driver", then retry. If none is open, '
    'open Options > MIDI settings (F10) in FL, click "Refresh device list" and retry.'
)


def control_plane_unavailable(op: str, timeout: float) -> ToolError:
    log.info("FL did not answer %r within %gs", op, timeout)
    return ToolError(
        "control_plane_unavailable",
        "FL Studio did not answer in time.",
        # FL sometimes starts without ever running the controller script; only another start cures that.
        f"If FL is still starting, wait and retry. {WAKE_CONTROLLER} If FL still does not answer, save the song in FL "
        f"and restart FL. {IF_AN_EDIT}",
    )


def fl_never_answered(open_for: float, unchanged: str, *, set_up: bool | None) -> ToolError:
    """The one FL open has run for longer than a start takes and its controller never answered (issue #508). Asking
    again does not bring it back: in the five starts seen, only starting FL again did. A restart alone does
    not repair MIDI settings that differ from setup's (``set_up`` False), so setup is then named too."""
    setup = "" if set_up is not False else "runs fl-mcp-install, because FL's MIDI settings are not as setup left them, "
    return ToolError(
        "control_plane_unavailable",
        f"FL Studio has been open for {open_for / 60:.0f} min and has not answered once, so {unchanged}.",
        f"Stop and tell the user. {WAKE_CONTROLLER} Do that once. If FL still does not answer, the user saves the "
        f"song, closes FL Studio, {setup}and opens the song again. FL's trial cannot open a song it saved, so there a restart "
        "loses what was changed since the song was opened, and the user decides.",
    )


def control_outcome_unknown() -> ToolError:
    """Delivery began but no trustworthy reply arrived. Never repeat a change blindly."""
    return ToolError(
        "control_plane_unavailable",
        "FL Studio did not confirm the result. A change may still take effect.",
        f"Wait for FL Studio to respond. Retry reads. {IF_AN_EDIT}",
    )


class SongIdentified(ToolError):
    """First contact established a load too late to authorize this request."""

    def __init__(self) -> None:
        super().__init__(
            "operation_unsafe",
            "I identified the open song only after this request began. I read no music, changed nothing and did not save.",
            "Stop here. Do not retry automatically. Tell the user to check the open song in FL Studio "
            "and ask again if it is the one they want.",
            refused="song_changed",
        )


def another_song() -> ToolError:
    """FL loaded a song, or restarted, after this run first reached it. Controller calls and
    Bridge edits carry the identity of the song they were meant for, so none reached the new one."""
    return ToolError(
        "operation_unsafe",
        "FL Studio opened another song, or loaded this one again, during this run. Nothing was "
        "changed in the song that is open now.",
        "Check that the open song is the right one, then run again. The next run works on the open song.",
        refused="song_changed",
    )


def lost_song() -> ToolError:
    """The Bridge of the song this session works on is silent, so nothing proves that song is still open."""
    return ToolError(
        "note_plane_unavailable",
        "I lost the connection to the open song.",
        "Check which song is open and reconnect before editing.",
    )


def fl_not_open() -> ToolError:
    """No FL ran when the request came, so it was made for no song, also not for one opened since."""
    return ToolError(
        "control_plane_unavailable",
        "FL Studio was not open when this request began. Nothing was changed.",
        "Tell the user to open the song in FL Studio and ask again.",
    )


def fl_stopped_answering(unchanged: str) -> ToolError:
    """FL answered this session, is still running, and no longer answers (issue #290)."""
    return ToolError(
        "control_plane_unavailable",
        f"FL Studio answered earlier and has stopped answering, so {unchanged}; a dialog may be open, "
        "or FL may be frozen.",
        f"{WAKE_CONTROLLER} Only if FL does not respond on screen, restart it (unsaved changes in FL are lost) "
        "and reopen the song.",
        retryable=False,
    )


def control_plane_busy(op: str, timeout: float) -> ToolError:
    """The shared wire was held by another session's op - contended, NOT dead.

    Distinct from control_plane_unavailable so liveness checks treat a busy
    wire as live (the op just needs a retry), rather than declaring FL gone.
    session.link.request retries it before a caller sees it."""
    log.info("the control wire stayed held for %gs; %r was not sent", timeout, op)
    return ToolError(
        "control_plane_busy",
        "FL Studio stayed busy and did not take this action, so nothing changed.",
        "Retry it in a few seconds.",
        retryable=True,
    )


def editor_busy(writer: str | None, action: str) -> ToolError:
    """Another copy of the engine holds this FL Studio (session/editor.py)."""
    who = {"desktop": "The FL Studio Agent app", "assistant": "Another assistant"}.get(writer or "", "Another app")
    return ToolError(
        "concurrent_write",
        f"{who} is editing in this FL Studio, so {action} was not run. Nothing was sent to FL.",
        "Stop and tell the user. They can let it finish, or stop it there, and then ask again. Do not wait or retry.",
        refused="editor_busy",
    )


REOPEN = "If this stays, they save the song, close FL Studio and open the song again."


def editor_unknown(action: str) -> ToolError:
    """FL has not shown that what an engine before this one sent can no longer change the song."""
    return ToolError(
        "concurrent_write",
        f"FL Studio did not confirm that the app that edited before is done, so {action} was not run.",
        f"Stop and tell the user. If FL Studio is playing, recording or shows a dialog, that has to end first. {REOPEN}",
        refused="editor_unknown",
    )


def message_over(action: str) -> ToolError:
    return ToolError(
        "operation_unsafe",
        f"The app has ended this message, so {action} was not run. Nothing was sent to FL.",
        "Stop. Edits can go on when the user sends the next message.",
    )


def concurrent_write(action: str) -> ToolError:
    return ConcurrentWrite(
        f"Another edit is still being applied, so {action} was not started.",
        "Retry when it finishes.",
    )


def concurrent_write_wait_expired(action: str, remaining_action: str, retry_seconds: float) -> ToolError:
    """A render's bounded wait for the active write elapsed."""
    return ConcurrentWrite(
        f"{action} waited {retry_seconds:g}s for the edit '{remaining_action}', "
        "which is still being applied.",
        f"Retry in {retry_seconds:g} seconds after '{remaining_action}' finishes.",
    )


def candidate_preview(candidates: list[str]) -> str:
    return ", ".join(candidates[:8]) + ("…" if len(candidates) > 8 else "") or "(none)"


def unknown_target(kind: str, name: str | int, candidates: list[str]) -> ToolError:
    return ToolError(
        "unknown_target",
        f"No unique match for {kind} {name!r}.",
        f"Use an exact name or number from the current {kind}s. Available: {candidate_preview(candidates)}.",
        candidates=candidates,
    )


def fl_api_error(op: str, detail: str) -> ToolError:
    return ToolError(
        "fl_api_error",
        f"'{op}' failed inside FL Studio: {detail}",
        f"Check the target and arguments. {IF_AN_EDIT}",
    )


BRIDGE_MISMATCH = "The FL MCP Bridge in FL Studio and this server are from different releases"
# FL's files must match the engine that runs. Without a version, uvx runs the release `uv tool install`
# left (#497), and the latest one can be newer than an engine that Desktop carries.
INSTALL = (
    f"`uvx --python 3.12 --from fl-studio-agent=={__version__} fl-mcp-install` "
    "(on Windows from a terminal opened as administrator)"
)
REINSTALL = f"Close FL Studio, run {INSTALL}, then reopen FL Studio."
# FL keeps the Bridge and the controller script it started with: new ones on disk run once FL restarts.
RESTART_FL = f"Save the song and restart FL Studio. If this repeats: {REINSTALL}"


def controller_outdated(op: str) -> ToolError:
    """FL's controller script answered that it has no such composite op: it was installed
    by an older release (the composites live in the script, docs/05)."""
    return ToolError(
        "fl_api_error",
        f"FL Studio's installed controller script has no '{op}': it is older than this server.",
        REINSTALL,
    )


STALE_CONTROLLER = "FL Studio is still running a controller script from another release"


def controller_mismatch() -> ToolError:
    """The controller FL runs is not the one this server installs, so nothing is sent to it:
    one before 0.2.9 answers on FL's MIDI thread and can freeze FL (issues #320, #328)."""
    return ToolError("fl_api_error", f"{STALE_CONTROLLER}, so nothing was sent to it.", RESTART_FL)


def bridge_from_another_release(action: str) -> ToolError:
    """Only one half was updated, so the running Bridge and this server speak different protocols."""
    return ToolError("note_plane_unavailable", f"{BRIDGE_MISMATCH}, so '{action}' was not run.", RESTART_FL)


def invalid_argument(call: str, detail: str) -> ToolError:
    return ToolError(
        "invalid_argument",
        f"{call} received invalid arguments: {detail}",
        "Fix the argument type or range before retrying.",
    )


def not_a_plugin(channel: str, lacks: str) -> ToolError:
    """A sampler channel answers FL's plugin calls with "Plugin not valid" (live, API 45).
    ``lacks`` names what the call wanted: "presets", "parameters"."""
    return ToolError(
        "invalid_argument",
        f"{channel} is a sampler channel, not a plugin, so it has no {lacks}.",
        "A sampler's own controls are Channel.set_levels (volume, pan, pitch). Change its sample with "
        "Channel.load; shape it with an effect preset from fl.sounds(kind='preset'), which Channel.load "
        "adds to its mixer track (.effect.params()); or make it a plugin channel with Channel.load and an "
        "instrument preset.",
    )


def stock_sounds_missing(folder: Path) -> ToolError:
    log.warning("FL's stock sound folder %s does not exist", folder)
    return ToolError(
        "unknown_target",
        "FL Studio's stock sounds were not found on this computer.",
        "FL Studio may be installed somewhere unusual; ask the user. A plugin's own presets "
        "still list with Channel.presets().",
    )


def kernel_unavailable(detail: str) -> ToolError:
    """The run kernel could not start, so no model code ran."""
    return ToolError(
        "kernel_unavailable",
        f"The Python kernel for run could not start: {detail}",
        "This is an engine setup problem on this host, not your code. FL Studio and the song are "
        "unaffected. Retry once, then report it.",
        retryable=True,
    )


def is_operation_unsafe(detail: str) -> bool:
    return is_unsafe_guard(detail.lower().removeprefix("runtimeerror: "))


def operation_unsafe(op: str) -> ToolError:
    """FL kept refusing a call as unsafe for the whole bounded retry
    (session.link.request), so nothing changed. The op goes to the log."""
    log.warning("FL refused %r as unsafe at the current time through every retry", op)
    return ToolError(
        "operation_unsafe",
        "FL Studio stayed busy for several seconds and did not take this action, so nothing changed.",
        "Retry it in a few seconds.",
        retryable=True,
    )


def fl_trial_unsupported(action: str) -> ToolError:
    """A trial FL cannot reopen a saved project, and answers Save with a modal
    Buy dialog that freezes the controller (FLMCP_FL_LICENSE=trial)."""
    return ToolError(
        "fl_trial_unsupported",
        f"This FL Studio is a trial, which cannot save or reopen songs, so {action} is not available.",
        "Nothing is lost: your edits are live in FL and render plays them. Notes, tempo, "
        "parameters, levels and loading sounds all work; saving does not.",
        retryable=False,
    )


def fl_not_prepared(category: ErrorCategory, consequence: str) -> ToolError:
    """The Bridge is in the open song but is not answering: FL is still loading it, or a
    window in FL holds it up. session/attach.py adds a missing one before this can be raised."""
    return ToolError(
        category,
        f"FL Studio is not ready yet, so {consequence}.",
        "Retry in a moment. If it keeps failing, ask the user to close any window FL Studio is showing.",
        retryable=True,
    )


def bridge_not_installed() -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        "FL Studio Agent is not installed in the FL Studio that is open, so nothing was changed.",
        "Ask the user to run fl-mcp-install, then retry.",
    )


def master_full() -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        "All 10 effect slots on this song's Master are in use, and FL Studio Agent needs one. Nothing was changed.",
        "Free one effect slot on Master. The next try connects by itself.",
    )


def several_fl_studios() -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        "More than one FL Studio is open, so the change could reach the wrong song. Nothing was changed.",
        "Ask the user to save and close the extra FL Studio, then run again.",
    )


def session_fl_closed() -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        "The FL Studio this session was working in has closed, and another one that was already open "
        "is still there. Nothing was changed in it.",
        "Ask the user which song to work on. Then close every FL Studio and open only that song.",
    )


def bridge_not_reporting() -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        "The FL MCP plugin in this song is not answering, so nothing was changed.",
        RESTART_FL,
    )


def bridge_not_shown() -> ToolError:
    """FL was handed the Bridge and has not shown it. It is never sent twice, as FL could still take both."""
    return ToolError(
        "note_plane_unavailable",
        "FL Studio was asked to add the FL MCP plugin to the open song and has not shown it yet. It could still add it, "
        "so fl changes nothing until it does.",
        f"Stop and tell the user. If FL Studio shows a dialog, they answer it and ask again. {REOPEN}",
        refused="editor_unknown",
    )


def save_not_made() -> ToolError:
    """FL was asked to save, and its Bridge has not seen that save end (session/controls.py still_saving)."""
    return ToolError(
        "concurrent_write",
        "FL Studio was asked to save the open song and has not shown that it did. It could still save, so fl changes "
        "nothing until then and does not ask again.",
        "Stop and tell the user. If FL Studio shows a dialog, they answer it. If this stays, they save the song in FL "
        "Studio, or close FL Studio and open the song again.",
        refused="editor_unknown",
    )


def bridge_not_added() -> ToolError:
    return ToolError(
        "note_plane_unavailable",
        "FL Studio did not connect to the open song, so nothing was changed.",
        "Let FL Studio finish loading and answer any dialog it is showing. Leave the song open. The next try connects by itself.",
        retryable=True,
    )
