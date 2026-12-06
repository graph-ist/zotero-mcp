"""Tools that read the library snapshot and the full texts together: bibliographies saved for
the DOI MCP's literature maps (save_references) and the claim register for drafts (check_claims)."""
import asyncio
import json
import os
import time
from typing import Annotated, Any

from pydantic import Field

from . import bibliography
from . import claims as cl
from .core import ToolError, key_of, tool
from .pdf import annotations_of, pages_from_webdav, pdf_attachment, text_from_webdav


def snapshot_items() -> list[dict]:
    from . import snapshot
    try:
        return json.load(open(snapshot.out_path(), encoding="utf-8")).get("items", [])
    except (OSError, ValueError):
        return []


@tool
async def save_references(
    item_keys: Annotated[list[str] | None, Field(description="Item keys (max 40 per call)")] = None,
    collection: Annotated[str | None, Field(description="Collection name or path: every item in it with a PDF/EPUB")] = None,
    only_without_doi: Annotated[bool, Field(description="With collection: only items without a DOI (books, humanities)")] = True,
    force: Annotated[bool, Field(description="Extract again even if already done")] = False,
) -> dict:
    """Store the bibliography (reference list) of the PDF or EPUB of many items in
    KNOWLEDGE_DIR/references/KEY.json, for other services: to read one paper's references use
    extract_references. The DOI MCP's literature maps use it as the
    work's references when OpenAlex and Semantic Scholar have none: books and philosophy.
    Reads the whole file from WebDAV (Zotero's text index stops after ~200k characters, before
    most book bibliographies); scans use their OCR text. Max 40 items per call; items already
    done are skipped unless force. 'not_found' = no bibliography recognised in the text."""
    if collection:
        want = collection.strip().lower()
        items = [it for it in snapshot_items()
                 if any(p.lower() == want or p.lower().endswith(" › " + want) or p.lower().startswith(want + " › ")
                        for p in it.get("collections", []))
                 and it.get("attachments") and not (only_without_doi and it.get("doi"))]
        keys = [it["key"] for it in items]
        if not keys:
            raise ToolError("no item with a PDF/EPUB in that collection (or the library snapshot is missing: refresh_library_snapshot)")
    else:
        keys = [key_of(k) for k in item_keys or []]
    if not keys:
        raise ToolError("give item_keys or collection")
    todo = [k for k in dict.fromkeys(keys) if force or not bibliography.load(k)]
    done_before = len(set(keys)) - len(todo)
    results, remaining = {}, todo[40:]
    snap = {it["key"]: it for it in snapshot_items()}
    for key in todo[:40]:
        try:
            # attachment from the snapshot (PDF first, else EPUB); else ask the API for the PDF
            atts = sorted((snap.get(key) or {}).get("attachments") or [], key=lambda a: a["contentType"] != "application/pdf")
            if atts:
                att_key, ctype = atts[0]["key"], atts[0]["contentType"]
            else:
                att = await pdf_attachment(key)
                att_key, ctype = att["key"], "application/pdf"
            text, ocr = await asyncio.to_thread(text_from_webdav, att_key, ctype)
            if ocr:
                results[key] = f"scan waiting for OCR ({ocr}): try again later"
                continue
            if not text:
                results[key] = "no file on WebDAV"
                continue
            entries = await asyncio.to_thread(bibliography.extract, text)
            bibliography.save(key, att_key, entries, len(text))
            results[key] = "not_found" if entries is None else len(entries)
        except ToolError as e:
            results[key] = f"error: {e}"
    found = [v for v in results.values() if isinstance(v, int)]
    return {"status": "ok", "extracted": results, "items_with_bibliography": len(found),
            "references": sum(found), "already_done": done_before,
            "remaining": len(remaining), **({"next": "call again for the remaining items"} if remaining else {})}


@tool
async def check_claims(
    claims: Annotated[list[dict], Field(description="Max 30. Each: {'claim': the sentence as written in the draft, "
                                        "'source': Zotero key, DOI or 'Surname year' as cited, 'title': title of the cited work from the reference list (give it: "
                                        "same author and year is often another paper), optional 'page': cited page, "
                                        "optional 'keywords': words in the source's language when the draft is in another, "
                                        "optional 'quotes': phrases the draft attributes verbatim (text in quotation marks is taken automatically)}")],
) -> dict:
    """Claim register for a draft: for each claim, the cited source in the library and the
    passages of its full text (PDF/EPUB on WebDAV, OCR for scans) that best match it, with page
    and a zotero://open-pdf link. Use it to check a draft before it is final.

    Workflow: you extract the claims from the draft (each sentence that asserts something and
    cites, or should cite, a source) and classify them (empirical, conceptual, thesis); this tool
    finds the evidence; then you read the passages and give each claim a verdict: 'supported'
    (a passage says it), 'partly' (says less, or something nearby), 'not found' (passages
    unrelated: the source may not say it, or say it elsewhere), 'source missing' (not in the
    library), 'uncited' (needs a source). Never mark 'supported' without quoting the passage and
    its page; say the reading level: 'full text' or 'metadata only' (no file). Matching is by
    words, not meaning: a low terms_matched is a reason to look again, not proof of absence.
    Quoted phrases are searched verbatim in the whole text: 'found_on_pages': [] means the
    source does not contain them (check OCR quality before calling it a misquotation)."""
    if not claims or len(claims) > 30:
        raise ToolError("give 1-30 claims")
    items = snapshot_items()
    if not items:
        raise ToolError("library snapshot missing: refresh it first")
    cache: dict[str, Any] = {}
    out = []
    for c in claims:
        claim, source = (c.get("claim") or "").strip(), (c.get("source") or "").strip()
        row: dict[str, Any] = {"claim": claim, "source": source}
        out.append(row)
        if not claim:
            row["status"] = "empty claim"
            continue
        if not source:
            row["status"] = "uncited"
            continue
        found, how = cl.resolve_source(source, items, c.get("title"))
        row["matched_by"] = how
        if not found:
            row["status"] = "source not in library"
            continue
        if how in ("author-year", "author-title", "author (year differs: other edition?)") and not c.get("title"):
            row["check"] = "matched without the cited title: confirm item.title is the cited work"
        if len(found) > 1:
            row["status"] = "ambiguous source"
            row["candidates"] = [{"key": i["key"], "title": i["title"], "year": i.get("year"), "creators": i.get("creators")[:3]}
                                 for i in found[:8]]
            continue
        it = found[0]
        row["item"] = {"key": it["key"], "title": it["title"], "year": it.get("year"), "creators": (it.get("creators") or [])[:3]}
        atts = sorted(it.get("attachments") or [], key=lambda a: a["contentType"] != "application/pdf")
        atts = [a for a in atts if a["contentType"] in ("application/pdf", "application/epub+zip")]
        if not atts:
            row["status"], row["level"] = "no file", "metadata only"
            continue
        att = atts[0]
        if att["key"] not in cache:
            pages, ocr = await asyncio.to_thread(pages_from_webdav, att["key"], att["contentType"])
            cache[att["key"]] = (cl.windows(pages) if pages else None, ocr, pages)
        wins, ocr, pages = cache[att["key"]]
        if not wins:
            row["status"], row["level"] = ("scan waiting for OCR" if ocr else "no text"), "metadata only"
            continue
        query = claim + " " + " ".join(c.get("keywords") or [])
        passages = cl.best_passages(query, wins)
        cited = str(c.get("page") or "").strip()
        if cited and cited not in {p["page"] for p in passages}:
            on_page = cl.best_passages(query, [w for w in wins if w["page"] == cited], k=1)
            if on_page:
                passages.append({**on_page[0], "cited_page": True})
        pdf = att["contentType"] == "application/pdf"
        for p in passages:
            if pdf and p["page"] != "?":
                p["link"] = f"zotero://open-pdf/library/items/{att['key']}?page={p.pop('n')}"
            p.pop("n", None)
        row.update(status="passages" if passages else "no matching passage", level="full text", passages=passages)
        qs = cl.quotes(claim) + list(c.get("quotes") or [])
        if qs:
            # a quotation that is not in the source is the clearest sign of a wrong attribution
            row["quotes"] = [{"phrase": q, "found_on_pages": [h["page"] for h in cl.find_exact(pages, q)]} for q in qs]
        figs = cl.numbers(claim)
        if figs:
            # a figure the draft attributes to the source must appear in it, like a quotation
            row["numbers"] = [{"figure": f, "found_on_pages": [h["page"] for h in cl.find_number(pages, f)]} for f in figs]
    counts: dict[str, int] = {}
    for r in out:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"claims": out, "summary": counts}


def fulltext_dir() -> str:
    from . import config
    return os.path.join(config.KNOWLEDGE_DIR, "fulltext")


async def _index_one(key: str, it: dict) -> dict | str:
    """Write fulltext/KEY.json for one item; a dict on success, else the reason as a string."""
    try:
        atts = sorted(it.get("attachments") or [], key=lambda a: a["contentType"] != "application/pdf")
        if atts:
            att_key, ctype = atts[0]["key"], atts[0]["contentType"]
        else:
            att = await pdf_attachment(key)
            att_key, ctype = att["key"], "application/pdf"
        pages, ocr = await asyncio.to_thread(pages_from_webdav, att_key, ctype)
        if ocr:
            return f"scan waiting for OCR ({ocr}): try again later"
        if pages is None:
            return "no file on WebDAV"
        anns = await annotations_of(key)
        doc = {"item": key, "attachment": att_key, "title": it.get("title"), "creators": it.get("creators"),
               "year": it.get("year"), "indexed": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "pages": [{"page": label, "text": text} for label, text in pages if text.strip()],
               "annotations": [{k: a.get(k) for k in ("key", "type", "page", "text", "comment")} for a in anns
                               if a.get("text") or a.get("comment")]}
        os.makedirs(fulltext_dir(), exist_ok=True)
        tmp = os.path.join(fulltext_dir(), f"{key}.json.tmp")
        old_umask = os.umask(0o027)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False)
            os.replace(tmp, os.path.join(fulltext_dir(), f"{key}.json"))
        finally:
            os.umask(old_umask)
        return {"pages": len(doc["pages"]), "annotations": len(doc["annotations"])}
    except ToolError as e:
        return f"error: {e}"
    except Exception as e:  # one unreadable file must not abort the whole indexing run
        return f"error: {type(e).__name__}: {e}"


def _state_path() -> str:
    from . import config
    # next to fulltext/, not inside it: the DOI MCP reads every .json file there as an item
    return os.path.join(config.KNOWLEDGE_DIR, ".fulltext_state.json")


def _load_state() -> dict:
    try:
        return json.load(open(_state_path(), encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    tmp = _state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, _state_path())


async def index_changed(max_items: int | None = 25) -> dict:
    """Bring KNOWLEDGE_DIR/fulltext up to date with the library: index items with a PDF/EPUB
    that have no file yet, re-index items whose attachment or annotations changed since the last
    run, remove the files of items no longer in the library. At most max_items items per run
    (None: all); the rest stays in the state file for the next run. An item that failed (no file
    on WebDAV, unreadable PDF) is retried only after its attachment or annotations change."""
    from . import snapshot
    from .core import req
    await asyncio.to_thread(snapshot.refresh)
    snap = {it["key"]: it for it in snapshot_items()}
    if not snap:
        raise ToolError("the library snapshot is missing or empty: refresh_library_snapshot")
    st = _load_state()
    since = st.get("version")
    skip: dict[str, str] = dict(st.get("skip") or {})
    att_parent = {a["key"]: k for k, it in snap.items() for a in it.get("attachments") or []}
    r = await req("GET", "/items", params={"limit": 1, "format": "keys"})
    if r.status_code != 200:
        raise ToolError(f"library not readable (HTTP {r.status_code})")
    version = int(r.headers.get("Last-Modified-Version") or 0)
    changed: list[str] = []
    if since is not None and version > int(since):
        start = 0
        while True:
            r = await req("GET", "/items", params={"since": since, "limit": 100, "start": start})
            if r.status_code != 200:
                raise ToolError(f"changes not readable (HTTP {r.status_code})")
            page = r.json()
            for o in page:
                d = o["data"]
                if d["itemType"] == "annotation":
                    parent = att_parent.get(d.get("parentItem") or "")
                elif d["itemType"] == "attachment":
                    parent = d.get("parentItem") or None
                else:
                    parent = None  # a metadata change leaves the page texts as they are
                if parent in snap:
                    changed.append(parent)
                    skip.pop(parent, None)
            start += len(page)
            if not page or start >= int(r.headers.get("Total-Results", "0")):
                break
    folder = fulltext_dir()
    have = {f[:-5] for f in os.listdir(folder) if f.endswith(".json")} if os.path.isdir(folder) else set()
    removed = sorted(k for k in have if k not in snap)
    for k in removed:
        os.remove(os.path.join(folder, f"{k}.json"))
    missing = [k for k, it in snap.items() if it.get("attachments") and k not in have and k not in skip]
    pending = [k for k in dict.fromkeys(list(st.get("pending") or []) + changed + missing)
               if k in snap and snap[k].get("attachments")]
    batch = pending if max_items is None else pending[:max_items]
    results: dict[str, Any] = {}
    for k in batch:
        res = await _index_one(k, snap[k])
        results[k] = res
        if isinstance(res, str) and not res.startswith("scan waiting"):
            skip[k] = res
    retry = [k for k, v in results.items() if isinstance(v, str) and v.startswith("scan waiting")]
    rest = pending[len(batch):] + retry
    _save_state({"version": version, "pending": rest, "skip": skip,
                 "last_run": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    indexed = [v for v in results.values() if isinstance(v, dict)]
    return {"status": "ok", "mode": "changed", "indexed": results, "items_indexed": len(indexed),
            "pages": sum(v["pages"] for v in indexed), "removed": removed, "remaining": len(rest),
            "skipped_failures": len(skip), **({"next": "call again for the remaining items"} if rest else {})}


@tool
async def index_fulltext(
    item_keys: Annotated[list[str] | None, Field(description="Item keys (max 25 per call)")] = None,
    collection: Annotated[str | None, Field(description="Collection name or path: every item in it with a PDF/EPUB")] = None,
    force: Annotated[bool, Field(description="Write again even if already indexed")] = False,
    changed: Annotated[bool, Field(description="The whole library, incrementally: items not indexed yet, items whose "
                                   "PDF or annotations changed since the last run; files of deleted items are removed")] = False,
    max_items: Annotated[int, Field(ge=1, le=200, description="With changed: items to process in this call")] = 25,
) -> dict:
    """Write the text of each item's PDF or EPUB, page by page, and its highlights and comments to
    KNOWLEDGE_DIR/fulltext/KEY.json for the shared corpus that the DOI MCP's search_everything
    reads together with the Obsidian notes. Scans use their OCR text (a scan without OCR is
    queued and reported). Max 25 items per call; items already indexed are skipped unless
    force. With changed=true it keeps the whole library indexed instead (index_worker.py does
    the same daily): new items, changed PDFs and annotations, deleted items."""
    if changed:
        if item_keys or collection:
            raise ToolError("changed works on the whole library: leave out item_keys and collection")
        return await index_changed(max_items)
    snap = {it["key"]: it for it in snapshot_items()}
    if collection:
        want = collection.strip().lower()
        keys = [it["key"] for it in snap.values()
                if any(p.lower() == want or p.lower().endswith(" › " + want) or p.lower().startswith(want + " › ")
                       for p in it.get("collections", [])) and it.get("attachments")]
        if not keys:
            raise ToolError("no item with a PDF/EPUB in that collection (or the library snapshot is missing: refresh_library_snapshot)")
    else:
        keys = [key_of(k) for k in item_keys or []]
    if not keys:
        raise ToolError("give item_keys or collection")
    todo = [k for k in dict.fromkeys(keys) if force or not os.path.exists(os.path.join(fulltext_dir(), f"{k}.json"))]
    done_before = len(set(keys)) - len(todo)
    results, remaining = {}, todo[25:]
    for key in todo[:25]:
        results[key] = await _index_one(key, snap.get(key) or {})
    indexed = [v for v in results.values() if isinstance(v, dict)]
    return {"status": "ok", "indexed": results, "items_indexed": len(indexed), "pages": sum(v["pages"] for v in indexed),
            "annotations": sum(v["annotations"] for v in indexed), "already_done": done_before,
            "remaining": len(remaining), **({"next": "call again for the remaining items"} if remaining else {})}
