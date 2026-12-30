#!/usr/bin/env python3
"""Watch SEC filings for tickers that carry tickers/<T>/filing-watch.json.

check   list unseen filings, cut them to the passages that bear on the fixed
        questions, and write the work files (no Claude)
render  turn Claude's JSON answers into Discord messages, keeping only quotes
        that appear word for word in the excerpts
send    post each message; record it only after Discord accepts it
mark    record a quiet run, or one message by hand

State lives in .filing-watch/state/ (the Actions cache), never in a commit.
It only reports: nothing here touches news.md, an Edge or a Tripwire.
Stdlib only. Not financial advice - informational research tooling only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import edgar  # noqa: E402
import notify_discord_ticker  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EXCERPT_LIMIT = 60_000
LOOKBACK_DAYS = 5
WINDOW = 600  # characters kept each side of a search hit
NOT_STATED = "not stated in the passages checked"


# ---------- files ----------

def _read_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _state_path(base: Path) -> Path:
    return base / "state" / "state.json"


def _output(**values):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            for key, value in values.items():
                fh.write(f"{key}={str(value).lower()}\n")


def configs(root: Path, only: str | None = None) -> dict:
    found = {p.parent.name: _read_json(p, None)
             for p in sorted(root.glob("tickers/*/filing-watch.json"))}
    if only:
        if only not in found:
            raise edgar.EdgarError(f"{only} has no tickers/{only}/filing-watch.json")
        return {only: found[only]}
    return found


# ---------- filing text ----------

def strip_html(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|ix:header)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?is)<!--.*?-->", " ", raw)
    raw = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table)>|<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</t[dh]>", " ", raw)
    text = html.unescape(re.sub(r"<[^>]*>", "", raw)).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def exhibit_names(row: dict) -> list[str]:
    """EX-99* documents listed in the filing's index.json."""
    folder = row["url"].rsplit("/", 1)[0]
    index = json.loads(edgar.get_text(f"{folder}/index.json"))
    names = [i["name"] for i in index["directory"]["item"]]
    types = {}
    headers = f"{row['accession']}-index-headers.html"
    if headers in names:
        # index.json carries no exhibit type; the headers file in it does.
        page = html.unescape(edgar.get_text(f"{folder}/{headers}"))
        for kind, name in re.findall(r"<TYPE>([^\s<]+).*?<FILENAME>([^\s<]+)", page, re.S):
            types[name] = kind.upper()
    primary = row["url"].rsplit("/", 1)[1]
    return [n for n in names
            if n != primary and n.lower().endswith((".htm", ".html", ".txt"))
            and (types[n].startswith("EX-99") if n in types
                 else re.search(r"ex(hibit)?[-_.]?99", n, re.I))]


def documents(row: dict) -> list[tuple[str, str]]:
    if not row.get("url"):
        raise edgar.EdgarError(f"{row['accession']}: no main document listed")
    folder = row["url"].rsplit("/", 1)[0]
    urls = [row["url"]] + [f"{folder}/{n}" for n in exhibit_names(row)]
    return [(u.rsplit("/", 1)[1], strip_html(edgar.get_text(u))) for u in urls]


# ---------- excerpting ----------

def _pattern(term: str):
    flags = 0 if term.isupper() else re.I  # "ATM" must not match "atm"
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, term.split())) + r"(?!\w)", flags)


def select(texts: list[str], terms: list[str], budget: int):
    """Best windows within budget. Returns ({doc: [(start, end)]}, was_cut)."""
    candidates = []
    for d, text in enumerate(texts):
        hits = [(m.start(), m.end(), rank) for rank, term in enumerate(terms)
                for m in _pattern(term).finditer(text)]
        for start, end, _ in hits:
            lo, hi = max(0, start - WINDOW), min(len(text), end + WINDOW)
            # Earlier-listed terms are more specific, so they weigh more.
            score = sum(len(terms) - r for r in {r for s, e, r in hits if lo <= s and e <= hi})
            candidates.append((-score, d, lo, hi))
    chosen: dict[int, list[tuple[int, int]]] = {}
    used, cut = 0, False
    for _, d, lo, hi in sorted(candidates):
        spans = chosen.get(d, [])
        merged = []
        for s, e in sorted(spans + [(lo, hi)]):
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        extra = sum(e - s for s, e in merged) - sum(e - s for s, e in spans)
        if used + extra > budget:
            cut = True
            continue
        chosen[d] = merged
        used += extra
    return chosen, cut


def _wrap(text: str) -> str:
    # The Read tool truncates very long lines.
    return "\n".join(textwrap.fill(line, 500, break_long_words=False, break_on_hyphens=False)
                     for line in text.split("\n"))


def build_excerpt(ticker: str, docs: list[tuple[str, str, str]], questions: list[dict],
                  limit: int) -> str:
    """docs: (accession, document name, text). Each question gets an equal share."""
    texts = [t for _, _, t in docs]
    note = "NOTE: passages were cut to fit the size limit for: {}."
    # Reserve room for headings, markers and the wrapping of long lines.
    share = max(0, int(limit * 0.85) - 1000) // len(questions)
    while True:
        parts, cut_ids = [f"=== {ticker} ==="], []
        for q in questions:
            chosen, cut = select(texts, q["terms"], share)
            if cut:
                cut_ids.append(q["id"])
            parts.append(f"=== passages for: {q['id']} ===")
            if not chosen:
                parts.append("=== no search term found ===")
            for d in sorted(chosen):
                for s, e in chosen[d]:
                    parts.append(f"--- {docs[d][0]} {docs[d][1]} ---")
                    parts.append(_wrap(texts[d][s:e]))
        if cut_ids:
            parts.insert(1, note.format(", ".join(cut_ids)))
        out = "\n".join(parts) + "\n"
        if len(out) <= limit or share == 0:
            return out[:limit]
        share = share * 9 // 10


# ---------- check ----------

def check(root: Path, base: Path, today: dt.date, ticker: str | None = None,
          accession: str | None = None) -> dict:
    state = _read_json(_state_path(base), {})
    pending = {"today": today.isoformat(), "tickers": {}}
    found = []  # (ticker, config, rows)
    for name, cfg in configs(root, ticker).items():
        saved = state.get(name, {})
        since = saved.get("since") or (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
        listed_from = min(since, cfg["milestones_list_since"])
        rows, _ = edgar.filings(name, since=None if accession else listed_from,
                                forms=None if accession else cfg["forms"], limit=1000)
        if accession:
            new = [r for r in rows if r["accession"] == accession]
            due = []
            if not new:
                continue
        else:
            seen = set(saved.get("seen", []))
            new = [r for r in rows if r["date"] >= since and r["accession"] not in seen]
            due = [m for m in cfg["milestones"]
                   if m["date"] <= today.isoformat() and m["date"] not in saved.get("milestones", [])]
        entry = {"since": since, "filings": new, "milestones": due}
        if due:
            entry["listed"] = [r for r in rows if r["date"] >= cfg["milestones_list_since"]]
        if new or due:
            pending["tickers"][name] = entry
        if new:
            found.append((name, cfg, new))
    if accession and not found:
        raise edgar.EdgarError(f"{accession}: not found among the watched tickers' filings")

    questions, excerpts = {}, []
    for name, cfg, new in found:
        docs = [(r["accession"], doc, text) for r in new for doc, text in documents(r)]
        excerpts.append(build_excerpt(name, docs, cfg["questions"], EXCERPT_LIMIT // len(found)))
        questions[name] = [{"id": q["id"], "question": q["question"]} for q in cfg["questions"]]

    work = base / "work"
    _write(work / "pending.json", json.dumps(pending, indent=2))
    if excerpts:
        _write(work / "excerpts.txt", "".join(excerpts))
        _write(work / "questions.json", json.dumps(questions, indent=2))
    return pending


# ---------- render ----------

_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def normalize(text: str) -> str:
    return " ".join(text.translate(_QUOTES).split())


def passages(excerpt: str) -> dict[str, str]:
    """Normalized filing text per ticker, without this script's marker lines."""
    out: dict[str, list[str]] = {}
    current = None
    for line in excerpt.split("\n"):
        head = re.fullmatch(r"=== ([A-Z.]+) ===", line)
        if head:
            current = head.group(1)
            out[current] = []
        elif current and not line.startswith(("=== ", "--- ", "NOTE: ")):
            out[current].append(line)
        elif current:
            out[current].append("\x00")  # a quote may not span a gap
    return {k: normalize("\n".join(v)) for k, v in out.items()}


def _safe(text: str) -> str:
    return " ".join(str(text).split()).replace("@", "@\u200b")


def check_answer(raw, text: str) -> dict:
    if not isinstance(raw, dict) or not str(raw.get("answer") or "").strip():
        return {"answer": NOT_STATED, "quote": None}
    answer = _safe(raw["answer"])
    quote = str(raw.get("quote") or "")
    if answer.lower().rstrip(".") == NOT_STATED:
        return {"answer": NOT_STATED, "quote": None}
    if len(normalize(quote)) >= 12 and normalize(quote) in text:
        return {"answer": answer, "quote": _safe(quote)}
    return {"answer": f"{answer} (unverified)", "quote": None}


def _link(row: dict) -> str:
    return f"{row['form']} filed {row['date']}: <{row['url']}>"


def render(root: Path, base: Path) -> list[Path]:
    work, out = base / "work", base / "work" / "out"
    pending = _read_json(work / "pending.json", None)
    state = _read_json(_state_path(base), {})
    answers, text = {}, {}
    if any(e["filings"] for e in pending["tickers"].values()):
        path = work / "answers.json"
        if not path.exists():
            raise ValueError("no answers.json - the Claude step did not write its answers")
        answers = json.loads(path.read_text(encoding="utf-8"))
        text = passages((work / "excerpts.txt").read_text(encoding="utf-8"))

    written = []

    def emit(stem: str, body: str, meta: dict):
        _write(out / f"{stem}.md", body + "\n")
        _write(out / f"{stem}.json", json.dumps(meta, indent=2))
        written.append(out / f"{stem}.md")

    for name, entry in pending["tickers"].items():
        cfg = configs(root, name)[name]
        rent = list(state.get(name, {}).get("rent", []))
        meta = {"ticker": name, "since": entry["since"]}
        if entry["filings"]:
            given = answers.get(name)
            if not isinstance(given, dict):
                raise ValueError(f"answers.json has no answers for {name}")
            lines = ["New SEC filing(s):"] + [f"- {_link(r)}" for r in entry["filings"]]
            for q in cfg["questions"]:
                a = check_answer(given.get(q["id"]), text[name])
                lines.append(f"\n**{q['label']}:** {a['answer']}")
                if a["quote"]:
                    lines.append(f"> {a['quote']}")
                if q["id"] == "rent":
                    newest = entry["filings"][0]
                    rent.append({"date": newest["date"], "url": newest["url"], **a})
                    meta["rent"] = rent[-1]
            emit(f"{name}.0-filings", "\n".join(lines),
                 {**meta, "accessions": [r["accession"] for r in entry["filings"]]})
            meta.pop("rent", None)
        for m in entry["milestones"]:
            lines = [f"**Milestone {m['date']}:** {m['text']}", "",
                     f"Filings since {cfg['milestones_list_since']}:"]
            lines += [f"- {_link(r)}" for r in entry["listed"]] or ["- none listed"]
            asks_rent = any(q["id"] == "rent" for q in cfg["questions"])
            if asks_rent and rent:
                lines.append("")
                lines.append("Saved rent answers (only filings this watch has checked):")
                lines += [f"- {r['date']}: {r['answer']}" for r in rent]
            elif asks_rent:
                lines.append("")
                lines.append("Rent answers are not on file. Check the filings above.")
            emit(f"{name}.1-milestone-{m['date']}", "\n".join(lines),
                 {**meta, "milestone": m["date"]})
    return written


# ---------- mark / send ----------

def mark(root: Path, base: Path, item: Path | None = None):
    """Record one posted message, or with no item the start date of a quiet run."""
    state = _read_json(_state_path(base), {})
    if item is None:
        pending = _read_json(base / "work" / "pending.json", None)
        if pending["tickers"]:
            raise ValueError("there are unposted messages; record them with send")
        today = dt.date.fromisoformat(pending["today"])
        for name in configs(root):
            state.setdefault(name, {}).setdefault(
                "since", (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat())
    else:
        meta = _read_json(item, None)
        saved = state.setdefault(meta["ticker"], {})
        saved.setdefault("since", meta["since"])
        for key, values in (("seen", meta.get("accessions", [])),
                            ("milestones", [meta["milestone"]] if "milestone" in meta else []),
                            ("rent", [meta["rent"]] if "rent" in meta else [])):
            have = saved.setdefault(key, [])
            have.extend(v for v in values if v not in have)
    _write(_state_path(base), json.dumps(state, indent=2))
    _output(marked=True)


def send(root: Path, base: Path):
    for body in sorted((base / "work" / "out").glob("*.md")):
        ticker = body.name.split(".")[0]
        rc = notify_discord_ticker.main([
            "--ticker", ticker, "--kind", "filing-watch", "--require-channel",
            "--date", dt.datetime.now(dt.timezone.utc).date().isoformat(),
            "--text-file", str(body)])
        if rc:
            raise ValueError(f"Discord did not accept {body.name}; nothing recorded for it")
        mark(root, base, body.with_suffix(".json"))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="SEC filing watch")
    ap.add_argument("command", choices=["check", "render", "send", "mark"])
    ap.add_argument("--ticker")
    ap.add_argument("--accession", help="replay one past filing, ignoring state")
    ap.add_argument("--item", help="mark: the message's .json file")
    ap.add_argument("--dir", default=str(ROOT / ".filing-watch"))
    args = ap.parse_args(argv)
    base = Path(args.dir)
    try:
        if args.command == "check":
            if not os.environ.get("EDGAR_IDENTITY"):
                raise edgar.EdgarError("EDGAR_IDENTITY is not set")
            today = dt.datetime.now(dt.timezone.utc).date()
            pending = check(ROOT, base, today, args.ticker or None, args.accession or None)
            tickers = pending["tickers"]
            claude = any(e["filings"] for e in tickers.values())
            _output(needs_claude=claude, has_messages=bool(tickers))
            for name, e in tickers.items():
                print(f"{name}: {len(e['filings'])} filing(s), {len(e['milestones'])} milestone(s)")
            if not tickers:
                print("Nothing new.")
        elif args.command == "render":
            for path in render(ROOT, base):
                print(f"### {path.stem}\n\n{path.read_text(encoding='utf-8')}")
        elif args.command == "send":
            send(ROOT, base)
        else:
            mark(ROOT, base, Path(args.item) if args.item else None)
    except (edgar.EdgarError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
