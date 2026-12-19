# Duplicate Finder

A small Python desktop application with a graphical interface (Tkinter) for finding and removing duplicate files by hash.

## Features

- Compares files by content using **SHA-256** (with a file-size pre-filter before hashing to speed up scanning).
- Two operating modes:
  - **Reference + scan**: select a reference directory and a directory to scan for copies of reference files.
  - **Single directory**: find duplicates inside one folder.
- Recursive directory traversal.
- Results displayed as groups: original/reference file and its duplicates.
- Visual comparison panel:
  - name, path, size, SHA-256;
  - thumbnail/preview for images (when the format is supported).
- Deletion **only after manual confirmation**:
  - delete selected duplicates;
  - delete all found duplicates.
- Quick button to open the selected file's folder.
- Application logging to `duplicate_finder.log` (next to the script).

## Requirements

- Python 3.10+ (recommended; Tkinter must be installed)
- Python standard library modules: `tkinter`, `hashlib`, `pathlib`, `threading`, `logging`, etc.

Optional (for better image previews):

```bash
pip install pillow
```

The app also works without Pillow: for some image formats, a text placeholder will be shown instead of a thumbnail.

## Run

1. Clone the repository or download the project files.
2. Go to the project folder.
3. Start the application:

```bash
python duplicate_finder.py
```

On Windows, this may also work:

```bash
py duplicate_finder.py
```

## How to use

1. Choose a mode:
   - **Compare with a reference directory** вЂ” select a reference folder and a folder to search for copies.
   - **Find duplicates inside one directory** вЂ” select a single folder.
2. Click **"Find duplicates"**.
3. Wait for the scan to complete.
4. Select a group/file in the list on the left:
   - the left side of the comparison panel shows the original/reference;
   - the right side shows the selected file (for example, a duplicate).
5. To delete files, select rows with type **"Duplicate"** and click:
   - **"Delete selected duplicates..."** вЂ” delete only selected files;
   - **"Delete all found duplicates..."** вЂ” delete all duplicates from the results.
6. Confirm deletion in the dialog window.

## Important notes

- The program deletes files only after user confirmation.
- In **Reference + scan** mode, files in the reference directory are not deleted.
- In **Single directory** mode, one file in each group is treated as the original (kept), and the rest are marked as duplicates.
- Comparison is based on content hash (SHA-256), not file name.
- Symbolic links are skipped during traversal.

## Logging

During operation, the app creates `duplicate_finder.log` in the same folder as `duplicate_finder.py`.

The log includes:
- application startup;
- scan parameters (mode and paths);
- scan progress/results;
- scan cancellation;
- errors;
- deletion actions (request, user confirmation/cancellation, result).

Log rotation is enabled:
- up to 2 MB per log file;
- up to 3 backup files (`duplicate_finder.log.1`, `.2`, `.3`).

## Project structure

```text
.
в”њв”Ђв”Ђ duplicate_finder.py   # Main application (GUI + duplicate-finding logic)
в”њв”Ђв”Ђ README.md             # Project documentation (Russian)
в”њв”Ђв”Ђ README.en.md          # Project documentation (English)
в””в”Ђв”Ђ duplicate_finder.log  # Log file (created at runtime)
```

## Limitations

- Image preview support depends on Tkinter/Pillow format support.
- Scanning large file sets may take noticeable time (content hashing).
- The app does not move files to the Recycle Bin/Trash вЂ” deletion is permanent after confirmation.

## License

This project is released into the public domain under [The Unlicense](LICENSE).
