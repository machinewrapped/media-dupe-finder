# Media Dupe Finder

Find duplicate files and folders that have piled up over the years, then move, delete or consolidate the extra copies.

Point it at one or more folders and it finds duplicates within and across all of them. 

## Requirements

- Windows 10 or 11
- Python 3.12 or newer
- A web browser

## What it finds

| Tab | Meaning |
|---|---|
| Identical folders | Same name, same contents, different places |
| Same name, one a subset | Every file in one copy is also in the other |
| Same name, different contents | Same name, but the contents differ (e.g. different rips of a film) |
| Renamed folders, same contents | Different names, identical contents |
| Files: same name & size | Single files duplicated outside any of the folder groups above |
| Derivative files | Files whose names match once your rewrite rules are applied, e.g. `Film.x265.mkv` and `Film.mkv`, or `Song.mp3` and `Song.flac`. The copy the rules leave unchanged is marked Original |

- Files count as the same when their name, size and a hash of their first MB all match. When a whole subtree is identical, only its top folder is listed.
- Generic folder names (`Season 1`, `Extras`, `Subs`, … configurable) only match when their parent folders match too.
- Derivative rules are edited under **Derivative rules…**, one `pattern => replacement` regex per line (a line without `=>` deletes what it matches). The defaults drop `x264`/`x265`/`h.264`/`hevc` tags and pair `.mp3` with `.flac`.

## What you can do

For each file or folder found , you can:
- **Move** to a holding folder: either `\_Duplicates` on the item's own drive (keeping its full path), or a folder you choose, where items land flat by name. On a name clash the parent folder's name is added, e.g. `Season 1 (Buffy The Vampire Slayer)`
- **Delete** (optionally to the Recycle Bin).
- **Consolidate here**, for folders with the same name but different contents:
  - duplicates in the other copies are deleted
  - anything missing is moved into this copy
  - files with the same name but different size/contents are left alone

## Features

- Browser-based interface
- Warns if the last copy of something would be deleted.
- Nothing is moved or deleted until you confirm the preview.
- Handles [directory junctions](https://learn.microsoft.com/en-us/windows/win32/fileio/hard-links-and-junctions). A folder reachable through two paths is not reported as its own duplicate.
- A log of every committed operation in `logs/`.

## Install and run

There are no dependencies other than Python standard libraries.

```
git clone https://github.com/machinewrapped/media-dupe-finder.git
cd media-dupe-finder
python dupefinder.py
```

A window opens - add the folders to scan and press **Scan**. When the scan finishes, the selection page opens in your browser. Make your selections and press **Commit**.

You can also pass folders on the command line: `python dupefinder.py D:\Movies E:\Movies`.

## Notes

- Each operation is independent. If an operation on a folder/file fails it is reported and the rest carry on.
- Before deleting a duplicate during a consolidation, it checks that the retained copy still exists. If it isn't, the duplicate is kept.
- The selection page is served on `127.0.0.1`, on a random port, and every request needs a token generated for that run.
- Duplicates are matched on name, size and the first MB, not a full-file hash.

## Tests

```
python -m unittest
```

## Licence

MIT. See [LICENSE](LICENSE).
