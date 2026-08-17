# maskgate

**Fail-closed identity redaction for document images, before they reach a cloud model.**

You have a photograph of a document that contains personal identifiers. You want a
language model to read the *contents* — but the identifiers must never leave the machine.

Blurring a box is the easy part. The hard part is the question nobody asks:

> **How do you know the redaction actually worked?**

`maskgate` answers it by reading its own output back and refusing to release the image
when it cannot prove the identifiers are gone.

---

## The design principle

Most redaction pipelines are *fail-open*: when detection fails, they emit the image
anyway, because emitting something feels more useful than emitting nothing.

`maskgate` is **fail-closed**. Every uncertainty resolves to *do not release*:

| situation | result |
|---|---|
| OCR could not run | blocked |
| fewer than 12 words readable | blocked |
| no identity trace **and** no name label **and** fewer than 2 identity labels found | blocked |
| barcode layer missing or disabled | blocked (a QR code can carry an ID number) |
| symbol payload could not be decoded | treated as *contains an ID* → masked |
| verification pass still sees an identity trace | blocked |
| corrupt input, size limit, decompression bomb | blocked before decode |

🔑 **On a block decision the raw image is not returned at all** — `masked_bytes` is
`None`. A bug in the calling code cannot leak the original, because the original is
never handed over.

The library's failure mode is *refusing to work*, never *silently leaking*.

## Two engines, on purpose

Detection and verification use **different OCR engines**.

- **Detection** — Windows OCR (fast, good on clean print)
- **Verification** — Tesseract (independent second reader)

The reason is a lesson learned the hard way: **an engine cannot audit itself.** A
detector that missed a small-print ID number will also miss it when asked to confirm
its own work. The verification pass exists to disagree.

## What it looks for

- **Digit chains** — 10–12 digits are treated as national ID candidates, *independent
  of checksum* (a misread ID is still an ID). Partial forms (`238******70`) have their
  own rule. Chains of 13+ are masked too, but never count as positive evidence.
- **Label-driven fields** — name, address, date of birth, and similar labels, with the
  value that follows them. Handles column layouts and label-less table rows.
- **Name extension** — when an ID number is followed by a name on the same line, the
  mask extends over the name.
- **Date network** — a `dd.mm.yyyy` date more than five years old is masked even when
  its label is unreadable, because a creased or damaged label used to be enough to leak
  a date of birth.
- **Barcodes, QR and Data Matrix** — decoded and inspected. A symbol whose payload
  contains an ID is masked. A symbol that *cannot* be decoded is masked, on the
  assumption that it might.

### Deliberate non-target

Product barcodes (EAN-13) are **preserved**, because they are business data rather than
identity — but only through a *positive evidence* gate: the symbol must be decoded, its
payload must be free of ID-like sequences, and its digits must match the text beneath it.
Loosening this to a simple "13 digits, leave it alone" rule caused real misreads.

## API

```python
import maskgate

result = maskgate.maskele(photo_bytes)          # photo_bytes: JPEG/PNG bytes

result["karar"]         # "GONDER" (release) | "GONDERME" (block)
result["maskeli_bytes"] # masked image bytes — None when blocked
result["sebepler"]      # human-readable reasons, especially on a block
result["maskeler"]      # the regions that were painted over
result["semboller"]     # barcode / QR / Data Matrix report
result["sinyaller"]     # detector signals behind the decision
result["sure_sn"]       # duration
```

Independent verification of an already-masked image:

```python
found, detail = maskgate.tc_izi_var_mi(masked_bytes)
# found == True  -> an identity trace survived (or the check could not run)
# found == False -> no trace detected
```

`tc_izi_var_mi` is fail-closed as well: if decoding fails, if no words are read, or if
the symbol scan errors, it reports *trace found*. **"I am not sure" never becomes
"clean."** It returns counts and types — never the values it found.

## Field record

This code ran in production, not only in tests.

| | |
|---|---|
| Deployment | 4 pharmacies, 8 workstations |
| Volume | 180 documents, 498 line items |
| Silent incorrect entries | **0** (upper bound 0.60% at 95% confidence) |
| Blocked by fail-closed | 10 of 180 (**5.6%**) — all 10 completed after a re-shoot; nothing was lost |

The 5.6% is the price of the design, and it is the honest number: the system stops rather
than guesses, and the operator takes another photo.

Three real leaks were found and closed in production that a synthetic corpus never
reproduced — a patient name, a date of birth, and an over-masked drug barcode. Regression
tests exist for all three.

## Limitations — read these before using it

- 🔴 **Windows only.** Detection uses the Windows OCR runtime. Porting means replacing
  the detection engine; the architecture allows it, the code does not yet.
- 🔴 **Tuned for Turkish documents.** ID-number rules, checksum logic, label vocabulary
  and date formats are Turkish-specific. The *structure* generalises; the rules do not.
- 🔴 **Mask extent is anchored to detected text.** The mask over a name field is sized
  from the words the OCR engine actually returned, plus padding. Text the engine drops
  entirely — a faint tail on a low-contrast scan, for example — was never measured, so
  padding is a heuristic and not a guarantee. The structurally correct fix is a geometric
  self-check ("is there readable text left outside the box I drew, on the identity
  line?"); it is **not implemented**. Note also that the verification pass looks for
  *recognisable* identity traces — digit sequences, labelled fields, decodable symbols —
  so a short orphaned fragment may match none of its patterns. Neither layer should be
  treated as complete on its own.
- **Comments are in Turkish.** They carry the reasoning behind non-obvious decisions,
  including measurements that overturned earlier assumptions, so they were kept rather
  than stripped.
- Quality depends on the photograph. Skewed or blurred input is more likely to be
  blocked than mis-redacted — which is the intended trade.

## Install

```bash
pip install -r requirements.txt
```

Also required, outside pip:

- **Tesseract OCR** with the Turkish language pack (`tur`). Without it the pipeline
  fails closed and nothing is released — by design, not by accident.

## Origin

Extracted from REOTA, a system that read paper prescriptions and entered them into
Turkey's national health reimbursement system. Identity data had to be removed on the
pharmacy's own machine before any image reached a cloud model. That constraint produced
this library. The wider project has been retired; this component is the part worth
keeping.

## License

MIT — see [LICENSE](LICENSE).
