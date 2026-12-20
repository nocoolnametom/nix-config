# image-cleanup

Read-only image inventory and review viewer for a set of directories containing
`.png`/`.jpg`/`.jpeg` files. No deletion logic, no third-party dependencies
(standard library only, Python 3).

Two subcommands:

- `inventory` — scan directories, write a manifest CSV with one row per file.
- `review` — build a self-contained HTML review page from a manifest CSV and
  (optionally) serve it read-only over localhost for a headless host.

## inventory

```
image-cleanup inventory --root DIR [--root DIR...] --out MANIFEST.csv \
    [--invokeai-url URL] [--invokeai-token TOKEN] \
    [--stash-url URL] [--stash-api-key-env VAR]
```

Recursively scans each `--root` for `.png`/`.jpg`/`.jpeg` (case-insensitive).
Directory symlinks are not followed; each skipped symlink is recorded in the
`notes` column (`skipped-symlink: <path>`). Roots are never written; `--out`
is written via temp+rename in the destination directory and is refused under
any scan root (exit 3).

Per file the manifest records: absolute path, sha256 (streamed), size in bytes,
mtime (UTC, ISO8601), pixel width/height, and any known prompt metadata:

- **PNG IHDR** gives dimensions. Oversized or non-parseable data yields blank
  dimensions plus `notes=dims-unknown`.
- **PNG tEXt/iTXt chunks** carry ComfyUI workflows: the `prompt` chunk is a
  workflow JSON graph. The tool extracts the `CLIPTextEncode` node texts in
  node order, joined with newlines (`prompt_source=comfyui`). The `workflow`
  chunk is not parsed here. If the graph cannot be parsed or no
  `CLIPTextEncode` text is found, the raw `prompt` JSON is kept with
  `prompt_source=png-raw`. iTXt chunks are decompressed when the compression
  flag is set.
- **Sibling `<stem>.json`** (image-prompt-loop sidecar): when present and
  parseable, the tool picks the entry whose image filename matches this file.
  Otherwise it falls back to the last non-empty `prompt` / `revised_prompt` /
  `final_prompt` field. In both cases `prompt_source=sibling-json` and
  `sidecar_json` points at the sidecar. (Field names: `prompt`,
  `revised_prompt`, `final_prompt`; the tool does not invent fields — a
  sidecar that matches neither filename nor any of those fields yields an
  empty prompt row.)
- **image-prompt-loop `log.json`** (shared per output directory, written as
  `log.json` next to `round-NN.png`): when no sibling `<stem>.json` exists,
  the tool falls back to the parent directory's `log.json` and selects only
  the entry whose `image` filename matches this file (no last-non-empty
  fallback). `sidecar_json` points at the actual `log.json`.
- **InvokeAI** (`--invokeai-url`, `--invokeai-token`): paginates the image
  list at `/api/v1/images?offset=N&limit=50` (`OffsetPaginatedResults`, page
  key `items`) and annotates files whose unique basename matches an entry's
  `image_name`. Prompt and seed are fetched per match from
  `/api/v1/images/i/{image_name}/metadata` (`positive_prompt`, `seed`).
  `invokeai_id` records the `image_name` (string). An empty basename match is
  skipped. On query failure: warns on stderr, emits rows with blank invokeai
  fields, exits 0.
- **Stash** (`--stash-url` + the env var named by `--stash-api-key-env`,
  default `STASH_API_KEY`): paginates `findImages` via the `filter` argument
  (`page` 1-based, `per_page` 50) through `POST /graphql` with an `ApiKey`
  header, aliasing `count` as `total` to keep the existing response handling.
  Entries are matched by exact
  path (`files[].path`) from the manifest rows; the basename fallback is used
  only when a basename occurs exactly once in both the scanned paths and the
  API images. The row keeps `source=stash` and records the Stash image `id`
  in `stash_id`. GraphQL errors or query failure: warns on stderr, emits
  rows with blank stash fields, exits 0.

Manifest columns (exact order):
`path,sha256,size_bytes,mtime_utc,width,height,seed,source,prompt,prompt_source,sidecar_json,invokeai_id,stash_id,notes`

`source` is `invokeai` if `invokeai_id` is set, else `stash` if `stash_id` is
set, else `comfyui` if a PNG prompt was embedded, else `unknown`.

Rows are sorted by path. The CSV is UTF-8 with normal csv quoting, one row per
file. Exit codes: 0 success; 2 usage error (bad flags, missing root, missing
sidecar root); 3 when `--out` cannot be written or would land under a root.

## review

```
image-cleanup review --manifest MANIFEST.csv --out review.html \
    [--terms FILE] [--serve PORT]
```

`--terms FILE` is required and must contain at least one non-blank, non-comment
line (one term per line, case-insensitive substring matched against the
prompt, `#` comments ignored). A missing/unreadable/empty terms file exits 2
and writes no HTML (fail closed).

Images are grouped by normalized prompt family (lowercase, whitespace-collapsed,
stripped). Within a family, rows are sub-grouped by seed when a seed is known,
otherwise one sub-group. Families with at least one matched row sort first;
after that, families sort by image count descending, then by name.

The HTML is self-contained (inline CSS/JS, no CDN, no network). Each image is
rendered as a single `<img loading="lazy" src="file://<absolute path>">`; no
thumbnails are made and no files are copied or staged. Groups render lazily:
each group's images are added to the page only when its header is clicked,
and images load via `loading="lazy"` — this keeps the initial load and the
DOM small at 10k+ rows. Families show a matched badge when any of their
rows matched the terms; navigating stays instant. The page writes only the
`--out` HTML file.

The toolbar provides a running selection count, per-group select (with an
indeterminate state for partial selections), per-image checkboxes, and an
"Export delete list" button. Exporting downloads `delete-list.jsonl` in this
pinned format, one JSON object per line, with a trailing newline and UTF-8
(no BOM):

```
{"path": "<absolute path>", "sha256": "<hex>", "source": "<comfyui|invokeai|stash>", "id": <integer or string or null>, "action": "delete"}
```

Only rows with a known source (`comfyui` | `invokeai` | `stash`) are exportable.
Selection is written only when the user clicks export; an empty selection
alerts and downloads nothing.

`--serve PORT` (optional, 127.0.0.1 only) serves the generated HTML and the
exact files named in the manifest over HTTP, confined to those manifest files
(path-indexed `/file/N`; anything else 404s). Nothing is copied or staged;
the page is the only output. For headless hosts, forward it over an SSH
tunnel, e.g.:

```
ssh -L 8080:127.0.0.1:8080 <host>
```
then open `http://127.0.0.1:8080/` locally.

Exit codes: 0 success; 2 usage error (including missing manifest, bad terms
file, bad port); 3 when `--out` cannot be written.

## Test

Run the offline suite from this directory (no network, no services):

```
python3 -m unittest -v test_image_cleanup.py
```

The suite uses synthetic PNGs/JPEG (hand-built fixtures) and a localhost
`http.server` fake for the InvokeAI/Stash paths; fake-server-dependent tests
skip automatically when localhost connections are unavailable. No real images,
no network, no secrets.

## Notes

No identifying values live in this package: no real image content, no terms
files, no secrets, no homelab paths. The tool is read-only end to end.
