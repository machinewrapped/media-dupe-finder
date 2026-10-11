# Media Dupe Finder

Find duplicate files and folders that have piled up across a media library over the years, then move, delete or consolidate the extra copies. Nothing changes on disk until you review the full list of operations and confirm it.

Point it at one or more folders, for example the media folders on each of your drives, and it finds duplicates within and across all of them. It handles [directory junctions](https://learn.microsoft.com/en-us/windows/win32/fileio/hard-links-and-junctions) carefully, so a library built from junctions pointing at several drives works too.

## What it finds

| Tab | Meaning |
|---|---|
| Identical folders | Same name, same contents, different places |
| Same name, one a subset | Every file in one copy is also in the other |
| Same name, different contents | Same name, but the contents differ (e.g. different rips of a film) |
| Renamed folders, same contents | Different names, identical contents |
| Files: same name & size | Single files duplicated outside any of the folder groups above |

Files count as the same when their name, size and a hash of their first MB all match. Only files whose name and size match another file are read for that hash, so the rest of the library stays untouched. When a whole subtree is identical, only its top folder is listed.

## Features

- Copies are shown side by side, aligned by relative path. Rows where the copies differ are highlighted.
- **Move** a copy to a holding folder, or **Delete** it (to the Recycle Bin by default). Selecting a folder covers everything in it. By default, moved items go to `_Duplicates` on their own drive, so a move is a quick rename. You can choose one folder instead, where they keep their full original path under the drive letter (`D:\Movies\X` becomes `<folder>\D\Movies\X`).
- **Consolidate here**, for folders with the same name but different contents: duplicates in the other copies are deleted, anything missing is moved into this copy, and files that differ are left alone for you to decide.
- A preview of every operation before anything happens, with a warning if every copy of something would be deleted.
- A log of every commit in `logs/`.
- Filters: a minimum file size, generic folder names (`Season 1`, `Extras`, `Subs`…) that only match when their parent folders match too, and search.

## Requirements

- Windows 10 or 11 (it uses the Recycle Bin, Explorer and NTFS junctions)
- Python 3.12 or newer. Nothing else: it uses only the standard library.

## Install and run

```
git clone https://github.com/machinewrapped/media-dupe-finder.git
cd media-dupe-finder
python dupefinder.py
```

A small window opens. Add the folders to scan and press **Scan**. When the scan finishes, the selection page opens in your browser. Make your selections there and press **Commit**; progress is shown in the window. You can also pass folders on the command line: `python dupefinder.py D:\Movies E:\Movies`. The folder list and your filter settings are remembered. A folder that's inside another folder on the list is skipped, since it's already covered.

## How it stays safe

- Nothing is moved or deleted until you confirm the preview.
- Each operation is independent. If something fails (a locked file, say), it's reported and the rest carry on. Anything that has disappeared since the scan is logged as a warning and skipped.
- Before deleting a duplicate during a consolidation, it checks that the copy being kept is still there and unchanged. If it isn't, the duplicate is kept.
- Moves between drives copy first and remove the original only once the copy is complete. A failed copy is cleaned up.
- Junctions are followed, but each physical folder is scanned once. A folder reachable through two paths is never reported as its own duplicate.
- Folders that are, or contain, a junction can't be moved or deleted as a whole (removing a junction removes only the link). Act on the folders inside instead.
- Hard links of one file aren't reported as copies.
- The selection page is served on `127.0.0.1` only, on a random port, and every request needs a token generated for that run. Closing the window stops the server.

## Limitations

- Duplicates are matched on name, size and the first MB, not a full-file hash. Formats that keep their tags at the end of the file (e.g. some MP4s) can differ only there.
- Files with different names are only matched as part of renamed folders, not on their own.
- After moving or deleting media, rescan your media server's library (e.g. Plex's "Scan Library Files" and "Empty Trash").

## Tests

```
python -m unittest
```

## Licence

MIT. See [LICENSE](LICENSE).
