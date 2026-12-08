# Makes plain `codex` join ChatGPT Desktop's App Server while that server is up. Source this after
# any other definition of `codex`. `codex --no-daemon` and `command codex` skip it.
if [[ ${functions[codex]-} != *_codex_desktop_host_socket* ]]; then
  if (( ${+functions[codex]} )); then
    functions[_codex_before_desktop_host]=${functions[codex]}
  else
    function _codex_before_desktop_host() { command codex "$@" }
  fi
fi

# Prints the shared socket when Desktop's server is alive and the arguments start a TUI session.
function _codex_desktop_host_socket() {
  local sock=${CODEX_HOME:-$HOME/.codex}/app-server-control/desktop-host.sock link arg skip=0
  local -a value_flags=(-c --config --enable --disable --remote-auth-token-env --env -i --image -m --model
    --local-provider -p --profile -s --sandbox -C --cd --add-dir -a --ask-for-approval)
  local -a commands=(agents exec e review login logout mcp plugin app-server remote-control app completion
    update doctor sandbox debug apply a queue archive delete migrate-rollouts migrate-nfs-db unarchive
    cloud exec-server features help)
  for arg in "$@"; do
    case $arg in
      --remote|--remote=*|--no-daemon|--cloud|-h|--help|-V|--version) return 1 ;;
    esac
  done
  # Only the TUI, `resume` and `fork` take a session to another server. A first word that is not a
  # command is a prompt for the TUI.
  for arg in "$@"; do
    if (( skip )); then
      skip=0
    elif [[ $arg == -* ]]; then
      (( ${value_flags[(Ie)$arg]} )) && skip=1
    else
      (( ${commands[(Ie)$arg]} )) && return 1
      break
    fi
  done
  # The link is named after the server's process: dh-<pid>.sock.
  link=$(readlink "$sock" 2>/dev/null) || return 1
  kill -0 "${${link#dh-}%.sock}" 2>/dev/null || return 1
  print -r -- "$sock"
}

function codex() {
  local sock
  if sock=$(_codex_desktop_host_socket "$@"); then
    print -u2 "codex: joining ChatGPT Desktop's server. This session ends if Desktop quits."
    _codex_before_desktop_host --remote "unix://$sock" "$@"
  else
    _codex_before_desktop_host "$@"
  fi
}
