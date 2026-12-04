import os
import re
import glob
import uuid
import shlex
import asyncio
import subprocess
import threading
from pathlib import Path

import requests
import edge_tts
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
from faster_whisper import WhisperModel

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
WORK = "/tmp/movie-recap-jobs"
os.makedirs(WORK, exist_ok=True)

app = Flask(__name__)
CORS(app)
JOBS = {}
LOCK = threading.Lock()
MODEL = None
MODEL_LOCK = threading.Lock()
q = shlex.quote

STYLES = {
    "normal": "a clear, neutral storyteller",
    "thriller": "tense and suspenseful",
    "funny": "light and humorous",
    "emotional": "emotional and touching",
}
VOICES = {"my-MM-ThihaNeural", "my-MM-NilarNeural"}


def get_whisper():
    global MODEL
    if MODEL is None:
        with MODEL_LOCK:
            if MODEL is None:
                MODEL = WhisperModel("small", device="cpu", compute_type="int8")
    return MODEL


def sh(cmd, cwd=None):
    result = subprocess.run(
        cmd, shell=True, cwd=cwd, capture_output=True, text=True
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout)[-1000:])
    return result.stdout


def duration(path):
    value = sh(
        f"ffprobe -v error -show_entries format=duration -of csv=p=0 {q(path)}"
    ).strip()
    return float(value)


def gemini(prompt):
    if not GEMINI_API_KEY:
        raise RuntimeError("Backend Settings ထဲမှာ GEMINI_API_KEY Secret မထည့်ရသေးပါ")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    response = requests.post(
        url,
        params={"key": GEMINI_API_KEY},
        json={"contents": [{"parts": [{"text": prompt}]}]},
        timeout=300,
    )
    if response.status_code != 200:
        raise RuntimeError("Gemini error: " + response.text[:400])
    data = response.json()
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("Gemini က recap စာသားမပြန်ပေးပါ")


def make_script(transcript, job):
    is_myanmar = job["language"] == "my"
    sentence_count = job["length_min"] * 9
    language = "Burmese (Myanmar Unicode, not Zawgyi)" if is_myanmar else "English"
    ending_rule = "- End every sentence with ။" if is_myanmar else ""
    prompt = f"""You are a movie recap narrator. Below is a transcript of a movie.
Write a recap narration in {language}, in {STYLES[job["style"]]} tone.
Rules:
- Tell the story from beginning to end, including the ending.
- Write about {sentence_count} short sentences, ONE sentence per line.
- No numbering, headings, or emojis.
{ending_rule}
- Output only the narration.

TRANSCRIPT:
{transcript[:300000]}"""
    output = gemini(prompt)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("Recap စာသား မထုတ်နိုင်ပါ")
    return lines


async def create_tts(lines, voice, rate, folder):
    for index, line in enumerate(lines):
        output = f"{folder}/a{index:04d}.mp3"
        await edge_tts.Communicate(line, voice, rate=rate).save(output)


def srt_time(seconds):
    hours = int(seconds // 3600)
    minutes = int(seconds % 3600 // 60)
    secs = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{int(secs):02d},{int((secs % 1) * 1000):03d}"


def build(job_id, job):
    folder = f"{WORK}/{job_id}"
    os.makedirs(folder, exist_ok=True)

    def set_status(value):
        JOBS[job_id].update(status=value)

    set_status("၁/၆ Video ဒေါင်းလုဒ်လုပ်နေ...")
    sh(
        f'yt-dlp -f "bv*[height<=720]+ba/b[height<=720]/b" '
        f'--merge-output-format mp4 --no-playlist -o "source.%(ext)s" '
        f'{q(job["link"])}',
        cwd=folder,
    )
    sources = glob.glob(f"{folder}/source.*")
    if not sources:
        raise RuntimeError("Video file မတွေ့ပါ")
    source = sources[0]

    set_status("၂/၆ အသံကို စာသားပြောင်းနေ...")
    whisper = get_whisper()
    segments, _ = whisper.transcribe(source, vad_filter=True)
    transcript = " ".join(segment.text.strip() for segment in segments)
    if len(transcript) < 200:
        raise RuntimeError("ဒီ video မှာ စကားပြောအသံ မရှိသလောက်ပါ")

    set_status("၃/၆ Recap ဇာတ်လမ်း ရေးနေ...")
    lines = make_script(transcript, job)

    set_status("၄/၆ အသံဖန်တီးနေ...")
    voice = job["voice"]
    if job["language"] == "en":
        voice = "en-US-GuyNeural" if "Thiha" in voice else "en-US-JennyNeural"
    asyncio.run(create_tts(lines, voice, job["speed"], folder))

    elapsed = 0.0
    subtitles = []
    audio_list = []
    for index, line in enumerate(lines):
        audio_path = f"{folder}/a{index:04d}.mp3"
        clip_duration = duration(audio_path)
        subtitles.append(
            f"{index + 1}\n{srt_time(elapsed)} --> {srt_time(elapsed + clip_duration)}\n{line}\n"
        )
        audio_list.append(f"file 'a{index:04d}.mp3'")
        elapsed += clip_duration

    Path(f"{folder}/subs.srt").write_text("\n".join(subtitles), encoding="utf-8")
    Path(f"{folder}/alist.txt").write_text("\n".join(audio_list), encoding="utf-8")
    sh(
        "ffmpeg -y -f concat -safe 0 -i alist.txt "
        "-c:a libmp3lame -q:a 3 narration.mp3",
        cwd=folder,
    )

    narration_duration = duration(f"{folder}/narration.mp3")
    source_duration = duration(source)
    clip_count = max(8, min(int(narration_duration / 6), 120))
    clip_length = narration_duration / clip_count

    if job["aspect_ratio"] == "9:16":
        video_filter = "scale=-2:1280,crop=720:1280,setsar=1,fps=30"
    else:
        video_filter = (
            "scale=1280:720:force_original_aspect_ratio=decrease,"
            "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30"
        )

    clip_list = []
    for index in range(clip_count):
        set_status(f"၅/၆ Video ဇာတ်ကွက်ဖြတ်နေ {index + 1}/{clip_count}")
        start = index * max(source_duration - clip_length, 0) / max(clip_count - 1, 1)
        sh(
            f'ffmpeg -y -ss {start:.2f} -i {q(source)} -t {clip_length:.2f} '
            f'-an -vf "{video_filter}" -c:v libx264 -preset ultrafast '
            f'-crf 25 -pix_fmt yuv420p c{index:04d}.mp4',
            cwd=folder,
        )
        clip_list.append(f"file 'c{index:04d}.mp4'")

    Path(f"{folder}/clips.txt").write_text("\n".join(clip_list), encoding="utf-8")
    sh(
        "ffmpeg -y -f concat -safe 0 -i clips.txt -c copy video.mp4",
        cwd=folder,
    )

    set_status("၆/၆ အသံနဲ့ ပေါင်းနေ...")
    inputs = "-i video.mp4 -i narration.mp3"
    filters = []
    video_map = "0:v"
    audio_map = "1:a"

    if job["subtitles"]:
        font_size = 14 if job["aspect_ratio"] == "9:16" else 18
        filters.append(
            f"[0:v]subtitles=subs.srt:force_style="
            f"'FontName=Noto Sans Myanmar,FontSize={font_size},Outline=2,MarginV=30'[v]"
        )
        video_map = "[v]"

    music_path = "/app/music.mp3"
    if job["background_music"] and os.path.exists(music_path):
        inputs += f" -stream_loop -1 -i {q(music_path)}"
        filters.append("[2:a]volume=0.12[m];[1:a][m]amix=inputs=2:duration=first:dropout_transition=0[a]")
        audio_map = "[a]"

    command = f"ffmpeg -y {inputs} "
    if filters:
        command += f'-filter_complex "{ ";".join(filters) }" '
    command += f"-map {video_map} -map {audio_map} "
    command += "-c:v libx264 -preset ultrafast -crf 25 " if job["subtitles"] else "-c:v copy "
    command += "-c:a aac -shortest out.mp4"
    sh(command, cwd=folder)

    JOBS[job_id].update(done=True, status="ပြီးပါပြီ")
    for path in glob.glob(f"{folder}/c*.mp4") + glob.glob(f"{folder}/a*.mp3"):
        try:
            os.remove(path)
        except OSError:
            pass


def worker(job_id, job):
    with LOCK:
        try:
            build(job_id, job)
        except Exception as error:
            JOBS[job_id].update(
                done=False, error=str(error)[:700], status="မအောင်မြင်ပါ"
            )


@app.get("/")
def home():
    return "Recap server OK"


@app.get("/health")
def health():
    return jsonify(ok=True, service="movie-recap-backend")


@app.post("/recap")
def recap():
    data = request.get_json(force=True, silent=True) or {}
    try:
        job = {
            "link": str(data["link"]).strip(),
            "length_min": int(data["length_min"]),
            "language": data["language"],
            "voice": data["voice"],
            "speed": str(data["speed"]),
            "style": data["style"],
            "aspect_ratio": data["aspect_ratio"],
            "subtitles": bool(data["subtitles"]),
            "background_music": bool(data["background_music"]),
        }
    except (KeyError, TypeError, ValueError):
        return jsonify(error="ပို့တဲ့ data မပြည့်စုံပါ"), 400

    if not job["link"].startswith(("http://", "https://")):
        return jsonify(error="Link မှန်မှန်ထည့်ပါ"), 400
    if (
        job["length_min"] not in (5, 10, 15, 20)
        or job["language"] not in ("my", "en")
        or job["voice"] not in VOICES
        or job["style"] not in STYLES
        or job["aspect_ratio"] not in ("16:9", "9:16")
        or not re.fullmatch(r"[+-]\d{1,2}%", job["speed"])
    ):
        return jsonify(error="ရွေးချယ်မှု မှားနေပါတယ်"), 400

    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {"status": "တန်းစီစောင့်နေ...", "done": False, "error": None}
    threading.Thread(target=worker, args=(job_id, job), daemon=True).start()
    return jsonify(id=job_id), 200


@app.get("/status/<job_id>")
def status(job_id):
    return jsonify(JOBS.get(job_id, {"error": "job မတွေ့ပါ", "done": False}))


@app.get("/download/<job_id>")
def download(job_id):
    job = JOBS.get(job_id)
    if not job or not job.get("done"):
        return "not ready", 404
    output = f"{WORK}/{job_id}/out.mp4"
    if not os.path.exists(output):
        return "output missing", 404
    return send_file(
        output,
        mimetype="video/mp4",
        as_attachment=request.args.get("dl") == "1",
        download_name="recap.mp4",
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=7860, threaded=True)
