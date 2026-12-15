# DWWF: Scorecard-Mania!

A standalone version of the wrestling prediction game. Anyone with the link can play
(no accounts). The host signs in with a password to add matches, enter results and
archive events.

It is one Python file plus one web page, with no packages to install (Python 3.9+).

## Run it on your computer

    ADMIN_PASSWORD=pick-something python3 server.py

Open http://localhost:8000. Click **Host login** at the bottom of the page.
If you don't set ADMIN_PASSWORD, one is generated and saved in `data/admin_password.txt`.

## Put it online

Any host that can run a Python process or a Docker container will do (for example
Render, Railway, Fly.io or a small VPS). Whichever you pick:

1. Upload this folder, or connect it from a Git repository.
2. Start command: `python3 server.py` (or build the included `Dockerfile`).
3. Set the environment variable `ADMIN_PASSWORD` to your host password.
4. **Attach a persistent disk or volume and set `DATA_DIR` to its path** (the Dockerfile
   uses `/data`). Everything is stored in one SQLite file there. Without a persistent
   disk, picks and results are erased every time the site restarts or redeploys.
5. Share the web address the host gives you. Use the https:// address so the host
   password is encrypted in transit.

Check that your plan includes a persistent disk before you rely on it.

## Deploy on Fly.io (step by step)

1. Install the Fly command line tool (`brew install flyctl` on Mac, or see fly.io/docs/flyctl/install)
   and sign in: `fly auth signup` (new account) or `fly auth login`. Fly asks for a card.
2. In this folder, open `fly.toml` and change `app = "..."` to a unique name.
3. Create the app: `fly apps create YOUR-APP-NAME`
4. Create the database volume in the same region as `primary_region`:
   `fly volumes create dwwf_data --region ord --size 1`
5. Set the host password: `fly secrets set ADMIN_PASSWORD="your-password"`
6. Deploy ONE machine: `fly deploy --ha=false`
7. Open it: `fly apps open`. Then check `fly status` shows exactly one machine.

**Keep it to one machine.** The data lives on a single volume and the server keeps a
live copy in memory, so a second machine would show different data.

Update later by running `fly deploy --ha=false` again. Your picks stay on the volume.
Copy the database for your own backup: `fly ssh sftp get /data/dwwf.sqlite3`.

## Deploy on Render (step by step)

Render's free web services erase the database on every restart and go to sleep after
15 minutes, so use a **paid instance with a persistent disk**.

1. Put this folder in a GitHub (or GitLab) repository. A private one is fine.
2. In the Render dashboard choose **New > Web Service** and connect that repository.
3. Language: **Docker** (Render finds the Dockerfile). Pick a paid instance type, not Free.
4. Open **Advanced** and add:
   - Environment variable `ADMIN_PASSWORD` = your host password
   - Environment variable `DATA_DIR` = `/var/data`
   - A **Disk** with mount path `/var/data` and size 1 GB
   - Health check path `/healthz` (optional)
5. Click **Create Web Service**. When the deploy finishes, open the `onrender.com` address.

A disk limits the service to one instance (which is what this app needs) and makes
redeploys take a few seconds offline. Render snapshots the disk every 24 hours.
If the deploy complains about no open port, add an environment variable `PORT` = `10000`.

## Backups

Copy `dwwf.sqlite3` from the data folder (stop the site first, or copy the `-wal` file
with it). Restoring is putting the file back.

## How it behaves

- Players enter a name and tap their picks. Picks save instantly and can be changed
  until the host locks the match or sets a winner. The server enforces this.
- The page refreshes itself every few seconds, so everyone sees new matches, results
  and the leaderboard without reloading.
- Scoring, tag/trios/ladder rules, archive and header image work as in the Claude version.
- Only the host (signed in) can add or change matches, results, the archive and the
  header image. Image upload accepts PNG, JPEG, GIF or WebP up to 5 MB.

## Limits to know about

- Players are not verified. Anyone who types the same name as another player edits that
  player's picks. Fine for friends; tell me if you need per-player PINs.
- There is one shared host password. Change it by changing `ADMIN_PASSWORD` and restarting.
- Sized for a group of friends (dozens of players), not thousands.
