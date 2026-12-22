"""Step 1 YouTube box: search, single and playlist downloads, progress and cancel."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.config import YOUTUBE_RE, ffmpeg_path
from app.core.errors import batch_problem, friendly_error, is_recognised
from app.models import SearchResult
from app.ui import dialogs
from app.ui.error_dialog import show_friendly_error
from app.ui.features.base import NEW_SONG_ROW_BG, AppBase
from app.ui.search_dialog import SearchChoiceDialog

# A search result longer than this is confirmed before it is downloaded: it is an album, a mix or a
# "10 hours of..." video far more often than one song.
LONG_DOWNLOAD_SEC = 20 * 60
DOWNLOAD_BUTTON_TEXT = "⬇ Download MP3"
# The button while one song is being downloaded: the next one can be chosen meanwhile.
DOWNLOAD_ANOTHER_TEXT = "⬇ Download Another Song"


@dataclass(slots=True, frozen=True)
class QueuedSong:
    """A song that was chosen while another was being downloaded; its turn comes after that one."""

    url: str
    title: str | None = None


@dataclass(slots=True)
class DownloadQueue:
    """The songs waiting for their turn, and the ones of this run that could not be downloaded."""

    waiting: list[QueuedSong] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (title, raw error)


def _length_in_words(seconds: float) -> str:
    """A length the way people say it: "25 minutes", "1 hour 5 minutes", "10 hours"."""
    hours, minutes = divmod(round(seconds / 60), 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes or not hours:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return " ".join(parts)


def _failed_songs(failures: Sequence[tuple[str, str]], limit: int = 8) -> str:
    """Bullet list of songs that could not be downloaded, each with a short reason."""
    lines = [f"• {title[:60]} — {friendly_error(err, 'download').title}" for title, err in failures[:limit]]
    if len(failures) > limit:
        lines.append(f"... and {len(failures) - limit} more.")
    return "\n".join(lines)


class DownloadMixin(AppBase):
    """Step 1 YouTube box: search, single and playlist downloads, progress and cancel."""

    # True when a search preview paused the user's music; it plays on once the results window closes.
    _resume_after_search = False
    # What the Download button says while a search or a playlist check is running ("" when none is).
    _searching = ""
    # What is being downloaded right now. A playlist takes the YouTube box for itself; while a
    # single song is downloaded, more songs can be chosen, and they wait in ``_download_queue``.
    _download_kind: Literal["", "song", "playlist"] = ""
    _download_queue: DownloadQueue
    # The song being downloaded, as it is named in messages.
    _downloading_title = ""
    # What the box held when the running download started: only that text is cleared afterwards,
    # never the next song that was typed in meanwhile.
    _box_text_at_start: str | None = None

    def _queue(self) -> DownloadQueue:
        """The download queue of this window (made when it is first needed)."""
        queue: DownloadQueue | None = vars(self).get("_download_queue")
        if queue is None:
            queue = self._download_queue = DownloadQueue()
        return queue

    def paste_youtube_link(self) -> None:
        try:
            txt = self.root.clipboard_get().strip()
            self.entry_url.delete(0, tk.END)
            self.entry_url.insert(0, txt)
            if YOUTUBE_RE.search(txt):
                self.set_status("YouTube link pasted! Click 'Download MP3' to get the song.")
            else:
                self.set_status("Text pasted into download field.")
        except Exception:
            self.set_status("Clipboard is empty or does not contain text.")

    def _on_url_focus(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        try:
            txt = self.root.clipboard_get().strip()
            if YOUTUBE_RE.search(txt) and not self.entry_url.get().strip():
                self.entry_url.delete(0, tk.END)
                self.entry_url.insert(0, txt)
                self.set_status("Detected YouTube link from clipboard! Click 'Download MP3'.")
        except Exception:
            pass

    def cancel_download(self) -> None:
        # The stopped job may take a moment to wind down; the controller drops anything it reports
        # after a newer job starts, so the Download button can be offered again straight away.
        was_downloading = self.download_ctrl.is_downloading
        queue = self._queue()
        dropped = len(queue.waiting)
        queue.waiting.clear()
        queue.failed.clear()
        self.download_ctrl.cancel()
        self._reset_download_ui()
        text = "Download stopped." if was_downloading else "Search stopped."
        if dropped:
            text += f" The {dropped} song(s) that were waiting were not downloaded."
        self.set_busy(False, text)

    def _reset_download_ui(self) -> None:
        """Return the YouTube box to its idle state (Download enabled, Stop disabled, no progress)."""
        self._searching = ""
        self._download_kind = ""
        self._show_download_controls()

    def _show_download_controls(self) -> None:
        """Set the YouTube box's buttons and progress bar to match what is running now."""
        if self._searching:
            text, usable = self._searching, False
        elif self._download_kind == "playlist":
            text, usable = "Downloading...", False
        elif self._download_kind == "song":
            text, usable = DOWNLOAD_ANOTHER_TEXT, True
        else:
            text, usable = DOWNLOAD_BUTTON_TEXT, True
        self.btn_download.config(text=text, state=tk.NORMAL if usable else tk.DISABLED)
        self.btn_cancel_dl.config(state=tk.NORMAL if (self._searching or self._download_kind) else tk.DISABLED)
        if not self._download_kind:
            self.prog_download.pack_forget()
            self.lbl_dl_metrics.pack_forget()

    def _search_finished(self) -> None:
        """A search or playlist check has ended; a download that runs meanwhile keeps its controls."""
        self._searching = ""
        self._show_download_controls()

    def _download_finished(self) -> None:
        """The running download has ended, one way or another."""
        self._download_kind = ""
        self._show_download_controls()

    def _update_download_progress(self, pct: float, speed: str = "", eta: str = "", finished: bool = False) -> None:
        if finished:
            self.prog_download["value"] = 100
            self.lbl_dl_metrics.config(text="Converting to MP3 & embedding cover art...")
        else:
            self.prog_download["value"] = pct
            parts = [f"{pct:.1f}%"]
            if speed:
                parts.append(speed)
            if eta:
                parts.append(f"ETA {eta}")
            self.lbl_dl_metrics.config(text=" • ".join(parts))

    def start_download(self) -> None:
        """Download MP3 button, and Enter in the box: search for the typed song, or download the pasted link.

        While one song is being downloaded, the next can be chosen: it waits for its turn.
        """
        if str(self.btn_download.cget("state")) == tk.DISABLED:
            # Enter in the box does not look at the button. A second search would open a second
            # list of results, and a playlist that is being downloaded keeps the box to itself.
            self.set_status("Still working on the last one. Please wait until it has finished.", icon="⏳")
            return
        query = self.entry_url.get().strip()
        if not query:
            dialogs.show_warning(self.root, "Nothing to Download", "Type a song name or paste a YouTube link first.")
            return
        if not Path(ffmpeg_path).exists():
            dialogs.show_warning(self.root, "Cannot Download", "ffmpeg.exe is missing, so audio cannot be converted.")
            return

        target_url, is_search = self.download_ctrl.resolve_query(query)
        if not is_search:
            if self.download_ctrl.is_playlist(target_url):
                if self._download_kind:
                    # Checking a playlist would stop the song that is being downloaded.
                    self.set_status(
                        "A whole playlist can be downloaded once the current download has finished.", icon="⏳"
                    )
                    return
                self._check_playlist(target_url)
                return
            # Direct URL: no search dialog
            self._download_or_queue(target_url)
            return

        # Search query: fetch matching options first and let user select
        self._searching = "Searching..."
        self._show_download_controls()
        self.set_busy(True, f'Searching YouTube for "{query}"...')

        self.download_ctrl.start_search(
            query,
            6,
            on_success=lambda results: self._safe_after(0, self._handle_search_results, query, results),
            on_error=lambda err: self._safe_after(0, self._handle_search_error, err),
        )

    def _check_playlist(self, url: str) -> None:
        """Read the playlist first, so the question can say how many songs it would download."""
        self._searching = "Checking..."
        self._show_download_controls()
        self.set_busy(True, "Checking the YouTube playlist...")
        self.download_ctrl.probe_playlist(
            url, on_done=lambda info, error: self._safe_after(0, self._on_playlist_checked, url, info, error)
        )

    def _on_playlist_checked(self, url: str, info: dict[str, Any] | None, error: str | None = None) -> None:
        """Offer the playlist's songs, or explain why it could not be read (offline, YouTube changed...)."""
        self._search_finished()
        self.set_busy(False)
        if error and is_recognised(error):
            # Being offline is not "private or empty": say what is wrong, and look for a fix.
            self.set_status("The YouTube playlist could not be read.", icon="⚠️")
            self._look_for_update_after_failure([error])
            show_friendly_error(self.root, error, "download")
            self._offer_ready_update([error])
            return
        single_ok = self.download_ctrl.has_video(url)
        if not info or not info.get("entries"):
            if single_ok and dialogs.ask_yes_no(
                self.root,
                "Playlist Could Not Be Read",
                "This link belongs to a YouTube playlist, but its list of songs could not be read "
                "(it may be private or empty).",
                yes="Download just this song",
                no="Cancel",
                icon=dialogs.ICON_WARNING,
            ):
                self._start_download_url(url)
            elif not single_ok:
                show_friendly_error(self.root, "Could not find any downloadable tracks in playlist.", "download")
            return

        count = int(info.get("count") or len(info["entries"]))
        title = str(info.get("title") or "YouTube Playlist")
        note = "\n\nThis may take a while; you can keep using the app meanwhile." if count > 25 else ""
        buttons = [dialogs.DialogButton(f"Download all {count} songs", "all", "primary")]
        if single_ok:
            buttons.append(dialogs.DialogButton("Just this one song", "one"))
        buttons.append(dialogs.DialogButton("Cancel", "cancel"))
        choice = dialogs.ask_choice(
            self.root,
            "YouTube Playlist",
            f'This link is the playlist "{title}" with {count} songs.{note}',
            buttons,
            cancel_value="cancel",
        )
        if choice == "all":
            self._start_playlist_download(url, info)
        elif choice == "one":
            self._start_download_url(url)
        else:
            self.set_status("Ready")

    def _start_playlist_download(self, url: str, probed: dict[str, Any] | None = None) -> None:
        """Download every song of a YouTube playlist, one after the other, with one report at the end."""
        self._download_kind = "playlist"
        self._box_text_at_start = self.entry_url.get()
        self._show_download_controls()
        self.set_busy(True, "Scanning playlist tracks...")
        self.prog_download.pack(fill=tk.X, pady=(4, 2))
        self.prog_download["value"] = 0
        self.lbl_dl_metrics.pack(fill=tk.X)
        self.lbl_dl_metrics.config(text="Fetching playlist info...")
        failures: list[tuple[str, str]] = []
        duplicates: list[str] = []

        def _on_probed(title: str, total: int) -> None:
            self._safe_after(0, self.set_status, f"Starting batch download of {total} tracks from '{title}'...")

        def _on_start(idx: int, tot: int, track_title: str) -> None:
            def _ui() -> None:
                self.set_status(f"Downloading [{idx}/{tot}]: {track_title}", icon="⬇")
                self.lbl_dl_metrics.config(text=f"Track {idx}/{tot}: {track_title[:35]}")

            self._safe_after(0, _ui)

        def _on_prog(idx: int, tot: int, pct: float, speed: str, eta: str) -> None:
            def _ui() -> None:
                self.prog_download["value"] = ((idx - 1) + (pct / 100.0)) / max(tot, 1) * 100.0
                parts = [f"Track {idx}/{tot}"]
                if speed:
                    parts.append(speed)
                if eta:
                    parts.append(f"ETA {eta}")
                self.lbl_dl_metrics.config(text=" • ".join(parts))

            self._safe_after(0, _ui)

        def _on_fin(_idx: int, _tot: int, fname: str) -> None:
            self._safe_after(0, self._show_downloaded_track, fname)

        def _on_failed(_idx: int, _tot: int, track_title: str, err: str) -> None:
            failures.append((track_title, err))

        def _on_duplicate(_idx: int, _tot: int, name: str) -> None:
            duplicates.append(name)

        self.download_ctrl.start_playlist(
            url,
            self.library_folder,
            on_probed=_on_probed,
            on_track_start=_on_start,
            on_track_progress=_on_prog,
            on_track_finished=_on_fin,
            on_track_failed=_on_failed,
            on_track_duplicate=_on_duplicate,
            on_batch_complete=lambda files, tot: self._safe_after(
                0, self._playlist_download_success, files, tot, list(failures), len(duplicates)
            ),
            on_batch_stopped=lambda files, tot, err: self._safe_after(
                0, self._playlist_download_stopped, files, tot, err, list(failures), len(duplicates)
            ),
            on_cancelled=lambda: self._safe_after(0, self._download_cancelled),
            on_error=lambda err: self._safe_after(0, self._download_error, err),
            probed=probed,
        )

    def _show_downloaded_track(self, filename: str) -> None:
        """Add one finished playlist song to the Library list, tinted green, leaving the user's view alone.

        Selecting it would take the selection away from a song the user had clicked, so Add to
        Playlist or Delete could act on the new song instead.
        """
        self._fresh_songs.add(filename)
        self.refresh_library(preserve_view=True)

    def _playlist_download_stopped(
        self, downloaded_files: list[str], total: int, err: str, failures: list[tuple[str, str]], already_there: int
    ) -> None:
        """Say why a playlist download ended early (no internet, full disk) and how to get the rest.

        The link stays in the box, so that the rest is one click away once the problem is solved.
        """
        self._download_finished()
        self.set_busy(False)
        self.refresh_library(preserve_view=True)
        count = len(downloaded_files)
        full = batch_problem(err) == "full"
        reason = "this computer's disk is full" if full else "the internet connection was lost"
        self.set_status(f"Playlist download stopped: {count} of {total} songs saved to Library.", icon="⚠️")
        parts = [f"The download stopped because {reason}. {count} of {total} songs were saved to your Library."]
        if already_there:
            parts.append(f"{already_there} song(s) were already in your Library.")
        if failures:
            parts.append(f"These {len(failures)} song(s) could not be downloaded:\n{_failed_songs(failures)}")
        first_step = (
            "• Empty the Recycle Bin, or delete files you no longer need."
            if full
            else "• Check that your computer is connected to the internet."
        )
        parts.append(
            f"{first_step}\n"
            "• Then download the same playlist again to get the rest. "
            "Songs that are already in your Library are not added twice."
        )
        dialogs.show_warning(self.root, "Playlist Download Stopped", "\n\n".join(parts))

    def _playlist_download_success(
        self,
        downloaded_files: list[str],
        total: int,
        failures: list[tuple[str, str]] | None = None,
        already_there: int = 0,
    ) -> None:
        """Report a finished playlist download truthfully: what was saved, skipped, and could not be.

        ``already_there`` songs were in the Library before and were not added a second time.
        """
        self._clear_box_if_unchanged()
        self._download_finished()
        self.set_busy(False)
        self.refresh_library(preserve_view=True)
        count = len(downloaded_files)
        had = (
            f" {already_there} song(s) were already in your Library and were not added again." if already_there else ""
        )
        if not failures:
            if not already_there:
                done = f"all {count} songs are now in your Library, marked in green."
            elif count:
                done = f"{count} new song(s) are now in your Library, marked in green.{had}"
            else:
                done = f"all {already_there} songs were already in your Library, so nothing was added."
            self.notify_success(f"Playlist download complete: {done}")
            return
        self.set_status(f"Playlist download finished: {count} of {total} songs saved to Library.{had}", icon="⚠️")
        self._look_for_update_after_failure([err for _title, err in failures])
        dialogs.show_warning(
            self.root,
            "Some Songs Could Not Be Downloaded",
            f"{count} of {total} songs were saved to your Library.{had}\n\n"
            f"These {len(failures)} song(s) could not be downloaded:\n{_failed_songs(failures)}\n\n"
            "You can try them again later, or search for a different version of each song.",
        )
        self._offer_ready_update([err for _title, err in failures])

    def _handle_search_results(self, query: str, results: list[SearchResult]) -> None:
        """Show the versions that were found, to choose the one to download."""
        self._search_finished()
        self.set_busy(False)
        if not results:
            dialogs.show_info(
                self.root,
                "No Matches Found",
                f'No results found on YouTube for "{query}".\n\n'
                "Try including both the artist and song title, or paste a direct YouTube link.",
            )
            return

        self._resume_after_search = False
        SearchChoiceDialog(
            self.root,
            query,
            results,
            on_select=self._search_result_chosen,
            on_cancel=self._search_cancelled,
            audio_engine=self.audio_engine,
            on_preview_play=self._on_search_preview_play,
        )

    def _on_search_preview_play(self) -> None:
        """Pause main playback when a search preview starts; the preview replaces the mixer's track,
        so resuming must reload the song at the paused position."""
        if (self.is_playing_main or self.is_playing_playlist) and not self.is_paused:
            self.pause_audio()
            self._resume_after_search = True
        self.playback_ctrl.mark_mixer_taken()

    def _resume_after_search_preview(self) -> None:
        """Carry on with the music that a search preview paused (music the user paused stays paused)."""
        resume, self._resume_after_search = self._resume_after_search, False
        if resume and self.is_paused and self.selected_file_path:
            self.pause_audio()  # on a paused song this resumes it

    def _search_cancelled(self) -> None:
        """The results window was closed without choosing a song."""
        self._resume_after_search_preview()
        # The status of a song that is being downloaded meanwhile stays.
        if not (self.is_playing_main or self.is_playing_playlist or self._download_kind):
            self.set_status("Ready")

    def _search_result_chosen(self, item: SearchResult) -> None:
        """Download the chosen search result, asking first when it is far longer than a song."""
        self._resume_after_search_preview()
        seconds = float(item.duration_sec or 0.0)
        if seconds > LONG_DOWNLOAD_SEC and not dialogs.ask_yes_no(
            self.root,
            "This Is a Long Recording",
            f"'{item.title}' is {_length_in_words(seconds)} long, so it is probably a whole album, a mix "
            "or a concert rather than one song.\n\n"
            "It takes much longer to download and uses more disk space.",
            yes="Download it anyway",
            no="Cancel",
            default_yes=False,
            icon=dialogs.ICON_WARNING,
        ):
            self.set_status("Nothing was downloaded. Search again to choose a different version.")
            return
        self._download_or_queue(item.url, item.title)

    def _handle_search_error(self, err: str) -> None:
        """Explain a failed search, and look for a fix when a newer version is the likely cure."""
        self._search_finished()
        self.set_busy(False, "Search failed.")
        self._look_for_update_after_failure([err])
        show_friendly_error(self.root, err, "search")
        self._offer_ready_update([err])

    def _download_or_queue(self, url: str, title: str | None = None) -> None:
        """Download the song now, or after the one that is being downloaded."""
        if not self._download_kind:
            self._start_download_url(url, title)
            return
        waiting = self._queue().waiting
        waiting.append(QueuedSong(url, title))
        self.entry_url.delete(0, tk.END)  # it is taken care of: the box is free for the next song
        name = f"'{title}'" if title else "The song"
        self.set_status(
            f"{name} will be downloaded after the current song ({len(waiting)} waiting). "
            "You can choose more songs meanwhile.",
            icon="⬇",
        )

    def _start_next_download(self) -> bool:
        """Start the song that has waited longest; False when none is waiting."""
        waiting = self._queue().waiting
        if not waiting or self._is_shutting_down:
            return False
        song = waiting.pop(0)
        self._start_download_url(song.url, song.title)
        self._box_text_at_start = None  # the box was cleared when this song was put in the queue
        return True

    def _clear_box_if_unchanged(self) -> None:
        """Empty the YouTube box after a download, unless the next song has been typed into it."""
        started_with, self._box_text_at_start = self._box_text_at_start, None
        if started_with is None or self.entry_url.get() == started_with:
            self.entry_url.delete(0, tk.END)

    def _start_download_url(self, target_url: str, display_title: str | None = None) -> None:
        """Download one song now; the YouTube box stays free to choose the next one."""
        status_text = f'Downloading "{display_title}"...' if display_title else "Downloading from YouTube..."
        waiting = len(self._queue().waiting)
        if waiting:
            status_text += f" {waiting} more waiting."
        metric_text = "Connecting to YouTube..."

        self._download_kind = "song"
        self._downloading_title = display_title or "A song"
        self._box_text_at_start = self.entry_url.get()
        self._show_download_controls()

        self.prog_download.pack(fill=tk.X, pady=(4, 2))
        self.prog_download["value"] = 0
        self.lbl_dl_metrics.pack(fill=tk.X)
        self.lbl_dl_metrics.config(text=metric_text)

        self.set_busy(True, status_text)

        self.download_ctrl.start_download(
            target_url,
            self.library_folder,
            on_progress=lambda pct, speed, eta, finished: self._safe_after(
                0, lambda: self._update_download_progress(pct, speed, eta, finished)
            ),
            on_success=lambda fname: self._safe_after(0, self._download_success, fname),
            on_cancelled=lambda: self._safe_after(0, self._download_cancelled),
            on_error=lambda err: self._safe_after(0, self._download_error, err),
            on_duplicate=lambda name: self._safe_after(0, self._download_duplicate, name),
        )

    def _download_duplicate(self, filename: str) -> None:
        """The song is in the Library already: show which one it is instead of adding a second copy."""
        self._clear_box_if_unchanged()
        self._download_finished()
        self.set_busy(False)
        if self.entry_search.get().strip():
            self.clear_search()  # the song may be filtered out of the list
        if filename in self.visible_files:
            row = self.visible_files.index(filename)
            self._fresh_songs.add(filename)
            self.listbox_lib.itemconfig(row, background=NEW_SONG_ROW_BG)
            self.listbox_lib.see(row)
        self.set_status(
            f"'{Path(filename).stem}' is already in your Library (marked in green), so it was not added again.",
            icon="ℹ️",
        )
        self._after_queued_download()

    def _download_success(self, filename: str) -> None:
        """Show the downloaded song; it is loaded into the player unless a song is being worked on."""
        self._clear_box_if_unchanged()
        self._download_finished()
        self.set_busy(False)
        if self._reveal_new_song(filename, keep_trim_work=True):
            self.notify_success("Download complete! The new song is ready: press PLAY to listen.")
        else:
            self.notify_success("Download complete! The new song is marked in green in your Library on the left.")
        self._after_queued_download()

    def _download_cancelled(self) -> None:
        """The stopped download has wound down: put the YouTube box back to idle."""
        self._download_finished()
        # No new status: Stop has said what was stopped (and how many waiting songs went with it).
        self.set_busy(False)

    def _download_error(self, error: str) -> None:
        """Explain a failed download, and look for a fix when a newer version is the likely cure.

        While other songs are waiting, or after others of this run have failed, the failure is kept
        for one report at the end: a lost connection must not open one message per waiting song.
        """
        self._box_text_at_start = None  # the text stays in the box, to try again
        self._download_finished()
        queue = self._queue()
        if queue.waiting or queue.failed:
            queue.failed.append((self._downloading_title, error))
            self.set_busy(False)
            self._after_queued_download()
            return
        self.set_busy(False, "Download failed.")
        self._look_for_update_after_failure([error])
        show_friendly_error(self.root, error, "download")
        self._offer_ready_update([error])

    def _after_queued_download(self) -> None:
        """Go on with the next waiting song; after the last one, report those that failed on the way."""
        if self._start_next_download():
            return
        queue = self._queue()
        failures, queue.failed = queue.failed, []
        if not failures:
            return
        self.set_status(f"{len(failures)} song(s) could not be downloaded.", icon="⚠️")
        errors = [err for _title, err in failures]
        self._look_for_update_after_failure(errors)
        shown = failures[:8]
        lines = [f"• {title[:60]} — {friendly_error(err, 'download').title}" for title, err in shown]
        if len(failures) > len(shown):
            lines.append(f"... and {len(failures) - len(shown)} more.")
        failed_list = "\n".join(lines)
        dialogs.show_warning(
            self.root,
            "Some Songs Could Not Be Downloaded",
            f"These {len(failures)} song(s) could not be downloaded:\n{failed_list}\n\n"
            "The other songs you chose are in your Library.\n\n"
            "You can try them again later, or search for a different version of each song.",
        )
        self._offer_ready_update(errors)

    def _look_for_update_after_failure(self, errors: list[str]) -> None:
        """Check for a new version in the background when a download failed in a way an update fixes.

        YouTube changes several times a year and each change needs a new release. Finding it now
        means the fix is downloaded while the user reads the message.
        """
        if not any(friendly_error(err, "download").suggests_update for err in errors):
            return
        # Once it is downloaded, the status bar says how to install it now (see _on_update_staged).
        self._update_wanted_now = True
        if self._available_update is None:  # otherwise it is already found: its badge is showing
            self._check_for_updates_on_launch()

    def _offer_ready_update(self, errors: list[str]) -> None:
        """After a failure that an update usually fixes: open the update window if the update is ready.

        A downloaded update is otherwise installed only at the next start, and someone who never
        closes the app would keep a downloader that no longer works.
        """
        if self.update_ctrl.pending_update is None or self._available_update is None:
            return
        if any(friendly_error(err, "download").suggests_update for err in errors):
            self._open_update_dialog()
