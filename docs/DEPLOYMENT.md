# Deployment

One Linux server with Docker runs everything: [deploy/compose.yml](../deploy/compose.yml). Caddy is the only
container reachable from outside. It serves the web app and the API under one address and gets a TLS certificate by
itself. Why one server: ADR-047.

CI starts exactly this setup on every push, with `localhost` as the domain, and backs it up, deletes all data and
restores it. **It has not been run on a public server yet.**

## First start

You need a server (2 CPUs and 4 GB of memory are a guess, not a measurement), ports 80 and 443 open, Docker with
Compose 2.20 or newer, and a domain whose DNS record points to the server.

```bash
git clone https://github.com/Ben2221/RepoLens /opt/repolens && cd /opt/repolens
cp deploy/.env.example deploy/.env && chmod 600 deploy/.env
nano deploy/.env                     # DOMAIN, POSTGRES_PASSWORD, REPOLENS_SECRET_KEY
docker compose -f deploy/compose.yml up -d --build
docker compose -f deploy/compose.yml logs -f caddy api worker
```

`openssl rand -hex 32` makes a suitable secret. Use letters and digits only for the database password: it becomes part
of a URL. Changing it later in `.env` does not change it in the existing database.

Anybody who finds the address can register. To keep others out, put a login in front (for example Caddy's
`basic_auth`) or allow only your own network; there is no setting to close registration.

## Private repositories

Without this section, only public repositories can be added. Register a GitHub App (GitHub, Settings, Developer
settings, GitHub Apps):

| Field | Value |
|---|---|
| Callback URL | `https://<DOMAIN>/github/callback` |
| Request user authorization during installation | off |
| Setup URL | `https://<DOMAIN>/` |
| Webhook | not active |
| Repository permissions | **Contents: read-only** (GitHub adds Metadata: read-only). Nothing else |

Then generate a client secret and a private key and put them in `deploy/.env`. The key has to be on one line:

```bash
awk '{printf "%s\\n", $0}' your-app.private-key.pem
```

Start again with the command above. Users now see "Link GitHub account" in the repository list. Someone also has to
install the App on the account or organization that owns the repository, and choose which repositories it may read.

If an AI provider is configured (OpenAI, Voyage or Anthropic), the server does not start until
`REPOLENS_ALLOW_PRIVATE_CODE_TO_AI_PROVIDERS=true` confirms that private code may be sent to it. The local
embedding model keeps code on the server, and so does a model on your own Ollama server. Ollama's `cloud` models
run on ollama.com and need the same confirmation.

For local development, the callback URL is `http://localhost:5173/github/callback` and the variables go into `.env`.

## Update

```bash
sh deploy/backup.sh
git pull
docker compose -f deploy/compose.yml up -d --build
```

Migrations run before the new API starts. The app is unavailable for a short time.

## Backup and restore

```bash
sh deploy/backup.sh                                        # writes deploy/backups/repolens-<time>.dump
sh deploy/restore.sh deploy/backups/repolens-<time>.dump   # replaces the whole database
```

Run the backup daily with cron and copy the files to another machine: a dump next to its database does not survive
the loss of the server. Dumps contain all indexed code, private repositories included. Redis needs no backup: jobs
are stored in Postgres and put back into the queue.

## Not included

No monitoring or alerts, no second server, no zero-downtime updates, no point-in-time recovery. Logs are JSON on
standard output with a request id, kept up to 50 MB per container.
