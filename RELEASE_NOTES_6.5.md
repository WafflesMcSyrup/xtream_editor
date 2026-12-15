## Xtream Editor 6.5

Project tabs, bulk imports for logos and EPG IDs, and a sturdier local guide.

**What's new**
- **Project tabs**: keep up to four projects open at once, each with its own search and filters. *File > At startup* chooses which ones reopen.
- **Import logos from a list** and **Import EPG IDs from a list** (Edit menu): fill in many channels at once from a CSV. Preview first, untick what you don't want, one undo step.
- **Logo preview on hover**: rest the mouse on a logo address to see the picture and its size.
- **Export just what's in view**: export only your favorites, one category or a search.
- **Third login**: save a third provider account and run a third server with `--account 3`.
- **Local server guide**: matches channels by name when IDs don't line up, retries failed downloads, and keeps the previous guide if a new one comes back far smaller. Logins are hidden in the log.
- Fixed: a saved second login couldn't be removed.

**Getting it**
- Any system: grab the source zip and run `python main.py` (needs Python 3.10+ and `pip install -r requirements.txt`).
- Windows programs (no Python needed), when attached, are in the assets below. Windows may show a SmartScreen warning because the apps aren't code-signed; choose *More info > Run anyway*.

Full list in [CHANGELOG.md](CHANGELOG.md).
