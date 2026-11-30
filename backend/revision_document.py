"""Restore an existing article and its owned pictures without rewriting its subject."""
import hashlib
import re

from .coordination_visual import inline_image_ids, replace_preserved_refs


def article_recovery_context(memory, jobs):
    """Recover richer formatting on resume only from the exact, already-frozen reviewer bytes."""
    old = memory.get("working_drafts") or []
    if not old or all(item.get("content_format") == "article_markdown" for item in old):
        return memory
    source = jobs.get(memory.get("revision_source_job_id")) or {}
    room_id = memory.get("room_id")
    if (not room_id or source.get("group_room_id") != room_id or source.get("conversation_id") != room_id
            or source.get("project_id") != memory.get("project_id")):
        return memory
    from .task_context import saved_drafts
    checked = {(item.get("step_id"), item.get("member_id"), item.get("source_sha256")): item
               for item in saved_drafts(source) if item.get("step_id") and item.get("content_format") == "article_markdown"}
    return {**memory, "working_drafts": [
        checked.get((item.get("step_id"), item.get("member_id"), item.get("source_sha256")), item)
        for item in old]}


def restored_article(memory, assets):
    """Return a real saved article with verified source pictures in their reading positions."""
    source_id = memory.get("revision_source_job_id")
    artifact = memory.get("artifact") or {}
    if not source_id or artifact.get("job_id") != source_id or not assets:
        return None
    candidates = [item for item in reversed(memory.get("working_drafts", []))
                  if item.get("content_format") == "article_markdown"]
    candidates.append(artifact)
    document = next((item for item in candidates if isinstance(item.get("content"), str)
                     and hashlib.sha256(item["content"].encode()).hexdigest() == item.get("content_sha256")
                     and re.search(r"^#\s+\S", item["content"], re.M)), None)
    if document is None:
        return None
    text = document["content"].strip()
    title = re.search(r"^#\s+(.+)", text, re.M)[1].strip()
    originals = [item for item in memory.get("reference_media", [])
                 if item.get("job_id") == source_id and item.get("kind") == "image"]
    copies = {item["sha256"]: item for item in assets if item.get("kind") == "image"}
    if (not originals or len(originals) != len(assets) or len(copies) != len(assets)
            or {item["sha256"] for item in originals} != copies.keys()):
        return None
    rewritten = replace_preserved_refs(text, originals, list(copies.values()))
    for source in originals:
        asset = copies[source["sha256"]]
        caption = re.sub(r"[\r\n\[\]<>]", " ", source.get("caption") or "配图").strip()
        picture = f"![{caption}]({asset['url']})"
        marker = "{{media:" + asset["slot_id"] + "}}"
        if marker in rewritten:
            rewritten = rewritten.replace(marker, picture)
        if asset["id"] in inline_image_ids(rewritten, [asset]):
            continue
        # Use only an explicit figure/section number from the source caption.
        # Unnumbered pictures stay together after the article with their actual captions.
        label = re.match(r"^(?:图|配图|Figure\s+|Fig\.\s*)([0-9]+)\b|^第\s*([0-9]+)\s*(?:核心)?章(?:节)?配图",
                         caption.replace("图 ", "图"), re.I)
        number = next((n for n in label.groups() if n), None) if label else None
        pattern = (rf"(?im)^(?:图\s*{number}|Figure\s+{number}|Fig\.\s*{number})(?:[ \t]*[｜|：:.、-]|[ \t]+)"
                   if number else None)
        positions = list(re.finditer(pattern, rewritten)) if pattern else []
        if len(positions) == 1:
            start = positions[0].start()
            rewritten = rewritten[:start] + picture + "\n\n" + rewritten[start:]
        else:
            rewritten += f"\n\n{picture}\n\n{caption}"
    if inline_image_ids(rewritten, assets) != {asset["id"] for asset in assets}:
        return None
    return title, rewritten
