# Deploying the call monitoring service

This guide takes a new server and an existing FusionPBX system to a working dashboard and
email reports.

```
 FusionPBX server                      Monitoring server (Docker Compose)
   Postgres (SELECT only)  <--SSH:22--   scheduler: polls calls, sends email
   recordings (read only)  <--SSH:22--   worker: transcribes and analyses
                                         web: dashboard
                                         db: the service's own Postgres
```

The service only reads from the PBX. It never runs on the PBX and never writes to it.

## 0. Before you start

### Consent and privacy

Every processed recording is **sent to Google** (the Gemini API) for transcription and
analysis, and copies of transcripts are kept on the monitoring server. Before you turn this
on, confirm that your call-recording notice or consent covers recording **and** AI processing
by a third party, for both customers and agents, under the law that applies to you.

Use a Gemini key from a project with **billing enabled**. Google's
[pricing page](https://ai.google.dev/gemini-api/docs/pricing) says free-tier data is used to
improve its products and paid-tier data is not.

Scores are produced by a model. Before management relies on them, compare 50 to 100 calls with
human reviewers.

### What you need

- A Linux server (not the PBX) with about 2 CPUs, 2 GB RAM and enough disk for the audio of
  your retention period (30 days by default).
- [Docker Engine](https://docs.docker.com/engine/install/) with the Compose plugin, and git.
- Outbound access from that server to `generativelanguage.googleapis.com` (HTTPS), your mail
  server, and the PBX on SSH port 22.
- Root access on the FusionPBX server.
- A Gemini API key from <https://aistudio.google.com>.
- An SMTP account for sending mail.

In the commands below, replace `pbx.example.com` with your PBX and `calls.example.com` with
the name of the monitoring server.

## 1. PBX: read-only database role

On the PBX:

```bash
sudo -u postgres psql fusionpbx
```

In `psql`:

```sql
CREATE ROLE callmonitor LOGIN;
\password callmonitor
ALTER ROLE callmonitor SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE fusionpbx TO callmonitor;
GRANT USAGE ON SCHEMA public TO callmonitor;
GRANT SELECT ON public.v_xml_cdr, public.v_extensions,
    public.v_call_center_agents, public.v_call_center_queues TO callmonitor;
```

`\password` asks for the password without putting it in the shell history. Keep it for
`PBX_DB_PASSWORD`. The role can read these four tables and no others. The read-only default is
a second safety net; the missing write grants are what protect the data.

The service connects through SSH to `127.0.0.1:5432` on the PBX, so Postgres does **not** need
to be opened to the network. It must accept password logins on `127.0.0.1` (the usual default
in `pg_hba.conf`: a `host ... 127.0.0.1/32 md5` or `scram-sha-256` line).

## 2. PBX: restricted SSH user

The user below can download recordings over SFTP and reach the PBX's Postgres through an SSH
tunnel. It cannot open a shell, run commands, upload, or forward anywhere else.

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin callmonitor
sudo usermod -p '*' callmonitor      # no password, but not a "locked" account
```

Create `/etc/ssh/sshd_config.d/callmonitor.conf` with exactly this content:

```
Match User callmonitor
    AuthenticationMethods publickey
    # Whatever the client asks for, it only gets read-only SFTP: no shell, no commands.
    ForceCommand internal-sftp -R
    PermitTTY no
    # Only "local" forwarding, and only to the PBX's own Postgres.
    AllowTcpForwarding local
    PermitOpen 127.0.0.1:5432
    PermitListen none
    AllowStreamLocalForwarding no
    AllowAgentForwarding no
    X11Forwarding no
    PermitTunnel no
Match all
```

Check that `/etc/ssh/sshd_config` has `Include /etc/ssh/sshd_config.d/*.conf` and a
`Subsystem sftp` line (Debian has both). Then test the syntax and reload. Keep your current
session open until you have confirmed you can still log in.

```bash
sudo sshd -t && sudo systemctl reload ssh
```

If your `sshd_config` uses `AllowUsers` or `AllowGroups`, add `callmonitor` there. If a
firewall or fail2ban limits SSH, allow the monitoring server's address.

### Install the public key

On the **monitoring server**, create the key (step 4 describes the directory):

```bash
git clone https://github.com/md-riaz/bangla-speech-transcription.git
cd bangla-speech-transcription
mkdir ssh
ssh-keygen -t ed25519 -N '' -C callmonitor -f ssh/id_ed25519
cat ssh/id_ed25519.pub
```

On the **PBX**, put that one line in the user's `authorized_keys`:

```bash
sudo install -d -m 700 -o callmonitor -g callmonitor /home/callmonitor/.ssh
echo 'PASTE THE PUBLIC KEY LINE HERE' | sudo tee /home/callmonitor/.ssh/authorized_keys
sudo chown callmonitor:callmonitor /home/callmonitor/.ssh/authorized_keys
sudo chmod 600 /home/callmonitor/.ssh/authorized_keys
```

Optionally put `from="MONITORING_SERVER_IP" ` in front of the key to accept it only from
that address.

### Optional: limit which files the user can see

SFTP read-only still lets the user **read** every file on the PBX that is world-readable. Check
that nothing with secrets is, in particular `/etc/fusionpbx/config.conf`. To confine the user
to the recordings, chroot it. The paths stay the same inside the chroot, so no setting changes:

```bash
R=/var/lib/freeswitch/recordings
sudo install -d -m 755 /srv/callmonitor$R        # every directory up to here must be root-owned
echo "$R /srv/callmonitor$R none bind,ro 0 0" | sudo tee -a /etc/fstab
sudo mount /srv/callmonitor$R
```

Then add `ChrootDirectory /srv/callmonitor` inside the `Match User callmonitor` block and
reload sshd.

### What was tested

The configuration above was tested with OpenSSH 9.6p1 (Ubuntu 24.04), and the automated
end-to-end test uses the same file with OpenSSH on Alpine:

| Attempt | Result |
|---|---|
| SFTP download from the recordings directory | works |
| SFTP upload, delete, rename, mkdir | refused |
| running a command, opening a shell | refused |
| password login | refused |
| tunnel to `127.0.0.1:5432` | works |
| tunnel to another port, or to `localhost:5432` | refused |
| remote (reverse) forwarding | refused |
| with `ChrootDirectory`: download a recording / `/etc/passwd` | works / not found |

`localhost` is refused although it means the same machine, so leave `PBX_DB_HOST=127.0.0.1`.
It was not tested on a FusionPBX installation; the `/etc/fstab` line was not tested across a
reboot.

## 3. PBX: read access to recordings

Use POSIX ACLs. They add a permission for this one user and leave the existing owner, group and
mode (which FreeSWITCH and FusionPBX rely on) unchanged.

```bash
sudo apt install acl
R=/var/lib/freeswitch/recordings
sudo setfacl -R -m u:callmonitor:rX "$R"          # existing files
sudo setfacl -R -d -m u:callmonitor:rX "$R"       # default ACL, inherited by new files
namei -l "$R"                                     # every parent directory must be passable
```

If a parent directory is not world-executable (for example `/var/lib/freeswitch`), give the
user permission to pass through it, without listing it:

```bash
sudo setfacl -m u:callmonitor:x /var/lib/freeswitch
```

Test with a real file, **including one recorded after you ran these commands**:

```bash
sudo -u callmonitor head -c1 /path/to/a/new/recording.wav >/dev/null && echo readable
getfacl /path/to/a/new/recording.wav
```

The ACL `mask` can cancel the permission. It comes from the group bits of the mode a program
creates the file with: a file created with mode 0640 or 0660 stays readable, but one created
with 0600 shows `#effective:---` and cannot be read. Which mode your system uses depends on
how FreeSWITCH, FusionPBX and any post-processing scripts are set up. If new recordings show
`#effective:---`, change the mode that program creates files with, or use a scheduled
`setfacl -R -m m::rX,u:callmonitor:rX` (note that this also changes the effective group
permission). Scripts that move or convert recordings may also drop ACLs.

## 4. Monitoring server: keys and settings

All commands from here on run on the monitoring server, inside the cloned directory.

### Record the PBX host key

The service refuses any host key that is not in `ssh/known_hosts`.

```bash
ssh-keyscan -t ed25519 pbx.example.com > ssh/known_hosts     # add -p PORT if SSH is not on 22
ssh-keygen -lf ssh/known_hosts
```

Compare that fingerprint with the one shown **on the PBX** by
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. They must be identical.

### Permissions

The containers run as user and group `10001`, and the SSH files are mounted read-only. Give
that user ownership of the private key:

```bash
sudo chown 10001:10001 ssh/id_ed25519
sudo chmod 600 ssh/id_ed25519
chmod 644 ssh/known_hosts
chmod 755 ssh
```

Keep the key without a passphrase; there is no setting for one. `ssh/` and `.env` hold
secrets: never commit them.

### Settings

```bash
cp .env.example .env
chmod 600 .env
openssl rand -hex 32      # for SECRET_KEY
openssl rand -hex 24      # for POSTGRES_PASSWORD
nano .env
```

Every setting is explained in `.env.example`. At least fill in:

- `SECRET_KEY`, `POSTGRES_PASSWORD`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`
- `PUBLIC_URL` (see HTTPS below)
- `PBX_SSH_HOST`, `PBX_DB_PASSWORD`
- `GOOGLE_API_KEY`
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`
- `REPORT_RECIPIENTS`, `ALERT_RECIPIENTS`
- `TZ`

**Quoting:** wrap any value containing `#` or `$` in single quotes, for example
`SMTP_PASSWORD='ab$cd#1'`.

## 5. First run

Build, then check every dependency before starting:

```bash
docker compose build
docker compose run --rm scheduler check --send-test-email
```

Each dependency gets a `PASS`, `FAIL` or `SKIP` line with the reason, and the command exits
non-zero if anything failed. The "recording" check needs at least one recorded call in the last
30 days. Fix failures, then start the service:

```bash
docker compose up -d
docker compose ps
```

`web` should become `healthy`; `migrate` shows `Exited (0)`, which is correct.

The dashboard listens on `127.0.0.1:8080` of the server only. Until HTTPS is set up, reach it
through an SSH tunnel from your own computer:

```bash
ssh -L 8080:127.0.0.1:8080 you@calls.example.com
```

and open <http://localhost:8080>. Sign in with `ADMIN_EMAIL` and `ADMIN_PASSWORD`. These two
settings only create the first account; afterwards you can remove `ADMIN_PASSWORD` from `.env`.

Calls from the last `INITIAL_BACKFILL_HOURS` (24) are picked up first, then new calls within a
few minutes of ending (`POLL_INTERVAL_SECONDS`).

### More users and changing passwords

```bash
docker compose run --rm web create-user someone@example.com --role viewer
docker compose run --rm web create-user you@example.com --role admin     # sets a new password
```

The password is asked for interactively. Viewers can read everything except the Emails page and
cannot retry or re-analyse calls.

### More workers

```bash
docker compose up -d --scale worker=3
```

Run exactly one `scheduler`. More workers use the same Gemini quota faster.

## 6. HTTPS

The bundled Caddy obtains and renews certificates automatically. You need a DNS name pointing
to the server, and ports 80 and 443 reachable from the internet. In `.env`:

```dotenv
DOMAIN=calls.example.com
PUBLIC_URL=https://calls.example.com
FORWARDED_ALLOW_IPS=*
```

`FORWARDED_ALLOW_IPS=*` lets the dashboard see each visitor's address instead of the proxy's, so
one person's failed logins do not use up the limit for everyone. It is safe only while
`BIND_ADDR` is `127.0.0.1`.

```bash
docker compose --profile https up -d
```

Keep `BIND_ADDR=127.0.0.1` so that the only way in is through HTTPS. Add `--profile https` to
later `docker compose` commands, or set `COMPOSE_PROFILES=https` in `.env`.

With an `https://` `PUBLIC_URL`, cookies are `Secure`: signing in over plain http no longer
works. If you have your own reverse proxy, point it at `127.0.0.1:8080` instead.

Docker publishes ports past `ufw` rules. Setting `BIND_ADDR=0.0.0.0` therefore exposes the
unencrypted dashboard even if `ufw` appears to block it.

## 7. Recordings from a local directory (optional)

If the recordings already reach this server (NFS, rsync), skip SFTP: set
`RECORDING_SOURCE=local` in `.env` and create `docker-compose.override.yml`:

```yaml
services:
  scheduler:
    volumes:
      - /mnt/pbx-recordings:/recordings:ro
  worker:
    volumes:
      - /mnt/pbx-recordings:/recordings:ro
```

`/mnt/pbx-recordings` must contain what `PBX_RECORDINGS_ROOT` contains on the PBX, and user
`10001` must be able to read it. The database is still read through SSH (steps 1 and 2) unless
you set `PBX_DB_VIA_SSH=false` and open the PBX Postgres to this server yourself.

## 8. FusionPBX settings worth checking

**Built-in transcription (avoid paying twice).** FusionPBX can transcribe recordings itself.
In the web interface look under *Advanced > Default Settings*, category `call_recordings`,
setting `transcribe_enabled` (and the same under each domain's settings). Or on the PBX:

```bash
sudo -u postgres psql fusionpbx -c "SELECT default_setting_value, default_setting_enabled
  FROM v_default_settings WHERE default_setting_category = 'call_recordings'
  AND default_setting_subcategory = 'transcribe_enabled'"
```

If it is on and you do not use those transcripts, turn it off.

**Stereo recording.** When each party is on its own channel, telling agent and customer apart
is more reliable. In FreeSWITCH this is the channel variable `RECORD_STEREO=true`, set in the
dialplan **before** recording starts. Where to set it depends on how your dialplan and queues
start recording. Verify on a new recording: `ffprobe file.wav` should report 2 channels.
Stereo files are twice as large.

## 9. Backup and restore

Back up the database, `.env` and `ssh/`. Store them as carefully as the recordings themselves:
they contain transcripts and credentials.

```bash
docker compose exec -T db pg_dump -U callmonitor -Fc callmonitor > callmonitor-$(date +%F).dump
```

Audio copies are optional (the PBX has the originals):

```bash
docker compose run --rm --no-deps -T --entrypoint tar web -C /data -czf - . > audio.tgz
```

Restore (this **replaces** the current database):

```bash
docker compose stop web worker scheduler
docker compose up -d db
docker compose exec -T db dropdb -U callmonitor --force callmonitor
docker compose exec -T db createdb -U callmonitor callmonitor
docker compose exec -T db pg_restore -U callmonitor -d callmonitor --exit-on-error < FILE.dump
docker compose up -d
```

and, for audio:

```bash
docker compose run --rm --no-deps -T --entrypoint tar web -C /data -xzf - < audio.tgz
```

`docker compose down` keeps the data. `docker compose down -v` **deletes** it.

## 10. Upgrade

Back up first, then:

```bash
git pull
docker compose build --pull
docker compose up -d
```

`migrate` updates the database before the other services start. Read `.env.example` for new
settings.

## 11. Troubleshooting

Start here:

```bash
docker compose ps
docker compose run --rm --no-deps scheduler check
docker compose logs --since 1h scheduler worker web
```

`--no-deps` runs the checks even when `migrate` or the database cannot start. Logs contain no
passwords, keys or transcript text, and are rotated (5 files of 10 MB per service).

| Symptom | What to do |
|---|---|
| `Missing required settings` | Fill in the named settings in `.env`, then `docker compose up -d`. |
| SSH login fails: host key | `ssh/known_hosts` is missing the PBX, or the key changed. Verify the fingerprint as in step 4 before replacing it. |
| SSH login fails: authentication | Public key not in `authorized_keys`, or `ssh/id_ed25519` not readable by user 10001. |
| PBX database fails | Wrong `PBX_DB_PASSWORD`, `PBX_DB_HOST` not `127.0.0.1`, or a missing grant. A "missing columns" message means your FusionPBX version differs; report the names. |
| Recording fails: permission denied | ACLs (step 3); check `getfacl` for `#effective:---`. |
| Recording fails: outside the root | Set `PBX_RECORDINGS_ROOT` to the directory your `record_path` values are in. |
| `.env` change has no effect | `docker compose up -d` recreates containers; `restart` does not reload `.env`. |
| Password with `#` or `$` rejected | Single-quote it in `.env`. |
| App database password rejected after editing `POSTGRES_PASSWORD` | It is only applied when the database is created. Run `docker compose exec db psql -U callmonitor -c '\password'`, enter the value from `.env`, then `docker compose up -d`. |
| No calls appear | Check the warning on the Overview page. Only recorded calls of at least `MIN_CALL_SECONDS`, in `CALL_DIRECTIONS`, are processed. |
| Calls stay pending | Gemini rate limit, or no worker running. See the worker log. |
| Calls failed | The call page shows the error. Fix the cause, then use *Retry* (admin). |
| No mail | See the Emails page. Nothing is queued while the recipient lists are empty. |
| Login impossible over http | `PUBLIC_URL` starts with `https://`; use the HTTPS address. |

Audio copies are deleted after `AUDIO_RETENTION_DAYS`; transcripts and scores stay until you
remove the database.
