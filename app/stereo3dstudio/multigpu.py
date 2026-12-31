"""Multi-GPU segment-parallel video conversion.

One video is split into segments at scene boundaries; long scenes are
subdivided into balanced sub-segments. A persistent worker process per GPU
runs the full iw3 pipeline for its segments (decode, depth, warp/inpaint,
encode), pulling the largest remaining segment from a dynamic queue. Segment
files are then concatenated by stream copy and the original audio is muxed
once at the end.

Why scene boundaries: a cut is already a state-reset point in iw3 (EMA depth
normalization resets, the stateful inpaint side model flushes), so a worker
starting exactly at a cut begins in the same temporal state the single-GPU
pipeline would have there. Mid-scene sub-segment starts instead process a
short warmup (default 60 frames) whose output is discarded, priming the EMA
normalization and the inpaint temporal buffer before the first kept frame.

Frame accuracy comes from the nunif processor: output frame PTS is the
global output frame index, and frame_start/frame_end drop encoded frames
outside [start, end), so segments tile the video with no duplicated or
dropped frames and concat is a pure stream copy (no re-encode).
"""
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from os import path

WARMUP_FRAMES = 60


def select_gpus(available, selected, primary):
    """Ordered GPU ids for a split job.

    available: CUDA device ids present. selected: the user's multi-select
    (settings["multi_gpu_devices"]); None means every available GPU, a list
    means those ids (stale/unknown ids are dropped). The Primary Device is
    always included and goes first so it gets the largest segment, even if
    a legacy saved subset omitted it.
    """
    available = [int(i) for i in available]
    if selected is None:
        chosen = list(available)
    else:
        wanted = set()
        for value in selected:
            try:
                wanted.add(int(value))
            except (TypeError, ValueError):
                continue
        chosen = [i for i in available if i in wanted]
    try:
        primary = int(primary)
    except (TypeError, ValueError):
        primary = chosen[0] if chosen else 0
    if primary in available:
        if primary in chosen:
            chosen.remove(primary)
        chosen.insert(0, primary)
    return chosen


class Segment:
    __slots__ = ("index", "start", "end", "warmup_start", "scene_start")

    def __init__(self, index, start, end, warmup_start, scene_start):
        self.index = index
        self.start = start              # first kept output frame
        self.end = end                  # one past the last kept frame
        self.warmup_start = warmup_start  # first processed frame (<= start)
        self.scene_start = scene_start  # start is a true scene cut (no warmup)

    @property
    def frames(self):
        return self.end - self.start

    def __repr__(self):
        return (f"Segment({self.index}, {self.start}-{self.end}, "
                f"warmup_from={self.warmup_start}, scene={self.scene_start})")


def plan_segments(total_frames, boundaries, fps, num_gpus=2, target_sec=45.0,
                  warmup_frames=WARMUP_FRAMES, min_sec=8.0):
    """Split [0, total_frames) at scene boundaries, subdividing long scenes.

    boundaries: iterable of scene-cut output frame indices.
    A scene longer than ~1.5x the target segment length is split into
    balanced sub-segments (sizes differ by at most one frame); sub-segment
    starts inside a scene get a warmup of `warmup_frames` discarded frames,
    clamped to the scene start. Tiny segments are merged into the previous
    one so worker startup/encode overhead cannot dominate.
    """
    total = int(total_frames)
    if total <= 0:
        return []
    fps = float(fps) or 30.0
    # Aim for several segments per GPU so the dynamic queue can balance
    # unequal GPU speeds, without making segments so short that warmup and
    # model/encode overhead dominate.
    target = float(target_sec) if target_sec else 45.0
    if num_gpus and num_gpus > 1:
        target = min(target, max(15.0, (total / fps) / (num_gpus * 4)))
    target_frames = max(1, int(round(target * fps)))
    # Never let the tiny-segment floor exceed half a target segment, or
    # merging cascades and collapses the whole plan into one segment.
    min_frames = max(1, min(int(round(min_sec * fps)), target_frames // 2))

    cuts = sorted({int(b) for b in (boundaries or []) if 0 < int(b) < total})
    scene_starts = [0] + cuts
    scene_ends = cuts + [total]

    raw = []  # (start, end, scene_start_frame)
    for s0, s1 in zip(scene_starts, scene_ends):
        length = s1 - s0
        if length <= int(target_frames * 1.5):
            raw.append((s0, s1, s0))
        else:
            n = -(-length // target_frames)  # ceil
            base, extra = divmod(length, n)
            pos = s0
            for i in range(n):
                size = base + (1 if i < extra else 0)
                raw.append((pos, pos + size, s0))
                pos += size

    # Merge tiny segments into the previous one (a worker crossing a scene
    # cut inside its segment still resets temporal state at the cut, because
    # the boundary list is passed through).
    merged = []
    for start, end, scene0 in raw:
        if merged and end - start < min_frames and merged[-1][1] == start:
            merged[-1] = (merged[-1][0], end, merged[-1][2])
        else:
            merged.append((start, end, scene0))
    if len(merged) > 1 and merged[0][1] - merged[0][0] < min_frames:
        merged[1] = (merged[0][0], merged[1][1], merged[0][2])
        merged.pop(0)

    segments = []
    for i, (start, end, scene0) in enumerate(merged):
        at_cut = start == scene0
        warmup_start = start if at_cut else max(scene0, start - int(warmup_frames))
        segments.append(Segment(i, start, end, warmup_start, at_cut))
    return segments


def probe_video(input_path):
    """(duration_sec, fps, has_audio, nb_frames) via PyAV, or None.

    nb_frames is the container's declared video frame count (0 if absent);
    it is more reliable than duration*fps, whose rounding can leave the
    final segment expecting a frame that does not exist.
    """
    try:
        import av
        with av.open(input_path) as c:
            st = c.streams.video[0]
            fps = float(st.average_rate) if st.average_rate else 0.0
            duration = 0.0
            if c.duration:
                duration = c.duration / 1_000_000
            elif st.duration and st.time_base:
                duration = float(st.duration * st.time_base)
            return duration, fps, len(c.streams.audio) > 0, int(st.frames or 0)
    except Exception:
        return None


def count_video_packets(p):
    import av
    n = 0
    with av.open(p) as c:
        st = c.streams.video[0]
        for packet in c.demux([st]):
            if packet.dts is not None and packet.size:
                n += 1
    return n


def concat_segments(segment_paths, input_path, output_path, comment=None,
                    log=lambda *_: None, video_codec=None, crf=18,
                    preset="fast", encode_gpu=None):
    """Re-stitch segment video in order + original audio -> output_path.

    Stream copy when every segment shares identical codec parameters
    (same GPU generation). Mixed generations differ -- Pascal NVENC has
    no HEVC B-frames, Ampere does -- and stream-copying across that join
    produces a file decoders reject, so those segments are decoded and
    re-encoded once. Workers encode segments 6 CRF below target to leave
    headroom for that second generation.
    Returns total video frames written.
    """
    import av
    tmp = path.join(path.dirname(output_path), "_tmp_" + path.basename(output_path))
    extras = set()
    seg_codec = None
    seg_pix_fmt = None
    seg_fps = None
    seg_size = None
    for seg_path in segment_paths:
        with av.open(seg_path) as seg:
            st = seg.streams.video[0]
            extras.add(st.codec_context.extradata or b"")
            seg_codec = st.codec_context.name
            seg_pix_fmt = st.codec_context.pix_fmt
            seg_fps = st.average_rate
            seg_size = (st.codec_context.width, st.codec_context.height)
    if len(extras) > 1:
        log("Multi-GPU: segment codec parameters differ across GPUs; "
            "re-encoding once during re-stitch.")
        return _concat_reencode(segment_paths, input_path, output_path, tmp,
                                comment, log, video_codec, crf, preset,
                                encode_gpu, seg_codec, seg_pix_fmt,
                                seg_fps, seg_size)
    total_packets = 0
    # Audio packets are collected up front: streams must all exist before
    # the first packet is muxed, and audio is interleaved by timestamp
    # with the video instead of appended after it.
    audio_packets = []
    audio_template = None
    try:
        with av.open(input_path) as src:
            if src.streams.audio:
                ast = src.streams.audio[0]
                audio_template = (ast.codec_context.name, ast.time_base,
                                  dict(ast.metadata))
                for packet in src.demux([ast]):
                    if packet.dts is None or not packet.size:
                        continue
                    audio_packets.append((packet.pts, packet.dts,
                                          packet.duration, bytes(packet)))
    except Exception as e:
        log(f"Multi-GPU: audio copy failed ({e}); output has no audio.")
        audio_packets = []
        audio_template = None

    with av.open(tmp, "w", options={"movflags": "+faststart"}) as out:
        if comment:
            out.metadata["comment"] = comment
        video_out = None
        audio_out = None
        offset = 0  # in output stream time_base units
        audio_idx = 0

        def mux_audio_until(video_sec):
            nonlocal audio_idx
            if audio_out is None:
                return
            tb = float(audio_out.time_base) if audio_out.time_base else 1.0
            while audio_idx < len(audio_packets):
                a_pts, a_dts, a_dur, data = audio_packets[audio_idx]
                if a_dts is not None and a_dts * tb > video_sec:
                    break
                pkt = av.Packet(data)
                pkt.pts = a_pts
                pkt.dts = a_dts
                pkt.duration = a_dur or 0
                pkt.stream = audio_out
                out.mux(pkt)
                audio_idx += 1

        for seg_path in segment_paths:
            with av.open(seg_path) as seg:
                st = seg.streams.video[0]
                if video_out is None:
                    video_out = out.add_stream_from_template(st)
                    if audio_template is not None:
                        with av.open(input_path) as src:
                            audio_out = out.add_stream_from_template(
                                src.streams.audio[0])
                tb = video_out.time_base
                shift = None
                span = 0
                for packet in seg.demux([st]):
                    if packet.dts is None or not packet.size:
                        continue
                    # Rescale segment timestamps into the output time base,
                    # rebase so the first frame's PTS lands on the offset,
                    # then shift. Rebasing on DTS instead would leave the
                    # B-frame reorder delay in PTS and open a gap at every
                    # join. DTS may go negative for the first segment; the
                    # container edit list handles that.
                    scale = float(st.time_base / tb) if st.time_base and tb else 1.0
                    pts = int(round(packet.pts * scale)) if packet.pts is not None else None
                    dts = int(round(packet.dts * scale)) if packet.dts is not None else None
                    dur = int(round((packet.duration or 0) * scale))
                    if shift is None:
                        shift = offset - (pts if pts is not None else (dts or 0))
                    packet.pts = (pts + shift) if pts is not None else None
                    packet.dts = (dts + shift) if dts is not None else None
                    packet.duration = dur
                    packet.stream = video_out
                    if packet.dts is not None and tb:
                        mux_audio_until(packet.dts * float(tb))
                    out.mux(packet)
                    total_packets += 1
                    span += max(dur, 1)
                offset += span
        mux_audio_until(float("inf"))
    os.replace(tmp, output_path)
    return total_packets


def _concat_reencode(segment_paths, input_path, output_path, tmp, comment,
                     log, video_codec, crf, preset, encode_gpu,
                     seg_codec, seg_pix_fmt, seg_fps, seg_size):
    """Decode segments in order, encode once, copy original audio."""
    import av
    from fractions import Fraction
    fps = Fraction(seg_fps) if seg_fps else Fraction(30, 1)
    encoder = video_codec or ("hevc_nvenc" if seg_codec == "hevc" else "h264_nvenc")
    options = {"preset": str(preset), "crf": str(crf)}
    if encoder in {"hevc_nvenc", "h264_nvenc"}:
        options["rc"] = "constqp"
        options["qp"] = str(crf)
        if encode_gpu is not None:
            options["gpu"] = str(encode_gpu)
    audio_packets, audio_src = _collect_audio(input_path, log)
    total = 0
    with av.open(tmp, "w", options={"movflags": "+faststart"}) as out:
        if comment:
            out.metadata["comment"] = comment
        video_out = out.add_stream(encoder, rate=fps, options=options)
        video_out.width, video_out.height = seg_size
        video_out.pix_fmt = seg_pix_fmt or "yuv420p"
        audio_out = None
        if audio_src is not None:
            with av.open(input_path) as src:
                audio_out = out.add_stream_from_template(src.streams.audio[0])
        audio_idx = 0

        def mux_audio_until(sec):
            nonlocal audio_idx
            if audio_out is None:
                return
            tb = float(audio_out.time_base) if audio_out.time_base else 1.0
            while audio_idx < len(audio_packets):
                a_pts, a_dts, a_dur, data = audio_packets[audio_idx]
                if a_dts is not None and a_dts * tb > sec:
                    break
                pkt = av.Packet(data)
                pkt.pts, pkt.dts, pkt.duration = a_pts, a_dts, a_dur or 0
                pkt.stream = audio_out
                out.mux(pkt)
                audio_idx += 1

        for seg_path in segment_paths:
            with av.open(seg_path) as seg:
                for frame in seg.decode(video=0):
                    frame.pts = total
                    frame.time_base = Fraction(1, 1) / fps
                    mux_audio_until(total / float(fps))
                    for pkt in video_out.encode(frame):
                        out.mux(pkt)
                    total += 1
        for pkt in video_out.encode(None):
            out.mux(pkt)
        mux_audio_until(float("inf"))
    os.replace(tmp, output_path)
    return total


def _collect_audio(input_path, log):
    """(packets, True/None): original audio packets held for interleaving."""
    import av
    packets = []
    try:
        with av.open(input_path) as src:
            if not src.streams.audio:
                return packets, None
            ast = src.streams.audio[0]
            for packet in src.demux([ast]):
                if packet.dts is None or not packet.size:
                    continue
                packets.append((packet.pts, packet.dts, packet.duration,
                                bytes(packet)))
        return packets, True
    except Exception as e:
        log(f"Multi-GPU: audio copy failed ({e}); output has no audio.")
        return [], None


def _settings_key(settings, input_path):
    st = os.stat(input_path)
    blob = json.dumps({k: settings.get(k) for k in sorted(settings)
                       if k not in ("gpu", "output_dir", "preset", "settings_tab",
                                    "reel_moments", "multi_gpu",
                                    "multi_gpu_devices")},
                      sort_keys=True, default=str)
    h = hashlib.sha256()
    h.update(path.abspath(input_path).encode())
    h.update(f"{st.st_size}:{st.st_mtime_ns}:".encode())
    h.update(blob.encode())
    return h.hexdigest()[:16]


class _Worker:
    """One persistent worker process bound to one GPU."""

    def __init__(self, gpu, settings, boundaries, on_message):
        self.gpu = gpu
        self.on_message = on_message
        pkg_dir = path.dirname(path.abspath(__file__))       # .../app/stereo3dstudio
        app_dir = path.dirname(pkg_dir)                      # .../app
        root = path.dirname(app_dir)                         # install root
        env = dict(os.environ)
        parts = [app_dir, path.join(root, "engine"), path.join(root, "thirdparty")]
        site = path.join(root, "runtime", "Lib", "site-packages")
        if path.isdir(site):
            parts.append(site)
        if env.get("PYTHONPATH"):
            parts.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env.setdefault("PYTHONNOUSERSITE", "1")
        # sys.executable may be a uv trampoline/junction path that cannot be
        # spawned directly; the real interpreter path can.
        python = os.path.realpath(sys.executable)
        self.proc = subprocess.Popen(
            [python, "-X", "utf8", "-m", "stereo3dstudio.multigpu", "--worker", str(gpu)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env)
        self._send({"cmd": "init", "settings": settings, "boundaries": list(boundaries)})
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _send(self, msg):
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except Exception:
            pass

    def _read(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    msg = {"type": "log", "text": line}
                msg.setdefault("gpu", self.gpu)
                self.on_message(msg)
        except Exception:
            pass
        self.on_message({"type": "exit", "gpu": self.gpu,
                         "code": self.proc.poll()})

    def run_segment(self, seg, input_path, seg_path, fps):
        self._send({"cmd": "segment", "index": seg.index, "input": input_path,
                    "output": seg_path, "start": seg.start, "end": seg.end,
                    "warmup_start": seg.warmup_start, "fps": fps})

    def stop(self):
        self._send({"cmd": "stop"})

    def pause(self, paused):
        self._send({"cmd": "pause", "paused": bool(paused)})

    def shutdown(self, kill=False):
        if kill:
            try:
                self.proc.kill()
            except Exception:
                pass
            return
        self._send({"cmd": "quit"})
        try:
            self.proc.wait(timeout=10)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class MultiGPUConverter:
    """Coordinator: plan, dispatch segments to per-GPU workers, re-stitch."""

    def __init__(self, converter):
        self.c = converter          # engine.Converter (callbacks + events)
        self.workers = []
        self._msgs = queue.Queue()

    # Converter.stop()/pause() forward here while a multi-GPU job runs.
    def stop(self):
        for w in self.workers:
            w.stop()

    def pause(self, paused):
        for w in self.workers:
            w.pause(paused)

    def convert(self, settings, input_path, output_dir):
        """Returns True if handled (done or stopped), False to fall back."""
        import torch
        from . import engine as E

        log = self.c.on_log
        if not torch.cuda.is_available() or torch.cuda.device_count() < 2:
            log("Multi-GPU: fewer than two CUDA GPUs; using single GPU.")
            return False
        if settings.get("autocrop"):
            log("Multi-GPU: auto-crop is computed per segment and could change "
                "framing mid-video; using single GPU.")
            return False
        if settings.get("video_format") not in ("mp4", "mkv"):
            log("Multi-GPU: only MP4/MKV output can be re-stitched by stream "
                "copy; using single GPU.")
            return False
        if settings.get("title_on") and (settings.get("title_text") or "").strip():
            log("Multi-GPU: title overlay is not supported yet; using single GPU.")
            return False
        probe = probe_video(input_path)
        if not probe or probe[0] <= 0 or probe[1] <= 0:
            log("Multi-GPU: could not probe the video; using single GPU.")
            return False
        duration, src_fps, _has_audio, nb_frames = probe
        out_fps = src_fps if settings.get("keep_source_fps") else min(
            src_fps, float(settings.get("max_fps") or src_fps))
        if nb_frames > 0 and src_fps > 0:
            total_frames = int(round(nb_frames * out_fps / src_fps))
        else:
            total_frames = int(round(duration * out_fps))
        if total_frames < int(out_fps * 20):
            log("Multi-GPU: video is short; using single GPU.")
            return False

        gpus = select_gpus(range(torch.cuda.device_count()),
                           settings.get("multi_gpu_devices"),
                           settings.get("gpu", 0))
        if len(gpus) < 2:
            log("Multi-GPU: fewer than two GPUs selected for the split "
                "(GPU tab); using single GPU.")
            return False
        primary = gpus[0]
        names = {i: torch.cuda.get_device_name(i) for i in gpus}

        # Scene boundaries once, in the coordinator (cache-aware). Workers
        # receive the list directly; they never re-detect.
        boundaries = []
        if settings.get("scene_detect", True):
            boundaries = self._boundaries(settings, input_path, output_dir, primary)
            if self.c.stop_event.is_set():
                return True
        segments = plan_segments(total_frames, boundaries, out_fps,
                                 num_gpus=len(gpus),
                                 target_sec=float(settings.get("multi_gpu_segment_sec") or 45))
        if len(segments) < 2:
            log("Multi-GPU: only one segment; using single GPU.")
            return False
        subdivided = sum(1 for s in segments if not s.scene_start)
        log(f"Multi-GPU: {len(segments)} segments ({len(boundaries)} scene cuts, "
            f"{subdivided} mid-scene starts with {WARMUP_FRAMES}-frame warmup) "
            f"across {len(gpus)} GPUs: " +
            ", ".join(f"GPU {i} {names[i]}" for i in gpus) + ".")
        if len(set(names.values())) > 1:
            log("Multi-GPU: GPUs differ in speed; the dynamic queue balances "
                "segments, but a much slower GPU can still set the finish time.")

        # Segment workspace keyed by source + settings: finished segments
        # survive a stop/crash and are reused on the next run.
        key = _settings_key(settings, input_path)
        stem = path.splitext(path.basename(input_path))[0]
        seg_dir = path.join(output_dir, f".stereo3d-multigpu-{stem}-{key}")
        os.makedirs(seg_dir, exist_ok=True)
        ext = settings.get("video_format") or "mp4"
        seg_path = {s.index: path.join(seg_dir, f"seg_{s.index:04d}.{ext}")
                    for s in segments}

        done = {}
        for s in segments:
            p = seg_path[s.index]
            if path.exists(p):
                try:
                    if count_video_packets(p) == s.frames:
                        done[s.index] = p
                except Exception:
                    pass
        if done:
            log(f"Multi-GPU: reusing {len(done)} finished segment(s) from a previous run.")

        # Largest first: the longest segment starts immediately instead of
        # becoming the tail.
        pending = sorted((s for s in segments if s.index not in done),
                         key=lambda s: -s.frames)
        progress = {s.index: (s.frames if s.index in done else 0) for s in segments}
        desc = path.basename(input_path)
        self.c.on_progress("start", desc, 0, total_frames)
        self._report_progress(desc, progress, total_frames)

        self.c.free_model()  # main process must not hold VRAM on the primary GPU
        attempts = {}
        busy = {}             # gpu -> Segment
        idle = []
        try:
            # Segments encode 6 CRF below target: if re-stitch must
            # re-encode (mixed GPU generations), the second generation
            # still lands at target quality.
            seg_settings = dict(settings)
            if seg_settings.get("video_codec") in {
                    "hevc_nvenc", "h264_nvenc", "libx264", "libx265"}:
                seg_settings["crf"] = max(0, int(seg_settings.get("crf", 18)) - 6)
            for gpu in gpus:
                w = _Worker(gpu, seg_settings, boundaries, self._msgs.put)
                self.workers.append(w)
                idle.append(w)
            while pending or busy:
                if self.c.stop_event.is_set():
                    self.stop()
                    break
                while idle and pending and not self.c.stop_event.is_set():
                    w = idle.pop(0)  # primary GPU first: largest segment
                    seg = pending.pop(0)
                    busy[w.gpu] = seg
                    attempts[seg.index] = attempts.get(seg.index, 0) + 1
                    log(f"Multi-GPU: segment {seg.index + 1}/{len(segments)} "
                        f"(frames {seg.start}-{seg.end}) -> GPU {w.gpu} {names[w.gpu]}")
                    w.run_segment(seg, input_path, seg_path[seg.index], out_fps)
                try:
                    msg = self._msgs.get(timeout=0.5)
                except queue.Empty:
                    if self.workers and all(w.proc.poll() is not None for w in self.workers):
                        raise RuntimeError("all multi-GPU workers exited")
                    continue
                kind = msg.get("type")
                if kind == "progress":
                    seg = busy.get(msg["gpu"])
                    if seg is not None and msg.get("index") == seg.index:
                        progress[seg.index] = min(seg.frames, int(msg.get("n", 0)))
                        self._report_progress(desc, progress, total_frames)
                elif kind == "log":
                    log(f"[GPU {msg['gpu']}] {msg.get('text', '')}")
                elif kind == "done":
                    seg = busy.pop(msg["gpu"], None)
                    w = next((x for x in self.workers if x.gpu == msg["gpu"]), None)
                    if seg is not None:
                        got = count_video_packets(seg_path[seg.index]) \
                            if path.exists(seg_path[seg.index]) else 0
                        if got == seg.frames:
                            done[seg.index] = seg_path[seg.index]
                            progress[seg.index] = seg.frames
                            self._report_progress(desc, progress, total_frames)
                        elif attempts.get(seg.index, 0) < 2 and not self.c.stop_event.is_set():
                            log(f"Multi-GPU: segment {seg.index + 1} produced {got} "
                                f"of {seg.frames} frames; retrying.")
                            pending.insert(0, seg)
                        else:
                            raise RuntimeError(
                                f"segment {seg.index + 1} produced {got} of "
                                f"{seg.frames} frames")
                    if w is not None:
                        idle.append(w)
                elif kind == "error":
                    seg = busy.pop(msg["gpu"], None)
                    w = next((x for x in self.workers if x.gpu == msg["gpu"]), None)
                    if self.c.stop_event.is_set():
                        break
                    if seg is not None and attempts.get(seg.index, 0) < 2:
                        log(f"Multi-GPU: segment {seg.index + 1} failed on GPU "
                            f"{msg['gpu']} ({msg.get('text', '')}); retrying.")
                        pending.insert(0, seg)
                        if w is not None and w.proc.poll() is None:
                            idle.append(w)
                    else:
                        raise RuntimeError(
                            f"segment {(seg.index + 1) if seg else '?'} failed on "
                            f"GPU {msg['gpu']}: {msg.get('text', '')}")
                elif kind == "exit":
                    seg = busy.pop(msg["gpu"], None)
                    self.workers = [w for w in self.workers if w.gpu != msg["gpu"]]
                    idle = [w for w in idle if w.gpu != msg["gpu"]]
                    if seg is not None and not self.c.stop_event.is_set():
                        if attempts.get(seg.index, 0) < 2 and self.workers:
                            log(f"Multi-GPU: worker GPU {msg['gpu']} exited; "
                                f"retrying segment {seg.index + 1} elsewhere.")
                            pending.insert(0, seg)
                        else:
                            raise RuntimeError(
                                f"worker GPU {msg['gpu']} exited during segment "
                                f"{seg.index + 1}")
                    if pending and not self.workers:
                        raise RuntimeError("all multi-GPU workers exited")
        finally:
            stopped = self.c.stop_event.is_set()
            for w in self.workers:
                w.shutdown(kill=stopped)
            self.workers = []

        if self.c.stop_event.is_set():
            log(f"Multi-GPU: stopped; finished segments kept in {seg_dir} for resume.")
            return True
        if len(done) != len(segments):
            raise RuntimeError(f"only {len(done)} of {len(segments)} segments finished")

        # Re-stitch: stream copy in segment order + original audio once.
        self.c.on_progress("start", f"{desc}: Re-stitching segments", 0, len(segments))
        args = E.build_args(settings, input_path, output_dir)
        args.video_extension = "." + (settings.get("video_format") or "mp4")
        out_name = E._make_output_filename(path.basename(input_path), args, video=True)
        out_path = path.join(output_dir, out_name)
        comment = E.settings_comment(settings, path.basename(input_path))
        packets = concat_segments(
            [seg_path[s.index] for s in segments], input_path, out_path,
            comment=comment, log=log,
            video_codec=settings.get("video_codec"),
            crf=int(settings.get("crf", 18)),
            preset=settings.get("preset", "fast"),
            encode_gpu=primary)
        self.c.on_progress("update", f"{desc}: Re-stitching segments",
                           len(segments), len(segments))
        self.c.on_progress("close", desc, total_frames, total_frames)
        log(f"Multi-GPU: wrote {out_path} ({packets} video frames, "
            f"expected about {total_frames}).")
        # Success: segment workspace is no longer needed.
        for p in seg_path.values():
            try:
                os.remove(p)
            except OSError:
                pass
        try:
            os.rmdir(seg_dir)
        except OSError:
            pass
        return True

    def _report_progress(self, desc, progress, total):
        self.c.on_progress("update", desc, min(total, sum(progress.values())), total)

    def _boundaries(self, settings, input_path, output_dir, primary):
        """Scene-cut frame indices from the iw3 cache, detecting once if needed."""
        from . import engine as E
        from iw3.utils import try_load_scene_cache, save_scene_cache
        args = E.build_args(settings, input_path, output_dir)
        pts = try_load_scene_cache(input_path, args)
        if pts is None:
            import nunif.utils.shot_boundary_detection as SBD
            from nunif.utils.ui import TorchHubDir
            from iw3.hub_dir import HUB_MODEL_DIR
            import torch
            device = torch.device(f"cuda:{primary}") if primary >= 0 else torch.device("cpu")
            with TorchHubDir(HUB_MODEL_DIR):
                pts = SBD.detect_boundary(
                    input_path, max_fps=args.max_fps, device=device,
                    hwaccel=args.hwaccel,
                    disable_software_fallback=args.disable_software_fallback,
                    start_time=None, end_time=None,
                    stop_event=self.c.stop_event,
                    suspend_event=self.c.suspend_event,
                    tqdm_fn=lambda **kw: E.ProgressBar(self.c.on_progress, **kw),
                    tqdm_title=f"{path.basename(input_path)}: Scene Boundary Detection")
            if not self.c.stop_event.is_set():
                save_scene_cache(input_path, pts, args)
        return sorted(int(p) for p in (pts or []))


# ---------------------------------------------------------------- worker side
def _worker_main(gpu):
    """Persistent per-GPU worker: JSON lines on stdin/stdout.

    The depth model stays loaded across segments. Stop/pause arrive on a
    reader thread so they take effect during a segment, not after it.
    """
    import threading as _t
    out_lock = _t.Lock()
    # Keep stdout reserved for the protocol; library prints become log lines.
    real_stdout = sys.stdout

    def send(msg):
        with out_lock:
            real_stdout.write(json.dumps(msg) + "\n")
            real_stdout.flush()

    class _LogStream:
        def write(self, text):
            for line in str(text).splitlines():
                if line.strip():
                    send({"type": "log", "text": line.strip()})
            return len(str(text))
        def flush(self):
            pass
        def isatty(self):
            return False
        def writable(self):
            return True
        def fileno(self):
            return real_stdout.fileno()

    real_stderr = sys.stderr
    # Import the engine BEFORE replacing stdout/stderr: torch/numpy DLL
    # initialization hangs when sys.stderr is a plain Python object.
    from . import engine as E
    from iw3.utils import set_state_args, iw3_main
    sys.stdout = _LogStream()
    sys.stderr = _LogStream()

    stop_event = _t.Event()
    suspend_event = _t.Event()
    suspend_event.set()
    jobs = queue.Queue()
    state = {"settings": None, "boundaries": []}

    def reader():
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            cmd = msg.get("cmd")
            if cmd == "init":
                state["settings"] = msg["settings"]
                state["boundaries"] = msg.get("boundaries") or []
            elif cmd == "segment":
                stop_event.clear()
                jobs.put(msg)
            elif cmd == "stop":
                stop_event.set()
                suspend_event.set()
            elif cmd == "pause":
                if msg.get("paused"):
                    suspend_event.clear()
                else:
                    suspend_event.set()
            elif cmd == "quit":
                jobs.put(None)
                return
        jobs.put(None)

    _t.Thread(target=reader, daemon=True).start()
    if os.environ.get("MULTIGPU_DEBUG"):
        import faulthandler
        faulthandler.dump_traceback_later(60, repeat=True, file=real_stderr)

    send({"type": "log", "text": f"worker ready on GPU {gpu}"})
    depth_model = None
    depth_key = None

    while True:
        job = jobs.get()
        if job is None:
            break
        seg_index = job["index"]
        send({"type": "log", "text": f"segment {seg_index + 1} starting"})
        try:
            settings = dict(state["settings"], gpu=gpu)
            input_path = job["input"]
            seg_out = job["output"]
            fps = float(job["fps"])
            args = E.build_args(settings, input_path, path.dirname(seg_out))
            args.output = seg_out
            args.start_time = job["warmup_start"] / fps
            args.end_time = job["end"] / fps + 0.5
            args.frame_start = int(job["start"])
            args.frame_end = int(job["end"])
            args.drop_audio = True
            args.scene_segment_pts = [str(int(p)).zfill(8)
                                      for p in state["boundaries"]]
            if getattr(args, "encode_note", ""):
                send({"type": "log", "text": args.encode_note})
            key = (args.depth_model, tuple(args.gpu), args.resolution)
            if key != depth_key:
                depth_model = None
                depth_key = key

            last = {"n": 0, "t": 0.0}

            def sink(phase, desc, n, total):
                if phase == "update":
                    now = time.time()
                    if n - last["n"] >= 10 or now - last["t"] >= 1.0:
                        last["n"], last["t"] = n, now
                        send({"type": "progress", "index": seg_index, "n": n})

            set_state_args(args, stop_event=stop_event,
                           suspend_event=suspend_event,
                           tqdm_fn=lambda **kw: E.ProgressBar(sink, **kw),
                           depth_model=depth_model)
            depth_model = args.state["depth_model"]
            try:
                if depth_model.loaded():
                    depth_model.reset()
                depth_model.disable_ema()
            except Exception:
                pass
            E._META["comment"] = E.settings_comment(settings, path.basename(input_path))
            from .settings import DEPTH_ONLY
            E._LIVE["depth_only"] = E.effective_settings(settings, input_path)["layout"] == DEPTH_ONLY
            iw3_main(args)
            if stop_event.is_set():
                send({"type": "error", "index": seg_index, "text": "stopped"})
            else:
                send({"type": "done", "index": seg_index})
        except Exception as e:
            import traceback
            send({"type": "log", "text": traceback.format_exc()})
            send({"type": "error", "index": seg_index, "text": str(e)})
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        sys.exit(_worker_main(int(sys.argv[2])))
