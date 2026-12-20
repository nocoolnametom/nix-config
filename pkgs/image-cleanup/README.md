# image-cleanup

Image inventory and review viewer for a set of directories containing
`.png`/`.jpg`/`.jpeg` files, plus a manifest-driven deletion runner. No
third-party dependencies (standard library only, Python 3).

Three subcommands:

- `inventory` — scan directories, write a manifest CSV with one row per file.
- `review` — build a self-contained HTML review page from a manifest CSV and
  (optionally) serve it read-only over localhost for a headless host.
- `delete` — delete (default: dry run) entries from a review-exported JSONL
  list. Dry run is the default; nothing is deleted unless `--apply` is given.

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

## delete

```
image-cleanup delete --list LIST.jsonl --root DIR [--root DIR...] \
    [--apply] [--keep-prompts] [--log FILE]
```

Consumes the pinned JSONL delete list written by the review viewer's
"Export delete list" button (one object per line), and per entry either
deletes it or reports it would be deleted. **Dry run is the default**: it
prints planned actions, changes nothing, and calls no mutating API. With
`--apply` it performs deletions. Only the paths listed are touched — no
globs, no recursive expansion, no deletion not listed.

Each entry is:

```json
{"path": "<absolute path>", "sha256": "<hex>", "source": "<comfyui|invokeai|stash>", "id": <integer or string or null>, "action": "delete"}
```

**Whole-run refusal (exit 2, nothing is deleted) when** any path is not
absolute, any path does not resolve under at least one `--root` (realpath
compare), any entry is a directory or symlink, any root is missing or not a
directory, any line is malformed, or any `action` is not `delete`. Entries
are canonicalized with `os.path.realpath` before the containment check, so a
symlinked root and a sibling symlink escape both fail closed.

Safety notes: hashing and deletion are anchored to the validated path
through a no-follow directory descriptor, so a symlink swapped into the path
after preflight cannot redirect them outside every `--root` (the run fails
closed with `cannot anchor path`). The log file is refused if it is a hard
link to the list or to any listed file (`os.path.samefile`, not just
realpath compare), in dry run as well. The audit log is only opened once
this guard passes. InvokeAI delete success is decided from the HTTP response
alone (any 2xx, including an empty `204 No Content` body), never from JSON
parsing.

Per entry (in list order):

- Duplicate paths are logged as `skip` (`duplicate path`).
- If the file exists and its sha256 (when present) does not match, the entry
  is logged as `error` (`sha256 mismatch`) and skipped; the run exits 1.
- Otherwise:
  - **comfyui / local**: unlink the file; then, unless `--keep-prompts`,
    unlink the sibling `<stem>.json` (regular file only, never a symlink).
  - **stash**: call the Stash GraphQL `imageDestroy` mutation by id
    (`delete_file` and `delete_generated` both `true`). On success the API
    owns the file/thumbnails/generated — nothing is unlinked locally. On
    failure the local file is left untouched (logged and the run continues).
  - **invokeai**: call the InvokeAI delete endpoint by id
    (`DELETE /api/v1/images/i/{image_name}`). Same rule: on failure the local
    file is left untouched.
- If the file is missing but an `id` is present, the API delete is still
  attempted (a record may outlive the file). For local entries a missing file
  is a `skip`.

API access comes from the environment, never from arguments:

- Stash: `STASH_URL` (base URL) and `STASH_API_KEY` (the `ApiKey` header).
- InvokeAI: `INVOKEAI_URL` (base URL) and `INVOKEAI_TOKEN` (optional bearer
  token).

Missing env for a source actually listed fails that entry (`error`), leaves
the file, and exits 1.

One JSONL line per entry is appended to `--log` (or stdout), with
`ts_utc`, `action` (`delete|would-delete|skip|error`), `path`, `sha256`,
`source`, `id`, `result` and `error`. The file is opened append-only and is
never the `--list` file or a listed path. A summary (`deleted`/
`would-delete`/`skipped`/`failed` counts) goes to stderr.

Exit codes: 0 when nothing failed (dry run included); 1 when any entry
failed; 2 on refusal/usage. Sequential processing only.

## Test

Run the offline suite from this directory (no network, no services):

```
python3 -m unittest -v test_image_cleanup.py
```

The suite uses synthetic PNGs/JPEG (hand-built fixtures) and a localhost
`http.server` fake for the InvokeAI/Stash paths; fake-server-dependent tests
skip automatically when localhost connections are unavailable. No real images,
no network, no secrets. The `delete` subcommand is covered by offline tests:
dry run leaves everything and makes no API call, `--apply` deletes the file
(and sidecar for local entries), `--keep-prompts` keeps the sidecar,
outside-root and symlink-escape refusals delete nothing, sha mismatch skips,
API failure leaves the file and exits 1, duplicates skip, missing file with
an id still calls the API. Hard-linked logs (to the list or to a listed
image) are refused in dry run as well, a parent directory swapped to a
symlink after validation fails closed and touches neither the victim outside
the root nor the reviewed file, InvokeAI treats an empty `204 No Content`
response as a successful delete, and a regular sidecar next to the reviewed
file is deleted through the same anchored descriptor.

## Notes

No identifying values live in this package: no real image content, no terms
files, no secrets, no homelab paths. `inventory` and `review` are read-only;
`delete` changes nothing unless `--apply` is given, and only ever touches the
paths in its list.
