# ⚡ YT-DLP Supercharged Downloader Workstation

[![Python](https://img.shields.io/badge/Python-3.8+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%7C%2011-0078D6?logo=windows)](https://microsoft.com)
[![yt-dlp](https://img.shields.io/badge/Powered%20By-yt--dlp-red?logo=youtube)](https://github.com/yt-dlp/yt-dlp)

An automated, cyber-styled terminal for **yt-dlp** that downloads videos and audio with **zero manual typing**, interactive **quality picker**, **browser cookie authentication**, **video trimming**, and **lossless audio**.

Whenever you copy a video link from YouTube, TikTok, Instagram, Twitter/X, Reddit, Kick, Rumble, etc., the terminal detects it from your clipboard and lets you pick quality or downloads automatically!

---

## 📦 Installation & Quick Start

### ⚡ Option 1: 1-Line PowerShell Web Installer (Fastest for Windows)
Open PowerShell and run this single command to install and set up your Desktop shortcut automatically:
```powershell
powershell -c "irm https://raw.githubusercontent.com/Realwaan/ytdlp-workstation/main/scripts/install.ps1 | iex"
```

---

### 🐍 Option 2: Install as a Python Package (`pip`)
You can install and run the workstation globally from any terminal using `pip`:
```bash
pip install git+https://github.com/Realwaan/ytdlp-workstation.git
```
*(Or via PyPI: `pip install ytdlp-workstation`)*

Once installed, launch it anytime from any directory:
```bash
ytdlp-workstation
```
*(Or: `python -m ytdlp_workstation`)*

---

### 💻 Option 3: Portable Clone & Run (Zero Installation)
If you prefer running it portably from a dedicated folder:
1. Clone or download this repo.
2. Double-click **`run.bat`** (or **`scripts\setup.bat`**).
   - Auto-checks and installs Python if needed
   - Downloads official `yt-dlp.exe` and `ffmpeg.exe`
   - Initializes local `downloads/` folder
3. Double-click **`scripts\create_desktop_shortcut.bat`** to pin a shortcut to your Desktop!

---

## Recover an interrupted queue

The interactive workstation saves unfinished jobs in `queue.sqlite3` beside `config.json`. After a restart, the queue opens **paused**. Run `queue` to review it, `cancel <ID>` to remove one job, `clearqueue` to remove all waiting jobs, or `resume` to start processing. After clearing a restored queue, run `resume` to start new downloads. The standalone rank runner uses an in-memory queue.

The preset and destination are fixed when you enqueue a job. Identical requests are blocked while queued or running. Different clip ranges, presets or destinations can be queued separately. Only one workstation at a time can use the recovery database. A second session logs a warning and runs in memory.

The database stores URLs, referers, filenames and output settings locally. Signed links can contain sensitive query parameters and can expire. Jobs with custom request headers are session-only. A crash during finalization can leave a completed file on disk and its job in the paused queue. Check the destination before resuming.

## File recovery and clipboard privacy

Use a dedicated downloads folder. Failed jobs leave recovery fragments and sidecar artwork in place. Startup reports pending fragments. Run `merge` to recover groups in the configured folder. A successful remux writes a separately named file if the destination already exists. Keep enough free space for the original, staging copy and remuxed output.

In the local `dashboard`, select **Retry** beside a failed or cancelled job to queue it with its saved options. The button stays disabled while that retry is queued or running. Older history entries may lack some settings. Raw cookies and request headers are excluded from retry settings.

In clipboard prompt mode, declining a link skips external lookups. Automatic mode can resolve links immediately. With no-watermark lookup enabled, TikTok links can be sent to TikWM. Disable that option in settings to skip these automatic lookups.

## Local verification

Run `python -m pytest` from the checkout. Rust-only tests require a compiled extension. Use `scripts\build_rust.bat` after installing the development dependencies and Rust toolchain. For a separate fallback run, set `YTDLP_WS_DISABLE_RUST=1` in the test process. The optional FFmpeg integration test uses a locally generated tone.

## 🚀 Quick Start

1. **Launch**:
   - Double-click **`YT-DLP Auto-Downloader`** on your **Desktop**, or
   - Double-click [run.bat](run.bat) in your checkout.
2. **Download & Pick Quality**:
   - Copy any video URL in your browser (`Ctrl+C`).
   - The terminal detects it and displays the **Video Quality Picker**:
     ```text
     ╔═══════════════════════════════════════════════════════════════╗
     ║ 🎥 PICK VIDEO QUALITY FOR THIS DOWNLOAD                       ║
     ║  [1] 4K / 2160p (Best Available) - Maximum possible resolution║
     ║  [2] 1440p (2K Quad HD)          - Ultra high quality         ║
     ║  [3] 1080p (Full HD)             - Recommended quality & size ║
     ║  [4] 720p  (HD)                  - Fast download, smaller size║
     ║  [5] 480p  (SD Standard)         - Low bandwidth              ║
     ║  [6] 360p  (Data Saver)          - Smallest video file size   ║
     ║  [7] Audio MP3 (320kbps)         - MP3 with artwork & tags    ║
     ║  [8] Audio M4A (Original AAC)    - Direct audio extraction    ║
     ║  [9] Audio FLAC (Lossless Studio)- Audiophile CD quality      ║
     ║  [a] Audio OPUS (Next-Gen)       - Ultra-efficient audio      ║
     ║  [b] Audio WAV (Raw PCM)         - Uncompressed audio for DAW ║
     ║  [0] Universal MKV (All Subs)    - Preserves all subtitles    ║
     ║  [f] Inspect All Formats (-F)    - Pick exact format ID table ║
     ║  [s] Skip / Cancel                                            ║
     ╚═══════════════════════════════════════════════════════════════╝
     ```
   - Press a **single key** (`1`-`9`, `a`, `b`, `0`) or press **`Enter`** to download in default best quality!

---

## 🎛️ Terminal Power Commands & Shortcuts

Type these commands directly at the `>>> ` prompt anytime:

| Command | Action |
|---|---|
| *(Copy in browser)* | Detects copied URL and triggers quality picker or auto-download |
| `<URL>` | Paste any URL directly to download |
| `play <song/artist>` | Search YouTube Music & instant download top track in **320kbps MP3** with cover art |
| `yt <query>` | Search YouTube and interactively pick from top 5 search results |
| `info <URL>` | Inspect video details, max resolution, audio codecs, and subtitles before downloading |
| `spotify <URL>` | Download Spotify track, album, or playlist in **320kbps MP3** with tags & art |
| `queue` / `qstatus` | View real-time concurrent queue status and parallel workers |
| `workers <1-5>` | Set number of concurrent parallel downloads *(e.g. `workers 3`)* |
| `fragments`, `fragments auto`, `fragments 1-32` | Show or set parallel fragments for new segmented downloads |
| `pause` / `resume` | Pause or resume processing of the download queue |
| `cancel <ID>` | Cancel a queued or active download |
| `clearqueue` | Remove all waiting jobs from the saved and live queue |
| `codec <compat/quality>` | Force H.264/AAC for TV compatibility or AV1/VP9 for maximum quality |
| `archive [toggle/clear]` | Manage `--download-archive` duplicate blocker |
| `trim <start>-<end> <URL>` | Download only a specific time segment *(e.g. `trim 01:15-02:30 https://...`)* |
| `items <range> <URL>` | Download only specific playlist tracks *(e.g. `items 1-5 https://...`)* |
| `1080p <URL>` | Download immediately in **1080p Full HD** |
| `720p <URL>` | Download immediately in **720p HD** |
| `4k <URL>` / `1440p <URL>` | Download immediately in **4K** or **2K Quad HD** |
| `480p <URL>` / `360p <URL>` | Download in **480p** or **360p** Data Saver |
| `mp3 <URL>` | Download as **320kbps MP3** with album art & tags |
| `m4a <URL>` / `aac <URL>` | Download as **Original AAC Audio** (.m4a) without re-encoding |
| `flac <URL>` | Download as **Lossless Studio FLAC** |
| `opus <URL>` / `wav <URL>` | Download as **OPUS** or raw **WAV** |
| `subs <URL>` | Force download and embed subtitles |
| `subs <lang> <URL>` | Embed subtitles in specific language *(e.g. `subs es URL`, `subs ja URL`)* |
| `subs list <URL>` | List all available subtitle languages for a video |
| `sb [on/off]` | Toggle SponsorBlock (auto-skip sponsored segments & intros) |
| `ref <referer> <URL>` | Download from cloud streaming servers with Referer header *(e.g. `ref https://videasy.net/ <m3u8_url>`)* |
| `site <name/url>` | Switch active streaming detector site *(e.g. `site cinejoy` or `site movy`)* |
| `f <URL>` | Inspect all available formats with `yt-dlp -F` and pick custom format ID |
| `cookies <browser>` | Borrow browser login session *(e.g. `cookies chrome`, `cookies edge`, `cookies off`)* |
| `limit <rate>` | Cap download speed *(e.g. `limit 5M`, `limit 10M`, `limit off`)* |
| `↑` / `↓` *(Arrow Keys)* | Recall previously entered commands and URLs from interactive history |
| `qmode` | Toggle Quality Picker (**Prompt Each Time** vs **Auto Use Default**) |
| `p` or `preset` | Change default quality preset (1-12) |
| `c` or `clip` | Toggle Clipboard Monitor (**Auto-detect** ➔ **Ask First** ➔ **Off**) |
| `o` or `open` | Open `downloads` folder in Windows File Explorer |
| `d` or `dir` | Change downloads folder destination |
| `h` or `history` [clear] | View recent download history (or `h clear` to reset) |
| `nowm <URL>` | Download clean unwatermarked video directly (TikTok, Douyin, CapCut) |
| `rank <#> [URL]` | YouTube Automation: download clean unwatermarked clip as `<#>.mp4` directly into `E:\YTAutomationFiles\src` |
| `<number>` *(e.g. `6`)* | Quick rank: type number directly at `>>> ` prompt to grab clipboard link and save as `6.mp4` |
| `rank list` / `rank dir` | View current ranked clips or inspect target automation folder |
| `sniff <URL>` | Sniff arbitrary webpage for embedded video streams (.m3u8/.mpd/.mp4) |
| `clean <1..N> [delogo/crop]` | Remove corner watermark (delogo) or crop banner from video |
| `norm [on/off/toggle]` | EBU R128 international broadcast audio loudness normalization (-16 LUFS) |
| `lyrics [on/off | song]` | Synchronized lyrics (.lrc) auto-downloading & LRCLIB search query |
| `dashboard` / `web [port]` | Open the local dashboard to monitor the queue, see errors and retry jobs |
| `sub <list/add/toggle/check>` | Automated channel subscriptions & background upload monitor |
| `webhook <list/add/test>` | Discord and HTTP JSON webhook completion notifications |
| `batch <file.txt>` | Import multi-line text file of URLs and enqueue downloads |
| `rust [status/bench/on/off]` | Inspect, live-benchmark, or toggle the native PyO3 Rust acceleration engine (`ytdlp_rust_core`) |
| `s` or `settings` | Full interactive settings menu |
| `u` or `update` | Run `yt-dlp -U` to update yt-dlp to latest version |
| `cls` or `clear` | Clear screen and reprint status dashboard |
| `q` or `exit` | Exit the terminal |

---

## 🦀 Native Rust Performance Core (`ytdlp_rust_core`)

The workstation includes an optional native Rust PyO3 extension (`rust_core/`) with an automatic pure-Python fallback:
- **Tokio HTTP/2 HLS (`.m3u8`) Turbo Engine**: Streams VOD HLS segments concurrently over pooled HTTP/2 sockets directly into a single coalesced file (zero `*-Frag<N>` disk churn), delegating encrypted or multi-audio manifests transparently to `yt-dlp`.
- **64 KiB Buffered MP4 Box Walker & 16 MiB Coalesced Stitcher**: Walks 32/64-bit ISO BMFF (`ftyp`/`moov`/`mdat`) headers and merges fragments outside Python's GIL with Windows `FILE_FLAG_SEQUENTIAL_SCAN` read-ahead hints.
- **Linear-Time DFA URL, Archive & Telemetry Parsers**: Accelerates batch URL sanitization, HTML/JSON-LD stream sniffing, `archive.txt` indexing, and `yt-dlp`/`aria2c` progress parsing by **15–30x**.
- **Local Rebuild & Live Benchmark**: Run `scripts\build_rust.bat` locally to compile the `abi3` wheel, or type `rust bench` inside the workstation terminal to benchmark Rust vs. Python on your hardware.

---

## 🍪 Browser Cookie Integration (Bypass Login & Age Walls)

To download age-restricted YouTube videos, Instagram posts, or Twitter/X sensitive clips:
1. In the terminal, type:
   ```text
   cookies chrome
   ```
   *(or `cookies edge`, `cookies firefox`, `cookies brave`)*
2. That's it! `yt-dlp` will automatically use your browser session to download login-restricted videos with no prompts or sign-in blocks.

---

## ✂️ Video Trimming & Clip Extractor

Use either command to request a time range. Automatic filenames include the range, such as `[clip 01.15-02.30]`, so the full recording and different clips can coexist. If you set a custom filename template, choose a distinct name for each clip. Clips bypass the download archive.
```text
trim 01:15-02:30 https://www.youtube.com/watch?v=...
clip 10:00-15:00 https://www.youtube.com/watch?v=...
```

---

## ☁️ Cloud Video Servers & Web Embeds (VidEasy, FileMoon, StreamTape, etc.)

Third-party movie/anime embed servers (like **VidEasy**, FileMoon, StreamTape, VidCloud, etc.) deliver standard **HLS (`.m3u8`)** or progressive `.mp4` chunks. They do not use commercial DRM encryption, but they **require an HTTP Referer header** to prevent hotlinking (which causes `403 Forbidden` if missing).

### How to Download from VidEasy or Cloud Servers:
1. Open the video page in your web browser (Chrome, Edge, or Firefox).
2. Press **`F12`** to open Developer Tools, then switch to the **Network** tab.
3. In the filter box, type **`m3u8`**.
4. Play the video for 2–3 seconds. A request ending in `.m3u8` (e.g., `playlist.m3u8` or `master.m3u8`) will appear in the list.
5. Right-click the `.m3u8` request ➔ **Copy** ➔ **Copy URL**.
6. In the terminal, run:
   ```text
   ref https://videasy.net/ <pasted_m3u8_url>
   ```
   *(Or replace `https://videasy.net/` with the domain of the website where you watched the video)*
7. The terminal passes `--referer` to `yt-dlp`, bypasses the 403 block, picks the highest resolution video stream, and compiles the full video with audio into your `downloads` folder!

> [!NOTE]
> **Commercial DRM Platforms (Netflix, Disney+, Prime Video, etc.)**: These services do not use open HLS or direct cloud files; they enforce proprietary Widevine/PlayReady hardware-level digital rights management (DRM) and license exchange handshakes. `yt-dlp` does not decrypt or bypass hardware DRM. Open cloud streaming servers and web embeds (VidEasy, etc.), however, use standard unencrypted streams and are fully supported.

---

## 🎵 Spotify Studio Engine (Tracks, Albums & Playlists)

The workstation features built-in Spotify media extraction:
- **Zero API Keys Required**: Uses public Spotify oEmbed and Web Embed JSON data directly.
- **Auto-Clipboard Detection**: Copy any `open.spotify.com/track/...`, `/album/...`, or `/playlist/...` link (or shortlink `spotify.link/...`), and the terminal immediately detects and queues it!
- **High-Fidelity 320kbps MP3**: Downloads the highest available studio master audio match.
- **Official Spotify Album Art & ID3 Tags**: Embeds the official high-resolution album cover and tags (`Artist`, `Title`, `Album`, `Track Number`).
- **Organized Album Subfolders**: Albums and playlists are automatically grouped into their own dedicated subfolder (`downloads/<Artist> - <Album>/01 - <Track>.mp3`).

---

## 🎧 Instant YouTube Audio Search (`play`) & Video Finder (`yt`)

Download music and videos without ever leaving the terminal or opening your browser:
- **Instant Audio (`play <song>`)**:
  ```text
  play hotel california eagles
  ```
  Searches YouTube, selects the top match, downloads the best audio stream, converts to 320kbps MP3, and embeds thumbnail cover art in one command.
- **Interactive Search (`yt <query>`)**:
  ```text
  yt synthwave radio
  ```
  Displays the top 5 YouTube results with video titles, channel names, and durations. Press `1`-`5` to download any item, `a` to download all 5, or `s` to cancel.

---

## 🔎 Media Inspector & Stream Inspector (`info`)

Inspect detailed video and stream properties before committing to a download:
```text
info https://www.youtube.com/watch?v=...
```
Displays:
- Video title, channel/uploader, view count, and upload date
- Exact duration and duration formatted in HH:MM:SS
- All available video resolutions (from 4K/2160p down to 360p) with container formats
- Available audio streams (M4A, OPUS, WebM) with sample rates and bitrates
- All available subtitle and closed-caption languages

---

## 🛡️ SponsorBlock Integration (`sb`)

Auto-skip YouTube sponsors, intro cards, self-promos, and channel subscribe reminders:
```text
sb on       # Enable SponsorBlock auto-skipping
sb off      # Disable SponsorBlock
sb          # Toggle on/off
```
When enabled, SponsorBlock segments are automatically trimmed directly during the stream merge process.

---

## ⌨️ Command History with Arrow Keys & History Management

- **Up & Down Arrow Navigation**: Press `↑` and `↓` at the `>>>` prompt to cycle through previously typed commands, URLs, and search queries.
- **History Reset**: View recent downloads with `history` (or `h`), and reset the log anytime with:
  ```text
  h clear
  ```

---

## 💾 Disk Space Safety Guard

The workstation actively monitors your target download drive:
- **Dashboard Badge**: Displays available free disk space directly in the status header (e.g. `156.8 GB Free`).
- **Low-Space Warning**: If free disk space drops below **1.0 GB**, the terminal proactively alerts you before initiating heavy video downloads to avoid incomplete files or corrupted system drives.

---

## Download speed

Use `limit off` to remove the workstation's rate cap. With `workers 1` and no cap, `fragments auto` requests up to 32 segments in parallel for HLS Turbo and yt-dlp's native fragmented downloads. Other automatic configurations use 16 per job. These settings take effect when the next job starts.

Run `fragments` to see the current setting. More requests can help when a server takes time to respond. If your host starts returning errors or speeds drop, try `fragments 16` or `fragments 8`. The setting does not change the number of connections used for ordinary direct files.

## 🛡️ Download retries and antivirus compatibility

Both engines use temporary `.part` files. For ordinary direct media links, the queue makes a short HTTP HEAD request to check for byte ranges, a known length and a strong ETag. When all three are available, it uses yt-dlp's HTTP downloader and a job-specific folder under `.workstation-parts`. The same job or a retry can continue from the saved offset if the URL and version still match. Ineligible transfers, including clips, playlists, authenticated requests and HLS, use the normal restart policy. Set `resume_direct_downloads` to `false` in `config.json` to disable these checks.

HTTP and fragment retries use exponential delays capped at 20 seconds. File access and fragment downloads allow up to 25 retries. A fragment that remains unavailable fails the job. If a file lock persists, close applications using the file before retrying.

The queue uses FFprobe when available to sample up to 128 packets per reported output. It looks for audio or video beyond attached artwork before adding new IDs to the archive. This check can catch invalid containers and empty streams. Damage later in a file may go undetected. A failed check leaves the file in place for inspection. Move it before retrying if necessary. With `verify_media` disabled or FFprobe missing, yt-dlp uses basic non-empty output checks. Archive skips require no new output.

---

## 🔔 Native Windows Desktop Notifications

Whenever a download completes, a native Windows 10/11 Toast notification pops up in the bottom-right corner of your screen showing the file title, duration, and download status—so you always know when your video is ready even if the terminal is minimized!

---

## 🌐 Supported Video Sites & Links (1,750+ Websites)

Powered by `yt-dlp`:
- **Social & Video Platforms**: YouTube, Shorts, TikTok, Instagram (Reels/Stories/Posts), Twitter/X, Facebook, Reddit, Twitch (Clips & VODs), Vimeo, Bilibili, Dailymotion, Pinterest, Threads, Snapchat, Tumblr, LinkedIn.
- **Livestreams & Hosts**: Kick, Rumble, Streamable, Loom, VK, OK.ru, Odysee, BitChute, Archive.org.
- **Audio & Podcasts**: SoundCloud, Bandcamp, Mixcloud, YouTube Music.
- **Direct Video Streams**: Any link ending in `.mp4`, `.m3u8`, `.webm`, `.mov`, `.mkv`, `.ts`, `.mpd`, etc.

---

## 📁 Repository Structure

| Path | Description |
|---|---|
| [run.bat](run.bat) | **1-Click Launcher** - Double-click to launch the workstation immediately |
| [bin/](bin/) | Local executables, excluded from Git (`yt-dlp.exe`, `ffmpeg.exe`, `ffprobe.exe`, `aria2c.exe`) |
| [data/](data/) | User configuration, history logs, and download archive (`config.json`, `history.json`, `archive.txt`, `queue.sqlite3`) |
| [scripts/](scripts/) | Setup utilities, desktop shortcut creator, and installer scripts |
| [ytdlp_workstation/](ytdlp_workstation/) | Core modular package (`core/`, `engine/`, `extractors/`, `queue/`, `web/`, `utils/`, `cli/`) |
| [downloads/](downloads/) | Default folder where downloaded media and music are saved |
| [tests/](tests/) | Local pytest unit and integration tests |
| [pyproject.toml](pyproject.toml) | Modern PEP 621 Python package configuration (v2.1) |
| [requirements.txt](requirements.txt) | Python dependencies (`colorama`, `pyperclip`, `yt-dlp`) |
| [.gitignore](.gitignore) | Git ignore rules excluding binaries (>100MB), personal downloads, and user logs |
| [LICENSE](LICENSE) | Open source MIT License |

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).

