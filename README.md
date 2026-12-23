# Roblox Manager

A desktop app for running several of **your own** Roblox accounts at once, each in its own window, on **macOS** and **Windows**.

![icon](icon.png)

## Features

- **Accounts:** sign in once per account in a normal sign-in window. Your password is never seen or stored.
- **Launch** one account, a selection, everyone, or a saved **group**, into a game, a specific server (Job ID) or a private server link.
- **Saved games:** keep favorite games and private servers one click away.
- **Join a friend:** see which friends are in a game and send your accounts to their server.
- **Arrange windows** in a grid automatically.
- **Memory meter:** shows how much each window uses and warns before you launch more than your computer can handle.
- **Status:** a live Running / Idle / Signed out badge on each account, plus automatic retry if Roblox closes on launch.
- **Labels and colors, drag to reorder, search.**
- **Themes:** Modern, or a retro Pixel look.
- **Backup and restore** (names, labels, games and groups; never logins).
- **Mac only:** optional Touch ID lock.

## Install

### Windows 10/11
1. Download this repo (green **Code** button → **Download ZIP**) and extract it.
2. Double-click **`Install Roblox Manager.bat`**. If you see "Windows protected your PC", click **More info → Run anyway**.
3. Open **Roblox Manager** from the Desktop or Start Menu.

> Close all Roblox windows **before** opening Roblox Manager. That is what lets several run at once.

### macOS (Apple Silicon or Intel, macOS 12+)
1. Download and extract this repo.
2. In Terminal, from the extracted folder, run:
   ```
   bash setup_roblox_manager.sh
   ```
3. Open **Roblox Manager** from Applications, Launchpad or Spotlight.

Both installers set up a private copy of Python with [uv](https://github.com/astral-sh/uv) and don't touch any other Python on your computer. Run the installer again to update.

## How it works

| | macOS | Windows |
|---|---|---|
| Multiple windows | Each account runs its own untouched copy of Roblox.app with its own data folder and private keychain | Holds Roblox's single-instance lock so every client stays open |
| Saved logins | macOS Keychain | Encrypted with your Windows account (DPAPI) |
| Sign-in window | Safari engine (WebKit) | Edge engine (WebView2) |

Roblox itself is never modified.

## Privacy and safety

- Only the Roblox session for each account is stored, never your password, and only on your own computer.
- Backups never include logins.
- Never share the app's data folder (`~/Library/Application Support/RobloxManagerMac` on Mac, `%APPDATA%\RobloxManager` on Windows): anyone with it could use your accounts.

## Disclaimer

This is an independent project, not made or endorsed by Roblox Corporation. Running several Roblox clients at once is not an official Roblox feature and may stop working after a Roblox update. Use it only with accounts you own, and follow Roblox's Terms of Use.
