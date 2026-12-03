#!/usr/bin/env bash
set -euo pipefail

BOOTSTRAP_REMOTE=0
DOTFILES="$HOME/dotfiles"
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)"
  DOTFILES="$SCRIPT_DIR"
else
  BOOTSTRAP_REMOTE=1
fi

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<'USAGE'
usage: bootstrap.sh [step ...]

steps: preflight homebrew repo packages shell link agents ghostty github fonts dnscrypt daily summary

Set DOTFILES_REPO to the clone URL when piping this script to bash.
USAGE
}

section_awk='
function update_section(line) {
  if (substr(line, 1, 1) == "[" && substr(line, length(line)) == "]") {
    in_section = (line == "[" section "]")
  }
}
BEGIN { in_section = (section == "") }
'

set_line() {
  local file="$1" section="$2" old="$3" new="$4"
  local old_count new_count line_numbers tmp

  [[ -f "$file" ]] || die "set_line: $file does not exist"

  read -r old_count new_count line_numbers < <(
    awk -v section="$section" -v old="$old" -v new="$new" \
      "$section_awk"'
      {
        update_section($0)
        if (in_section && $0 == old) {
          old_count++
          line_numbers = line_numbers (line_numbers == "" ? "" : ",") NR
        }
        if (in_section && $0 == new) {
          new_count++
        }
      }
      END { print old_count + 0, new_count + 0, line_numbers }
      ' "$file"
  )

  if ((old_count > 1)); then
    die "set_line: $file: line '$old' occurs $old_count times in section '$section' (lines: $line_numbers)"
  fi

  if ((old_count == 0)); then
    if ((new_count > 0)); then
      printf 'already applied: %s: %s\n' "$file" "$new"
      return 0
    fi
    die "set_line: $file: line '$old' is absent and replacement '$new' is not present in section '$section'"
  fi

  tmp="$(mktemp "${TMPDIR:-/tmp}/set-line.XXXXXX")"
  if ! awk -v section="$section" -v old="$old" -v new="$new" \
    "$section_awk"'
    {
      update_section($0)
      if (!done && in_section && $0 == old) {
        print new
        done = 1
        next
      }
      print
    }
    ' "$file" >"$tmp"; then
    rm -f "$tmp"
    die "set_line: failed while editing $file at line '$old'"
  fi
  cat "$tmp" >"$file"
  rm -f "$tmp"
  printf 'applied: %s: %s\n' "$file" "$new"
}

trusted_casks() {
  awk '/^cask / && /trusted: true/ {
    line = $0
    sub(/^cask[[:space:]]+"/, "", line)
    sub(/".*/, "", line)
    print line
  }' "$DOTFILES/Brewfile"
}

trusted_cask_apps() {
  local cask
  while IFS= read -r cask; do
    brew info --cask --json=v2 "$cask" | /usr/bin/jq -r '.casks[0].artifacts[] | select(has("app")) | .app[0]'
  done < <(trusted_casks)
}

remove_quarantine_for_apps() {
  local apps_dir="${1:-/Applications}"
  shift 2>/dev/null || true
  local app app_path

  for app in "$@"; do
    app_path="$apps_dir/$app"
    [[ -d "$app_path" ]] || continue
    if ! spctl -a -t exec "$app_path" >/dev/null 2>&1 && \
      xattr -p com.apple.quarantine "$app_path" >/dev/null 2>&1; then
      if ! xattr -dr com.apple.quarantine "$app_path" 2>/dev/null; then
        sudo xattr -dr com.apple.quarantine "$app_path" || return
      fi
      printf 'removed quarantine: %s\n' "$app_path"
    fi
  done
}

link_path() {
  local src="$1" dest="$2" current backup_ts
  backup_ts="$(date +%Y%m%d%H%M%S)"
  mkdir -p "$(dirname "$dest")"

  if [[ -L "$dest" ]]; then
    current="$(readlink "$dest")"
    if [[ "$current" == "$src" ]]; then
      printf 'already linked: %s\n' "$dest"
      return 0
    fi
  fi

  if [[ -e "$dest" || -L "$dest" ]]; then
    mv "$dest" "$dest.bak.$backup_ts"
    printf 'backed up: %s -> %s.bak.%s\n' "$dest" "$dest" "$backup_ts"
  fi
  ln -sfn "$src" "$dest"
  printf 'linked: %s -> %s\n' "$dest" "$src"
}

step_preflight() {
  [[ "$(uname -s)" == "Darwin" ]] || die "bootstrap requires macOS"
  [[ "$(uname -m)" == "arm64" ]] || die "bootstrap requires Apple silicon (arm64)"
  sudo -v
  while true; do
    sudo -v
    sleep 30
  done >/dev/null 2>&1 &
  SUDO_KEEPALIVE_PID=$!
  trap 'kill "$SUDO_KEEPALIVE_PID" 2>/dev/null || true' EXIT
}

step_homebrew() {
  if ! command -v brew >/dev/null 2>&1; then
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  fi
  eval "$(/opt/homebrew/bin/brew shellenv)"
}

step_repo() {
  local target="$HOME/dotfiles" repo_url
  if [[ "$BOOTSTRAP_REMOTE" == 1 || "$DOTFILES" != "$target" ]]; then
    if [[ ! -d "$target/.git" ]]; then
      repo_url="${DOTFILES_REPO:-}"
      if [[ -z "$repo_url" && "$BOOTSTRAP_REMOTE" != 1 ]]; then
        repo_url="$(git -C "$DOTFILES" remote get-url origin 2>/dev/null || true)"
      fi
      [[ -n "$repo_url" ]] || die 'set DOTFILES_REPO to the clone URL of the dotfiles repository'
      git clone "$repo_url" "$target"
    fi
    exec "$target/bootstrap.sh" "$@"
  fi
}

step_packages() {
  brew bundle --file "$DOTFILES/Brewfile"
  chmod go-w /opt/homebrew/share /opt/homebrew/share/zsh/site-functions

  local app
  local apps=()
  while IFS= read -r app; do
    [[ -n "$app" ]] && apps+=("$app")
  done < <(trusted_cask_apps)
  if ((${#apps[@]} > 0)); then
    remove_quarantine_for_apps /Applications "${apps[@]}"
  fi

  local manager
  manager="$(command -v Karabiner-VirtualHIDDevice-Manager 2>/dev/null || true)"
  if [[ -z "$manager" && -x "/Applications/.Karabiner-VirtualHIDDevice-Manager.app/Contents/MacOS/Karabiner-VirtualHIDDevice-Manager" ]]; then
    manager="/Applications/.Karabiner-VirtualHIDDevice-Manager.app/Contents/MacOS/Karabiner-VirtualHIDDevice-Manager"
  fi
  if [[ -n "$manager" ]]; then
    "$manager" activate
  else
    printf 'warning: Karabiner-VirtualHIDDevice-Manager not found\n' >&2
  fi
}

step_shell() {
  if [[ ! -d "$HOME/zsh-defer/.git" ]]; then
    git clone https://github.com/romkatv/zsh-defer.git "$HOME/zsh-defer"
  fi
  mkdir -p "$HOME/.local/bin" "$HOME/.local/share/zsh"
  touch "$HOME/.hushlogin"
}

copy_if_absent() {
  local src="$1" dest="$2"
  if [[ ! -e "$dest" ]]; then
    mkdir -p "$(dirname "$dest")"
    cp "$src" "$dest"
    printf 'copied: %s\n' "$dest"
  else
    printf 'already present: %s\n' "$dest"
  fi
}

install_file() {
  local tmp="$1" dest="$2" backup_ts
  mkdir -p "$(dirname "$dest")"

  if [[ -f "$dest" ]] && cmp -s "$tmp" "$dest"; then
    rm -f "$tmp"
    printf 'already generated: %s\n' "$dest"
    INSTALL_FILE_CHANGED=0
    return 0
  fi
  if [[ -e "$dest" || -L "$dest" ]]; then
    backup_ts="$(date +%Y%m%d%H%M%S)"
    mv "$dest" "$dest.bak.$backup_ts"
    printf 'backed up: %s -> %s.bak.%s\n' "$dest" "$dest" "$backup_ts"
  fi
  cat "$tmp" >"$dest"
  rm -f "$tmp"
  printf 'generated: %s\n' "$dest"
  INSTALL_FILE_CHANGED=1
  return 0
}

generate_allowed_signers() {
  local key="$HOME/.ssh/id_ed25519_git_sign.pub" desired email
  [[ -f "$key" ]] || return 0
  email="$(git config --global user.email || true)"
  if [[ -z "$email" ]]; then
    printf 'allowed signers skipped: set git user.email, then rerun bootstrap.sh link\n'
    return 0
  fi
  desired="$(mktemp "${TMPDIR:-/tmp}/allowed_signers.XXXXXX")"
  printf '%s namespaces="git" %s\n' "$email" "$(awk '{print $1 " " $2}' "$key")" >"$desired"
  install_file "$desired" "$HOME/.ssh/allowed_signers"
}

generate_gitconfig() {
  local dest="$HOME/.gitconfig" desired key value
  desired="$(mktemp "${TMPDIR:-/tmp}/gitconfig.XXXXXX")"
  cat >"$desired" <<EOF_GITCONFIG
[include]
	path = ~/dotfiles/git/gitconfig
[user]
	signingkey = $HOME/.ssh/id_ed25519_git_sign.pub
[gpg "ssh"]
	allowedSignersFile = $HOME/.ssh/allowed_signers
EOF_GITCONFIG
  for key in user.name user.email; do
    value="$(git config --file "$dest" "$key" 2>/dev/null || true)"
    [[ -z "$value" ]] || git config --file "$desired" "$key" "$value"
  done

  install_file "$desired" "$dest"
  generate_allowed_signers
}

merge_stretchly() {
  local live_dir="$HOME/Library/Application Support/Stretchly"
  local live="$live_dir/config.json"
  local tracked="$DOTFILES/stretchly/config.json"
  local merged

  if pgrep -x Stretchly >/dev/null 2>&1; then
    osascript -e 'quit app "Stretchly"' || true
    for _ in {1..15}; do
      pgrep -x Stretchly >/dev/null 2>&1 || break
      sleep 1
    done
    if pgrep -x Stretchly >/dev/null 2>&1; then
      die "Stretchly did not quit; refusing to edit $live"
    fi
  fi

  mkdir -p "$live_dir"
  merged="$(mktemp "${TMPDIR:-/tmp}/stretchly-config.XXXXXX")"
  if [[ -f "$live" ]]; then
    /usr/bin/jq -s '.[0] * .[1]' "$live" "$tracked" >"$merged"
  else
    cp "$tracked" "$merged"
  fi
  /usr/bin/jq empty "$merged"
  cat "$merged" >"$live"
  rm -f "$merged"
  printf 'merged: %s\n' "$live"
  open -a Stretchly
}

step_link() {
  link_path "$DOTFILES/zsh/zshrc" "$HOME/.zshrc"
  link_path "$DOTFILES/zsh/zprofile" "$HOME/.zprofile"
  mkdir -p "$HOME/.ssh"
  chmod 700 "$HOME/.ssh"
  link_path "$DOTFILES/ssh/config" "$HOME/.ssh/config"
  link_path "$DOTFILES/karabiner" "$HOME/.config/karabiner"
  link_path "$DOTFILES/oh-my-posh/config.json" "$HOME/.config/oh-my-posh.json"
  copy_if_absent "$DOTFILES/devin/config.json" "$HOME/.config/devin/config.json"
  generate_gitconfig
  merge_stretchly
}

render_agents_md() {
  local harness="$1" minus_harness="${2:-}"
  local tools="$DOTFILES/agents/tools.tsv"
  local template="$DOTFILES/agents/AGENTS.template.md"

  /usr/bin/awk \
    -v harness="$harness" \
    -v minus_harness="$minus_harness" \
    -v toolsfile="$tools" \
    -v templatefile="$template" '
function toolfail(message) {
  printf "%s:1: %s\n", toolsfile, message > "/dev/stderr"
  failed = 1
  exit 1
}
function fail(message) {
  printf "%s:%d: %s\n", templatefile, FNR, message > "/dev/stderr"
  failed = 1
  exit 1
}
function scan_line(line,    out, rest, pos, end, token, value) {
  out = ""
  rest = line
  while ((pos = index(rest, "{{")) > 0) {
    end = index(substr(rest, pos + 2), "}}")
    if (end == 0) {
      out = out rest
      rest = ""
      break
    }
    token = substr(rest, pos + 2, end - 1)
    if (!(token in tokens)) {
      fail("unknown token {{" token "}}")
    }
    value = values[token, harness]
    if (emit && value == "-") {
      fail("token {{" token "}} has no " harness " value on an emitted line")
    }
    out = out substr(rest, 1, pos - 1) value
    rest = substr(rest, pos + end + 3)
  }
  return out rest
}
function leading_spaces(line,    pos) {
  pos = 1
  while (substr(line, pos, 1) == " ") {
    pos++
  }
  return pos - 1
}
function backtick_run_length(line, pos,    len) {
  len = 0
  while (substr(line, pos + len, 1) == "`") {
    len++
  }
  return len
}
function find_backtick_run(line, start, wanted,    pos, len) {
  for (pos = start; pos <= length(line); pos++) {
    if (substr(line, pos, 1) != "`") {
      continue
    }
    len = backtick_run_length(line, pos)
    if (len == wanted) {
      return pos
    }
    pos += len - 1
  }
  return 0
}
function fence_opens(line,    spaces, pos, char, len) {
  spaces = leading_spaces(line)
  if (spaces > 3) {
    return 0
  }
  pos = spaces + 1
  char = substr(line, pos, 1)
  if (char != "`" && char != "~") {
    return 0
  }
  len = 0
  while (substr(line, pos + len, 1) == char) {
    len++
  }
  if (len < 3) {
    return 0
  }
  opened_fence_char = char
  opened_fence_len = len
  return 1
}
function fence_closes(line,    spaces, pos, len, rest) {
  spaces = leading_spaces(line)
  if (spaces > 3) {
    return 0
  }
  pos = spaces + 1
  if (substr(line, pos, 1) != fence_char) {
    return 0
  }
  len = 0
  while (substr(line, pos + len, 1) == fence_char) {
    len++
  }
  if (len < fence_len) {
    return 0
  }
  rest = substr(line, pos + len)
  return rest ~ /^[ \t]*$/
}
function strip_comments(line,    out, rest, comment_pos, tick_pos, tick_len, close_pos) {
  out = ""
  rest = line
  stripped_any = in_comment
  while (rest != "") {
    if (in_comment) {
      close_pos = index(rest, "-->")
      if (close_pos == 0) {
        rest = ""
        stripped_any = 1
        break
      }
      rest = substr(rest, close_pos + 3)
      in_comment = 0
      stripped_any = 1
      continue
    }

    comment_pos = index(rest, "<!--")
    tick_pos = index(rest, "`")
    if (comment_pos == 0 && tick_pos == 0) {
      out = out rest
      rest = ""
      break
    }
    if (tick_pos > 0 && (comment_pos == 0 || tick_pos < comment_pos)) {
      tick_len = backtick_run_length(rest, tick_pos)
      close_pos = find_backtick_run(rest, tick_pos + tick_len, tick_len)
      if (close_pos > 0) {
        out = out substr(rest, 1, close_pos + tick_len - 1)
        rest = substr(rest, close_pos + tick_len)
      } else {
        out = out substr(rest, 1, tick_pos + tick_len - 1)
        rest = substr(rest, tick_pos + tick_len)
      }
      continue
    }

    out = out substr(rest, 1, comment_pos - 1)
    in_comment = 1
    comment_open_line = FNR
    rest = substr(rest, comment_pos + 4)
    stripped_any = 1
  }
  return out
}
FILENAME == toolsfile {
  if (FNR == 1) {
    for (i = 2; i <= NF; i++) {
      harness_column[$i] = i
    }
    if (!(harness in harness_column)) {
      toolfail("unknown harness " harness)
    }
    if (minus_harness != "" && !(minus_harness in harness_column)) {
      toolfail("unknown minus-harness " minus_harness)
    }
    next
  }
  if (NF > 1) {
    tokens[$1] = 1
    for (name in harness_column) {
      values[$1, name] = $(harness_column[name])
    }
  }
  next
}
{
  template_line = FNR
  line = $0
  marker = ""

  if (!in_comment) {
    if (index(line, "<!-- @if ") == 1 && substr(line, length(line) - 3) == " -->") {
      marker = "if"
      inner = substr(line, 10, length(line) - 13)
    } else if (index(line, "<!-- @unless ") == 1 && substr(line, length(line) - 3) == " -->") {
      marker = "unless"
      inner = substr(line, 14, length(line) - 17)
    }
    if (marker != "" && inner ~ /^[A-Za-z0-9_-]+( [A-Za-z0-9_-]+)*$/) {
      if (depth != 0) {
        fail("nested @if or @unless")
      }
      depth = 1
      in_else = 0
      selected_main = (marker == "unless")
      selected_minus = (marker == "unless")
      count = split(inner, names, " ")
      for (i = 1; i <= count; i++) {
        if (!(names[i] in harness_column)) {
          fail("@" marker " names unknown harness " names[i])
        }
        if (names[i] == harness) {
          selected_main = (marker == "if")
        }
        if (names[i] == minus_harness) {
          selected_minus = (marker == "if")
        }
      }
      next
    }

    if (line == "<!-- @else -->") {
      if (depth == 0) {
        fail("@else without @if or @unless")
      }
      if (in_else) {
        fail("duplicate @else")
      }
      in_else = 1
      selected_main = !selected_main
      selected_minus = !selected_minus
      next
    }

    if (line == "<!-- @endif -->") {
      if (depth == 0) {
        fail("@endif without @if or @unless")
      }
      depth = 0
      selected_main = 0
      selected_minus = 0
      in_else = 0
      next
    }
  }

  stripped_any = 0
  if (in_fence) {
    if (fence_closes(line)) {
      in_fence = 0
    }
  } else if (!in_comment && fence_opens(line)) {
    in_fence = 1
    fence_char = opened_fence_char
    fence_len = opened_fence_len
  } else {
    line = strip_comments(line)
  }
  if (stripped_any) {
    sub(/[ \t]+$/, "", line)
    if (line ~ /^[ \t]*$/) {
      next
    }
  }

  if (minus_harness == "") {
    emit = (depth == 0 || selected_main)
  } else {
    emit = (depth != 0 && selected_main && !selected_minus)
  }
  rendered = scan_line(line)
  if (emit) {
    if (rendered ~ /^[ \t]*$/) {
      pending_blank = emitted_any
    } else {
      if (pending_blank || (gap && emitted_any)) {
        print ""
      }
      print rendered
      emitted_any = 1
      pending_blank = 0
      gap = 0
    }
  } else if (minus_harness != "" && emitted_any) {
    gap = 1
  }
}
END {
  if (!failed && in_comment) {
    printf "%s:%d: EOF inside HTML comment\n", templatefile, comment_open_line > "/dev/stderr"
    exit 1
  }
  if (!failed && depth != 0) {
    printf "%s:%d: EOF inside @if or @unless block\n", templatefile, template_line > "/dev/stderr"
    exit 1
  }
}
' "$tools" "$template"
}

install_rendered_agents() {
  local harness="$1" dest="$2" minus_harness="${3:-}" tmp last
  tmp="$(mktemp "${TMPDIR:-/tmp}/agents-md.XXXXXX")"
  if ! render_agents_md "$harness" "$minus_harness" >"$tmp"; then
    rm -f "$tmp"
    die "failed to render agents/AGENTS.template.md for $harness"
  fi
  last="$HOME/.local/state/dotfiles/agents/$harness.md"
  if [[ -f "$dest" && ! -L "$dest" && -e "$last" ]] && cmp -s "$dest" "$last" && ! cmp -s "$tmp" "$dest"; then
    rm -f "$dest"
  fi
  install_file "$tmp" "$dest"
  mkdir -p "$(dirname "$last")"
  cp "$dest" "$last"
  if ((INSTALL_FILE_CHANGED)); then
    AGENTS_CHANGED+=("$harness")
  fi
}

install_devin_plugin() {
  local origin source plugin_list

  if ! command -v devin >/dev/null 2>&1; then
    printf 'devin plugin skipped: devin CLI is not installed\n'
    return 0
  fi
  if ! devin auth status >/dev/null 2>&1; then
    printf 'devin plugin skipped: devin CLI is not signed in\n'
    return 0
  fi
  plugin_list="$(devin plugins list 2>/dev/null || true)"
  if grep -q 'dotfiles-agents' <<<"$plugin_list"; then
    printf 'devin plugin skipped: dotfiles-agents is already installed\n'
    return 0
  fi
  if ! git -C "$DOTFILES" cat-file -e origin/main:agents/devin-plugin/AGENTS.md 2>/dev/null; then
    printf 'devin plugin skipped: push agents/devin-plugin to GitHub first, then rerun\n'
    return 0
  fi
  origin="$(git -C "$DOTFILES" remote get-url origin 2>/dev/null || true)"
  if [[ ! "$origin" =~ github\.com[:/]([^/]+/[^/]+)$ ]]; then
    printf 'devin plugin skipped: origin is not a GitHub repository\n'
    return 0
  fi
  source="${BASH_REMATCH[1]%.git}#agents/devin-plugin"
  if devin plugins install -y "$source"; then
    printf 'devin plugin installed: %s\n' "$source"
  else
    printf 'devin plugin skipped: install failed for %s\n' "$source"
  fi
  return 0
}

step_agents() {
  git -C "$DOTFILES" submodule update --init

  AGENTS_CHANGED=()
  install_rendered_agents claude "$HOME/.claude/rules/agents.md"
  install_rendered_agents codex "${CODEX_HOME:-$HOME/.codex}/AGENTS.md"
  install_rendered_agents grok "${GROK_HOME:-$HOME/.grok}/AGENTS.md"
  install_rendered_agents opencode "$HOME/.config/opencode/AGENTS.md"
  install_rendered_agents pi "${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/AGENTS.md"
  install_rendered_agents devin-cloud "$DOTFILES/agents/devin-plugin/AGENTS.md"
  install_rendered_agents devin "$HOME/.config/devin/AGENTS.md" devin-cloud

  install_devin_plugin

  local skill name link target dir
  for skill in "$DOTFILES/agents/skills"/*; do
    [[ -f "$skill/SKILL.md" ]] || continue
    name="$(basename "$skill")"
    link_path "$skill" "$HOME/.agents/skills/$name"
    link_path "$skill" "$HOME/.claude/skills/$name"
  done

  for dir in "$HOME/.agents/skills" "$HOME/.claude/skills"; do
    [[ -d "$dir" ]] || continue
    for link in "$dir"/*; do
      [[ -L "$link" ]] || continue
      target="$(readlink "$link")"
      [[ "$target" == "$DOTFILES/agents/skills/"* ]] || continue
      [[ -e "$target" ]] && continue
      rm "$link"
      printf 'pruned: %s\n' "$link"
    done
  done

  if ((${#AGENTS_CHANGED[@]} > 0)) && [[ " ${AGENTS_CHANGED[*]} " == *" devin-cloud "* ]]; then
    printf 'sync reminders:\n'
    printf '%s\n' 'devin-cloud: commit and push agents/devin-plugin/AGENTS.md, then run: devin plugins update dotfiles-agents'
  fi
}

step_ghostty() {
  local cfg="$HOME/Library/Application Support/com.mitchellh.ghostty/config.ghostty"

  if [[ ! -f "$cfg" ]]; then
    /Applications/Ghostty.app/Contents/MacOS/ghostty +show-config >/dev/null 2>&1 || true
  fi
  if [[ ! -f "$cfg" ]]; then
    open -g -j -a Ghostty
    for _ in {1..15}; do
      [[ -f "$cfg" ]] && break
      sleep 1
    done
    osascript -e 'quit app "Ghostty"' || true
  fi
  [[ -f "$cfg" ]] || die "Ghostty did not create $cfg"

  set_line "$cfg" "" '# font-family = Iosevka' 'font-family = "LJ'\''s Iosevka Term"'
}

ssh_key_uploaded() {
  local endpoint="$1" pubkey_file="$2" key
  key="$(awk '{print $1 " " $2}' "$pubkey_file")"
  gh api "$endpoint" --paginate --jq '.[].key' 2>/dev/null | grep -Fxq "$key"
}

step_github() {
  local auth_key="$HOME/.ssh/id_ed25519_git_auth"
  local sign_key="$HOME/.ssh/id_ed25519_git_sign"

  mkdir -p "$HOME/.ssh"
  chmod 700 "$HOME/.ssh"
  [[ -f "$auth_key" ]] || ssh-keygen -t ed25519 -f "$auth_key" -C "$USER@$(hostname -s) git auth"
  [[ -f "$sign_key" ]] || ssh-keygen -t ed25519 -f "$sign_key" -C "$USER@$(hostname -s) git signing"
  generate_allowed_signers
  ssh-add --apple-use-keychain "$auth_key" 2>/dev/null || ssh-add "$auth_key"

  if gh auth status >/dev/null 2>&1; then
    gh auth status 2>&1 | grep -q admin:ssh_signing_key || gh auth refresh -h github.com -s admin:public_key,admin:ssh_signing_key
  else
    gh auth login -p ssh --skip-ssh-key -w -s admin:public_key,admin:ssh_signing_key
  fi

  if ! ssh_key_uploaded user/keys "$auth_key.pub"; then
    gh ssh-key add "$auth_key.pub" --type authentication --title "$(hostname -s) git auth"
  fi
  if ! ssh_key_uploaded user/ssh_signing_keys "$sign_key.pub"; then
    gh ssh-key add "$sign_key.pub" --type signing --title "$(hostname -s) git signing"
  fi

  touch "$HOME/.ssh/known_hosts"
  gh api meta --jq '.ssh_keys[]? | "github.com " + .' 2>/dev/null | while IFS= read -r host_key; do
    grep -Fxq "$host_key" "$HOME/.ssh/known_hosts" || printf '%s\n' "$host_key" >>"$HOME/.ssh/known_hosts"
  done

  gh config set git_protocol ssh
  if ! gh extension list 2>/dev/null | grep -q 'gh-actions-lock'; then
    gh extension install github/gh-actions-lock
  fi
}

step_fonts() {
  local font_dir="$HOME/Library/Fonts"
  [[ -f "$font_dir/lj-iosevka-term-normal.ttf" ]] && {
    printf 'already installed: lj-iosevka-term-normal.ttf\n'
    return 0
  }

  local run_id tmp archive font copied
  run_id="$(gh run list -R jaschiu/ljs-iosevka -w "build fonts" -b master -s success -L 1 --json databaseId --jq '.[0].databaseId')"
  [[ -n "$run_id" ]] || die 'no successful build fonts run found on jaschiu/ljs-iosevka master'

  tmp="$(mktemp -d "${TMPDIR:-/tmp}/lj-iosevka.XXXXXX")"
  if ! gh run download "$run_id" -R jaschiu/ljs-iosevka -D "$tmp"; then
    rm -rf "$tmp"
    die 'font artifacts have expired; run: gh workflow run -R jaschiu/ljs-iosevka "build fonts"'
  fi

  while IFS= read -r archive; do
    (cd "$tmp" && zstd -dc "$archive" | tar -x)
  done < <(find "$tmp" -type f -name '*.tar.zst' -print)

  mkdir -p "$font_dir"
  copied=0
  while IFS= read -r font; do
    cp "$font" "$font_dir/"
    copied=$((copied + 1))
  done < <(find "$tmp" -type f -path '*/lj-iosevka-*/TTF/*.ttf' -print)
  rm -rf "$tmp"
  ((copied > 0)) || die 'downloaded font artifacts contained no lj-iosevka TTFs'
  printf 'installed %s font files\n' "$copied"
}

apply_dnscrypt_edits() {
  local toml="$1"
  set_line "$toml" "" 'ipv6_servers = false' 'ipv6_servers = true'
  set_line "$toml" "" 'doh_servers = true' 'doh_servers = false'
  set_line "$toml" "" 'require_dnssec = false' 'require_dnssec = true'
  set_line "$toml" local_doh "# listen_addresses = ['127.0.0.1:3000']" "listen_addresses = ['127.0.0.1:3000']"
  set_line "$toml" local_doh "# path = '/dns-query'" "path = '/dns-query'"
  set_line "$toml" local_doh "# cert_file = 'localhost.pem'" "cert_file = '/opt/homebrew/etc/localhost+2.pem'"
  set_line "$toml" local_doh "# cert_key_file = 'localhost.pem'" "cert_key_file = '/opt/homebrew/etc/localhost+2-key.pem'"
  set_line "$toml" monitoring_ui 'enabled = false' 'enabled = true'
}

step_dnscrypt() {
  local etc=/opt/homebrew/etc
  local toml="$etc/dnscrypt-proxy.toml"

  if [[ ! -f "$etc/localhost+2.pem" || ! -f "$etc/localhost+2-key.pem" ]]; then
    mkcert -install
    (cd "$etc" && mkcert localhost 127.0.0.1 ::1)
  fi

  apply_dnscrypt_edits "$toml"

  sudo brew services restart dnscrypt-proxy
  for _ in {1..15}; do
    if dig +short +time=1 +tries=1 @127.0.0.1 example.com 2>/dev/null | grep -q .; then
      networksetup -setdnsservers Wi-Fi 127.0.0.1
      printf 'Wi-Fi DNS set to 127.0.0.1\n'
      return 0
    fi
    sleep 1
  done
  printf 'warning: dnscrypt-proxy did not answer on 127.0.0.1; leaving Wi-Fi DNS unchanged\n' >&2
}

step_daily() {
  local label="local.daily-update"
  local dest="$HOME/Library/LaunchAgents/$label.plist"
  local domain tmp
  domain="gui/$(id -u)"

  tmp="$(mktemp "${TMPDIR:-/tmp}/daily-update-plist.XXXXXX")"
  cat >"$tmp" <<EOF_PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$label</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DOTFILES/bin/daily-update</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>9</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
EOF_PLIST

  if [[ -f "$dest" ]] && cmp -s "$tmp" "$dest" && launchctl print "$domain/$label" &>/dev/null; then
    rm -f "$tmp"
    printf 'already loaded: %s\n' "$label"
    return 0
  fi
  mkdir -p "$(dirname "$dest")"
  cat "$tmp" >"$dest"
  rm -f "$tmp"
  launchctl bootout "$domain/$label" 2>/dev/null || true
  launchctl bootstrap "$domain" "$dest"
  printf 'loaded: %s\n' "$label"
}

step_summary() {
  cat <<'SUMMARY'
Manual follow-ups:
- Set your git identity with git config --global user.name and user.email.
- Grant Karabiner-Elements its input monitoring and driver permissions.
- Download Betterbird and Shuffle manually; neither has a Homebrew cask.
- Copy Passwords.kdbx over for KeePassXC.
- Log in to devin, claude, codex, aws and Devin Desktop.
- Quit Stretchly before running brew upgrade, then rerun:
  ~/dotfiles/bootstrap.sh packages
- When macOS asks, allow daily-update App Management (cask upgrades) and
  permission to control apps (quitting them before upgrade).
- Allow notifications for Script Editor; daily-update notifications appear
  under it.
- After editing agents/AGENTS.template.md or agents/tools.tsv, rerun
  ~/dotfiles/bootstrap.sh agents and follow its sync reminders.
SUMMARY
}

run_step() {
  case "$1" in
    preflight) step_preflight ;;
    homebrew) step_homebrew ;;
    repo) step_repo "${BOOTSTRAP_STEPS[@]:BOOTSTRAP_INDEX+1}" ;;
    packages) step_packages ;;
    shell) step_shell ;;
    link) step_link ;;
    agents) step_agents ;;
    ghostty) step_ghostty ;;
    github) step_github ;;
    fonts) step_fonts ;;
    dnscrypt) step_dnscrypt ;;
    daily) step_daily ;;
    summary) step_summary ;;
    *) usage >&2; die "unknown step: $1" ;;
  esac
}

main() {
  local steps step
  if (($# == 0)); then
    set -- preflight homebrew repo packages shell link agents ghostty github fonts dnscrypt daily summary
  fi
  steps=("$@")
  BOOTSTRAP_STEPS=("${steps[@]}")
  for BOOTSTRAP_INDEX in "${!steps[@]}"; do
    step="${steps[$BOOTSTRAP_INDEX]}"
    printf '\n==> %s\n' "$step"
    run_step "$step"
  done
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
