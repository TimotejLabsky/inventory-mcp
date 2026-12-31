# Setting it up

Run only one copy at a time: a second one refuses to start on the same database. With
Docker, the volume at `/data` must be writable for user id 10001.

## Settings

All settings are environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `LLM_URL` | none | Base URL of an OpenAI-compatible API |
| `LLM_MODEL` | none | Model name; it needs image input to read scanned PDFs |
| `LLM_API_KEY` | none | API key, if the API needs one |
| `TZ` | `UTC` | Time zone for the scan and the web pages |
| `DEFAULT_CURRENCY` | `EUR` | For items added without a currency, and for all sums. Other currencies are converted at the ECB rate of the purchase day |
| `DEFAULT_WARRANTY_MONTHS` | `24` | Used when the invoice states no warranty; `0` for none |
| `OWNER_NAMES` | none | Comma-separated names you have on invoices, such as your surname, your company or its ID number. An invoice that names another customer then waits for your approval |
| `SHOP_DOMAINS` | none | Comma-separated sender domains whose PDFs are always read, besides a few large shops |
| `SCAN_CRON` | `15 3 * * *` | When the scan runs |
| `SCAN_BACKFILL_DAYS` | `365` | How far back to look; raising it later fetches the older mail |
| `SCAN_BACKFILL_STEP_DAYS` | `365` | Old mail is fetched and read in steps of this length, newest first |
| `SCAN_BACKFILL_MAX_MESSAGES` | `2000` | Limit for each step |
| `SCAN_ORDER_EMAILS` | `true` | Also read emails about orders without a PDF |
| `ACCOUNTS_FILE` | `/data/accounts.yaml` | Mailboxes to scan, see `config/accounts.example.yaml` |
| `GMAIL_TOKENS_FILE` | `/data/secrets/gmail-tokens.json` | Gmail access, see below |
| `INVENTORY_DB` | `/data/inventory.db` | Database; PDFs go to `invoices/` beside it |
| `INVOICES_DIR` | none | Another folder for PDFs and order emails, such as a mounted network drive. After each scan they move there, into `YYYY/MM/`; the first time all of them. It has to exist and be writable. Do not rename or move files in it, the app opens them there, and include it in your backups |
| `OIDC_*` | none | Sign-in for `/mcp`, see below |
| `WEB_UI_USER_HEADER` | none | Switches the web pages on, see below |
| `MCP_ALLOWED_HOSTS`, `MCP_ALLOWED_ORIGINS` | none | Comma-separated host names and origins accepted on `/mcp` |
| `LOG_LEVEL` | `INFO` | |

Invoices are sent to the API behind `LLM_URL`. Use a model you run yourself if they
should not leave your network.

## Gmail

1. In a Google Cloud project, enable the Gmail API and create an OAuth client of type
   "Desktop app". Publish the consent screen: in "Testing", access ends after 7 days.
2. After `pip install -e .`, run `python scripts/oauth_bootstrap.py --client-secret FILE` on a
   computer with a browser. It asks
   only for read access and writes the tokens file. Keep that file secret.
3. Copy `config/accounts.example.yaml` to `accounts.yaml` and list the mailbox there.
4. Put both files where the server looks for them. With `compose.yaml`:

   ```bash
   docker compose exec -T inventory sh -c 'cat > /data/accounts.yaml' < accounts.yaml
   docker compose exec -T inventory sh -c \
     'umask 077; mkdir -p /data/secrets; cat > /data/secrets/gmail-tokens.json' < .secret/gmail-tokens.json
   ```

5. Ask your MCP client to scan (`trigger_scan`), or wait for the night. `scan_status` says
   what is still missing.

## Sign-in

`/mcp` requires an OAuth access token from an OpenID provider, set with `OIDC_ISSUER`,
`OIDC_RESOURCE`, `OIDC_CLIENT_ID` and `OIDC_JWKS_FILE` (see `src/inventory_mcp/auth.py`).
Without them the server refuses to start. Everyone whom the provider lets use that client gets
the whole inventory, so limit there who that is.

The web pages have no login of their own. Set `WEB_UI_USER_HEADER` (for example
`Remote-User`) only behind a reverse proxy that signs users in and sets that header, and
keep everything else away from the port, because anyone who can reach it can send the
header. Keep `/mcp` and `/.well-known` outside the proxy login; they use the tokens above.

## Checking a model

`scripts/eval_extraction.py` scores a model on your own invoices: pairs of `NAME.pdf` and
`NAME.json` (expected values) in `samples/`, which git ignores. It uses the `LLM_*` settings;
see `--help` for the JSON format.

## Builds

GitHub Actions runs the tests and publishes the image. To use your own runners, set the
repository variables `TEST_RUNNER` and `IMAGE_RUNNER` to their labels. They are used only
while the repository is private. Never register your own runners for a public repository: a
pull request can change the workflow and run a stranger's code on them.
