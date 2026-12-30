# SeamlessMonitor

A Windows system tray app for a desk with two PCs. It switches the input of a Dell P2422H monitor, turns the extended display on and off, and lets one mouse and keyboard control both PCs.

It is a single Python file and needs no extra packages.

## Features

- **Monitor input:** switch a Dell P2422H between HDMI, DisplayPort and VGA without touching its buttons.
- **Extended display:** turn it on or off, and choose whether the second screen is on the left or right.
- **Mouse and keyboard sharing:** move the pointer past the edge of the screen to use the other PC.
- **Copy and paste between PCs:** text, pictures and files.
- **Start with Windows:** optional, from the tray menu.
- **Light and dark mode:** follows your Windows setting.

## Requirements

- Windows 10 or 11
- Python 3.8 or later, from [python.org](https://www.python.org/downloads/)
- A Dell P2422H with **DDC/CI** turned on in the monitor's **Others** menu (for input switching only)
- Both PCs on the same local network (for sharing only)

## Getting started

1. Download this repository, or clone it.
2. Double-click `SeamlessMonitor.pyw`, or run:

   ```
   python SeamlessMonitor.pyw
   ```

3. Left-click the tray icon to open the panel. Right-click it for the menu.

| Command | What it does |
|---|---|
| `python SeamlessMonitor.pyw` | Starts the app and opens the panel |
| `python SeamlessMonitor.pyw --tray` | Starts quietly in the tray |
| `python SeamlessMonitor.pyw --demo` | Lets you try the panel without changing anything |

## Connect two PCs

Use the same version of SeamlessMonitor on both PCs.

1. On the first PC, right-click the tray icon, choose **Connect two PCs...** and click **New code**.
2. On the second PC, open the same window, type the code and click **Connect**.
3. If Windows asks about the firewall, allow **private networks**.
4. In the panel, set **The other PC is on the** to **Left** or **Right**.

Move the pointer past that edge of the screen to use the other PC, or press **Ctrl + Alt + K**.

If you also use an extended display, put the second screen and the other PC on opposite sides. Otherwise the pointer has to cross the second screen first.

## Keyboard shortcuts

| Keys | Where | Action |
|---|---|---|
| Ctrl + Alt + K | Anywhere, while connected | Switch the mouse and keyboard to the other PC |
| Space | Panel | Turn the extended display on or off |
| 1 / 2 / 3 | Panel | HDMI / DisplayPort / VGA |
| Esc | Panel | Close the panel |

## Build an EXE

1. Keep `SeamlessMonitor.pyw`, `SeamlessMonitor.ico` and `build_exe.bat` in the same folder.
2. Exit SeamlessMonitor if it is running.
3. Double-click `build_exe.bat`. It installs PyInstaller, so it needs an internet connection.

The finished app is `dist\SeamlessMonitor.exe`.

## Privacy and security

- The two PCs connect directly over TCP port **24880**. The app accepts connections only from private network addresses.
- Traffic is encrypted and signed with keys made from the pairing code. The encryption was written for this app and has not been independently reviewed, so use it only on a network you trust.
- **Keep the pairing code private.** It lets a PC control yours. Clicking **New code** stops the old one from working.
- Settings are stored in `%APPDATA%\SeamlessMonitor.json`. The pairing secret in that file is encrypted for your Windows account.

## Limits

- Text and pictures: up to 50 MB per copy
- Files: up to 2 GB per copy
- Input switching supports the Dell P2422H only

## Troubleshooting

| Problem | What to try |
|---|---|
| No Dell P2422H found | Check its cable and power. |
| The monitor did not accept the command | Turn on **DDC/CI** in the monitor's **Others** menu. |
| The input buttons are not available | Turn on the extended display first. |
| The extended display does not turn on | Check that the second monitor is connected and on, and that **Win + P > Extend** works. |
| Looking for the other PC... | Check that the app is running on the first PC, both PCs are on the same network, and the firewall allows private networks. |
| The code does not match the other PC | Make a new code on the first PC and type it again on the second. |
| Port 24880 is used by another program | Close the other program, then turn sharing on again. |
| An earlier version is still running | Right-click its tray icon, choose **Exit** and start SeamlessMonitor again. |

## Known issues

- The pointer can freeze briefly if both mice move at once.
- A key held while crossing to the other PC can stay stuck there.
- Turning sharing off and on quickly can break the connection.
- Long messages can overlap in the panel.
