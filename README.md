# Backstep

**An undo button for AI agents.** When an agent deletes the wrong files, rows or tables, Backstep puts them back and keeps the work people did since.

[![tests](https://github.com/shivanshubyte/backstep-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/shivanshubyte/backstep-ai/actions/workflows/ci.yml)

[![The Backstep page: an agent knocks blocks out of a 3D undo arrow, then undo flies them back](docs/backstep.gif)](https://shivanshubyte.github.io/backstep-ai/)

- **[Try the live page](https://shivanshubyte.github.io/backstep-ai/)**: the real Backstep screen on made-up shop data.
- **[Break a real database](https://shivanshubyte.github.io/backstep-ai/shop/)**: Postgres running in your browser, with the same undo engine as the tool.

In the terminal it looks like this:

```
$ backstep log
#3    2m           sql      drop table orders
                            drops table public.orders with 120 rows
#1    3m           shell    clean up old data
                            1 file changed; orders: 80 deleted; customers: 20 deleted

$ backstep undo --to 1
Undone as #4. 1 file changed; orders: 80 inserted; customers: 20 inserted; restore table public.orders
```

Your team's edits and your customers' new orders from the last three minutes are still there. That is the difference from restoring a backup.

## Why

Agents now run shell commands and SQL on real systems, and sometimes they are wrong. Many tools in this space try to stop the mistake: approvals, policies,
sandboxes. Backstep assumes some mistakes get through, and makes them cheap.

| | Files changed by shell commands | Database rows | Dropped tables | Keeps other people's later work | Runs on your machine |
|---|---|---|---|---|---|
| Claude Code `/rewind` | only files it had already edited | no | no | not checked | yes |
| Git | tracked files | no | no | by hand | yes |
| Database backup | no | yes | yes | no | depends |
| Rubrik Agent Rewind | yes | yes | not checked | says so | no, enterprise cloud |
| **Backstep** | yes | yes | yes | yes | yes |

## Set up

Needs Python 3.11+. The database part needs Postgres (tested on 16, and on 19 in the browser demo). Tested on Linux and macOS.

```bash
git clone https://github.com/shivanshubyte/backstep-ai.git
pipx install -e ./backstep-ai           # or pip install -e, inside a virtual environment
cd your-project
export DATABASE_URL=postgresql://...      # leave out to protect files only
backstep init --claude                    # --claude: watch Claude Code through its hooks
backstep ui                               # the timeline, at http://localhost:4747
```

**Any MCP client** (Claude Desktop, Cursor, your own agent) gets `run_command`, `sql`, `preview_sql`, `history` and `undo`:

```json
{"mcpServers": {"backstep": {"command": "backstep", "args": ["mcp"], "cwd": "/path/to/your-project"}}}
```

**Emails, payments, tickets.** Put other MCP servers behind Backstep and say how each tool is undone, in `backstep.toml`:

```toml
[servers.mail]
command = "npx"
args = ["-y", "your-mail-server"]
[tools."mail.send_email"]
hold = 30                                 # really sent after 30 seconds; undo before that and it never happened
[tools."tracker.create_issue"]
undo = "close_issue"                      # reversed by calling this
undo_args = { id = "$reply.id" }
```
Calls with neither rule go straight through and are marked as not undoable.

## Commands

`backstep log`, `show 3`, `undo` (the last action that still stands), `undo 3 5`, `undo --to 3`, `undo --look` (only say what would happen), `preview "SQL"`, `sql "SQL"`, `run "command"`,
`forget --days 30`. Undoing an undo, by its number, is redo.

If someone changed the same value after the agent did, nothing moves and you see who and what. Then `--keep` undoes everything else, or `--force` lets the old values win.

## The page

`backstep ui` opens the timeline at http://localhost:4747. The arrow stands for your project and is driven by the real history.

- An agent at work turns the page red. What it breaks knocks blocks out of the arrow, more of them for a bigger change.
- Undo flies the blocks home along the path they left by.
- Drag the timeline to see how things stood at any moment. Looking changes nothing.

It is one HTML file with hand-written WebGL2 and no libraries. It has a pause button, follows the system's reduced motion setting, and works without WebGL.

## How it works

- **Rows.** Triggers record before and after images of every change, by anyone, tagged with the action that made it. Undo works column by column: if the agent changed a
  customer's name and a colleague then changed their city, undo puts the name back and leaves the city.
- **Dropped tables.** `sql` runs the statement, sees what the schema lost, rolls back, moves the originals out of sight, and runs it again on stand-ins. Restoring a dropped
  million-row table takes 0.02 s, because it never went anywhere.
- **Untracked drops.** A `DROP TABLE` that an agent sends some other way (`psql` in a shell) is stopped by an event trigger, with directions to the tracked way.
- **Files.** The project folder is snapshotted before and after each step, `.git` and ignored files included. Undo is a three-way merge.
- **Together.** Files and database move as one: a conflict or a full disk on one side leaves both alone.

The database engine is one plain SQL file, `backstep/engine.sql`, usable from any language.

## How it was tested

- 240 random scenarios: agents delete, truncate, drop, rename and alter, while "people" work on the same rows. After undo the database must equal a twin that only the people
  touched. Undo, redo and undo again must each land exactly.
- 300 random file merges, each compared with `git merge-file`.
- Deliberate cases: awkward data types, columns named like our own variables, partitions, accounts without superuser rights, a disk that fills up halfway.
- Speed on 2 cores: deleting 1 million rows 0.4 s without Backstep, 11 s recorded, 20 s to undo. Updating 100,000 rows 3 s, undo 4 s. A 20,000-file project snapshots in
  0.2 s once warm.

## Limits. Please read these

- **It is a safety net, not a lock.** It protects against mistakes. An agent that sets out to destroy its own history, or has the superuser password, can.
- **Files outside the project folder** are not watched. `rm -rf ~/Documents` is not covered. Files over 100 MB are noticed but not copied.
- **Bulk writes get slower** (see above), and history takes space: every changed row is stored. Run `backstep forget` on a schedule.
- **Cannot be rebuilt:** dropped sequences, policies, extensions, and types. Statements that drop those are refused unless a person runs them with `--allow-loss`. Restored views
  and functions lose their GRANTs, and a restored column moves to the end of the table.
- **Without superuser** (common on managed databases) the untracked-drop guard cannot be installed, and your own triggers do fire during an undo.
- `VACUUM`, `CREATE INDEX CONCURRENTLY` and scripts with their own `COMMIT` cannot go through `sql`. A JSON `null` inside a json column comes back as an SQL `NULL`.
- Work an agent leaves running in the background after its step ends counts as someone else's.
- History holds copies of your files and rows, secrets included, in `~/.backstep` (readable only by you) and in the `backstep` schema.
- The Claude Code hooks are tested with simulated events, and were tried by hand in live sessions (2.1.285, macOS). Claude Code does not report a refused command, so one
  that also stops Claude can show as `running` until Claude finishes its next turn or closes.

- The database user must not be called `backstep`; the installer says so.

## Running the tests

A superuser on a scratch Postgres: `DATABASE_URL=postgresql://dev:dev@localhost:5432/dev pytest`. Each test makes and drops its own database.

## Layout

`backstep/engine.sql` the database engine · `files.py` snapshots and merging · `core.py` the timeline · `mcp_server.py` · `hook.py` · `cli.py` · `ui.py` and `web/` the page · `demo/` the shop with Postgres in the browser · `site/` builds the public page · `tests/`

## License

[MIT](LICENSE). The demo includes [PGlite](https://github.com/electric-sql/pglite) (Apache-2.0). The page uses the fonts Anybody and B612 (SIL Open Font License).
