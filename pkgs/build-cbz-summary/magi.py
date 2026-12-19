"""Magiv3 detector for build-cbz-summary: panels, people, text regions and OCR per page.

screenplay.py draws Magiv3's person boxes (lettered) and text regions (numbered) on
each page it sends to the vision LLM, and lists the detector's OCR text beside it.

Magiv3 (ragavsachdeva/magiv3) is Florence-2 based remote code: it needs
transformers 4.x (it breaks on 5.x) and attn_implementation="eager". It is loaded
from a pinned revision in the local Hugging Face cache, offline: the caller sets
HF_HUB_CACHE and HF_HUB_OFFLINE=1 before importing this module.

Progress is kept in OUT.partial.jsonl, one page per line, so an interrupted volume
resumes where it stopped; OUT (a JSON list, one record per page) is written at the end.
"""
import io
import json
import os
import sys
import time
import zipfile

from screenplay import list_pages, page_label


def torch_device(device):
    """torch's name for a device: "gpu" is torch's "cuda", which is also what its ROCm (AMD)
    builds call the GPU; anything else ("cpu", "cuda:1") is passed as given."""
    return "cuda" if device == "gpu" else device


def _plain(o):
    return o.tolist() if hasattr(o, "tolist") else str(o)


def detect(cbz, out, repo, revision, threads=16, device="cpu", limit=None):
    """Run Magiv3 over the CBZ's pages and write OUT. Returns the list of page records.

    Pages already in OUT (from a --limit run) or in OUT.partial.jsonl are kept; the model is
    loaded only when some page is missing."""
    zf = zipfile.ZipFile(cbz)
    names = list_pages(zf)
    if limit:
        names = names[:limit]
    partial = out + ".partial.jsonl"
    done = {}
    if os.path.exists(out):
        with open(out) as f:
            done = {r["page"]: r for r in json.load(f)}
    if os.path.exists(partial):
        for line in open(partial):
            try:
                r = json.loads(line)
            except ValueError:
                continue  # a line cut short by an interruption
            done[r["page"]] = r
    todo = [n for n in names if page_label(n) not in done]
    if todo:
        import numpy as np
        import torch
        from PIL import Image
        from transformers import AutoModelForCausalLM, AutoProcessor

        torch.set_num_threads(threads)
        device = torch_device(device)
        if device.startswith("cuda") and not torch.cuda.is_available():
            raise SystemExit(f"Magiv3: no GPU for --device {device}: this torch build has no GPU support "
                             "(nixpkgs rocmSupport or cudaSupport) or sees no GPU")
        dtype = torch.float32 if device == "cpu" else torch.float16
        t0 = time.time()
        model = AutoModelForCausalLM.from_pretrained(
            repo, revision=revision, torch_dtype=dtype, trust_remote_code=True, attn_implementation="eager"
        ).to(device).eval()
        processor = AutoProcessor.from_pretrained(repo, revision=revision, trust_remote_code=True)
        print(f"magi: model loaded in {time.time() - t0:.0f}s; {len(todo)} of {len(names)} pages to read",
              file=sys.stderr)
        with open(partial, "a") as f:
            for k, n in enumerate(todo, 1):
                img = np.array(Image.open(io.BytesIO(zf.read(n))).convert("RGB"))
                t = time.time()
                with torch.no_grad():
                    det = model.predict_detections_and_associations([img], processor)[0]
                    ocr = model.predict_ocr([img], processor)[0]
                rec = json.loads(json.dumps({"page": page_label(n), "seconds": round(time.time() - t, 1),
                                             "detections": det, "ocr": ocr}, default=_plain))
                done[rec["page"]] = rec
                f.write(json.dumps(rec) + "\n")
                f.flush()
                print(f"magi: page {rec['page']} ({k}/{len(todo)}) {rec['seconds']}s", file=sys.stderr)
    # Write every page read so far, in reading order: a --limit run must not drop the rest.
    order = {page_label(n): k for k, n in enumerate(list_pages(zf))}
    with open(out + ".tmp", "w") as f:
        json.dump(sorted(done.values(), key=lambda r: order.get(r["page"], len(order))), f)
    os.replace(out + ".tmp", out)
    os.remove(partial) if os.path.exists(partial) else None
    return [done[page_label(n)] for n in names]
