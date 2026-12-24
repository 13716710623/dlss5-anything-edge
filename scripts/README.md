# Scripts

## `apply-bridge.ps1`

Copies the repository's modified `dlss5_bridge` Python package over an installed DLSS Anything
Companion bridge. It requires the Companion to be installed first, creates a timestamped backup
of the existing package unless `-NoBackup` is passed, and removes stale `__pycache__` files.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\apply-bridge.ps1
```

Optional parameters:

- `-BridgeRoot <path>`: target package directory; defaults to
  `%LOCALAPPDATA%\DLSS5Stream\bridge\dlss5_bridge`.
- `-NoBackup`: skip the timestamped backup.
- `-WhatIf`: preview the file operations.

## `optional/dlss-switch-topmost.ps1`

Optional Windows helper that keeps the extension's existing "DLSS 5 总开关" window topmost on the
primary display. It does not create the window and does not install itself as a startup entry.
Run it hidden manually or from a Task Scheduler/startup shortcut if you want that behavior.

