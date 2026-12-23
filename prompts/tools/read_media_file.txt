Read image and PDF files with structured metadata.

PURPOSE
- Extract structured information from images (format, dimensions, color mode) via Pillow.
- Extract text and page count from PDFs via pypdf / PyPDF2.
- Fall back to plain UTF-8 text for text files. Missing files, oversized files and missing
  optional dependencies return structured errors — never raise.

PARAMETERS
- path (string, required): Absolute path to the media file.
- max_bytes (integer, optional): Size cap in bytes (default 20 MiB). Oversized files return
  a structured error instead of being decoded.

WHEN TO USE
- You need image dimensions / format before deciding how to display, resize or embed it.
- You need the text content of a PDF (report, spec, paper).
- read_file rejects binary files — use this tool for images and PDFs instead.

WHEN NOT TO USE
- Plain UTF-8 text files: use read_file (cheaper, preserves line numbers).
- Searching across many files: use search_files (grep / glob mode).
- Raw byte inspection: use execute_shell (`file`, `xxd`).

GOOD EXAMPLE
```
read_media_file(path="/repo/docs/spec.pdf")
# → pages + extracted text; cite the text, don't re-read the PDF.
```

BAD EXAMPLE
```
read_media_file(path="/repo/src/auth.py")   # text file — use read_file
read_media_file(path="~/Desktop/pic.png")   # use the real absolute path
```
