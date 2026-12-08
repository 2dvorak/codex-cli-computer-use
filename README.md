# codex-cli-computer-use

Chrome computer use for Codex CLI on macOS. The tool in this repository, Desktop Host, lets Codex CLI sessions use the official Chrome tool of ChatGPT Desktop, and lets Desktop and the CLI share sessions.

It is an unofficial experiment and is not affiliated with OpenAI. It depends on how one version of ChatGPT Desktop starts its Codex App Server, so an update to ChatGPT can break it. Read [Security](#security) before installing: it weakens a check that ChatGPT Desktop makes on purpose.

## What it does

ChatGPT Desktop's computer-use plugin controls Chrome through a helper process (`node_repl`, registered as the MCP server `cua_repl`). Desktop's browser host only answers a helper that runs under the Desktop app. A session started with plain `codex` in a terminal runs under the CLI's own daemon, so its browser calls fail with "The browser access host is unavailable".

With Desktop Host installed:

- A CLI session can open pages, read them and follow links in Chrome with the same official tool that Desktop chats use.
- Desktop and the CLI see the same sessions. A session started in the terminal appears in Desktop's sidebar.
- In persist mode, CLI sessions keep running when ChatGPT quits and get the browser back when it reopens.

## Requirements

- macOS with ChatGPT Desktop in `/Applications`. Tested with version 26.1201.41126.
- Chrome computer use already working in a Desktop chat. Desktop Host does not set up the browser side.
- Codex CLI. Tested with 0.174.0.
- `/usr/bin/python3`, which comes with Apple's Command Line Tools (`xcode-select --install`). No other packages are needed.

## Install

```sh
git clone https://github.com/2dvorak/codex-cli-computer-use
cd codex-cli-computer-use
./install
```

Then quit ChatGPT with **⌘Q** and reopen it. Check that Desktop loads your chats, and ask a Desktop chat to open a page in Chrome.

`./install` adds a login job named `local.codex-desktop-host.login`. At each login the job sets two launchd values that point ChatGPT Desktop at the stand-in CLI in this folder, and exits. Nothing keeps running. The folder must stay where it is. After moving it, run `./install` again.

If ChatGPT opens at login before the job has run, quit and reopen ChatGPT once.

## Choose a mode

### Basic mode: sessions on Desktop's server

This is the mode after `./install`. A CLI session joins the App Server that Desktop started:

```sh
codex --remote "unix://$HOME/.codex/app-server-control/desktop-host.sock"
```

To make plain `codex` do this, add the following line to `~/.zshrc`, after any other definition of `codex`:

```sh
source /path/to/codex-cli-computer-use/shell.zsh
```

While Desktop's server is up, `codex`, `codex resume` and `codex fork` then join it. Every other command, `codex --no-daemon` and `command codex` run as before.

Sessions in this mode end when ChatGPT quits or restarts its server. Their threads stay saved and can be resumed.

### Persist mode: sessions that outlive Desktop

Persist mode keeps sessions on the CLI's own daemon and runs only the browser helper under Desktop. Plain `codex` already uses that daemon, so the shell function is not needed.

```sh
./persist-on    # then quit and reopen ChatGPT
./persist-off   # back to basic mode, then quit and reopen ChatGPT
```

- **While ChatGPT is closed,** CLI sessions keep running. Browser calls fail with a message that Desktop is not running.
- **When ChatGPT is back,** the next browser call starts a new helper. JavaScript variables from before the restart are gone, and the first result tells the model so. Tabs stay open in the browser.
- **In the first seconds after ChatGPT starts,** a browser call from a session that was already open can be refused once with "Local browser access is unavailable for this chat". Retry it.

## Check and switch off

`./codex-desktop-host-status` prints the state of each part and changes nothing. It also says when the installed ChatGPT version differs from the tested one.

To switch Desktop Host off without uninstalling, create the file `~/.codex/app-server-control/desktop-host-off` and reopen ChatGPT. Desktop then gets its real CLI directly. The same happens by itself if `stdio_relay.py` cannot be parsed. Delete the file and reopen ChatGPT to switch it back on.

Logs are in `~/.codex/log/`: `desktop-host-launch.log` records each App Server start, and `desktop-host-relay.log` holds the relay's messages and errors.

## Uninstall

```sh
./uninstall
```

Then quit and reopen ChatGPT. If `~/.zshrc` sources `shell.zsh`, delete that line. ChatGPT Desktop removes the bridge entry from `~/.codex/config.toml` itself at its next start.

## How it works

Desktop reads the path of its Codex CLI from `CODEX_CLI_PATH`. The install points that at `codex-desktop-host`, a shell script that passes every invocation to the bundled CLI, except the one that starts an App Server. `CODEX_APP_SERVER_FORCE_CLI=1` makes Desktop start its own App Server through that path.

**Basic mode.** The stand-in starts the real App Server with an extra Unix socket (`dh-<pid>.sock`) and gives Desktop's stdio to `stdio_relay.py`, which relays it to that socket. The process chain stays Desktop → `codex` → `node_repl`, which is the chain the browser host accepts. Desktop starts two App Servers and restarts them on its own. The relay reads the `initialize` request to find the one Desktop uses as its main server and points `desktop-host.sock` at it.

**Persist mode.** The relay sends Desktop's main connection to the CLI daemon (`app-server-control.sock`) instead, and starts the daemon if needed. If the daemon cannot be reached, Desktop uses its own server as in basic mode. The server under Desktop stays up for one purpose: `browser_bridge.py`.

- **The bridge.** `config.toml` names `browser_bridge.py` as the `cua_repl` helper. Desktop clears that entry every time it starts, so the relay changes that request into one that writes the bridge entry. The bridge asks the server under Desktop (`desktop-spawner.sock`) to start the real helper with `command/exec`, and relays MCP messages between Codex and that helper.
- **After a restart.** Codex opens a lease on the helper and names it in every call. A new helper does not know earlier leases, so the bridge remembers them and opens them again.
- **Sessions that were open before Desktop started.** Desktop gives the browser only to sessions it has seen start or become idle on its main connection. Five seconds after Desktop connects, the relay asks the daemon for its loaded sessions and reports each one to Desktop as idle, followed by its real status if a turn is running. `CODEX_DESKTOP_HOST_ANNOUNCE_DELAY` changes the delay in seconds.

The daemon keeps a bridge process and reuses it for later sessions of the same kind. After changing `browser_bridge.py`, stop the running bridge processes so that the next session starts a new one. A change to `stdio_relay.py` takes effect when ChatGPT restarts.

To record the message flow of bridges started from then on, create the file `~/.codex/app-server-control/browser-bridge-trace`. The log is `browser-bridge-trace.log` in the same folder and includes the code of each browser call. Delete the file to stop.

## Limits

- **It is tied to one Desktop version.** Everything above was observed in ChatGPT Desktop 26.1201.41126. After an update, run the status check and the tests.
- **The helper's state does not outlive Desktop.** The helper must run under Desktop, so quitting ChatGPT ends it in both modes.
- **Persist mode uses the stock CLI daemon.** It runs without the launch options Desktop gives its own server, and only `cua_repl` is bridged. Other Desktop-only tools are not available in sessions on the daemon.
- **Desktop treats the CLI path as an override.** It then omits its Codex Sites git credential settings and its bundled git path. It also records the stand-in as `CODEX_CLI_PATH` for `node_repl` in `config.toml`, so moving this folder breaks `node_repl` until Desktop rewrites the value at its next start.
- **Cloud-backed threads are untested.** Whether `CODEX_APP_SERVER_FORCE_CLI=1` affects Desktop's cloud or long-lived threads has not been checked.

## Security

ChatGPT Desktop only gives browser control to processes that descend from the Desktop app. That check keeps other software on your account away from your browser sessions. Desktop Host opens two local entry points around it:

- **`desktop-host.sock`.** Any process running as you can connect and drive sessions, including the browser tool. The CLI daemon's own socket has always allowed this for its sessions. In persist mode those sessions now have the browser tool too.
- **`desktop-spawner.sock`.** Any process running as you can ask the App Server under Desktop to start a process, which then passes Desktop's check.

The sockets are in `~/.codex/app-server-control`, which only your account can read, so other users of the Mac are excluded. Software running as you is not. Install Desktop Host only on a Mac where you accept that.

Desktop Host does not modify ChatGPT Desktop or the Codex CLI, and the helper that talks to the browser is OpenAI's own, unchanged.

## Related project

[codex-multi-access](https://github.com/2dvorak/codex-multi-access) shares a live Codex session between the CLI, ChatGPT Desktop and ChatGPT Mobile Remote by connecting Desktop to the CLI daemon. With that route on, no session runs under the Desktop app, so the official Chrome tool stops working in Desktop as well as in the CLI. Desktop Host shares sessions the other way round, which keeps the Chrome tool.

Both can be installed at the same time. While Desktop Host is on, Desktop connects through Desktop Host and ignores the connection setting that multi-access made.

- **Persist mode.** Desktop and the CLI share the sessions on the CLI daemon, as they do under multi-access, and the Chrome tool works in both.
- **Basic mode.** Sessions live on Desktop's own server. Sessions on the CLI daemon are not shared with Desktop.
- **After `./uninstall`.** The multi-access connection takes over again.

Mobile Remote has not been tested with Desktop Host.

## Test

```sh
/usr/bin/python3 -B -m unittest -v test_host
```

Most tests need ChatGPT Desktop installed and are skipped without it. They use a temporary Codex home and do not touch your sessions. They start the stand-in with Desktop's arguments, connect a second client to the shared socket, send a 9 MiB request through the relay, and check that the shared socket follows Desktop's main server across a restart. They cover the off switch, the shell function, and persist mode with a second App Server as the long-lived server. The bridge is tested with `fake_helper.py` in place of the browser helper: a restart, a call in flight when Desktop quits, and a session started while Desktop is closed.

## License

[MIT](LICENSE)
