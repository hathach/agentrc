#!/usr/bin/env python3
"""Texas Instruments adapter (MSP430, MSP432E4, TM4C).

TI needs no document index at all, because its datasheet URLs are derived from the
part number: `ti.com/lit/ds/symlink/<part>.pdf`. Verified for msp430f5529,
msp432e401y, tm4c123gh6pm and tm4c1294ncpdt.

That leaves the opposite problem — where does the *part list* come from? By default it
comes from the TinyUSB BSP tree, which is the reason we want these documents in the
first place. A part TinyUSB doesn't support isn't in scope, so scanning `hw/bsp` both
supplies the list and bounds it. Every candidate is probed and only real PDFs are kept,
so a wrong guess yields nothing rather than a phantom entry. `parts` replaces the BSP
list with named parts (`ina3221`, `tca9548a`); a named part with no datasheet is an
error, since the caller asked for it by name.

⚠️ Datasheets only. Errata and technical reference manuals are published under TI
literature numbers (`/lit/er/slaz…`, `/lit/ug/spmu…`) that cannot be derived from a
part number — those need the browser route, and are reported as missing rather than
silently omitted.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from doclib import Doc, NotFound, begin_enumeration, http_get, last_modified, partial_enumeration, pdf_info   # noqa: E402

AUTHOR = "Texas Instruments"
BSP = Path.home() / "code" / "tinyusb" / "hw" / "bsp"
DS = "https://www.ti.com/lit/ds/symlink/{}.pdf"
# pdfinfo's Author: "Texas Instruments, Incorporated [SLAS590,P" — number, then revision.
_LITERATURE = re.compile(r"^Author:.*\[(S[A-Z]{3}[A-Z0-9]{3,4})\b", re.M)

USB_SCOPE = None
USB_SCOPE_NOTE = "USB capability is read from each part's datasheet"

# BSP directory -> family label, and the part-number shape to look for inside it.
FAMILIES = {
    "msp430":    ("MSP430",   re.compile(r"\bmsp430[a-z]\d{3,5}\b", re.I)),
    "msp432e4":  ("MSP432E4", re.compile(r"\bmsp432e\d{3}[a-z]?\b", re.I)),
    "tm4c":      ("TM4C",     re.compile(r"\btm4c\d{3,4}[a-z0-9]{3,7}\b", re.I)),
}


def _parts_from_bsp() -> dict:
    """{part: family} for every TI part named anywhere under its BSP directory."""
    out = {}
    for d, (fam, rx) in FAMILIES.items():
        root = BSP / d
        if not root.is_dir():
            continue
        for f in root.rglob("*"):
            out.update({m.lower(): fam for m in rx.findall(f.name)})
            if not f.is_file() or f.suffix.lower() not in (".c", ".h", ".mk", ".cmake", ".txt", ".ld", ""):
                continue
            try:
                for m in rx.findall(f.read_text(encoding="utf-8", errors="ignore")):
                    out[m.lower()] = fam
            except OSError:
                continue
    return out


def enumerate_docs(families=None, types=None, refresh=False, parts=None) -> list:
    begin_enumeration()
    if types and "datasheet" not in types:
        return []
    want = {f.upper() for f in families} if families else None
    catalogue = {p.lower(): p.upper() for p in parts} if parts else _parts_from_bsp()
    docs, missing = [], []
    for part, fam in sorted(catalogue.items()):
        if want and fam not in want:
            continue
        url = DS.format(part)
        try:                       # probe: only real PDFs become documents
            http_get(url, timeout=30, accept="application/pdf",
                     validate=lambda b: b.startswith(b"%PDF"))
        except RuntimeError as e:
            if isinstance(e, NotFound):
                print(f"  no datasheet at ti.com/lit/ds/symlink/{part}", file=sys.stderr)
            else:
                partial_enumeration(f"{url}: fetch failed")
            missing.append(part)
            continue
        docs.append(Doc(
            vendor="ti", doc_id=part.upper(), doc_type="datasheet",
            version=last_modified(url), title=f"{part.upper()} Datasheet",
            url=url, author=AUTHOR, family=[fam], desc="", verify_id=False,
            aliases=[f"{part.upper()} Datasheet", part.upper()]))
    if parts and missing:
        raise SystemExit(f"no TI datasheet for named part(s): {', '.join(missing)}")
    return docs


def printed_number(path: Path) -> str | None:
    """The literature number, from the PDF's own metadata."""
    m = _LITERATURE.search(pdf_info(path))
    return m.group(1) if m else None


if __name__ == "__main__":
    for d in enumerate_docs():
        print(f"  {d.doc_id:<18} {d.family[0]:<10} {d.version}")
