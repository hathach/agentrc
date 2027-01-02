# Maintaining download-doc

The adapter-author and debugging side of the skill: why the conventions are what
they are, the failure modes each piece of the core guards against, and how to add a
vendor. `SKILL.md` is the run guide.

## The pipeline

```
vendor adapter          shared core
enumerate()  ──▶  diff vs Calibre identifiers  ──▶  download  ──▶  import / replace  ──▶  report
                  (st:DS12930, nxp:MCXA344...)
```

Everything vendor-specific lives in an adapter; everything else is shared. Adding a
vendor should mean writing one adapter, not another pipeline. `sync.py add` is the
same import path for one document named by hand: it builds the `Doc` an adapter would
and goes through the same `fetch` / `verified` / `Library.add` calls.

Books added by hand before this skill existed carry no identifier, so an
identifier-only diff would import a second copy of each. Adapters declare `aliases`
(the title shapes their vendor's files were historically filed under) and those land
in a **legacy** bucket: reported, never touched. They can't be revision-compared — the
old title records no revision — so the only automatic action would be replacing a
book the user filed themselves, on a guess. `add` refuses a document whose ID matches
such a title for the same reason.

The plan listing is how a wrong document ID gets caught: a regex bug that turned
`RM0433` into `RM433` once reported "6 outdated" when the truth was 31. And `--apply`
waits for a FreeFileSync `calibre-library.ffs_batch` mirror because importing mid-sync
races a 17 GB mirror to omv and produces spurious "another calibre program is running"
errors.

## USB scope per vendor

Each adapter declares its scope in `USB_SCOPE` and `USB_SCOPE_NOTE`: a set of parts,
`"all"`, or `None` for "resolve per family from the documents themselves", which
`sync.py` does through `doclib.UsbIndex` and reports on every run.

⚠️ Don't be tempted to mine ST's datasheet blurbs for "USB". It looks like it works —
it finds USB in 10 of 24 series — and it is wrong: STM32G4, L5, U5 and WB all have USB
and all score zero, because those descriptions are truncated marketing text. That
heuristic silently drops whole series. When capability can't be derived, the adapter
says so in the run output rather than applying a filter that quietly under-reports.

Derive USB-capable part lists from current datasheets (`pdftotext -f 1 -l 6 … | grep -i otg`)
rather than model recall, which can omit newer parts.

A family is recorded as USB-less only from a run over the default scope whose adapter
reported no partial enumeration (`doclib.partial_enumeration`, below); such a verdict carries
`"complete": true` in `usb-capability.json`. A negative without it predates that contract
and is treated as unresolved until a complete run reads the family again.

## Why the conventions

The convention list itself is in `SKILL.md`; dedup depends on matching it exactly.

Identifiers are the single source of truth for "do we already have this?". Don't add
an import log alongside them — two sources of truth drift, and one `calibredb list
--for-machine` at startup gives you the same answer in one query, survives log loss,
and sees books added by any other route. Cache it in memory for the run, not on disk.

The `Revision:` comments line is read back by `Library.entry()` when the title carries
no `Rev n` — titles only hold numeric revisions, so a letter or date revision lives
there and nowhere else.

`calibredb add` has no `--comments`, so import is add-then-`set_metadata`. If the
second call fails you get a book with the right identifier and no comments — which an
identifier-only check will call "done" forever. When auditing, treat *has identifier
but empty comments* as needing repair rather than as complete.

A vendor's identifier scheme and its author name go together: one vendor filed as
`nordic:` under one book and `nordicsemi:` or "Nordic Semiconductor ASA" under the
next splits its books in two, and the legacy match (by author) stops seeing half of
them. `add` refuses either second spelling against what the library already holds.

An ID that is not printed in the document (a filename stem, a `<part>-<kind>` name)
sets `Doc.verify_id = False`: there is nothing on page 1 to check it against, and
`calibre_title()` trails it in parentheses. Where the document has a number of its own, the
adapter gives it, and the title leads with it instead: `Doc.number` when the index names it
(Microchip, WCH), or a `printed_number(pdf)` function that reads it from the downloaded file
and returns None when the file does not settle it (Renesas, TI). An ID must never
carry the revision, or every new revision becomes a new book instead of a refresh.

## Things that will bite you

**Validate the payload; never trust the exit status.** Both vendors serve HTML error
and login pages with a 200, so success has to mean "the JSON parsed" or "the file
starts with `%PDF`". `doclib.http_get` takes a validator, tries wget then curl, and
raises only when no client returned something that passes. Keep it that way rather
than picking a favourite client — which one works has been observed to differ between
processes on the same host at the same minute.

Two artifacts masquerade as bot-blocking; both cost hours if you take them at face
value:

- **curl globs `{ }`.** NXP's API takes its query as a brace-wrapped path segment.
  Without `-g`, curl strips the braces and requests a malformed URL, which returns
  406 — or 404 with a 745-byte "Page not available" body that looks exactly like an
  Akamai block. It isn't. `curl -g` returns a clean 200.
- **`%{size_download}` counts wire bytes.** With `--compressed`, a 29,896-byte JSON
  body reports 3,878. That reads as truncation. Compare *file* sizes, not counters.

**Vendors throttle for real, though.** A burst of index fetches and st.com stops
answering — dropped connections, no error page, so it presents as a network fault, and
it can take out every client in the process at once. Indexes are cached under
`~/.cache/download-doc/` and paced apart for this reason. An empty result usually
means "backed off", not "wrong URL": wait and re-run, and cached progress is kept.
Some vendors block every scripted client outright (Nordic answers 403 to wget and
curl alike); that is a browser download and `sync.py add --pdf`, not a retry.

**Report revision-comparison outcomes explicitly.** `compare_rev()` returns
`newer | current | incomparable | unparseable` with a detail string. Use it for
reports so "up to date" remains distinguishable from "cannot be checked";
`rev_newer()` is the boolean wrapper for callers that do not need that distinction.

**So is a revision the vendor re-schemed.** If the local book records `1.1` and the
vendor now reports `30 January 2024` — or `2` becomes `B` after a rewrite — both parse
fine, but they cannot be ordered against each other, and `rev_newer` refuses forever.
That refusal is correct and invisible: it reads as "already current". Those pairs get
their own `UNCHECKABLE` line and an `incomparable` column in the coverage arithmetic,
so a convention change surfaces the first time it appears.

**An unparseable revision is a silent, permanent stall.** A document whose revision
can't be parsed enumerates, matches and imports perfectly — and can then never be
compared, so it reports "0 outdated" forever, which looks exactly like "everything is
current". Espressif's `v1.8` did this. The coverage block therefore names them:

```
  errata      catalogue    4 = 2 current + 2 legacy
              (2 revision(s) unparseable — cannot be checked for updates: AN123='DRAFT', ...)
```

so the next unhandled format announces itself the first time it appears rather than
after someone notices a vendor has never once published an update. `--strict` turns
that into a non-zero exit for automation.

**Revisions are not version numbers.** ST's are clean (`12.0`), but NXP's `RevisionNo`
is free text and roughly a third of errata put a date in it (`10DEC2013`,
`30 January 2024`, even `11 Sep 019`). `doclib.parse_rev` returns a *kind* —
`num` / `date` / `alpha` / `unknown` — and comparison refuses to order across kinds.
Separated dates are detected **before** the numeric branch, because `30.01.2024`
matches `\d+(\.\d+)*` and parses as version `(30, 1, 2024)` — which orders *older*
than `(1, 1, 2024)` and so silently refuses every real update across a month or year
boundary. DD/MM vs MM/DD is resolved only when a field exceeds 12 or both agree;
a genuinely ambiguous `01.02.2024` stays unknown rather than guessing. A date is
neither newer nor older than `2.0`; it's unknowable. Under-replacing shows up in the
report and is recoverable; over-replacing deletes a good local PDF on the strength of
a parse artifact. Keep that asymmetry.

**Check the file is the document you asked for.** Vendors do serve the wrong one —
NXP returned `SAC57D5x_1N87P` for a request for `SAC57D54H_1N87P`. A wrong PDF filed
under the right identifier is worse than a missing book, because it looks correct
forever. `verify_identity` reads page 1 and compares, and it **must** use the
Rev-adjacent pattern: on ST's ES0392 errata sheet the first ID-shaped token on page 1
is `RM0433`, the reference manual it cites, so a bare match would reject 124 valid
errata sheets. A mismatch blocks the import; an unfindable or unconfirmable code only
warns in a sync, and blocks `add`, which files a hand-typed ID only on `ok` (or on
`skipped` under `--id-not-printed`): a typo is the likelier cause there.

**Reconcile coverage per type, and print it.** `catalogue == new + current + legacy +
outdated + incomparable + gated`, per document type, every run. This is the one check that catches a
silent drop — and unlike an exception, a silent drop reports as a confident success.
It's also what lets you *prove* a fix cost nothing rather than argue about it:
`124 = 91 + 33 + 0`.

**A download isn't always a PDF.** `fetch_document` classifies before importing: NXP
`DRM*` bundles arrive as a zip holding `<CODE>.pdf` plus HW/SW packages (extract the
PDF, discard the rest); some codes resolve to an online HTML doc site with no file at
all; and a few open only through a session-signed `cache.nxp.com` URL that is
unobtainable headlessly. Each needs a different answer, and none of them is a retry.

**The GUI keeps a sqlite lock after content-server imports.** With the Calibre GUI
open, `sync.py --apply` writes through its content server fine — but afterwards the
idle GUI held `metadata.db` locked for well over five minutes (2026-09-01), so anything
that reads the database directly (`retitle.py`, `sqlite3`) fails with "database is
locked". `calibredb` through the server still works; route reads that way or wait.

**Microchip has no revision field; a file is pinned or rolling.** `…-DS00001692D.pdf`
pins Rev D and never changes; `…-DS00001692.pdf` is the rolling latest (it served Rev E
while the D file still existed, so when both are listed the pinned one is dropped). A
rolling file's version is the sitemap `<lastmod>` date, harvested into the cache as
`url<TAB>lastmod` — a date compares against a date, and it moves when the file does.
Consequence: books imported before lastmod was recorded carry `Revision: unknown`, and
the core's "local unreadable → refresh" rule marks every one of them OUTDATED on the
next run. That is one deliberate re-download (or a backfill of `Revision:` with the
date each book was added), not a bug — but it is ~100 documents, so read the plan first.

**Sweep the download directory case-insensitively and extension-agnostically.**
Browser-mediated downloads don't match the doc code: casing differs
(`MKMxxZxxACxx5RM.pdf` for code `MKMXXZXXACXX5RM`), Chrome appends ` (1)`, and some
docs arrive as a `.zip` with the PDF inside. A strict match "misses" files that
downloaded fine and re-fetches them every retry. `doclib.sweep_download_dir` handles
this and lives in the core because any browser-mediated vendor hits it.

**Never dedupe NXP mask-set errata on title or mask similarity.** `KINETIS_K_0N50M`
and `KINETIS_V_0N50M` look like revisions of each other and are different products
(MK22FN vs MKV31F). Dedupe on the document code only. If two really do look
redundant, confirm with `pdftotext` against the "applies to mask X for these
products" list inside the PDF before removing either.

## Documents that need a human

Roughly half of NXP's Arm-MCU catalogue — and nearly every reference manual — is
gated. Those are reported, not silently dropped:

- **Login-gated** (`webapp/Download?colCode=`) — needs a signed-in browser;
  `references/nxp.md` has the flow.
- **Per-document EULA** (`sps/download/license.jsp`) — a licence agreement.
  **Get the user's explicit say-so before accepting one on their behalf.** Accepting
  a licence is a legal act performed in their name; it is not yours to click.
- **Moderated request** (`mod_download.jsp?appType=moderated`) — not a EULA at all,
  but a form asking for the user's NXP salesperson and email, sent for approval.
  Never submit it automatically.
- **`*-NDA` codes** — unobtainable without an NDA. A few codes in NXP's own index
  are simply dead 404s.

Report what was skipped and *why*, per document. Across a 1,500-document import the
interesting output was not the successes — it was the ~70 that needed a person. A run
that says only "done" hides precisely the part the user has to act on.

## Adding a vendor

Write `scripts/vendor_<name>.py` exposing:

```python
AUTHOR = "<company name as Calibre files it>"
enumerate_docs(...) -> list[doclib.Doc]   # Doc(vendor, doc_id, doc_type, version,
                                          #     title, url, author, family, desc)
```

An adapter that fetches over the network starts `enumerate_docs()` with
`doclib.begin_enumeration()` and calls `doclib.partial_enumeration(why)` whenever a fetch
fails and it carries on without what that fetch would have listed; `sync.py` then
calls the list partial (an empty one "enumeration failed", not "no documents") and records
no family as USB-less from it. A probe that finds nothing is a failure too unless the
server said so: `doclib.http_get` raises `doclib.NotFound`, a `RuntimeError`, on a 404 or 410.

Normalize `doc_type` to the shared tag vocabulary (`sync.KINDS`) so the library stays
searchable across vendors, set `verify_id=False` where the ID is not printed in the
document, and put the vendor's quirks in `references/<name>.md` rather than in the
core. Then import it in `sync.py` and add it to `VENDORS` there. If the vendor already has books from
`sync.py add`, keep their identifier scheme and author so the adapter's diff sees them.
If you find yourself special-casing a vendor inside `doclib.py`, the abstraction is
leaking.

Run `python3 -X utf8 -m unittest tests.test_download_doc` from the agentrc checkout after
touching the core; it also runs the self-tests of `doclib.py` (revision parsing and doc-ID
regexes) and `titles.py`, whose real-world fixtures live beside the code.
