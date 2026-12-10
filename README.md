# dotfiles

Personal dotfiles managed with [GNU Stow](https://www.gnu.org/software/stow/).

## Quick Start

```bash
# Clone and install
git clone git@github.com:shaiu/dotfiles.git ~/dotfiles
cd ~/dotfiles
./install.sh
```

## Packages

| Package | What it manages |
|---------|----------------|
| `zsh` | Shell config, aliases, functions |
| `git` | Git config with delta pager |
| `tmux` | Tmux config with TPM plugins |
| `nvim` | Neovim config (Lua-based, lazy.nvim) |
| `vim` | Vim config with vim-plug |
| `ghostty` | Ghostty terminal emulator |
| `wezterm` | WezTerm terminal emulator |
| `herdr` | Herdr agent multiplexer (theme matched to WezTerm) |
| `aerospace` | AeroSpace tiling window manager |
| `karabiner` | Karabiner-Elements keyboard remapping |
| `p10k` | Powerlevel10k prompt theme |
| `bat` | bat theme (tokyonight_night) |
| `gh-dash` | gh-dash PR and issue dashboard |
| `zed` | Zed editor settings and keymap |
| `claude-oss` | Wrapper that runs Claude Code on an open model for allow-listed repos |
| `deepseek-review` | DeepSeek PR reviewer run by launchd (see below) |
| `claude` | Claude Code hooks, copied and registered rather than stowed: one tells Herdr how to resume a session after a reboot (`claude/install-herdr-resume.sh`); one labels the Herdr terminal with the sub-agents it runs, for the space-tree sidebar (`claude/install-claude-subagents.sh`) |

## Selective Install

Stow only the packages you want:

```bash
cd ~/dotfiles
stow zsh tmux nvim  # only these three
```

## Machine-Specific Config

Secrets and work-specific settings go in local files (gitignored):

- `~/.zshrc.local` - Shell secrets, work exports, machine-specific aliases
- `~/.gitconfig.work` - Work email (auto-included for repos under `~/git/`)
- `~/.config/zsh/alias.d/*.alias`, `~/.config/zsh/functions/*`, `~/.config/zsh/env/**` - files not in this repo are sourced too, so work-only aliases and functions live there
- `~/.ssh/config` - per-machine hosts, kept out of this public repo

## deepseek-review

A launchd job that reviews pull requests with DeepSeek (through OpenRouter). Every 2 minutes it looks at the PRs of ready Shepherdr tasks. For each repo in the allowlist it reviews new commits and posts a neutral `deepseek-review` check run. It also posts a PR review when it finds something at or above the must-fix level. Only code files are sent to the model.

| What | Where |
|------|-------|
| Entry script | `~/.local/libexec/deepseek-review/deepseek-review` |
| Repo allowlist (`owner/name` per line) | `~/.config/deepseek-review/allowed-repos` |
| Defaults and per-repo `deny` globs | `~/.config/deepseek-review/config.json` |
| Machine-local settings (not in git) | `~/.config/deepseek-review/config.local` |
| State and event log | `~/.local/state/deepseek-review/` (`log.jsonl`) |
| launchd output | `~/.local/state/deepseek-review/launchd.out.log` and `launchd.err.log` |
| LaunchAgent | `~/Library/LaunchAgents/com.shaiungar.deepseek-review.plist` (rendered from `launchd/`, copied) |

This repo is public, so the GitHub App id lives only in `config.local`, for example `{"app_id": 123456}`. Secrets are in the Keychain: service `openrouter-claude-oss` (the OpenRouter key, shared with `claude-oss`) and service `deepseek-review-app` (the App private key, base64).

`install.sh` stows the package and renders the plist. It loads the job only when `config.local` exists. Otherwise it prints a reminder: finish setup, then run `install.sh` again.

**Kill switch:** put `{"enabled": false}` in `config.local`. The next tick does nothing, and the manual `review` command is blocked too. Remove it (or set `true`) to turn the reviewer back on.

```bash
~/.local/libexec/deepseek-review/deepseek-review tick                          # review ready task PRs (what launchd runs)
~/.local/libexec/deepseek-review/deepseek-review status                        # recent reviews and this month's cost
~/.local/libexec/deepseek-review/deepseek-review review owner/name 42 --dry-run  # review one PR by hand, post nothing
```

## Brew Packages

```bash
brew bundle --file=~/dotfiles/Brewfile
```
