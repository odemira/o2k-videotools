"""Running a render: progress, cancellation, verification, publication.

Cancellation crosses the WSL/Windows boundary, which is why it is not
``Popen.terminate()``: that kills the interop relay and can orphan an ``ffmpeg.exe``
still holding a 40 GB file open.  Instead ``q\\n`` goes to stdin, ffmpeg finalises the
moov and exits 0, and what is left on disk is a **valid shorter file**.

The process is faked here -- ``popen`` is replaced with a stub that behaves like ffmpeg
and puts a real MP4 where the partial goes -- so the state machine, the progress parser
and the publication are all exercised deterministically.  The verification step is
genuine: it probes that real file with the real ffprobe.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time

import pytest

from o2k.jobs import JobState, RenderJob, list_partials, sweep_partials
from o2k.keyframes import KeyframeIndex
from o2k.probe import probe_many
from o2k.render import partial_name, prepare
from o2k.winexec import WinPath

pytestmark = pytest.mark.requires_wsl


@pytest.fixture(scope="module")
def kf(ffprobe_bin):
    return KeyframeIndex(cache=None)


# --------------------------------------------------------------------------------------
# a stand-in for ffmpeg.exe
# --------------------------------------------------------------------------------------


class FakeStdin:
    def __init__(self, proc):
        self.proc = proc
        self.written: list[str] = []

    def write(self, text):
        self.written.append(text)
        if "q" in text:
            self.proc.quit_requested = True

    def flush(self):
        pass


class FakeProc:
    """Behaves like the real ffmpeg closely enough for the job machinery.

    Emits ``-progress pipe:1`` blocks on stdout, copies ``source`` to ``destination``
    when it finishes, and stops early -- leaving a valid file -- once ``q`` arrives.
    ``wait()`` blocks on the stdout generator finishing, the way a real ``Popen`` does,
    so the drain thread and the waiting thread do not fight over the pipe.
    """

    def __init__(self, argv, *, source: str, samples: list[dict], exit_code: int = 0):
        self.argv = argv
        # argv carries the Windows representation, which is what ffmpeg.exe wants and
        # what Python cannot open.  Translate back for the stand-in.
        self.destination = WinPath.of(argv[-1]).linux
        self.source = source
        self.samples = samples
        self.exit_code = exit_code
        self.quit_requested = False
        self.stdin = FakeStdin(self)
        self.stdout = self._blocks()
        self.stderr = iter(())
        self._returncode = None
        self._done = threading.Event()

    def _blocks(self):
        try:
            last: dict = {}
            for block in self.samples:
                if self.quit_requested:
                    break
                last = block
                for key, value in block.items():
                    yield f"{key}={value}\n"
                yield "progress=continue\n"
            self._finish()
            # Real ffmpeg's closing block repeats the final field values; it is never a
            # bare `progress=end`.
            for key, value in last.items():
                yield f"{key}={value}\n"
            # Set *before* the last yield: the drain loop breaks as soon as it reads
            # `progress=end` and never resumes the generator, so a `finally` alone would
            # leave the waiter blocked for ever.
            self._done.set()
            yield "progress=end\n"
        finally:
            try:
                self._finish()
            finally:
                self._done.set()

    def _finish(self):
        if self._returncode is not None:
            return
        try:
            with open(self.source, "rb") as src, open(self.destination, "wb") as dst:
                dst.write(src.read())
        finally:
            # Always report an exit, or the waiter blocks for ever on a stand-in bug.
            self._returncode = self.exit_code

    def poll(self):
        return self._returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self._returncode

    @property
    def returncode(self):
        return self._returncode


def sample(out_time_us: int, total_size: int, frame: int = 0):
    return {
        "frame": str(frame),
        "fps": "600.0",
        "bitrate": "100000kbits/s",
        "total_size": str(total_size),
        # Both keys are emitted by real ffmpeg, and out_time_ms also carries
        # microseconds.  Reading it as milliseconds inflates every position by 1000x.
        "out_time_us": str(out_time_us),
        "out_time_ms": str(out_time_us),
        "speed": "12.5x",
    }


@pytest.fixture
def render(media, kf, tmp_path, monkeypatch):
    """Build a real request over the fixtures, with ffmpeg replaced by :class:`FakeProc`."""

    def make(*, source=None, samples=None, exit_code=0, keeps=None, options=None, **job_kwargs):
        infos = probe_many([media.chapters[0]])
        output = WinPath.of(str(tmp_path / "merged.MP4"))
        request = prepare(infos, output, keeps=keeps, options=options, index=kf)

        real_source = source or str(media.chapters[0])
        blocks = samples if samples is not None else [
            sample(1_000_000, 100_000, 60),
            sample(2_000_000, 220_000, 120),
            sample(4_004_000, 400_000, 240),
        ]
        created: list[FakeProc] = []

        def fake_popen(argv, **kwargs):
            proc = FakeProc(argv, source=real_source, samples=blocks, exit_code=exit_code)
            created.append(proc)
            return proc

        monkeypatch.setattr("o2k.jobs.popen", fake_popen)
        job = RenderJob(request, index=kf, **job_kwargs)
        return job, request, created

    return make


# --------------------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------------------


def test_progress_reads_out_time_us_never_out_time_ms(render):
    """``out_time_ms`` also carries microseconds; reading it as milliseconds would report
    a 4 s render as 4000 s and put the ETA in the next decade."""
    seen = []
    job, _request, _ = render(on_progress=seen.append)
    job.run()

    assert seen, "no progress was reported at all"
    assert [round(p.out_time, 3) for p in seen] == [1.0, 2.0, 4.004, 4.004]
    assert max(p.out_time for p in seen) < 10.0


def test_the_percentage_is_monotonic_and_bounded(render):
    seen = []
    job, _request, _ = render(on_progress=seen.append)
    job.run()

    percents = [p.percent for p in seen]
    assert percents == sorted(percents), percents
    assert all(0.0 <= p <= 100.0 for p in percents)
    assert job.latest is seen[-1]


def test_progress_carries_the_speed_and_the_written_size(render):
    seen = []
    job, _, _ = render(on_progress=seen.append)
    job.run()

    assert seen[-1].speed == pytest.approx(12.5)
    assert seen[-1].total_size == 400_000
    assert seen[-1].done_bytes == 400_000
    assert seen[-1].bitrate == "100000kbits/s"


def test_a_progress_callback_that_raises_does_not_kill_the_render(render):
    def explode(progress):
        raise RuntimeError("the UI thread had a bad day")

    job, _, _ = render(on_progress=explode)
    result = job.run()
    assert result.ok


def test_the_eta_stays_none_until_it_means_something(render):
    seen = []
    job, _, _ = render(on_progress=seen.append)
    job.run()
    # elapsed is well under two seconds here, so an ETA would be noise.
    assert all(p.eta_seconds is None for p in seen)


def test_a_job_never_writes_a_windows_path_into_the_working_directory(render, tmp_path):
    """A ``.win`` string handed to Python's ``open`` does not fail on ext4 -- a backslash
    is a legal filename character there, so the whole Windows path becomes one literal
    file in the CWD and a 40 GB render lands somewhere nobody will look.

    The suite-wide guard in ``conftest.py`` catches this everywhere; this test names it
    where it would do the most damage.
    """
    before = set(os.listdir(os.getcwd()))
    job, request, _ = render()

    job.run()

    appeared = set(os.listdir(os.getcwd())) - before
    assert appeared == set(), appeared
    assert request.units[0].output.exists(), "the output must be in the tmp dir"
    assert os.path.dirname(request.units[0].output.linux) == str(tmp_path)


# --------------------------------------------------------------------------------------
# publication
# --------------------------------------------------------------------------------------


def test_a_completed_render_is_published_atomically(render, tmp_path):
    """``os.rename`` within one directory: atomic, and not a 40 GB copy."""
    job, request, _procs = render()

    result = job.run()

    assert result.ok and result.status == JobState.COMPLETED
    output = request.units[0].output
    assert output.exists()
    assert result.outputs == (output,)
    assert result.units[0].published

    partial = request.units[0].partial(job.job_id)
    assert not partial.exists(), "the temp file must be gone, not copied"
    assert list_partials(str(tmp_path)) == []
    assert partial.name.startswith("."), "a half-written file must not look finished"


def test_the_written_file_is_verified_before_it_is_published(render, media):
    job, _request, _ = render()
    result = job.run()

    notes = " ".join(result.units[0].verification)
    assert "gpmd at index" in notes
    assert "GoPro MET" in notes
    assert "duration" in notes


def test_a_file_of_the_wrong_length_is_refused_and_kept_as_evidence(render, media, tmp_path):
    """A short write is exactly what a truncated render looks like, and publishing it
    under the final name would make it indistinguishable from a good one."""
    job, request, _ = render(source=str(media.chapters[2]))  # 2.002s, planned 4.004s

    result = job.run()

    assert result.status == JobState.FAILED
    assert not result.units[0].published
    assert not request.units[0].output.exists()

    message = result.units[0].message
    assert "failed verification and was NOT published" in message
    assert "kept at" in message
    assert "differs from the planned" in message
    assert request.units[0].partial(job.job_id).exists()


def test_a_nonzero_exit_keeps_the_partial_and_reports_it(render):
    job, request, _ = render(exit_code=1)
    result = job.run()

    assert result.status == JobState.FAILED
    assert "ffmpeg exited 1" in result.units[0].message
    assert "partial file is kept at" in result.units[0].message
    assert not request.units[0].output.exists()


# --------------------------------------------------------------------------------------
# cancellation
# --------------------------------------------------------------------------------------


def test_cancel_asks_ffmpeg_to_finalise_rather_than_killing_it(render):
    """``Popen.terminate()`` kills the WSL interop relay and can orphan an ``ffmpeg.exe``
    holding a 40 GB file.  ``q`` makes it write the moov and exit 0."""
    job, _request, _procs = render()
    job.cancel()

    result = job.run()

    assert job.cancelled
    assert result.status == JobState.CANCELLED
    assert any("asking ffmpeg to finalise (q)" in m for m in result.messages)


def test_a_cancelled_render_leaves_a_valid_shorter_file_unpublished(render, request_probe=None):
    """The final name has to keep meaning "the complete render", so the valid partial is
    left under its temp name and the user is told how much was written."""
    job, request, procs = render()

    # Cancel once the first progress block has been seen, the way a UI would.
    def cancel_on_first(progress):
        job.cancel()

    job.on_progress = cancel_on_first
    result = job.run()

    assert result.status == JobState.CANCELLED
    unit = result.units[0]
    assert not unit.published
    assert not request.units[0].output.exists(), "an incomplete render must not take the name"

    partial = request.units[0].partial(job.job_id)
    assert partial.exists()
    assert result.kept_partials == (partial,)
    assert unit.duration > 0, "the leftover file is valid and probeable"
    assert unit.size > 0

    note = " ".join(result.messages)
    assert "is a VALID" in note
    assert "not published as merged.MP4" in note
    assert procs[0].stdin.written == ["q\n"]


def test_a_cancelled_render_can_be_promoted_deliberately(render):
    job, request, _ = render(promote_on_cancel=True)
    job.on_progress = lambda p: job.cancel()

    result = job.run()

    assert result.status == JobState.CANCELLED
    assert result.units[0].published
    assert request.units[0].output.exists()


def test_cancel_is_idempotent_and_safe_before_the_process_exists(render):
    job, _, _ = render()
    job.cancel()
    job.cancel()
    assert job.state == JobState.CANCELLING
    assert job.cancelled


# --------------------------------------------------------------------------------------
# stale partial sweeping
# --------------------------------------------------------------------------------------


def make_partial(directory, name, job_id, *, age_seconds=0.0):
    path = os.path.join(str(directory), partial_name(name, job_id))
    with open(path, "wb") as fh:
        fh.write(b"\0" * 1024)
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
    return path


def test_list_partials_finds_only_our_own_debris(tmp_path):
    ours = make_partial(tmp_path, "session.MP4", "abc123def456")
    (tmp_path / "session.MP4").write_bytes(b"finished")
    (tmp_path / "unrelated.partial.mp4").write_bytes(b"someone else's")

    found = [p.linux for p in list_partials(str(tmp_path))]
    assert found == [ours]


def test_the_startup_sweep_removes_stale_partials(tmp_path):
    stale = make_partial(tmp_path, "old.MP4", "deadbeef1234", age_seconds=48 * 3600)
    fresh = make_partial(tmp_path, "new.MP4", "cafef00d5678")

    removed = sweep_partials(str(tmp_path))

    assert [p.linux for p in removed] == [stale]
    assert not os.path.exists(stale)
    assert os.path.exists(fresh), "nothing younger than the age floor is touched"


def test_the_sweep_never_touches_a_live_job(tmp_path):
    """A second o2k process rendering right now must not be sabotaged."""
    live = make_partial(tmp_path, "live.MP4", "aaaa1111bbbb", age_seconds=48 * 3600)
    other = make_partial(tmp_path, "other.MP4", "cccc2222dddd", age_seconds=48 * 3600)

    removed = sweep_partials(str(tmp_path), keep=("aaaa1111bbbb",))

    assert [p.linux for p in removed] == [other]
    assert os.path.exists(live)


def test_a_dry_run_reports_without_deleting(tmp_path):
    stale = make_partial(tmp_path, "old.MP4", "deadbeef1234", age_seconds=48 * 3600)
    removed = sweep_partials(str(tmp_path), dry_run=True)
    assert [p.linux for p in removed] == [stale]
    assert os.path.exists(stale)


def test_running_a_job_sweeps_the_output_volume_first(render, tmp_path):
    stale = make_partial(tmp_path, "old.MP4", "deadbeef1234", age_seconds=48 * 3600)
    job, _, _ = render()

    job.run()

    assert not os.path.exists(stale)
