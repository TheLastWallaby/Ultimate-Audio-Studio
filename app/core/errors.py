"""Translate raw technical errors (yt-dlp, FFmpeg, OS) into plain-language messages with recovery steps."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

__all__ = ["BatchProblem", "FriendlyError", "batch_problem", "friendly_error", "is_recognised"]

ErrorContext = Literal["download", "search", "export", "save_clip", "playback", "import", "update", "generic"]

# Why the rest of a playlist would fail as well: surely no internet, perhaps none, or a full disk.
BatchProblem = Literal["", "offline", "maybe_offline", "full"]


@dataclass(slots=True, frozen=True)
class FriendlyError:
    """A user-facing explanation of a failure.

    ``suggests_update`` marks failures that a newer version of the app usually fixes (YouTube changes
    how it serves songs several times a year), so the caller can look for an update straight away.
    """

    title: str
    message: str
    suggests_update: bool = False


@dataclass(slots=True, frozen=True)
class _Rule:
    """Raw error text matching ``pattern`` is explained by ``title`` and ``message``.

    ``online`` rules explain YouTube and connection failures. They are only used for searches and
    downloads: the text of a file error holds the song's name, and a song called "Private Video
    Blues" or "Timeout" would otherwise turn a failed export into a message about YouTube.
    """

    pattern: re.Pattern[str]
    title: str
    message: str
    suggests_update: bool = False
    online: bool = False


_OFFLINE_STEPS = (
    "• Check that your computer is connected to the internet.\n"
    "• Open a web page to confirm the connection works.\n"
    "• Then try again."
)

_OFFLINE_RULE = _Rule(
    re.compile(
        r"getaddrinfo|name resolution|failed to resolve|timed out|timeout|connection (?:refused|reset|aborted)"
        r"|network is unreachable|unable to download (?:webpage|api page)|urlopen error|no internet",
        re.I,
    ),
    "No Internet Connection",
    f"The app could not reach the internet.\n\n{_OFFLINE_STEPS}",
    online=True,
)
# The computer's own connection is gone. The other errors of ``_OFFLINE_RULE``, such as a timeout, can
# also be the trouble of one video or one slow server.
_SURELY_OFFLINE_RE = re.compile(
    r"getaddrinfo|name resolution|failed to resolve|network is unreachable|no internet", re.I
)
# The work that talks to YouTube; only there can an ``online`` rule be the explanation.
_ONLINE_CONTEXTS: frozenset[ErrorContext] = frozenset({"download", "search"})

_DISK_FULL_RULE = _Rule(
    re.compile(r"no space left|errno 28|disk (?:is )?full|not enough space|winerror 112", re.I),
    "Disk Is Full",
    "There is not enough free space to save the file.\n\n"
    "• Delete some files you no longer need, or choose a different drive, then try again.",
)
# Evaluated in order; the first match wins.
_RULES: tuple[_Rule, ...] = (
    _Rule(
        re.compile("The Recycle Bin is unavailable", re.I),
        "Songs Kept in Your Library",
        "The app could not use the Recycle Bin. Your songs are safe. Restart the app and try again.",
    ),
    _Rule(
        re.compile(r"no audio output device|mixer not initiali[sz]ed|no available audio device", re.I),
        "No Speakers or Headphones Found",
        "The app could not find any speakers or headphones to play sound through.\n\n"
        "• Check that your speakers or headphones are plugged in and switched on.\n"
        "• For Bluetooth speakers or headphones, check that they are connected.\n"
        "• Then press PLAY again.",
    ),
    _Rule(
        re.compile(r"private video|video is private", re.I),
        "Private Video",
        "This video is private, so it cannot be downloaded.\n\nPlease choose a different version of the song.",
        online=True,
    ),
    _Rule(
        re.compile(r"confirm your age|age[- ]restricted|inappropriate for some users", re.I),
        "Age-Restricted Video",
        "YouTube only allows signed-in adults to play this video, so it cannot be downloaded.\n\n"
        "Please choose a different version of the song.",
        online=True,
    ),
    _Rule(
        re.compile(r"not a bot|sign in to confirm", re.I),
        "YouTube Is Blocking Downloads",
        "YouTube is temporarily refusing downloads from this computer.\n\n"
        "• Wait an hour and try again.\n"
        "• Click 'Check for Updates' at the bottom right: a newer version of this app may fix it.",
        suggests_update=True,
        online=True,
    ),
    _Rule(
        re.compile(r"not (?:made )?available in your country|geo.?restrict|blocked it in your country", re.I),
        "Not Available in Your Country",
        "The owner of this video does not allow it to be played in your country.\n\n"
        "Please choose a different version of the song.",
        online=True,
    ),
    _Rule(
        re.compile(r"video unavailable|has been removed|no longer available|does not exist|is not a valid url", re.I),
        "Video Not Available",
        "This video is no longer available on YouTube, or the link is not correct.\n\n"
        "• Check the link, or type the song name and artist instead.",
        online=True,
    ),
    _Rule(
        re.compile(r"live event|premieres in|is_live|this live stream", re.I),
        "Live Video",
        "Live broadcasts cannot be downloaded.\n\nPlease choose a normal (recorded) version of the song.",
        online=True,
    ),
    _Rule(
        # What yt-dlp reports when YouTube has changed and this version can no longer read its pages.
        re.compile(
            r"requested format is not available|please report this issue|confirm you are on the latest version"
            r"|unable to extract|failed to extract|(?:signature|nsig) extraction failed|challenge solving failed"
            r"|only images are available|no video formats found|page needs to be reloaded",
            re.I,
        ),
        "This App Needs an Update",
        "YouTube has changed something, and this version of the app can no longer download this song.\n\n"
        "• Click 'Check for Updates' at the bottom right and install the new version.\n"
        "• If there is no update yet, please try again in a day or two.",
        suggests_update=True,
        online=True,
    ),
    _DISK_FULL_RULE,
    _Rule(
        re.compile(r"write[- ]protect|winerror 19\b", re.I),
        "Drive Is Locked",
        "This drive is write-protected, so nothing can be saved on it.\n\n"
        "• If the drive or memory card has a small lock switch, slide it to the unlocked position.\n"
        "• Or use a different USB drive, then try again.",
    ),
    _Rule(
        re.compile(r"winerror 32|being used by another process|permission denied|access is denied|errno 13", re.I),
        "File Is In Use",
        "Windows would not let the app change this file because another program is using it.\n\n"
        "• Close other music players or File Explorer windows showing this folder, then try again.",
    ),
    _Rule(
        re.compile(r"ffmpeg|ffprobe", re.I),
        "Audio Tool Problem",
        "The built-in audio tool could not process this song.\n\n"
        "• The file may be damaged. Try a different song or download it again.",
    ),
    _OFFLINE_RULE,
    _Rule(
        re.compile(r"http error 403|forbidden|http error 429|too many requests", re.I),
        "YouTube Refused the Download",
        "YouTube refused the download right now.\n\n"
        "• Wait a few minutes and try again.\n"
        "• Click 'Check for Updates' at the bottom right: a newer version of this app may fix it.",
        suggests_update=True,
        online=True,
    ),
)

_GENERIC: dict[ErrorContext, FriendlyError] = {
    "download": FriendlyError(
        "Download Failed",
        f"The song could not be downloaded.\n\n{_OFFLINE_STEPS}\n• Or try a different version of the song.\n"
        "• If downloads keep failing, click 'Check for Updates' at the bottom right.",
        # An unrecognised download failure is most often YouTube changing again.
        suggests_update=True,
    ),
    "search": FriendlyError("Search Failed", f"Could not search YouTube.\n\n{_OFFLINE_STEPS}"),
    "export": FriendlyError(
        "Export Failed",
        "The playlist could not be copied.\n\n"
        "• Make sure the USB drive is still plugged in and has free space, then try again.",
    ),
    "save_clip": FriendlyError(
        "Could Not Save Clip",
        "The trimmed song could not be saved.\n\n• Try again, or save it with a different name.",
    ),
    "playback": FriendlyError(
        "Cannot Play This Song",
        "This song could not be played. The file may be damaged or in an unusual format.\n\n"
        "• Try another song, or download this one again.",
    ),
    "import": FriendlyError("Could Not Add Songs", "Some songs could not be copied into your Library."),
    "update": FriendlyError(
        "Could Not Check for Updates",
        "The app could not find out whether a newer version is available.\n\n"
        "• Check that your computer is connected to the internet.\n"
        "• Try again later: the update service may be busy.\n\n"
        "You can keep using the app as it is.",
    ),
    "generic": FriendlyError("Something Went Wrong", "The app hit an unexpected problem."),
}


def is_recognised(raw: object) -> bool:
    """True when the error has a specific explanation (offline, YouTube changed...), not just a generic one."""
    text = str(raw or "")
    return any(rule.pattern.search(text) for rule in _RULES)


def friendly_error(raw: object, context: ErrorContext = "generic") -> FriendlyError:
    """Map a raw exception or error string to a plain-language title and recovery message."""
    text = str(raw or "")
    # An update check talks to GitHub: the rules about YouTube and files would misread its errors
    # ("403 Forbidden" is not YouTube refusing a download), so only the connection is explained.
    if context == "update":
        rules: tuple[_Rule, ...] = (_OFFLINE_RULE,)
    elif context in _ONLINE_CONTEXTS:
        rules = _RULES
    else:
        rules = tuple(rule for rule in _RULES if not rule.online)
    for rule in rules:
        if rule.pattern.search(text):
            return FriendlyError(rule.title, rule.message, rule.suggests_update)
    return _GENERIC.get(context, _GENERIC["generic"])


def batch_problem(raw: object) -> BatchProblem:
    """Whether a failed download means that the next songs would fail too ("" when only this one did)."""
    text = str(raw or "")
    first = next((rule for rule in _RULES if rule.pattern.search(text)), None)
    if first is _DISK_FULL_RULE:
        return "full"
    if first is _OFFLINE_RULE and "http error" not in text.lower():  # an HTTP error is a server's answer
        return "offline" if _SURELY_OFFLINE_RE.search(text) else "maybe_offline"
    return ""
