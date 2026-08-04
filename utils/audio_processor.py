import os
import tempfile
import uuid
import shutil
import yt_dlp
from pydub import AudioSegment


def download_youtube_audio(url: str, output_dir: str) -> str:
    output_path = os.path.join(output_dir, "%(title)s.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": output_path,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "wav",
                "preferredquality": "192",
            }
        ],
        "quiet": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filename = ydl.prepare_filename(info).replace(".webm", ".wav").replace(".m4a", ".wav")
    return filename


def convert_to_wav(input_path: str, output_dir: str) -> str:
    """Convert any audio/video file to WAV format using pydub."""
    output_path = os.path.join(output_dir, f"converted_{uuid.uuid4().hex}.wav")
    audio = AudioSegment.from_file(input_path)
    audio = audio.set_channels(1).set_frame_rate(16000)  # 16kHz
    audio.export(output_path, format="wav")
    return output_path


def chunk_audio(wav_path: str, output_dir: str, chunk_minutes: int = 10) -> list:
    audio = AudioSegment.from_wav(wav_path)
    chunk_ms = chunk_minutes * 60 * 1000
    chunks = []
    for i, start in enumerate(range(0, len(audio), chunk_ms)):
        chunk_path = os.path.join(output_dir, f"chunk_{i}.wav")
        chunk = audio[start:start + chunk_ms]
        chunk.export(chunk_path, format="wav")
        chunks.append(chunk_path)
    return chunks


def process_input(source: str) -> tuple[list, str]:
    temp_dir = tempfile.mkdtemp(prefix="video_agent_")
    try:
        if source.startswith("http://") or source.startswith("https://"):
            print("Detected YouTube URL, downloading audio...")
            wav_path = download_youtube_audio(source, temp_dir)
        else:
            print("Detected local file, converting to WAV...")
            wav_path = convert_to_wav(source, temp_dir)

        print("Chunking audio...")
        chunks = chunk_audio(wav_path, temp_dir)
        print(f"Audio ready - {len(chunks)} chunk(s) created.")
        return chunks, temp_dir
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def cleanup_temp_dir(temp_dir: str) -> None:
    shutil.rmtree(temp_dir, ignore_errors=True)
