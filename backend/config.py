import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

ARIA2_RPC_URL = os.getenv("ARIA2_RPC_URL", "http://127.0.0.1:6800/jsonrpc")
ARIA2_TOKEN = os.getenv("ARIA2_TOKEN", "")
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", str(Path.home() / "Downloads")))
DATA_DIR = Path(os.getenv("DATA_DIR", str(Path.home() / ".local/share/interlace")))
TMDB_TOKEN = os.getenv("TMDB_TOKEN", "")
TMDB_LANGUAGE = os.getenv("TMDB_LANGUAGE", "en-US")
UPLOAD_TMP_DIR = Path(os.getenv("UPLOAD_TMP_DIR", str(DOWNLOAD_DIR / ".interlace-tmp")))
THUMBNAIL_CACHE_DIR = Path(os.getenv("THUMBNAIL_CACHE_DIR", str(DOWNLOAD_DIR / ".thumbnails")))
CONSOLE_HOST = os.getenv("CONSOLE_HOST", "0.0.0.0")
CONSOLE_PORT = int(os.getenv("CONSOLE_PORT", "8000"))
INTERLACE_VERSION = os.getenv("INTERLACE_VERSION", "0.1.0-dev")
INCANDENZA_DEVICES = Path(os.getenv("INCANDENZA_DEVICES", "~/.config/incandenza/devices.toml")).expanduser()
YT_DLP_PATH = os.getenv("YT_DLP_PATH", "")
# With the 8 s a relay has for its first bytes it stays below the 30 s the phones wait.
STREAM_RESOLVE_TIMEOUT = 20
STREAM_COOKIES_FILE = os.getenv("STREAM_COOKIES_FILE", "")
STREAM_IMPERSONATE = os.getenv("STREAM_IMPERSONATE", "chrome")
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "")
FFMPEG_RUNTIME_DIR = Path(
    os.getenv("FFMPEG_RUNTIME_DIR", str(Path(__file__).resolve().parent / ".runtime" / "ffmpeg"))
)
FFPROBE_PATH = os.getenv("FFPROBE_PATH", "")
MEDIA_PROBE_TIMEOUT = 20
MEDIA_PROBE_CONCURRENCY = 2
STREAM_RELAY_BASE_URL = os.getenv("STREAM_RELAY_BASE_URL", "http://127.0.0.1:8000")
STREAM_RELAY_INITIAL_BUFFER = int(os.getenv("STREAM_RELAY_INITIAL_BUFFER", "8"))
STREAM_RELAY_READ_RATE = float(os.getenv("STREAM_RELAY_READ_RATE", "1.25"))
