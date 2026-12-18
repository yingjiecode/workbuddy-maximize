# Reasoning Effort & Context Window, Maxed Out (WorkBuddy + TRAE CN + 豆包工作/DoubaoWork)

> WorkBuddy keeps defaulting every new conversation to the lowest reasoning tier and a 300K context window. This tool makes **max the persistent default**: every model, conversation and scheduled task starts at the highest tier it supports.

WorkBuddy ships server-side defaults — reasoning effort at the lowest tier, context window at 300K.
Raising them by hand means opening the model picker once per model, then repeating it for every scheduled
task. And when the server pushes a fresh config, those manual choices are overwritten back to the lowest tier.

This tool writes "max" into your own local defaults across three layers: model defaults and per-model
preferences, conversations and automations in the database, and the "last selected tier" in local storage.
After one run, new conversations and new tasks start at maximum with no clicking. The settings live in local
files and survive restarts, shutdowns and offline use.

> The only thing that can reset them is a fresh server-side config push (major update, cache clear).
> One more click on **Maximize** restores everything. The GUI's "persistence" panel spells out both cases.

> **One app, three tabs**: switch between **WorkBuddy**, **TRAE CN** and **豆包工作** at the top.
> The TRAE tab reads `%APPDATA%\Trae CN\User\globalStorage\state.vscdb` and writes each
> built-in model's reasoning effort and Max (1M context) switch to its highest tier.
> Quit TRAE before applying; the app can force-quit it for you after confirmation.
>
> The 豆包工作 (DoubaoWork) tab reads
> `%LOCALAPPDATA%\DoubaoWork\User Data\Default\IndexedDB\chrome_doubaowork-chat_0.indexeddb.leveldb`,
> sets every model's default reasoning effort and context length (1M, adding a 1M option when the server only sends 256K/300K) to the
> highest tier, and turns on the deep-thinking switch. Quit DoubaoWork before applying;
> force-quitting closes its window and drops any in-progress chat.

**Tested on Windows** (5 accounts / 186 conversations verified). macOS and Linux are untested.

![GUI (light)](docs/screenshot.png)

Light theme is the default; the `☾ 夜间` button in the top-right switches to dark and the choice is remembered.

## Quick start

Grab the latest `maximize-v5.4.0-win64.zip` from [Releases](../../releases), unzip, and double-click
**`思考强度拉满-上下文拉满.exe`** — a native Qt window opens, no command line needed.
Quit WorkBuddy completely first, then hit the blue **Maximize** button.

> The exe is unsigned (PyInstaller), so SmartScreen may warn about an unknown publisher.
> Click *More info → Run anyway*. The tool makes no network requests and never patches the app; the source is here if you prefer to audit it.

From source:

```bash
pip install PySide6-Essentials
python launcher.py            # GUI
python launcher.py --cli       # terminal menu
```

## What it changes

| Target | Result |
|---|---|
| Context window | The maximum each model supports (1,000,000 for most; 960,000 for hy4 series) |
| Reasoning effort | The highest tier each model supports (`max` / `xhigh` / `high`) |
| Thinking switch | Turned on for models that default to off (DeepSeek-V4-Pro / V4-Flash / GLM-4.6) |
| Existing conversations | Corrected to each model's ceiling |
| Automations | Moved to the highest tier |
| Multiple accounts | Scans every account directory on the machine |

## What it does NOT do

- Does not modify the app itself (no `app.asar` patching, no exe patching, no injection, no hooks)
- Makes no network requests — everything is local
- Does not bypass authentication or billing. A larger context window costs **more** credits per turn, not less
- Only touches config files and the local SQLite database that WorkBuddy writes to your user directory

## How it works

Settings live in four places, read in this order of precedence:

1. Chromium localStorage `cb-effort:by-model` / `cb-newtask:model` — tiers you picked manually (highest precedence)
2. `storage/user-*/scoped/*/model-context-window.json` — per-model context preference, **used first for new chats**
3. `storage/user-*/scoped/*/wb-product-config.json` — model catalog defaults (a server-issued snapshot cache)
4. `workbuddy.db` — per-conversation and per-automation values

That explains two common symptoms:

- **"Some models work, some don't"** — if you ever manually picked a tier for a model, that record shadows the
  default. Use `深度修复.bat` (Deep Fix) for those: the storage is leveldb, and editing it directly corrupts it,
  so the tool launches the app with a debug port and lets the app write the value itself.
- **"It reverted to 300K after restart"** — `wb-product-config.json` is a server snapshot that may be re-fetched
  at startup. The durable one is `model-context-window.json`.

### Why DeepSeek-V4-Pro needs thinking switched on manually

Not a bug — a product quirk. Each model carries two flags:

| Flag | Meaning |
|---|---|
| `onlyReasoning` | `true` = reasoning is the only mode (V4.1-Flash, GLM-5.3, Kimi-K3.1-Pro…) |
| `reasoning.canDisableThinking` | `false` = reasoning cannot be switched off |

The frontend decides the default with:

```js
isThinking = onlyReasoning === true || canDisableThinking === false || storedPreference
```

`DeepSeek-V4-Pro` is `onlyReasoning: false` + `canDisableThinking: true`, so with no stored preference
its switch is **off**. `DeepSeek-V4-Flash` and `GLM-4.6` behave the same — three models in total.
For these, raising the effort to `max` does nothing until the switch is on. The preference lives in
localStorage `cb-thinking-pref:by-model` (e.g. `{"deepseek-v4-pro": true}`); since v4.4.0 the tool
writes it for you.

## Usage

WorkBuddy must have been logged in at least once on this machine.

**Downloaded the zip?** No Python needed:

1. Fully quit WorkBuddy (tray icon → Quit; confirm no process left in Task Manager)
2. Double-click `思考强度拉满-上下文拉满.exe`, then click **一键拉满** (Maximize)
3. Start WorkBuddy again

**Running from source?** Python 3.10+ (check "Add to PATH" during install), then double-click
`一键拉满.bat` instead — the three `.bat` files only exist in the source tree, not in the zip.

Every run backs up to `backup/<timestamp>/` first, preserving the original directory layout.

### Switching accounts

Settings are stored **per account**, in separate directories:

- Accounts previously signed in on this machine: handled in one run ✅
- Existing conversations: handled ✅ (the database is shared machine-wide)
- A brand-new account never signed in here: sign in once, quit, run the tool ❌ → ✅

Click **只检测** (Check) any time — or run `检测.bat` from source — to see, per account, what is still
below its ceiling. It is read-only and changes nothing.

### Still showing the old tier?

Click **深度修复** (Deep Fix) — or run `深度修复.bat` from source. It starts WorkBuddy with a debug port so the app rewrites its own tier records,
then refreshes the window. Afterwards, close that window and reopen normally so the debug port is closed.

## Known limits

- **Fast / Balanced / Deep** (快速 / 均衡 / 极致) are packaged tiers whose `maxInputTokens` and `maxAllowedSize`
  were hardcoded to 300000 with no tier field at all. The tool adds tiers and raises the cap, but these are
  product tiers routed server-side — if the server rejects the cap, requests still count as 300K.
  In that case pick a concrete model (glm-5.3, kimi-k3.1-pro, …) which is 1M natively.
- **Single-tier models** (hy3 192K, minimax 200K, deepseek-v3 96K): that is the model's real capability.
  Local config cannot exceed it.
- **Models added by the server later**: no local preference exists yet, so they start at 300K.
  Quit, run the tool once, done.

## DoubaoWork (豆包工作) tab

The **豆包工作** tab edits two IndexedDB (LevelDB) records after DoubaoWork is fully closed:

- `samantha-web-mode-model-menu-store`: every model's default reasoning effort (highest
  non-"自动" level) and default context length (always 1M; if the server only sends 256K/300K, a 1M option is added to `context_length_config.option_list`)
- `samantha-web-deep-thinking-store` plus `Preferences` (`saman.local_storage_for_web.home`):
  turns the deep-thinking switch on (not Auto)

DoubaoWork re-fetches its model menu from the server on every launch, so a cache-only edit is
overwritten on reopen. It also rewrites its own `doubaowork` Run entry back to
`DoubaoWork.exe --launch_from=auto_run`, which lets it bypass the launcher on the next login.
Maximize therefore installs a startup guard: it adds a separate Run entry
`MaximizeAutoStart` pointing to `"<tool exe>" --doubao-launch`, and marks `doubaowork` as
disabled under `HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run`,
so Windows skips the client-repaired entry even if DoubaoWork rewrites it. Desktop / Start Menu
shortcuts also point through `--doubao-launch`; originals are backed up to
`backup/shortcut-backup-<timestamp>/` and `backup/autostart-backup-<timestamp>/`. At launch the
tool injects a small script through the local DevTools port. The script caps every model menu
response to the highest defaults and fixes the deep-thinking default without touching
DoubaoWork's installed program files.

It backs up the whole LevelDB directory and `Preferences` to `backup/doubao-<timestamp>/` (last
20 kept), appends one LevelDB WAL WriteBatch, then re-reads and verifies the result; on any
failure the backup is restored automatically. New chats start at the maximum; old chats where
you manually picked a lower tier keep their own choice. Re-run Maximize if the shortcut is
recreated or after a reinstall.

## Restore

Backups live in `backup/<timestamp>/` (WorkBuddy/TRAE) and `backup/doubao-<timestamp>/` (DoubaoWork).
Copy the original files back over the same relative paths.
Deep Fix only rewrites tier records — re-selecting a tier in the UI overwrites them again.

## CLI

```bash
python workbuddy_maximize.py              # everything (recommended)
python workbuddy_maximize.py --check      # check only, no writes
python workbuddy_maximize.py --models     # model defaults only
python workbuddy_maximize.py --sessions   # existing conversations only
python fix_local_storage.py               # deep fix (WorkBuddy must be closed)
```

## Disclaimer

Not affiliated with Tencent or the WorkBuddy team. Everything happens on your own machine against your own
config; nothing is uploaded. Editing these files is unsupported behaviour — a WorkBuddy update may change the
schema and break the tool. Back up your data; use at your own risk. Larger context windows consume more
credits per turn.

## License

MIT
