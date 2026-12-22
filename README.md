# podcast-adcutter

Removes ad reads from podcast episodes after Audiobookshelf downloads them.
You subscribe in Audiobookshelf (or any app that uses it) as usual. Nothing else to add or paste.
It runs entirely on your NAS: no cloud services, no GPU.

## What it does

It keeps a live connection to Audiobookshelf, so it starts within seconds of an
episode finishing its download or a podcast being added. It also checks every 15
minutes, in case the connection was down. The status line in the web UI says
**Live** while it's connected. For each episode added in the last 3 days:

1. **Ad chapters already marked?** If the episode's chapters have titles like
   "Ad break", "Sponsor: …", "Advertisement" or "Mid-roll", those chapters are cut.
   No transcription needed, so this takes a few seconds.
2. **No ad chapters?** The episode is transcribed locally with Whisper, and the
   detector looks for ad reads: an opening line ("this episode is brought to
   you by…", "support for this podcast comes from…") followed by a call to action
   ("go to example.com slash show", "use code…", "terms apply"). It cuts from the
   opening line to the last call to action, plus a following "and now back to the show".
3. The original is saved to `data/backups` (kept 7 days), the episode file is
   replaced, and Audiobookshelf is asked to rescan it so your app shows the new length.

**Cut or speed up.** By default ads are cut out. With `AD_ACTION=speed` (or
**Ads: Speed up** in the UI) they stay in but play faster, 3× by default
(`AD_SPEED`), with the pitch unchanged. Speeding up is more forgiving: if the
detector ever flags part of the show, you still hear it, just fast, and can rewind.

Chapters are moved to match, and tags and cover art are kept. Cutting copies the
audio without re-encoding, so quality is unchanged. Speeding up has to re-encode
the episode (at its original bitrate), which costs a little quality and some CPU
time; see below.

**New podcasts get your download settings.** Audiobookshelf adds a podcast with
auto-download off, so new episodes never arrive on their own. When a
podcast it hasn't seen before is added with that off, it gets: auto-download on,
checked daily at 06:00, 3 new episodes per check, 3 kept on disk. If it has no
episodes yet, its latest 3 are downloaded straight away. Each podcast is set up
once, so changes you make to one afterwards (say, keeping every episode of a
favourite) are kept. Change the numbers, or turn this off, on the Settings tab.
This also happens in dry run, since it doesn't touch any episode files.

**Episodes someone is partway through** are processed anyway, so their place can move by
up to the time saved. On the Settings tab you can change this to "only when nobody's place
would move" (stopped for 10 minutes and still before the first ad) or "leave them alone".
**Process anyway** on a skipped episode overrides the setting for that one.

**Never touched automatically:** episodes that everyone who started them has finished,
episodes older than `MAX_EPISODE_AGE_DAYS`, and shows listed in `EXCLUDE_PODCASTS`.

## Web UI

Open `http://<nas-ip>:8095`. Processing is fully automatic; the page is for
seeing what happened and fixing the odd mistake:

- **Status:** what it's doing right now (e.g. "Transcribing: Episode 212, for 2m"),
  when it last checked and when it checks next, with a **Check now** button.
- **Mode:** *Automatic* (edit episodes), *Dry run* (detect and log, change nothing) or
  *Paused*. A mode set here overrides `DRY_RUN` in `.env` and survives restarts.
- **Ads:** *Cut* or *Speed up*, with the speed (1.5×–5×). Applies to episodes
  processed from then on; overrides `AD_ACTION` / `AD_SPEED`.
- **Episodes:** everything it has handled, with status and listening time saved.
  Click one to see each ad with the words spoken in it, **Play the ad** (from the
  backup), **Play the join** (the seam in the edited file) or **Play it sped up**,
  **Restore original**, **Check again**, and the full transcript: search it, click a
  line to play from there; detected ads are shaded.
- **Shows:** a switch per show to stop processing it.
- **Log:** the latest log lines.
- **Settings:** the Audiobookshelf address and API key, with a **Test** button
  that shows who you're connected as. Saving tests first and takes effect
  immediately. The key is never shown again after saving. Also the download
  settings given to new podcasts (episodes to download, episodes to keep, daily check time).

The UI has no login. Keep port 8095 on your home network; don't forward it on
your router. Set `WEB_PORT=0` to turn it off.

## What it won't catch

Phrase detection is good at classic host-read sponsor spots. It will miss:
- ads with no spoken sponsor line or call to action (music-only promos, network promos for other shows),
- ads in other languages, unless you change `WHISPER_LANGUAGE`/`WHISPER_MODEL`,
- ads woven into conversation without the usual phrasing.

It is deliberately cautious: an opening line with no call to action after it is
left alone. Run it with `DRY_RUN=true` for a week and read the log before you let it cut.

## Speed on a low-power NAS

Measured on a 2-core Intel Celeron NAS (no GPU, no AVX) with the default
limits in `docker-compose.yml` (1.5 cores, low priority): `tiny.en` transcribed
a 58-minute episode in 7 minutes, about **8x real time**. So a new hour-long
episode is checked roughly 8–10 minutes after it downloads, and a backlog of
16 hours of audio takes about 2 hours. Episodes with ad chapters skip
transcription entirely. DSM and Audiobookshelf playback stay responsive.

**Speeding up** re-encodes the whole episode after transcription. On a desktop PC
limited to 1.5 cores a 68-minute MP3 took 48 seconds; expect a few minutes per
hour of audio on a NAS Celeron (not yet measured there). Cutting takes seconds.

Because of this delay, an episode can be played (or downloaded to your phone by
your app) before it has been cleaned. Copies on your phone keep their ads.

**Memory:** many 2-core NAS models ship with 2 GB. The container uses roughly 500 MB for a
1-hour episode, more for long ones (decoded audio is about 230 MB per hour). If
you run a lot else, upgrade the RAM or lower `mem_limit` and accept that very
long episodes may fail (they'll just be left untouched).

## Setup

### 1. Get an API key
Audiobookshelf → **Settings → API Keys** → create one for an **admin** user,
with no expiry (older versions: **Settings → Users** → your admin user → API token).
It must be an admin's, so the service can rescan items and see everyone's
progress. You'll paste it into the web UI in step 5.

### 2. Find your podcast folder
In Container Manager, open your Audiobookshelf container → **Settings → Volume**.
Note the line for podcasts, e.g. `/docker/audiobookshelf/podcasts` → `/podcasts`.
- The left side is the NAS folder (in SSH it's under `/volume1/...`).
- The right side is the path Audiobookshelf sees.

### 3. Put the files on the NAS
Make a folder such as `/volume1/docker/podcast-adcutter` (File Station works) and
put `docker-compose.yml` and `.env.example` from this repository in it.
Then:
- Copy `.env.example` to `.env` and leave `DRY_RUN=true` for now. You can set
  `ABS_URL` and `ABS_TOKEN` there too, or leave them for the Settings tab.
- In `docker-compose.yml`, change the podcasts volume line so the left side
  is your NAS folder and the right side matches what Audiobookshelf uses.
- Check `user:` matches the owner of your podcast files. Over SSH:
  `ls -ln /volume1/docker/audiobookshelf/podcasts` shows the numeric owner and group.
  If Audiobookshelf runs as root, files may be root-owned. In that case use
  `user: "0:0"`, or fix ownership first.
- Create an empty `data` folder next to `docker-compose.yml`.

### 4. Start it
`docker-compose.yml` uses the published image,
`ghcr.io/elliotsalisbury/podcast-adcutter:latest`, built for Intel/AMD (amd64)
by GitHub Actions on every push to `main`. You only need `docker-compose.yml`,
`.env` and a `data` folder on the NAS.

Container Manager → **Project → Create** → choose the folder → it finds
`docker-compose.yml` → start. Or over SSH:

```sh
cd /volume1/docker/podcast-adcutter
sudo docker compose up -d
sudo docker logs -f podcast-adcutter
```

To update later: Container Manager → **Project → Action → Build** (it pulls the
new image), or `sudo docker compose pull && sudo docker compose up -d`.
To build from source instead, replace the `image:` line with `build: .` and
copy the whole repository to the NAS.

The first transcription downloads the Whisper model (~75 MB for `tiny.en`) into `data/models`.

### 5. Connect, check the dry run, then turn it on
Open the UI at `http://<nas-ip>:8095`. On the **Settings** tab, enter the
Audiobookshelf address as the container sees it (e.g.
`http://192.168.1.10:13378/audiobookshelf`, including any sub-path, or
`http://audiobookshelf/audiobookshelf` if both containers share a Docker network)
and the API key, then **Save**. Then watch the Episodes tab, or the log (Container Manager → Container → podcast-adcutter → Log). You'll see lines like:

```
[dry run] would cut 61s from 'Episode 212': 0:22-0:43, 31:07-32:05
```

Listen to those timestamps in your app, or with the players in the UI. When you're
happy, switch the mode to **Automatic** in the UI. Episodes already checked in
the dry run aren't cut retroactively; use **Check again** on any you want cut.

## Undoing a cut or speed-up
Use **Restore original** in the UI. It puts the file back and rescans it in Audiobookshelf.
Originals are kept in `data/backups/<episode id>.<ext>` for `BACKUP_DAYS`. To stop a
show from being processed, turn it off on the Shows tab (or add its exact title
to `EXCLUDE_PODCASTS`).

## Trying the detector on a folder
To see what would be cut without Audiobookshelf, mount a folder of episodes
read-only and run the scan command. With `--cut` it also writes edited copies
you can listen to:

```sh
docker run --rm -v /volume1/docker/audiobookshelf/podcasts:/podcasts:ro -v ./scan:/out podcast-adcutter \
  python -m app.scan /podcasts --out /out --limit 10 --cut
```

The report (`scan/report.md`) lists each detected ad with the words spoken in it.

## Tuning
All settings are in `.env.example`, with comments. The useful ones:

| Setting | Default | What it does |
|---|---|---|
| `DRY_RUN` | `true` in the example | Log what would be cut; touch nothing |
| `AD_ACTION` | `cut` | `cut` removes ads; `speed` keeps them but plays them faster |
| `AD_SPEED` | 3 | How much faster ads play with `AD_ACTION=speed` (1–10) |
| `MAX_EPISODE_AGE_DAYS` | 3 | Ignore episodes added before this |
| `STARTED_EPISODES` | `process` | Episodes someone is partway through: `process`, `safe` (only when their place wouldn't move) or `skip` |
| `LIVE_UPDATES` | `true` | Keep a live connection to Audiobookshelf; `false` only checks every `POLL_INTERVAL_MINUTES` |
| `NEW_PODCAST_DEFAULTS` | `true` | Give newly added podcasts the download settings below |
| `NEW_PODCAST_DOWNLOAD` / `NEW_PODCAST_KEEP` / `NEW_PODCAST_HOUR` | 3 / 3 / 6 | Episodes to download, episodes to keep (0 = all), hour of the daily check |
| `WHISPER_MODEL` | `tiny.en` | `base.en` is more accurate, roughly 2–3x slower |
| `AD_CHAPTER_PATTERN` | ad/sponsor/advert/… | Regex for chapter titles that count as ads |
| `MIN_AD_SECONDS` / `MAX_AD_SECONDS` | 8 / 240 | Ignore detections outside this length |
| `OLLAMA_URL` | empty | Optional local LLM (e.g. Ollama on your PC) to double-check each detection |

## Files
- `app/main.py`: the polling loop and per-episode steps
- `app/detect.py`: ad chapter matching and transcript phrase detection
- `app/media.py`: ffprobe/ffmpeg chapter reading and cutting
- `app/transcribe.py`: local Whisper
- `app/abs_client.py`: the Audiobookshelf API calls used
- `app/web.py`, `app/static/index.html`: the web UI
- `app/scan.py`: try the detector on a folder, no Audiobookshelf needed
- `tests/e2e_mock_abs.py`: end-to-end test against a fake Audiobookshelf server
- `tests/test_speed.py`: checks speeding up ads (length, chapters, tags, cover art)
- `tests/ui_demo.py`: the UI with cut test episodes, to try it without a real library
