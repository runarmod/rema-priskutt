# rema-priskutt

Activates your weekly REMA 1000 price cuts ("Personlige Priskutt") and posts them to Discord, with pictures.

New price cuts come every Sunday, but only count after you tap "Aktiver Priskutt" in the REMA app. This does the tapping. It checks hourly from Sunday 00:10 until the new ones are in, and otherwise every 6 hours, which also keeps the login alive.

Unofficial: not made or approved by REMA 1000, and it may stop working whenever they change their app. Use it with your own account.

> [!NOTE]
> This project was built together with an AI (Claude), which wrote most of the code, tests and docs. Use it at your own risk.
>
> <a href="https://0rwx.com/"><img src="https://0rwx.com/static/AI-W-light.svg" alt="AI:W, AI collaboration" width="120"></a>

## Setup

1. **Discord webhook:** channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL.
2. Put `DISCORD_WEBHOOK_URL=<the URL>` in a `.env` file next to this `compose.yaml`:

   ```yaml
   services:
     rema-priskutt:
       image: ghcr.io/runarmod/rema-priskutt:latest
       container_name: rema-priskutt
       restart: unless-stopped
       init: true
       environment:
         DISCORD_WEBHOOK_URL: ${DISCORD_WEBHOOK_URL:?}
       volumes:
         - rema-data:/data
       read_only: true
       cap_drop: [ALL]
       security_opt: ["no-new-privileges:true"]

   volumes:
     rema-data:
   ```

3. Start it with `docker compose up -d`, then log in once:

   ```sh
   docker exec -it rema-priskutt python rema.py login
   ```

   It prints a link. Open it **on a computer** (a phone opens the REMA app instead), log in with Vipps, and paste the address you end up on. The page itself will be blank or show an error, which is expected. Any price cuts already active are then posted to Discord.

If the login stops working, you get a message on Discord. Run the same command again.

The login is stored in the `rema-data` volume. Treat it like a password.

To check right away:

```sh
docker exec rema-priskutt python rema.py check
```

## Settings

| Variable | Default | |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | | Required |
| `REMA_APP_VERSION` | `5.0.9.1335` | The app version to report. Raise it if REMA starts rejecting old versions |

## Releasing

Run the `Build image` workflow from the Actions tab and pick major, minor or patch. It bumps the version, tags it and publishes `ghcr.io/runarmod/rema-priskutt`. Pushes and PRs only check and build.

Renovate keeps Python, uv, the packages and the GitHub Actions up to date.

## Developing

```sh
uv sync
uv run ruff format
uv run ruff check
uv run ty check
uv run pytest
```
