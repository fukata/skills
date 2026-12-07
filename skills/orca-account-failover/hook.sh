#!/usr/bin/env bash
# Claude Code の StopFailure hook（matcher: rate_limit）の入口。setup.sh が settings.json に登録する。
# 利用上限で止まったセッションを別の Claude アカウントで再開する worker.js を、切り離して起動する。
# worker.js は止まった claude 自身を終了させるので、その子として動かすと一緒に落ちる。
#
# 止めたいとき: 状態ディレクトリに disabled という名前のファイルを置く。
# 試すとき: ORCA_ACCOUNT_FAILOVER_DRY_RUN=1（判定を記録するだけ）
set -u

# Orca の端末で動いているセッションだけを対象にする。claude -p や他の端末のセッションでは、
# 再開コマンドを打ち込む先の端末が無い
[ -n "${ORCA_TERMINAL_HANDLE-}" ] || exit 0

dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export ORCA_ACCOUNT_FAILOVER_STATE_DIR="${ORCA_ACCOUNT_FAILOVER_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/orca-account-failover}"
# 止める目印はスクリプトの置き場所ではなく状態ディレクトリに置く。スキルの更新で消えないようにするため
[ -e "$ORCA_ACCOUNT_FAILOVER_STATE_DIR/disabled" ] && exit 0
mkdir -p "$ORCA_ACCOUNT_FAILOVER_STATE_DIR/events" || exit 0
payload="$(mktemp "$ORCA_ACCOUNT_FAILOVER_STATE_DIR/events/XXXXXXXX.json")" || exit 0
cat >"$payload"

# hook はシェルを挟んで起動されるので、親をたどって claude 本体を探す
claude_pid=""
pid=$PPID
for _ in 1 2 3 4 5; do
  [ -n "$pid" ] && [ "$pid" -gt 1 ] || break
  if [ "$(ps -o comm= -p "$pid" 2>/dev/null)" = "claude" ]; then
    claude_pid=$pid
    break
  fi
  pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')"
done

# worker は Node.js で動かし、Orca は ORCA_CLI_COMMAND などから公開 CLI を選ぶ。
# Electron の同梱モジュールやインストール先の構成は使わない。
log="$ORCA_ACCOUNT_FAILOVER_STATE_DIR/failover.log"
if ! node_bin="$(command -v node)"; then
  printf '{"ts":"%s","event":"error","message":"Node.js executable not found (install Node.js 18+)"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >>"$log"
  rm -f "$payload"
  exit 0
fi

# 親プロセスの Node/Electron 向け起動オプションを持ち込まない。
env -u NODE_OPTIONS -u NODE_REPL_EXTERNAL_MODULE -u ELECTRON_RUN_AS_NODE -u BUN_OPTIONS \
  setsid "$node_bin" "$dir/worker.js" --payload "$payload" --claude-pid "$claude_pid" \
  >>"$log" 2>&1 </dev/null &
exit 0
