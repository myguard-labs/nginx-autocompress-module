#!/usr/bin/env python3
"""The training and held-out documents of the adaptive selection.

    ci/tools/adaptive_corpus.py --check       the documents are the fixed ones and do not overlap
    ci/tools/adaptive_corpus.py --out DIR     write them to DIR/<split>/<class>/<name>
    ci/tools/adaptive_corpus.py --manifest    write the hashes, after a deliberate change

The documents are made up here, so they are this project's own. ci/fixtures/adaptive.json
fixes their bytes: a change of the generator or of Python that changes them is refused. The
two splits have words and templates of their own, and `overlap` finds any run of bytes that
both have. Curves and tables come from "train"; "holdout" only judges them.
"""

import argparse
import functools
import hashlib
import json
import random
import sys
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "fixtures" / "adaptive.json"
# The largest size class of src/choose.rs, and room to take a body from the middle.
LENGTH = 256 * 1024 + 8 * 1024
SPLITS = ("train", "holdout")
DOCUMENTS = {
    "json": ("list.json", "detail.json"),
    "html": ("article.html", "listing.html"),
    "jscss": ("app.js", "site.css"),
}
# No run of this many bytes is in a training and a held-out document.
WINDOW = 64
# Syllables that the other split does not use.
SYLLABLES = {
    "train": ([c + v for c in "bdfgklmnprstv" for v in "aei"], "train"),
    "holdout": ([v + c for v in "ou" for c in "bcdfhjlmnrstwz"], "holdout"),
}


def words(split, rng):
    syllables, _ = SYLLABLES[split]
    return ["".join(rng.choices(syllables, k=rng.randint(1, 4))) for _ in range(2000)]


def text(rng, vocabulary, weights, low, high):
    return " ".join(rng.choices(vocabulary, weights, k=rng.randint(low, high)))


def json_list(split, rng, say):
    number = rng.randrange
    if split == "train":
        return (
            f'{{"id":{number(10**7)},"sku":"{say(1, 1)}-{number(10**4)}","title":"{say(2, 7)}",'
            f'"price":{number(10**5) / 100},"stock":{number(500)},"tags":["{say(1, 1)}"]}},\n'
        )
    return (
        f'  {{\n    "userRef": "u{number(10**9)}",\n    "displayName": "{say(2, 3).title()}",\n'
        f'    "lastSeenAt": "20{number(20, 27)}-{number(1, 13):02}-{number(1, 29):02}",\n'
        f'    "score": {number(10**4)},\n    "verified": {rng.choice(["true", "false"])}\n  }},\n'
    )


def json_detail(split, rng, say):
    number = rng.randrange
    if split == "train":
        return (
            f'{{"order":{{"number":"A{number(10**8)}","lines":[{{"product":"{say(2, 4)}",'
            f'"quantity":{number(1, 9)},"total":{number(10**6) / 100}}}],'
            f'"note":"{say(5, 20)}"}}}}\n'
        )
    return (
        f'{{"ticket": {number(10**6)}, "history": [{{"author": "{say(1, 2)}", '
        f'"message": "{say(8, 30)}", "atEpoch": {number(10**9, 2 * 10**9)}}}], '
        f'"priority": {number(5)}}}\n'
    )


def article(split, rng, say):
    if split == "train":
        return f'<p class="lead-{rng.randrange(9)}">{say(30, 90).capitalize()}.</p>\n'
    return (
        f'<section data-part="{rng.randrange(10**4)}"><h3>{say(2, 6).title()}</h3>'
        f"<div>{say(40, 80)}</div></section>\r\n"
    )


def listing(split, rng, say):
    number = rng.randrange
    if split == "train":
        return (
            f'<div class="card" id="item-{number(10**6)}">\n  <h2><a href="/{say(1, 1)}/'
            f'{say(1, 1)}.html">{say(2, 4).title()}</a></h2>\n  <p>{say(10, 30)}</p>\n</div>\n'
        )
    return (
        f'<tr data-row="{number(10**6)}"><td><img src="/thumbs/{number(10**5)}.webp" '
        f'alt="{say(2, 5)}"></td><td>{say(3, 12)}</td><td>{number(10**4) / 100} EUR</td></tr>\n'
    )


def script(split, rng, say):
    number = rng.randrange
    a, b, c = say(1, 1), say(1, 1), say(1, 1)
    if split == "train":
        return (
            f"function {a}{b.title()}({c}) {{\n  const {a} = document.querySelector('.{b}-"
            f"{number(99)}');\n  if (!{a}) return {number(1000)};\n"
            f"  return {a}.{c}.map((x) => x * {number(100)});\n}}\n"
        )
    return (
        f"export const {a}{number(999)} = async ({b}) => {{\n"
        f'  for await (let {c} of {b}.stream("{say(1, 3)}")) {{\n'
        f"    yield {{ ...{c}, weight: {number(10**4)} }};\n  }}\n}};\n"
    )


def style(split, rng, say):
    number = rng.randrange
    if split == "train":
        return (
            f".{say(1, 1)}-{say(1, 1)} > .{say(1, 1)} {{\n  margin: {number(32)}px "
            f"{number(32)}px;\n  color: #{number(1 << 24):06x};\n}}\n"
        )
    return (
        f"@media (min-width:{number(20, 90)}em){{#{say(1, 1)}{number(99)}{{display:grid;"
        f"gap:.{number(10, 99)}rem;background:rgb({number(256)} {number(256)} {number(256)})}}}}\n"
    )


MAKERS = {
    "list.json": json_list,
    "detail.json": json_detail,
    "article.html": article,
    "listing.html": listing,
    "app.js": script,
    "site.css": style,
}


@functools.cache
def generate(split, name):
    """The bytes of a document, before they are held against the manifest."""
    _, seed = SYLLABLES[split]
    rng = random.Random(f"{seed} {name}")
    vocabulary = words(split, rng)
    weights = [1 / (rank + 5) for rank in range(len(vocabulary))]
    say = functools.partial(text, rng, vocabulary, weights)
    parts, length = [], 0
    while length < LENGTH:
        parts.append(MAKERS[name](split, rng, say))
        length += len(parts[-1])
    return "".join(parts)[:LENGTH].encode("ascii")


def documents():
    for split in SPLITS:
        for kind, names in DOCUMENTS.items():
            for name in names:
                yield split, kind, name


def hashes(made):
    return {
        f"{split}/{kind}/{name}": hashlib.sha256(made(split, name)).hexdigest()
        for split, kind, name in documents()
    }


def overlap(made):
    """What a held-out document shares with a training one, or None."""
    seen = {}
    for split, _, name in documents():
        if split == "train":
            data = made(split, name)
            for at in range(len(data) - WINDOW + 1):
                seen[data[at : at + WINDOW]] = name
    for split, _, name in documents():
        if split == "holdout":
            data = made(split, name)
            for at in range(len(data) - WINDOW + 1):
                if other := seen.get(data[at : at + WINDOW]):
                    return f"held-out {name} has {WINDOW} bytes of training {other} at {at}"
    return None


def check(made=generate, manifest=MANIFEST):
    """Raises ValueError unless the documents are the fixed ones and do not overlap."""
    fixed = json.loads(manifest.read_text(encoding="ascii"))
    found = hashes(made)
    if fixed != found:
        changed = sorted(k for k in fixed.keys() | found.keys() if fixed.get(k) != found.get(k))
        raise ValueError(f"not the documents of {manifest.name}: {', '.join(changed)}")
    if shared := overlap(made):
        raise ValueError(f"training and held-out overlap: {shared}")


def document(split, name):
    """A document, checked against the manifest."""
    data = generate(split, name)
    fixed = json.loads(MANIFEST.read_text(encoding="ascii"))
    kind = next(kind for kind, names in DOCUMENTS.items() if name in names)
    if hashlib.sha256(data).hexdigest() != fixed[f"{split}/{kind}/{name}"]:
        raise ValueError(f"{split}/{kind}/{name} is not the fixed document")
    return data


def write(out):
    check()
    for split, kind, name in documents():
        path = out / split / kind / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(document(split, name))


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--check", action="store_true")
    what.add_argument("--out", type=Path)
    what.add_argument("--manifest", action="store_true")
    options = parser.parse_args()
    if options.manifest:
        MANIFEST.write_text(json.dumps(hashes(generate), indent=2) + "\n", encoding="ascii")
    elif options.out:
        write(options.out)
    else:
        check()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(f"error: {error}")
