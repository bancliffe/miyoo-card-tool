# Miyoo Card Tool

Share your Miyoo Mini Plus SD card setup (OS, themes, emulator config, ROMs) with
friends, and install someone else's setup without losing your own saves.

## Download

| System  | File | How to run |
|---------|------|------------|
| Windows | `MiyooCardTool.exe` | Double-click. Nothing to install. |
| Linux   | `MiyooCardTool-linux-x86_64` | `chmod +x MiyooCardTool-linux-x86_64` then run it. Nothing to install. |
| Linux / macOS (any CPU) | `miyoo-card-tool-linux.tar.gz` | Extract, run `./miyoo-card-tool`. Needs `python3` (and `python3-tk` for the window). |
| Anything with Python 3.8+ | `miyoo_card_tool.py` | `python3 miyoo_card_tool.py` |

Windows may show a "Windows protected your PC" warning because the .exe isn't code-signed:
click *More info* → *Run anyway*.

## Use it

Open the tool, put the SD card in your computer and pick it from the list.

**Sharing your setup:** click *Create shareable image…*. The tool writes a `.zip` that
contains everything on the card **except**:

- saves, save states, game-switcher screenshots, play-time history, recently played
- the `Screenshots` folder
- RetroAchievements / ScreenScraper logins, netplay names and passwords (blanked)
- hotspot, FTP and SSH passwords
- filesystem junk (`FSCK*.REC`, `System Volume Information`, macOS `._*` files)

**Installing a shared setup:** click *Install image…*. By default the tool:

1. backs up your saves (and your logins) to a zip on your computer and verifies it
2. erases the card (an unticked *Erase* option overwrites files instead)
3. writes the shared setup
4. puts your saves and logins back

Keep the backup zip. If anything goes wrong you can use *Restore saves…* to put your
saves on any card.

If the creator left ROMs out of the image, your `Roms` folder is left alone.

## Command line

```
python miyoo_card_tool.py list
python miyoo_card_tool.py create E:\ my-setup.zip [--no-roms] [--no-compress] [--note "text"] [--dry-run]
python miyoo_card_tool.py install E:\ my-setup.zip --clean [--backup saves.zip]
python miyoo_card_tool.py backup E:\ [saves.zip]
python miyoo_card_tool.py restore E:\ saves.zip
```

The same commands work with `MiyooCardTool.exe` or the Linux binary in place of
`python miyoo_card_tool.py`.

## Building

```
python -m pip install pyinstaller
python build.py          # standalone binary for the OS you run it on -> dist/
python build.py --pyz    # also the Linux/macOS zipapp tarball (can be built on any OS)
```

PyInstaller can't cross-compile, so the standalone Linux binary must be built on Linux.
Without a Linux machine, push the repo to GitHub and run the **build** workflow
(Actions tab → build → Run workflow). It builds the Windows and Linux binaries and
attaches them to a release when you push a `v*` tag.

## Notes

- Built and tested against Onion OS 4.x. Stock firmware save locations are also covered.
  To change what counts as personal data, edit `PERSONAL_PATHS` and `SANITIZE_FILES`
  at the top of the script.
- Only share ROMs and BIOS files you have the right to share.
- Always eject the card safely before removing it.
