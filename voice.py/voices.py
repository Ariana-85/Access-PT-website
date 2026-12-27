"""Local macOS speech output and on-device dictation for Scarlet."""
import io
import wave
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

VOICE_DIR = Path(__file__).resolve().parent
_build_lock = threading.Lock()
_build_dir = None
_build_key = None


def speak(text):
    """Speak directly on the Mac when running this module outside Streamlit."""
    if text and sys.platform == "darwin":
        subprocess.run(["/usr/bin/say"], input=text, text=True, check=False)


def stop_speaking():
    """Browser playback is controlled by its audio player."""
    # Avoid terminating unrelated speech processes.
    return None


def speech_audio(text, style="Preppy and upbeat"):
    """Return a WAV for browser playback, generated entirely on the Mac."""
    if not text.strip() or sys.platform != "darwin":
        raise RuntimeError("Spoken replies require macOS.")
    with tempfile.TemporaryDirectory(prefix="scarlet_speech_") as folder:
        aiff = Path(folder) / "reply.aiff"
        wav = Path(folder) / "reply.wav"
        try:
            say_rate = {
                "Preppy and upbeat": "185",
                "Calm and gentle": "165",
                "Direct and concise": "175",
            }.get(style, "185")
            subprocess.run(
                ["/usr/bin/say", "-v", "Samantha", "-r", say_rate, "-o", str(aiff)], input=text, text=True,
                capture_output=True, check=True, timeout=90,
            )
            subprocess.run(
                ["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16", str(aiff), str(wav)],
                capture_output=True, check=True, timeout=30,
            )
            data = wav.read_bytes()
            with wave.open(io.BytesIO(data), "rb") as audio:
                if audio.getnframes() == 0:
                    raise RuntimeError("Mac speech synthesis returned an empty recording.")
            return data
        except (OSError, subprocess.SubprocessError, wave.Error) as exc:
            raise RuntimeError("Could not create the spoken reply on this Mac.") from exc


def _dictation_helper():
    global _build_dir, _build_key
    source = VOICE_DIR / "dictate.swift"
    plist = VOICE_DIR / "speech-info.plist"
    key = (source.stat().st_mtime_ns, plist.stat().st_mtime_ns)
    with _build_lock:
        if _build_dir is not None and _build_key == key:
            return Path(_build_dir.name) / "dictate"
        compiler = shutil.which("swiftc")
        if not compiler:
            raise RuntimeError("Mac command line tools are needed for local dictation.")
        build = tempfile.TemporaryDirectory(prefix="scarlet_dictation_")
        output = Path(build.name) / "dictate"
        try:
            subprocess.run(
                [compiler, "-module-cache-path", str(Path(build.name) / "modules"),
                 str(source), "-o", str(output),
                 "-Xlinker", "-sectcreate", "-Xlinker", "__TEXT",
                 "-Xlinker", "__info_plist", "-Xlinker", str(plist)],
                capture_output=True, check=True, timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            build.cleanup()
            raise RuntimeError("Could not build the Mac dictation helper. Check Xcode Command Line Tools.") from exc
        if _build_dir is not None:
            _build_dir.cleanup()
        _build_dir, _build_key = build, key
        return output


_whisper_model = None
_whisper_lock = threading.Lock()


def recording_info(wav_bytes, normalize=False):
    """Measure the browser recording and optionally boost quiet PCM speech."""
    import numpy as np
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as recording:
            params = recording.getparams()
            frames = recording.readframes(recording.getnframes())
    except (wave.Error, EOFError) as exc:
        raise RuntimeError("The microphone recording is not a readable WAV file.") from exc
    if not frames or not params.framerate:
        raise RuntimeError("The recording is empty. Please record again.")
    if params.sampwidth != 2 or params.comptype != "NONE":
        raise RuntimeError("Please record again using the browser microphone control.")
    samples = np.frombuffer(frames, dtype="<i2").astype(np.float32)
    if not samples.size:
        raise RuntimeError("The recording is empty. Please record again.")
    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(samples * samples)))
    duration = params.nframes / params.framerate
    info = {"seconds": duration, "peak": peak / 32768, "rms": rms / 32768}
    if not normalize:
        return info
    if peak < 30 or rms < 2:
        raise RuntimeError("The microphone recording has almost no sound. Play it back and check the selected microphone.")
    gain = min(12.0, max(1.0, 0.06 * 32768 / max(rms, 1)), 0.95 * 32768 / max(peak, 1))
    if gain <= 1:
        return wav_bytes
    output = io.BytesIO()
    with wave.open(output, "wb") as recording:
        recording.setparams(params)
        recording.writeframes(np.clip(samples * gain, -32768, 32767).astype("<i2").tobytes())
    return output.getvalue()


def transcribe(wav_bytes):
    """Transcribe locally with the installed Whisper model. Audio never leaves the app."""
    global _whisper_model
    prepared = recording_info(wav_bytes, normalize=True)
    model_dir = VOICE_DIR / "models" / "tiny.en"
    if not (model_dir / "model.bin").is_file():
        raise RuntimeError("The local English transcription model is missing.")
    try:
        from faster_whisper import WhisperModel
        with _whisper_lock:
            if _whisper_model is None:
                _whisper_model = WhisperModel(
                    str(model_dir), device="cpu", compute_type="int8",
                    cpu_threads=4, local_files_only=True,
                )
            options = dict(language="en", beam_size=5, condition_on_previous_text=False)
            segments, _ = _whisper_model.transcribe(
                io.BytesIO(prepared), no_speech_threshold=0.85,
                log_prob_threshold=-1.5, **options
            )
            text = " ".join(segment.text.strip() for segment in segments).strip()
            if not text:
                segments, _ = _whisper_model.transcribe(
                    io.BytesIO(prepared), no_speech_threshold=0.95,
                    log_prob_threshold=-2.0, **options
                )
                text = " ".join(segment.text.strip() for segment in segments).strip()
    except ImportError as exc:
        raise RuntimeError("The local transcription library is missing from the Streamlit environment.") from exc
    except Exception as exc:
        raise RuntimeError("Local Whisper transcription failed. Restart Streamlit and try again.") from exc
    if not text:
        raise RuntimeError("No speech was recognized. Play the recording below to check the microphone.")
    return text


def speech_player_html(text, autoplay=False, style="Preppy and upbeat"):
    """Browser-local speech fallback with a manual playback control."""
    import json
    payload = json.dumps(text).replace("<", "\\u003c")
    voice_style = json.dumps(style)
    html = """<!doctype html><html><body style="font:14px system-ui;color:#f4f7fb;background:#0d1522;margin:4px">
    <button id="speak" style="background:#18263a;color:#f4f7fb;border:1px solid #344963;border-radius:7px;padding:7px 14px">Speak reply</button>
    <button id="stop" style="background:#18263a;color:#f4f7fb;border:1px solid #344963;border-radius:7px;padding:7px 14px">Stop</button>
    <span id="status" style="margin-left:8px"></span>
    <script>
    const text = __TEXT__;
    const auto = __AUTO__;
    const style = __STYLE__;
    const status = document.getElementById("status");
    const synth = window.speechSynthesis;
    function speak() {
      if (!synth || !window.SpeechSynthesisUtterance) {
        status.textContent = "Speech playback is unavailable in this browser."; return;
      }
      const voices = synth.getVoices().filter(v => v.localService && /^en(-|_)/i.test(v.lang));
      if (!voices.length) {
        status.textContent = "No local English voice is ready. Try Speak reply again."; return;
      }
      const voice = voices.find(v => /Samantha/i.test(v.name)) || voices[0];
      synth.cancel();
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.voice = voice;
      utterance.lang = voice.lang;
      utterance.rate = style === "Calm and gentle" ? 0.94 : style === "Direct and concise" ? 1.0 : 1.04;
      utterance.pitch = style === "Calm and gentle" ? 1.02 : style === "Direct and concise" ? 1.05 : 1.12;
      utterance.onstart = () => { status.textContent = "Speaking"; };
      utterance.onend = () => { status.textContent = ""; };
      utterance.onerror = () => { status.textContent = "Press Speak reply to play."; };
      synth.speak(utterance);
    }
    document.getElementById("speak").onclick = speak;
    document.getElementById("stop").onclick = () => { if (synth) synth.cancel(); status.textContent = ""; };
    if (auto && synth) {
      let attempted = false;
      const start = () => { if (!attempted && synth.getVoices().length) { attempted = true; speak(); } };
      synth.addEventListener("voiceschanged", start);
      setTimeout(start, 250);
      setTimeout(() => { if (!attempted) status.textContent = "Press Speak reply to play."; }, 1200);
    }
    </script></body></html>"""
    return (html.replace("__AUTO__", "true" if autoplay else "false")
            .replace("__STYLE__", voice_style).replace("__TEXT__", payload))
