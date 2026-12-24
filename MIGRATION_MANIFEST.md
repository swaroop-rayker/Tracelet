# MIGRATION_MANIFEST - Claude Code to Google Antigravity

**Scanned 2026-12-24.** Nothing in `.claude/` was changed.

**Result: there is almost nothing to migrate.** This project has no custom skills, slash commands,
subagents, hooks, permission rules, JS workflows, output styles or MCP servers. Its automation is
in ordinary files that any agent can run: `scripts/tl`, `.github/workflows/ci.yml` and `AGENTS.md`.

What was scanned:

| Location | Found |
|---|---|
| `.claude/skills/`, `commands/`, `agents/`, `rules/`, `hooks/`, `workflows/`, `output-styles/` | None exist |
| `.claude/settings.json`, `.claude/settings.local.json` | None exist |
| `.claude/launch.json` | **Exists** (untracked): one dev-server entry, section 3 |
| `.mcp.json` | Does not exist |
| `~/.claude/` skills, commands, agents, rules, hooks | None |
| `~/.claude/settings.json` | Model context sizes only; no hooks, permissions or environment |
| `~/.claude.json`, this project's entry | No MCP servers, no allowed tools; only the folder-trust flag |
| Git hooks (`.git/hooks`, `core.hooksPath`) | None |
| 33 past session logs for this project | Used to see which tools were really used |

Antigravity locations below come from its documentation
([customization discovery](https://antigravity.google/docs/customization-discovery/)) and have not
been tried here.

---

## 1. Skills & Slash Commands

**Custom to this project: none.** So nothing uses `$ARGUMENTS` or `$1`, and no `description`
frontmatter is missing.

Skills that came with the Claude app and were used here:

| Skill | Uses here | What it did | Migrate? |
|---|---|---|---|
| `anthropic-skills:docs` | 2 | Editing documents in Claude Docs | No; the project's docs are in `docs/` |
| `anthropic-skills:built-in-browser` | 1 | Guidance for Claude's browser pane | No; use Antigravity's own browser |

**Worth creating in Antigravity (optional).** These were done by hand each time, and are already
described in the repo. As skills they would go in `.agents/skills/<name>/SKILL.md`, with `name`
matching the folder and a `description`:

| Suggested skill | Source to wrap |
|---|---|
| `verify` | `./scripts/tl verify`; single checks in `AGENTS.md` section 2 |
| `release-and-deploy` | `docs/RUNBOOK.md` sections 3 and 4. Must ask the owner first |
| `log-error` | The entry format at the top of `docs/ERRORS.md` |
| `new-adr` | `docs/decisions/`, and the documentation table in `AGENTS.md` section 4 |

---

## 2. Subagents

**Custom to this project: none.** One built-in agent was used:

| Agent | Uses here | Purpose | Claude-specific tools |
|---|---|---|---|
| `web-fetch` | 5 | Read a web page and answer from it | `WebFetch` |

No agent file needs its tools mapped. If you write agents for Antigravity
(`.agents/agents/<name>.md`), these are the Claude tools this project relied on:

| Claude tool | Used for | What to look for in Antigravity |
|---|---|---|
| `Bash`, `PowerShell` | Nearly everything: `tl`, Docker, git, `gh` | Terminal. Use Git Bash for `scripts/tl` on Windows |
| `Read`, `Grep` | Reading and searching code | File view and search |
| `Edit`, `Write` | Changing files | File edit. Keep LF line endings |
| `WebSearch`, `WebFetch` | Looking things up | Web search and page reading |
| `mcp__Claude_Browser__*` | Checking the dashboard | Built-in browser. The final check is always `https://localhost` through Caddy |
| `Monitor`, `TaskStop`, background tasks | Long runs: `tl verify`, CI, releases | Background terminal commands |
| `AskUserQuestion` | Decisions for the owner | Ask in chat |

---

## 3. Hooks, Permissions & Scripts (Manual Migration Needed)

### Hooks

**None configured.** Session logs do show hook messages, but the Claude desktop app adds them itself,
and they stop when you leave it:

| Trigger | Behavior | Recreate? |
|---|---|---|
| `PostToolUse` after `Write` or `Edit` | Reminds the agent to check a visible change in the browser before finishing | Optional. `AGENTS.md` already asks for screenshots of UI work |
| `PostToolUse` after `Write` or `Edit` on an HTML file | Notes that the file is open in the browser pane | No |
| `SessionStart` after a long session is summarized | Reminds the agent to keep its task list current | No |

### Permissions

**No allow, deny or ask rules exist.** Limits came from Claude's permission mode and from written
instructions. Antigravity will not know these limits unless it reads them, so **set its own approval
settings** to require confirmation for:

- `git push`, `gh pr merge`, and any commit the owner did not ask for
- `./scripts/tl release --push`, `deploy`, `restore` and `reset` (`reset` erases all data)
- `gcloud compute ssh` and `gcloud compute scp`: production access
- `docker compose down -v` and anything else that deletes the database volume
- reading or changing `.env`, `secrets/` or `docs/private/`

### Scripts and app features

**No `workflows/*.js` files exist.** Two other things need a manual replacement:

| Item | Exact behavior | In Antigravity |
|---|---|---|
| `.claude/launch.json`, entry `dashboard-dev` | Runs `npm --prefix web run dev:host` (Vite, port 5173) | Run it in a terminal. It fails if `web/node_modules` holds Linux binaries (`AGENTS.md` section 3); then use the Caddy build |
| Claude's "Auto-fix pull requests" | Wakes the agent when a watched PR has a CI failure, merge conflict or review comment | No file to copy. Run `gh pr checks <number> --watch` |

---

## 4. MCP Servers

**None configured for this project:** no `.mcp.json`, and no project or user entries in
`~/.claude.json`. So there are no transports, commands, `${VAR}` placeholders or variables to carry
over.

MCP tools that were used came from the Claude app or the owner's Claude account:

| Server | Transport | Used for | Variables | Migrate? |
|---|---|---|---|---|
| Claude Browser | Built into the app | Dashboard checks | None | No; use Antigravity's browser |
| Claude in Chrome | Browser extension | Listed browsers twice, nothing more | None | No |
| Claude Docs | Account connector, sign-in held by Claude | Editing documents | None | No; nothing in the repo depends on it |
| Claude app helpers (`ccd_*`, `terminal`) | Built into the app | Task list, PR status, terminal output | None | No |

The owner's Claude account has other connectors. This project never used them, and they are left out
because this repository is public.

If you add servers later, Antigravity reads `.agents/mcp_config.json` for a project and
`~/.gemini/config/mcp_config.json` for all projects. **Keep tokens out of the project file:** it would
be public. GitHub needs no server, because `gh` is already signed in on the owner's PC.

---

## Checklist

- [ ] Open the repo in Antigravity and confirm that it loads `AGENTS.md`
- [ ] Set its approval settings for the commands in section 3
- [ ] Run `./scripts/tl verify` from its terminal
- [ ] Optional: create the four skills in section 1
- [ ] Delete this file when done
