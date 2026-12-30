"""The hover law: a hover card shows values, it never explains.

A card is a head and rows of `label · value · note`. What is typed in a template is the
frame; the figures come from the page's data. So the frame stays short:

    head       at most 5 words        the thing's name
    label      at most 3 words        what the figure is, never an instruction ("Click", "Type")
    value/note at most 4 typed words  (a figure printed from data is not counted)
    closing    at most 6 words
    data-tip   at most 6 words        a plain one-line hover

and no cell is a sentence. Every row prints something from the page's data: a figure, a name, a
state. A row that is only typed words ("This build · kept · on the bar") reads the same
whatever the build holds, so it is an explanation however short, and it is not allowed. (Only
a mark that is there to be asked, the small "i" or a pill ending in "?", may hold a short list.) A button's card lists what the click changes, one row for each
thing, as `before → after`. With nothing to add, there is no hover: it never restates the
label and never says what a thing is for. An explanation goes in a help drawer the reader
opens on purpose.

The scan reads the words typed in every `tc(...)` call, every card written out by hand
(`data-tip-head`, `data-tip-rows`) and every `data-tip`. Every page is held at zero, a new
one included. NOT_SWEPT is empty and stays empty: it is there only so a page taken over
from elsewhere can be listed with its count for the one batch it takes to clean it."""
import functools
import glob
import json
import os
import re

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "app", "web")
HEAD_MAX, LABEL_MAX, CELL_MAX, CLOSING_MAX, TIP_MAX = 5, 3, 4, 6, 6

# Pages not swept yet: file → hovers over the law today. Empty: every page obeys.
NOT_SWEPT: dict[str, int] = {}

_WORD = re.compile(r"[A-Za-z0-9%+\-/→×·'’]+")
_FORMAT = re.compile(r"\{[^{}]*\}|%[-+ 0-9.,]*[a-zA-Z]")          # '{:,}', '%.1f', '%g'
_CALL = re.compile(r"\b[A-Za-z_][\w.]*\([^()]*\)")                # filter and function arguments
_TOKEN = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|\bif\b|\belse\b|[()\[\]]""")


def words(text: str) -> int:
    """Words a reader reads: format codes and bare separators (·, →, +) are not words."""
    return sum(1 for w in _WORD.findall(_FORMAT.sub(" ", text)) if re.search(r"[A-Za-z0-9]", w))


def _typed(cell: str) -> list[str]:
    """The texts one cell can show, a list for each way its `if … else` can go: only what is
    typed in the template (a filter's arguments and a condition's words are never shown)."""
    prev = None
    while prev != cell:
        prev, cell = cell, _CALL.sub(" ", cell)
    tok = _TOKEN.findall(cell)

    def cond(i):
        shown, i = concat(i)
        if i < len(tok) and tok[i] == "if":
            depth, i = 0, i + 1
            while i < len(tok) and not (tok[i] == "else" and depth == 0):
                if tok[i] in "([":
                    depth += 1
                elif tok[i] in ")]":
                    if depth == 0:
                        return shown, i
                    depth -= 1
                i += 1
            if i < len(tok):
                other, i = cond(i + 1)
                return shown + other, i
        return shown, i

    def concat(i):
        ways = [""]
        while i < len(tok):
            t = tok[i]
            if t[0] in "'\"":
                ways, i = [w + " " + t[1:-1] for w in ways], i + 1
            elif t in "([":
                inner, i = cond(i + 1)
                i += i < len(tok) and tok[i] in ")]"
                ways = [w + " " + x for w in ways for x in inner][:64]
            else:
                break
        return ways, i

    return cond(0)[0]


def _args(expr: str) -> list[str]:
    """The top-level arguments of a call."""
    out, depth, quote, cur, skip = [], 0, None, "", False
    for c in expr:
        if skip:
            cur, skip = cur + c, False
        elif quote:
            cur += c
            skip, quote = c == "\\", None if c == quote else quote
        elif c in "'\"":
            quote, cur = c, cur + c
        elif c == "," and depth == 0:
            out, cur = out + [cur], ""
        else:
            depth += (c in "([{") - (c in ")]}")
            cur += c
    return [a.strip() for a in out + [cur]]


def _calls(text: str):
    """Every tc(...) call in a file: where it starts, and its argument text."""
    for m in re.finditer(r"\btc\(", text):
        i, depth, quote = m.end(), 1, None
        while i < len(text) and depth:
            c = text[i]
            if quote:
                i += c == "\\"
                quote = None if c == quote else quote
            elif c in "'\"":
                quote = c
            else:
                depth += (c in "([") - (c in ")]")
            i += 1
        yield m.start(), text[m.end():i - 1]


# A label names a figure. These open an instruction or an explanation instead.
_TELLS = re.compile(r"^(click|press|tap|type|hover|open it|change it|use it|then|such as|or type|so|because|note|tip)\b", re.I)


def _is_prose(text: str) -> bool:
    """A sentence: it stops and goes on, or it ends in a full stop."""
    return bool(re.search(r"[A-Za-z]{2}[.!?;:](\s+\S|$)", text.strip().rstrip("…")))


_STR = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*\"""")


def _says_nothing(cells: list[str]) -> bool:
    """A row with no data in it: every cell is typed text or a typed number, always the same.
    (A cell with a condition shows a state of the page, so it counts as data.)"""
    return not any(re.search(r"[A-Za-z_]", _STR.sub(" ", c)) for c in cells)


def over(path: str) -> list[tuple[int, str, str]]:
    """Every hover text in one file that breaks the law: (line, which part, the text)."""
    text = open(path, encoding="utf-8").read()
    bad = []

    def line(pos):
        return text.count("\n", 0, pos) + 1

    def check(pos, part, cell, most):
        for shown in _typed(cell):
            shown = " ".join(shown.split())
            if words(shown) > most or _is_prose(shown) or (part == "label" and _TELLS.match(shown)):
                bad.append((line(pos), part, shown))
                return

    def asked(m):
        """A mark that is only there to be asked: the small "i", or a pill that ends in "?"."""
        s, e = text.rfind("<", 0, m.start()), text.find(">", m.end())
        return 'class="ch-i"' in text[s:m.start()] or bool(re.match(r"[^<]*\?<", text[e + 1:e + 60]))

    def rows(pos, expr, reference=False):
        for m in re.finditer(r"\[([^\[\]]*)\]", expr):
            cells = _args(m.group(1))
            if 2 <= len(cells) <= 4:
                if not reference and _says_nothing(cells[:3]):
                    bad.append((line(pos), "no value", " · ".join(cells)))
                for k, cell in enumerate(cells[:3]):
                    check(pos, ("label", "value", "note")[k], cell, LABEL_MAX if k == 0 else CELL_MAX)

    for pos, expr in _calls(text):
        if "macro" in text[max(0, pos - 12):pos]:
            continue
        args = _args(expr)
        check(pos, "head", args[0], HEAD_MAX)
        rows(pos, args[1] if len(args) > 1 else "")
        if len(args) > 2:
            check(pos, "closing", args[2], CLOSING_MAX)
    # a card written out by hand: data-tip-head="…" data-tip-rows='{{ [[…]] | tojson }}'
    for m in re.finditer(r"data-tip-rows='\{\{(.*?)\}\}'", text, re.S):
        rows(m.start(), m.group(1), asked(m))
    for attr, most, part in (("data-tip-head", HEAD_MAX, "head"), ("data-tip", TIP_MAX, "tip")):
        for m in re.finditer(attr + r'="([^"]*)"', text):
            shown = " ".join(re.sub(r"\{\{.*?\}\}|\{%.*?%\}", " ", m.group(1)).split())
            if words(shown) > most or _is_prose(shown):
                bad.append((line(m.start()), part, shown))
    if path.endswith(".js"):
        notes = [(m.start(), m.group(2)) for m in re.finditer(
            r"""(?:dataset\.tip|\bnote|\btip)\s*[=:]\s*(['"`])((?:\\.|(?!\1).)*)\1""", text)]
        notes += [(m.start(), m.group(1)) for m in re.finditer(r'class="pn-menu-n"[^>]*>([^<]*)<', text)]   # a menu's note line
        for pos, typed in notes:
            shown = " ".join(re.sub(r"\$\{.*?\}", " ", typed).split())
            if words(shown) > TIP_MAX or _is_prose(shown):
                bad.append((line(pos), "tip", shown))
    return bad


def files() -> list[str]:
    return ([f for f in sorted(glob.glob(os.path.join(ROOT, "templates", "**", "*.html"), recursive=True))
             if not f.endswith("tipcard.html")]                  # (the macro itself: its rows are a usage note)
            + sorted(glob.glob(os.path.join(ROOT, "static", "*.js"))))


def name(path: str) -> str:
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


@functools.lru_cache(maxsize=1)
def counts() -> dict[str, list]:
    return {name(f): b for f in files() if (b := over(f))}


def test_the_scan_reads_only_what_a_reader_sees():
    assert words("{:,}") == 0 and words("%.1f%%") == 0 and words("3 of 5 · free") == 4 and words("2 → 5") == 2
    # one text for each way an `if … else` can go; a condition's words are never shown
    assert sorted(w.strip() for w in _typed("'as paid' if 'fees' in b.a.done else 'as planned'")) == ["as paid", "as planned"]
    # what a filter is given is not shown
    assert [w.strip() for w in _typed("(rows | selectattr('kind', 'equalto', 'copy') | list | length) ~ ' jobs'")] == ["jobs"]
    assert _is_prose("Fixed price is used. Change it under Prices") and _is_prose("Press to load it again.")
    assert not _is_prose("2 → 5") and not _is_prose("1.5 days") and not _is_prose("pricing…")
    assert _TELLS.match("Click to") and _TELLS.match("Type") and not _TELLS.match("Typed") and not _TELLS.match("Sold")


def test_a_row_of_typed_words_is_an_explanation():
    assert _says_nothing(["'This build'", "'kept'", "'on the bar'"]) and _says_nothing(["'T1'", "'time −20%'", "''"]) and _says_nothing(["'Extra'", "0", "''"])
    assert not _says_nothing(["'Builds'", "B.builds | length", "''"]) and not _says_nothing(["'Bot'", "'online' if cmd.online else 'offline'", "''"])


def test_a_hover_shows_values_and_never_explains():
    found = counts()
    lines = [f"{f}:{ln} {part}: {text}" for f, bad in sorted(found.items()) if f not in NOT_SWEPT for ln, part, text in bad]
    assert not lines, "Hovers that explain instead of showing values:\n  " + "\n  ".join(lines)


@pytest.mark.parametrize("page", sorted(NOT_SWEPT))
def test_a_page_not_swept_yet_never_gains_one(page):
    n = len(counts().get(page, []))
    assert n <= NOT_SWEPT[page], f"{page} has {n} hovers over the law, {NOT_SWEPT[page]} allowed"
    assert n == NOT_SWEPT[page], f"{page} is down to {n}: lower its number in NOT_SWEPT (delete the line at 0)"


if __name__ == "__main__":      # python tests/test_hover_law.py [--json] [part of a file name…]
    import sys
    found = counts()
    if "--json" in sys.argv:
        print(json.dumps({f: len(b) for f, b in found.items()}, indent=1, sort_keys=True))
    else:
        want = [a for a in sys.argv[1:] if not a.startswith("--")]
        for f, b in found.items():
            if want and not any(w in f for w in want):
                continue
            print(f"== {f} ({len(b)})")
            for ln, part, text in (b if want else []):
                print(f"   {ln:4} {part:7} {text[:150]}")
        print("TOTAL", sum(len(b) for b in found.values()), "in", len(found), "files")
