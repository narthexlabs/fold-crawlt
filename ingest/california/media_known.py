"""Refresh step of the California YouTube catalog: rebuild RAW/verified.json from the committed channels.json + audit.json, so
media_feed.py re-reads the tabs of the channels already catalogued without resolving a link or asking for an About page again.

    python3 -I ingest/california/media_known.py && python3 -I ingest/california/media_feed.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from media_common import OUT, RAW, now_iso  # noqa: E402

ch = json.loads((OUT / "channels.json").read_text())
au = json.loads((OUT / "audit.json").read_text())
dio = [dict(c, diocese=c["diocese"], diocese_match={"reasons": c.get("reasons")}) for c in ch["diocese_channels"]]
(RAW / "verified.json").write_text(json.dumps({
    "built_at": now_iso(), "counts": ch["counts"], "channels": ch["channels"], "diocese_channels": dio,
    "unverified": au.get("unverified") or [], "borrowed": au.get("borrowed") or [], "unresolved": au.get("unresolved") or []}, ensure_ascii=False))
print(f"known channels: {len(ch['channels'])} parish / school, {len(dio)} diocese")
