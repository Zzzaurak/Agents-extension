# Agents Extension

Personal Codex extensions, standalone skills, and a linked literature workflow project.

## Contents

- `mineru-pdf-router`: a Codex plugin that routes PDF/document parsing through MinerU and exposes an MCP tool for Markdown extraction.
- `opencode-delegator`: a Codex plugin that delegates explicit text-heavy routine work to the local `opencode` CLI through MCP.
- `codex-delegator`: an Antigravity plugin that lets Gemini act as a Chinese tech lead, requirement expander, and diff/test auditor driving the official local `codex` CLI (`codex exec` / `codex exec resume`).
- `codex-study-mode`: a standalone Codex skill for staged Chinese teaching and literature-project-based learning.
- `project-storage`: standalone skills for [Python project design](project-storage/python-project-design/SKILL.md) and [React frontend design](project-storage/react-frontend-design/SKILL.md).
- `research-literature-pipeline`: a Git submodule for the literature workflow repo.

## Install With npx

Install all packaged plugins and skills from GitHub:

```bash
npx github:Zzzaurak/Agents-extension install all
```

Install selected items:

```bash
npx github:Zzzaurak/Agents-extension install mineru-pdf-router opencode-delegator
npx github:Zzzaurak/Agents-extension install codex-delegator
npx github:Zzzaurak/Agents-extension install codex-study-mode
npx github:Zzzaurak/Agents-extension install python-project-design react-frontend-design
```

The installer:

- copies Codex plugins into `~/plugins/`, matching the personal marketplace's
  `./plugins/<name>` source paths;
- creates or updates `~/.agents/plugins/marketplace.json`;
- copies Codex skills into `~/.codex/skills/`;
- copies Antigravity plugins into `~/.gemini/config/plugins/`.

Override destinations when needed:

```bash
npx github:Zzzaurak/Agents-extension install all --codex-home ~/.codex
npx github:Zzzaurak/Agents-extension install all --marketplace-root ~/.agents/plugins
npx github:Zzzaurak/Agents-extension install codex-delegator --antigravity-home ~/.gemini/config
```

For a marketplace at `<root>/.agents/plugins`, the installer copies plugins to
`<root>/plugins/`. Other custom marketplace directories store copies in their
own `plugins/` subdirectory.

Preview changes without writing files:

```bash
npx github:Zzzaurak/Agents-extension install all --dry-run
npx github:Zzzaurak/Agents-extension uninstall codex-delegator --dry-run
```

Use `uninstall <all|item...>` with the same destination flags to remove the installed copies. Uninstall retains native Codex history and bridge caches. Installation stages and validates the package before replacing an existing copy. If a transaction is interrupted, inspect any reported recovery directory or lock before retrying.

## Configuration

### MinerU PDF Router

The MCP server runs with `python3` from `PATH`; use a Python environment with `requests` available.

Optional configuration lives at:

```text
~/.codex/mineru-pdf-router.env
```

Use `mineru-pdf-router/assets/mineru-pdf-router.env.example` as the field reference. If `MINERU_API_KEY` is absent, the plugin falls back to the MinerU v1 lightweight route when possible.

### OpenCode Delegator

Install and authenticate the local `opencode` CLI before using this plugin.

Optional defaults live at:

```text
~/.config/opencode/opencode-delegator.env
```

Use `opencode-delegator/assets/opencode-delegator.env.example` as the field reference. The plugin also works without this file and will use opencode's own defaults.

### Codex Delegator (Antigravity Plugin)

Install Python 3.10+ on macOS or Linux and sign in to the official local Codex CLI. The bridge probes the installed CLI's capabilities dynamically.

- Checks native and bridge session history for the project before delegation, then reads and resumes a confirmed related session by ID.
- Uses the current checkout by default. Explicit `--branch` uses `git switch`, and a managed worktree is opt-in for new writable tasks.
- Defaults to full access for `run`, supports the independent `--readonly-task` contract and Git verification, and inherits recorded sandbox restrictions on resume.
- Verifies numbered Chinese reports against CLI events and Git evidence. See the [plugin guide](codex-delegator/README.md) for setup and session handoff.

### Codex Study Mode

Invoke explicitly with one of:

```text
$codex-study-mode
启用学习模式
按学习skill下一步
按skill下一步
```

The skill is intentionally narrow: it should not activate for ordinary coding, paper summaries, or quick explanations unless explicitly requested.

## Development

Clone with submodules when working on the whole repository:

```bash
git clone --recurse-submodules git@github.com:Zzzaurak/Agents-extension.git
```

If the repo was cloned without submodules:

```bash
git submodule update --init --recursive
```

Check local path leaks before publishing:

```bash
rg -n --hidden --glob '!**/.git/**' "$HOME" .
```

Validate the npm package contents:

```bash
npm pack --dry-run
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
node --check bin/agents-extension.js
```

The extension files should not contain API keys, tokens, private PDFs, research notes, or machine-specific absolute paths.
