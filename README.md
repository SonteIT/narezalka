# narezalka

Turn long videos and live streams into captioned vertical clips, ready to post. Free and open source: run it on
your own computer or server, with your own AI key.

Paste a YouTube, Twitch or Kick link (or upload a file) and narezalka finds the moments worth clipping, cuts them to
9:16, adds word-by-word captions and a hook, and can post them to your connected accounts. It can also record a
creator's live stream and clip the highlights while the stream is still running.

## What it does

- **Clips from any video.** Transcribes the audio, asks an AI which moments would hold a stranger's attention, and
  renders each one with captions in one of three styles.
- **A small editor before clipping.** Trim the start and end, change volume or mute, speed up or slow down, and rotate
  or flip the picture. The original is left as it is: the edits only shape the version the clips are made from.
- **Live clipping.** Records a stream into a rolling buffer and clips as it happens, using loudness, chat activity
  and the transcript.
- **Workspaces per creator.** Channels, clip settings, posting rules and an activity log for each creator you clip.
- **Posting.** Connect YouTube, Instagram and TikTok in one click, then queue or auto-post finished clips, with
  spacing and daily caps (see [DEPLOY.md](DEPLOY.md#connecting-youtube-instagram-and-tiktok) for the one-time setup).
- **No sign-in on your own computer.** It opens straight into the dashboard. On a shared server, switch accounts on
  (`NAREZALKA_ACCOUNTS=1`) for email or Google sign-in and an admin dashboard.
- **Your own AI.** Gemini, OpenAI, Grok, Groq, OpenRouter, Claude, a local model through Ollama, or anything that
  speaks the OpenAI chat format. No key at all also works: clips are then picked by loudness.

## Quick start

You need Python 3.10 or newer and `ffmpeg`. On Windows: `winget install Gyan.FFmpeg`. On a Mac: `brew install ffmpeg`.
On Linux: `sudo apt install ffmpeg`. narezalka finds it by itself and tells you in the dashboard if it is missing.

Put narezalka in a short folder that stays put: `C:\narezalka` on Windows, `~/narezalka` on a Mac or Linux. Not inside a
temporary folder or an AI assistant's workspace: those get cleaned up, and on Windows a folder that deep stops the
speech model from loading (Windows can't open files whose full path is over 260 characters). If an AI assistant
installs it for you, it should ask you where to put it first ([AGENTS.md](AGENTS.md) tells it to).

On Windows:

```bash
git clone <this repository> C:\narezalka
```

```bash
cd C:\narezalka
```

On a Mac or Linux:

```bash
git clone <this repository> ~/narezalka
```

```bash
cd ~/narezalka
```

```bash
pip install -r requirements.txt
```

Start the server:

```bash
python -m studio.server
```

The first start downloads the speech model by itself (about 480 MB, once; for captions in another language, such as
Russian, it downloads the multilingual Whisper model instead, about 460 MB).

Open http://127.0.0.1:8765. There is no sign-in: it opens straight into the dashboard. Go to **Settings, AI**, choose
your AI service, paste your key and press **Save and test** (see [Choose your AI](#choose-your-ai)).

## Windows app (.exe)

The desktop build starts the same server on `127.0.0.1` and opens it in its own window. If the native window cannot
start, it opens the default browser instead. Build it on Windows with:

```powershell
powershell -ExecutionPolicy Bypass -File build_exe.ps1
```

The build uses PyInstaller **onedir** on purpose. faster-whisper, sherpa-onnx, ctranslate2 and av ship native
libraries; onefile would unpack hundreds of megabytes into a temp folder on every start and is more often blocked by
antivirus. The script installs the build tools (PyInstaller and pywebview; see `requirements-desktop.txt`) if they are
missing, then writes `dist\narezalka\narezalka.exe`.

Put the whole `narezalka` folder in a short, permanent path (for example `D:\narezalka`) and run `narezalka.exe`.
Windows cannot load the speech model from paths that are too deep, so keep the full path well under 260 characters.

- **Data**: `data\` and `storage.json` are created next to `narezalka.exe`, so the folder is easy to back up and move.
  If the exe sits somewhere read-only (for example `C:\Program Files`), data goes to `%LOCALAPPDATA%\narezalka`
  instead. A `data` folder you already have next to the exe is used as it is.
- **Logs**: `data\logs\desktop.log`.
- **Settings**: an optional `.env` next to `narezalka.exe` is read before anything starts (keys, ports, limits). Do not
  put secrets inside the built folder or in git.
- **ffmpeg is not bundled**: install it (`winget install Gyan.FFmpeg`), or put `ffmpeg\bin` next to the exe.
- **First start** downloads the speech model (about 480 MB, once). The dashboard shows the progress, and the same
  messages are written to the log.
- **One copy at a time**: launching a second copy opens the first copy's page. Port 8765 is used when free, otherwise
  the next free port; set `NAREZALKA_PORT` to choose one.
- **No sign-in by default**, exactly like `python -m studio.server`. Set `NAREZALKA_ACCOUNTS=1` in `.env` for accounts.

`python -m studio.server`, Docker and the deploy files are unchanged. The desktop launcher is `desktop.py`; the
build recipe is `narezalka.spec`. `narezalka.exe --check` starts the server, waits for `/healthz`, prints the address
and stops, which is useful for checking a fresh build.

## Choose your AI

narezalka needs a chat model that can return JSON. The easy way is in the dashboard: **Settings, AI**. Pick the
service, paste your key, press **Find models** to choose from the service's own list, then **Save and test**. The
key is kept in the data folder on your machine and is never shown again.

If you prefer a file (or run a server), the same three things can go in `.env`. What is saved in the dashboard wins:

```ini
NAREZALKA_AI_PROVIDER=gemini
NAREZALKA_AI_MODELS=gemini-2.5-flash
NAREZALKA_AI_KEY=your-key-here
```

| `NAREZALKA_AI_PROVIDER` | Service | Where to get a key |
|---|---|---|
| `gemini` | Google Gemini | https://aistudio.google.com/apikey |
| `openai` | OpenAI | https://platform.openai.com/api-keys |
| `xai` | Grok (xAI) | https://console.x.ai |
| `groq` | Groq | https://console.groq.com/keys |
| `openrouter` | OpenRouter (many models, one key) | https://openrouter.ai/keys |
| `anthropic` | Claude | https://console.anthropic.com |
| `ollama` | A model on your own machine, no key | https://ollama.com |
| `custom` | Any OpenAI-compatible address: also set `NAREZALKA_AI_BASE_URL` | |

- `NAREZALKA_AI_MODELS` is the model id exactly as the service names it. Model names change often, so check the
  service's current list. Several ids separated by commas are tried in order, which gives you a fallback.
- A fast, inexpensive model is the right choice. A one-hour video is read in about four requests.
- You pay the AI service directly for what you use. The **AI usage** page in the app shows how many requests and
  tokens each video took.
- Speech to text does not use the AI service. It runs on your own machine, so audio never leaves it.

## Settings

Everything is set through environment variables, normally in a `.env` file next to this README.
[`.env.example`](.env.example) lists every setting with a short explanation. The ones that matter first:

| Setting | What it is for |
|---|---|
| `NAREZALKA_AI_PROVIDER`, `NAREZALKA_AI_MODELS`, `NAREZALKA_AI_KEY` | The AI that picks clips and writes titles (or set it in the dashboard) |
| `NAREZALKA_ACCOUNTS` | `1` makes everyone sign in. Use it on any server other people can reach |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Optional: Sign in with Google, and connecting YouTube |
| `NAREZALKA_SMTP_*`, `NAREZALKA_MAIL_FROM` | Optional: confirmation and password emails |
| `NAREZALKA_DATA` | Where videos, clips and the database are kept (default `./data`) |

`.env`, the `secrets/` folder and all user data are ignored by git. Keep keys there, never in the code.

## Admins

This only matters with accounts switched on (`NAREZALKA_ACCOUNTS=1`); without them you are the owner and can do
everything. An account is an admin only when the database says so. No email address is special in the code and no web request
can change a role. Do it on the machine that runs narezalka:

```bash
python -m studio.admin grant you@example.com
```

`revoke` and `list` work the same way. The admin dashboard is at `/admin` and answers "not found" to everyone else.

## How it is built

| Part | What it is |
|---|---|
| `studio/` | The server: FastAPI, the clip pipeline, live recording, accounts |
| `studio/ai.py` | The only file that talks to an AI service. Add a provider here |
| `web/` | The pages: landing, sign-in, the app, the admin dashboard (plain HTML, CSS and JavaScript, no build step) |
| `desktop.py`, `narezalka.spec`, `build_exe.ps1` | The Windows window launcher and its PyInstaller build (onedir) |
| `tests/` | Tests that run against a throwaway copy of the app |
| `deploy/`, `Dockerfile`, `docker-compose.yml` | One-server deployment with PostgreSQL and automatic HTTPS |

Video work is done with `ffmpeg` and `yt-dlp`. Speech is transcribed with `sherpa-onnx` and the Parakeet model
(English), or with `faster-whisper` and a Whisper model when the captions are in another language (`NAREZALKA_CAPTION_LANG`).
Data is kept per user: accounts in the database (SQLite on your own computer, PostgreSQL on a server), videos and
clips in each user's own folder. [AGENTS.md](AGENTS.md) is a short map of the code for contributors and AI coding
assistants.

## Where your videos and clips are kept

Everything narezalka keeps is in one folder: videos, clips, recordings, creators, settings and the speech model. By
default it is the `data` folder inside narezalka. **Settings, Storage** shows the folder and how much room its drive
has, opens it in one click, and lets you move it to another drive: choose the new folder, and narezalka moves
everything there the next time it starts. If the drive is nearly full, narezalka says so and stops taking new videos
until there is room. (`NAREZALKA_DATA` in `.env` still works and takes priority.)

By default the **Скачать** buttons use the browser's own download folder. In local mode (sign-in off), set
`NAREZALKA_DOWNLOAD_DIR=C:\Clips` in `.env` and the same buttons copy each finished clip into that folder instead,
named after its title; a name that already exists gets ` (2)`. The folder is created if needed. This is off when
accounts are on, so several people never write into one shared folder. For the Windows app, put the same line in
the `.env` next to `narezalka.exe`.

## Updating

By default narezalka does not check for updates and does not contact any upstream repository. To update an
installed copy, replace the folder with a newer one and restart it (your `.env`, keys and clips are not touched).
If you installed it with git, `git pull && pip install -r requirements.txt` and restart (with Docker:
`git pull && docker compose up -d --build`).

If you want the in-dashboard "new version" notice, point it at your own repository: set
`NAREZALKA_UPDATE_REPO=owner/repo` and `NAREZALKA_UPDATE_CHECK=1` in `.env`. It then asks GitHub once a minute, and
only the two commit ids are sent.

## Deploy

[DEPLOY.md](DEPLOY.md) walks through a single server with Docker: the app, PostgreSQL, and Caddy for HTTPS.

```bash
docker compose up -d --build
```

## How it behaves under load

- The page asks the server one small question every few seconds. When nothing has changed, the answer comes
  straight from memory.
- Each person's videos wait in their own line and the lines take turns, so one person cannot hold everyone up.
- The server measures its own processor, memory and disk every second. Extra videos and recordings start only
  while there is room, wait briefly when it is nearly full, and continue the moment it frees up.
- There are no limits on upload size, video length, recordings, creators or storage unless you set them in
  `.env`. Twenty videos can be sent at once. Request sizes are always capped, so junk can't fill the memory.

## Tests

```bash
python tests/run.py
```

This starts a copy of the app on a spare port with an empty temporary data folder, runs the permission, abuse and
queue tests against it, then removes it. It needs no keys and never touches real data.

## Security

- With sign-in off, narezalka listens on this computer only (`127.0.0.1`), refuses changes sent by other websites,
  and only answers to its own address. Do not expose it to the internet that way: turn accounts on.
- Passwords are stored only as salted scrypt hashes. Sessions are random tokens stored hashed; cookies are HTTP-only.
- Every route works out who is asking from the session, never from the request, so users only reach their own data.
- Only known video sites are fetched, and text from videos is treated as data when it is shown to the AI.
- Found a problem? Please report it privately through the repository's security advisories instead of opening a
  public issue.

## Using it responsibly

Clip videos you made, or have permission to use. You are responsible for the rights to what you download, clip and
post, and for following the terms of the sites you fetch from and post to.

## Licence

[MIT](LICENSE). Caption fonts in `studio/fonts/` (Anton, Archivo Black, Poppins, Montserrat Alternates) are under
the SIL Open Font License; the licence texts are in the same folder.
