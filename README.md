# inventory-mcp

Keeps track of the things you own: what you bought, where, for how much, and how long the
warranty lasts. It finds invoices and orders in your Gmail, reads them with a language
model of your choice, and asks you about anything it is not sure of. You use it from
Claude or another MCP client, or in the browser.

![The list of items, with filters on the left](docs/items.png)

## Try it

```bash
git clone https://github.com/TimotejLabsky/inventory-mcp && cd inventory-mcp
docker compose up --build
```

Open <http://localhost:8000>, or connect Claude Code and add your first item by asking:

```bash
claude mcp add --transport http inventory http://localhost:8000/mcp
```

This works without Gmail and without a model. Without Docker, you need Python 3.12 or newer:

```bash
pip install -e .
INVENTORY_DB=./data/inventory.db INVENTORY_ALLOW_NO_AUTH=1 WEB_UI_USER_HEADER=Host \
  python -m inventory_mcp.server
```

Both switch the sign-in off. The second also listens on all interfaces, so use it only on
a network you trust.

## Fill it from Gmail

You need a Google OAuth client and a model behind an OpenAI-compatible API, hosted or your
own. Your invoices are sent to that model. [docs/setup.md](docs/setup.md) covers both, the
sign-in for real use, and all settings.

## How it works

1. The scan looks for emails with a PDF that look like invoices and saves the PDF.
   An order that came without a PDF is saved as the text of its first email.
2. The model reads it: text if the PDF has any, page images otherwise.
3. Clear results are added. Unclear ones wait for your approval: possible duplicates (by
   invoice or serial number), totals that do not add up, gift cards. Bills without goods,
   food and payment slips are only filed. What is known only from an order email always
   asks, and is settled by itself if the invoice arrives later. A credit note marks what was sent back as returned.
   If a shop writes that it cancelled or refunded an order, you are asked whether it came. The
   same thing ordered from two shops within 60 days is asked about too, and so is an
   invoice addressed to someone else once `OWNER_NAMES` is set.
4. Purchases are sorted into your categories, which you can add, rename and describe. Things
   that have probably worn out, been used up or gone with an old phone are suggested as gone;
   you say which still exist.

Gmail access is read-only: it cannot change, send or delete mail. Everything is kept in one
SQLite file with the documents next to it.

It is tested mostly with Slovak and Czech invoices. The prompts are in
`src/inventory_mcp/extract/llm.py`; `scripts/eval_extraction.py` shows how well a model
does on yours.

## For agents

- **Using it:** [skill/SKILL.md](skill/SKILL.md) tells an agent which tool to use and when to
  ask you. `sh skill/install.sh` installs it for Claude Code.
- **Setting it up or changing it:** point your agent at [AGENTS.md](AGENTS.md).

## Contributing

This is a personal project. Issues are welcome, pull requests are closed; feel free to
fork it. Report security problems privately, see [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE). The bundled htmx has its own license, see
`src/inventory_mcp/web/static/htmx-LICENSE.txt`.
