# Text pool: writing in the user's style

The prompt corpus shows what a user decides. The text pool shows how they write. `scripts/text_pool.py` stores the
user's own texts and their corrections of model drafts, finds examples for the text part an agent is about to write, and
exports the material for a tool that ranks drafts by style.

## What goes in

One JSON file per sample, described in `schemas/text-sample.schema.json`:

```json
{
  "unit": "headline",
  "genre": ["social-post"],
  "topics": ["economy"],
  "date": "2026-01-01",
  "authorship": "edited_llm",
  "consent": "private-ok",
  "third_parties": false,
  "draft": "A headline by a model",
  "text": "The headline the user made of it",
  "lesson": "Opens with a small scene instead of a slogan",
  "lesson_status": "hypothesis"
}
```

- **Cut a correction to the part that changed.** If only the headline was changed, store a `headline`, not the whole post.
  Link the parts of one text with `parent`.
- **Say honestly who wrote it.** `self` means without a language model. Corrected drafts keep traces of the model, so
  they count as `edited_llm`, and texts accepted unchanged as `llm_approved`.
- **A lesson from one correction is a `hypothesis`.** Set it to `confirmed` only when the user says so.
- Spelling mistakes are not style. Do not store them as a lesson.

## Privacy

- The pool and every export must be outside all git repositories. The script refuses anything else.
- Built-in redaction runs before anything is stored. It covers keys, e-mail addresses and the like, but **not names**.
  Samples with `third_parties: true` therefore need `--redaction-rules` with the names. The script cannot check whether
  the list is complete. Leave out texts about clients or
  health instead of redacting them.
- `pending` samples and their parts are stored but never returned or exported. Consent to a whole text includes its parts.
- `revoke` deletes a sample and everything cut out of it. Run `export` again afterwards to update an earlier export.

## Use

```bash
python scripts/text_pool.py --pool ~/private/textpool add sample.json
python scripts/text_pool.py --pool ~/private/textpool query --unit headline --genre social-post --topic economy --k 5
python scripts/text_pool.py --pool ~/private/textpool export ~/private/style
python scripts/text_pool.py --pool ~/private/textpool revoke T_0123456789abcdef0123
```

`query` prefers corrections, then own texts, then accepted model texts. If too few samples fit, it adds some with another
topic or genre and marks them. A correction comes with its rejected draft, as an example of what not to do.

`export` writes `samples/` (texts with authorship `self`) and `pairs.jsonl` (`{"draft": …, "final": …}` per line).
It only writes to a new or empty folder, or to one of its own earlier exports.

Agents should take over how an example is built, not its words. Project rules come before personal style.
