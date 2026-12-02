# Installing GuardRails

GuardRails has a one-command installer for a fresh **Ubuntu 22.04+ / Debian 12+
x86_64** VPS. It installs the Discord/FastAPI backend, the cTrader connector,
the headless MT5 stack (Wine Staging + Xvfb + the provisioning watcher), builds
the PWA when Node is available, and installs the systemd units.

The manual walkthrough in [LINUX_DEPLOY.md](LINUX_DEPLOY.md) remains the
reference for what each service does and for recovery. The installer automates
that layout; it does not create Discord applications, cTrader portal
applications, Cloudflare DNS records, or broker accounts.

---

## Quick start

On the VPS, as a user with sudo:

```bash
curl -fsSL https://raw.githubusercontent.com/jobmwitah/GuardRails/main/install.sh \
  -o /tmp/guardrails-install.sh
sudo bash /tmp/guardrails-install.sh install
```

Or clone first and run the checkout:

```bash
sudo git clone https://github.com/jobmwitah/GuardRails.git /opt/guardrails
cd /opt/guardrails
sudo ./install.sh install
```

The first run is interactive. It asks for:

- Discord bot token (`DISCORD_TOKEN`)
- your Discord user ID, alert channel ID, and guild ID
- the public HTTPS origin, if you have one
- optionally, cTrader Open API client ID/secret
- optionally, a Cloudflare Tunnel token

Random secrets (`BRIDGE_TOKEN`, `CREDENTIAL_KEY`, the connector token, and the
mobile API token) are generated automatically. Existing values in
`/opt/guardrails/.env` are preserved on later runs.

After the backend starts, the generated `.env` is mode `600` and owned by the
`guardrails` service user.

### What happens during install

1. Installs apt packages and creates the `guardrails` user.
2. Creates/uses `/opt/guardrails`, builds a Python venv, and installs
   `requirements.txt`.
3. Writes or updates `/opt/guardrails/.env`.
4. Installs and starts the backend unit.
5. For the full profile: builds Wine Staging 11.22 into `/opt/wine-staging`,
   starts Xvfb, installs MT5 once under Wine, compiles `EA_Bridge.ex5`, and
   creates the pristine `/opt/guardrails/mt5/_template`.
6. Installs and starts the cTrader connector when credentials are present.
7. Builds `mobile/dist` when Node 18+ is available.
8. Runs a local `/health` check.

A full Wine build takes roughly **20–60 minutes** on a small VPS. The installer
creates `/swapfile2` when RAM + swap is below 4 GB; 2 GB RAM is recommended.
Disk use is roughly 8–10 GB including Wine and MT5.

---

## Profiles and options

```bash
sudo ./install.sh install --profile backend    # backend only, no cTrader/MT5
sudo ./install.sh install --profile ctrader    # backend + cTrader
sudo ./install.sh install --profile full       # everything (default)
sudo ./install.sh install --no-mobile          # skip the PWA build
sudo ./install.sh install --no-wine            # skip Wine/MT5
sudo ./install.sh install --with-mobile        # install Node 22 and build PWA
sudo ./install.sh install --non-interactive    # read secrets from environment
sudo ./install.sh install --dry-run            # print the plan, change nothing
```

Useful commands after install:

```bash
sudo ./install.sh doctor
sudo ./install.sh status
sudo ./install.sh logs
sudo ./install.sh backup
sudo ./install.sh update
```

The same operations are available through `make`:

```bash
make install
make install PROFILE=backend
make doctor
make logs UNIT=guardrails-ctrader
make backup DEST=/var/backups/guardrails
make restore FILE=/var/backups/guardrails/guardrails-20261201T120000Z.tar.gz
```

Run `make` or `sudo ./install.sh help` for the complete list. `make` comes from
the installer's `build-essential` package, so on a bare host run
`sudo ./install.sh install` (or `sudo apt install make`) before using the
Makefile.

### Non-interactive install

For cloud-init or a secrets manager, export the required values and use
`--non-interactive`. Missing required values are a hard error; random secrets
are still generated.

```bash
export DISCORD_TOKEN='...'
export OWNER_DISCORD_ID='123456789012345678'
export ALERT_CHANNEL_ID='123456789012345678'
export GUILD_ID='123456789012345678'
export PUBLIC_BASE_URL='https://guardrails.example.com'
# Optional:
export CTRADER_CLIENT_ID='...'
export CTRADER_CLIENT_SECRET='...'
export CLOUDFLARE_TUNNEL_TOKEN='...'

sudo -E ./install.sh install --non-interactive --no-cloudflared
```

The values are written to `/opt/guardrails/.env`; the exported shell values
are not left in a unit file. With `--non-interactive`, a full-profile install
without `CTRADER_CLIENT_ID`/`CTRADER_CLIENT_SECRET` skips the cTrader connector
instead of failing; run `sudo ./install.sh configure` later to add it.

---

## After the installer

1. **Discord application** — create the bot, enable the Message Content intent
   if required by the bot, invite it with Send Messages + Use Slash Commands,
   then restart the backend once. Slash commands sync on startup.
2. **MT5 account** — run `/addaccount account:<login> phase:<challenge|funded>
   server:<exact-server>`. The bot DMs a one-time HTTPS link; enter the trading
   password there. The root provisioner clones `_template`, logs in once, and
   scrubs the password. If the broker server is not in the shared catalog, paste
   the broker's official MetaQuotes `.exe` link on the setup page.
3. **cTrader account** — register `PUBLIC_BASE_URL/ctrader/callback` in the
   cTrader Open API portal exactly, then run `/addctrader`.
4. **Cloudflare Tunnel** — the installer can install `cloudflared` if you give
   it a tunnel token. Add a public hostname pointing at
   `http://localhost:8000` in Cloudflare Zero Trust, or terminate TLS another
   way. `PUBLIC_BASE_URL` must be the exact HTTPS origin.
5. Run `sudo ./install.sh doctor` after the first account reports.

The MT5 service units are templated by login. Do not start two terminals for the
same login, and do not run `wineserver -k` while other accounts are trading —
all terminals share `/opt/guardrails/mt5/wineprefix-staging`.

---

## Updating

```bash
cd /opt/guardrails
sudo ./install.sh update
# or
make update
```

`update` pulls with `git pull --ff-only`, reinstalls Python dependencies,
rebuilds the PWA (preserving `guardrails-android.apk`), reinstalls unit files,
and restarts the backend and cTrader connector. It restarts the MT5
provisioner and file bridges but leaves `terminal64.exe` instances running.

If `EA_Bridge.mq5` changed, `update` prints a warning. Rebuild the template
during a maintenance window after stopping the MT5 units:

```bash
sudo systemctl stop 'guardrails-mt5@*.service'
sudo ./install.sh mt5-template --force
```

If you keep local edits on the VPS, commit or stash them first; the installer
never forces a merge.

---

## Backup and restore

`backup` uses SQLite's online backup API, then archives the database, `.env`,
cTrader connector state, and a manifest:

```bash
sudo ./install.sh backup
sudo ./install.sh backup /var/backups/guardrails
```

`restore` stops the backend and connector, keeps a timestamped copy of the
current database, restores the database and cTrader connector state, and starts
the backend again. It does not restore MT5 terminal trees. Add `--with-env` to
restore `.env` too.

```bash
sudo ./install.sh restore /var/backups/guardrails/guardrails-....tar.gz --yes
```

---

## Doctor checks

`doctor` is read-only. It checks the OS, git checkout, venv imports, `.env`
permissions and required keys, Fernet key validity, SQLite integrity, service
states, `/health`, Wine/MT5 template, active MT5 report age, the public
endpoint, and the PWA build. It exits nonzero only on failures, not warnings.

```bash
sudo ./install.sh doctor
```

---

## Troubleshooting

### Wine build fails

Check the build log:

```bash
sudo tail -n 80 /var/log/guardrails-wine-build.log
```

The build needs the Wine development packages, about 3 GB of free disk, and
enough memory. On a 1 GB VPS, keep the installer's swap file (or add 4 GB
manually) and limit parallelism:

```bash
sudo WINE_JOBS=1 ./tools/install_wine_staging.sh
```

An existing `/opt/wine-staging` reporting `wine-11.22 (Staging)` is reused.

### MT5 setup produces no terminal

```bash
sudo systemctl stop 'guardrails-mt5@*' 2>/dev/null || true
sudo systemctl stop guardrails-xvfb
sudo systemctl start guardrails-xvfb
sudo ./install.sh mt5-template --force
```

The bootstrap refuses to run while an MT5 account unit is active because all
accounts share one Wine prefix. If only a leftover installer or debug
`terminal64.exe` is running, it stops the shared Wine server and retries. If it
fails, the half-built tree is left at `/opt/guardrails/mt5/_bootstrap` for
inspection; the existing `_template` is only replaced after the new one is
verified.

### cTrader connector exits immediately

- Confirm `PUBLIC_BASE_URL` is the exact HTTPS origin.
- Confirm `CTRADER_REDIRECT_URI` matches the portal byte-for-byte.
- Check `journalctl -u guardrails-ctrader -n 80`.
- Do not change `CREDENTIAL_KEY` after connecting an account; doing so makes the
  stored OAuth tokens unreadable.

### Backend is not healthy

```bash
sudo systemctl status guardrails --no-pager
sudo journalctl -u guardrails -n 100 --no-pager
curl -fsS http://127.0.0.1:8000/health
```

The unit reads `/opt/guardrails/.env` via `EnvironmentFile`. A missing or
malformed value prevents startup; `doctor` names the missing key.

### Uninstall

```bash
sudo ./install.sh uninstall                 # remove units, keep data
sudo ./install.sh uninstall --purge         # delete /opt/guardrails as well
sudo ./install.sh uninstall --purge --purge-wine
```

`--purge` asks you to type `DELETE`. Wine and MT5 trees are kept unless
`--purge-wine` is also passed. Backups under `/var/backups/guardrails` are
never removed automatically. A Cloudflare Tunnel installed by the installer is
left running; remove it with `sudo cloudflared service uninstall` if it is no
longer needed.

---

## Security notes

- `.env` contains the Discord bot token, OAuth client secret, and Fernet key.
  Keep it mode `600`, owned by `guardrails`, and never commit it.
- The backend listens on `127.0.0.1:8000`. Only the Cloudflare Tunnel (or your
  own reverse proxy) should expose it.
- The MT5 provisioner runs as root because it clones terminal trees and writes
  one-time credentials; it scrubs the password after the first successful login.
- Do not paste MT5 or cTrader passwords into Discord. Use the bot's one-time
  links.
- Rotate any credential that has appeared in chat, a ticket, or a log. See
  [LINUX_DEPLOY.md](LINUX_DEPLOY.md#8-secret-rotation).
