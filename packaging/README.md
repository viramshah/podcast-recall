# Building the R1 tester app

`make app` builds `dist/Podcast Recall.app` and `dist/PodcastRecall-<version>.dmg` (Apple Silicon
only). Send testers the `.dmg` and [`docs/R1_Tester_Guide.md`](../docs/R1_Tester_Guide.md).

## Before the first build (once)

1. **Tools:** a Mac with an Apple chip, Xcode command line tools (`xcode-select --install`), and
   [uv](https://docs.astral.sh/uv/). The build downloads Python and the locked dependencies.
2. **Google OAuth client (shared, testing mode)**, in Google Cloud Console, in the project that
   has the YouTube Data API v3 enabled:
   - *OAuth consent screen:* User type **External**, publishing status **Testing**. Scope:
     `https://www.googleapis.com/auth/youtube.readonly` only.
   - *Test users:* add each tester's Google address (up to 100). Anyone else sees "Access
     blocked"; the app tells them to send you their address.
   - *Credentials → Create credentials → OAuth client ID → **Desktop app***. Download the JSON.
   - In testing mode Google expires the sign-in after 7 days; the app shows "Time to reconnect
     Google" and the tester clicks Reconnect.
3. **Podcast Index key:** the key and secret from podcastindex.org. It is built into the tester
   app (decision of 2026-12-02); replace it before the 50-person beta.

## Where the secrets go (never in git)

The build reads each value from the first place that has it:

| Value | 1. Environment variable | 2. `packaging/build_config.local.json` | 3. The command line's own file |
|---|---|---|---|
| Google Desktop client JSON | `PR_GOOGLE_CLIENT_SECRET_FILE=/path/client.json` | `"google_client_secret_file"` | `~/.podcast-recall/client_secret.json` |
| Podcast Index key / secret | `PODCASTINDEX_KEY`, `PODCASTINDEX_SECRET` | `"podcastindex_key"`, `"podcastindex_secret"` | `~/.podcast-recall/podcastindex.env` |
| Feedback address (optional) | `PR_FEEDBACK_EMAIL` | `"feedback_email"` | — |
| Pinned Ollama download (optional) | `PR_OLLAMA_URL`, `PR_OLLAMA_SHA256` | `"ollama_url"`, `"ollama_sha256"` | — |

`packaging/build_config.local.json` is git-ignored; copy `build_config.example.json` to create
it. If you already use the command line, column 3 means `make app` needs no setup. The values
are written only into `dist/Podcast Recall.app/Contents/Resources/` (`client_secret.json`,
`bundle_config.json`); `dist/` and `build/` are git-ignored, and `tests/test_packaging.py` fails if
a Google secret or token is ever committed. The build stops if a secret is missing (CI builds with
`PR_ALLOW_MISSING_SECRETS=1`, which makes an app that cannot sign in).

Anyone who has the `.dmg` can read these two values out of it. That is accepted for 4 testers
(a Desktop OAuth client cannot keep its secret anyway); rotate the Podcast Index key before a wider
beta.

## Build

```sh
make app                       # or: bash packaging/build_app.sh
PR_VERSION=0.1.1 make app      # set the version shown in Settings and in the file name
```

Steps: write the built-in settings → bundle Python 3.12 (python-build-standalone, via `uv`) →
install the locked dependencies (`uv export --frozen`) and this package → add ffmpeg (from
`imageio-ffmpeg`, or `PR_FFMPEG_BIN`) → precompile → `--self-check` (imports, ffmpeg,
certificates) → sign → `.dmg`.

**Signing.** By default the app is signed ad hoc. macOS then blocks the first open of a download;
the tester guide explains "Open Anyway". To avoid that, sign and notarize with a Developer ID:

```sh
xcrun notarytool store-credentials podcast-recall --apple-id you@example.com --team-id TEAMID
CODESIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)" NOTARY_PROFILE=podcast-recall make app
```

## Try it before sending it

1. Open the `.dmg`, drag the app to Applications, double-click it. The chat opens in your browser
   at `http://127.0.0.1:8765/` (the next free port if that one is taken).
2. Check: system check → downloads (about 10 GB with 16 GB of memory) → Continue with Google →
   sources → library build → first cited answer.
3. Quit from Settings → Quit. Logs: `~/.podcast-recall/logs/podcast-recall.log` (redacted).

## How the app runs

Double-click runs `Contents/MacOS/PodcastRecall` (`launcher.sh`): the bundled Python in isolated
mode runs `podcast_recall.desktop`. If the app is already running it opens the browser and exits.
Otherwise it starts the server in the background, waits for it, opens the browser and exits, so a
second double-click always brings the chat back. The server keeps running until Settings → Quit.
All data stays in `~/.podcast-recall/` (the AI runtime in `~/.podcast-recall/runtime/`); the
sign-in stays in the Keychain.
