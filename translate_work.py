"""Translation sweep worker: translate + QC ONE non-English library work per run.

Replicates the Adamantius pattern for every foreign work in the library:
drive the app's OWN /translate endpoint (identical cache keys to the browser),
then quality-check — mechanical checks on every block (coverage, script,
length ratio) and an LLM faithfulness judge on a sample. Appends one JSON line
per work to ledger.jsonl (the resumable source of truth); works already in the
ledger are never redone. English-probing works are recorded as skipped and the
picker moves on (bounded) until one work is actually translated.

Local hardware only: the app's endpoint → vLLM :8000; the judge → vLLM :8000.
"""
import json
import random
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

APP = "http://localhost:8080"
QWEN = "http://localhost:8000/v1/chat/completions"
COOKIE = "session=eyJzdHVkZW50X2VtYWlsIjogInRkYXl0b24yNUBnbWUucG9wdWxpd2ViLmNvbSJ9.alFMMA.T0q7aNzfQAuakHDu0Qu5EMNuyVg"
LEDGER = Path("/mnt/projects/dev/apostles-translation-sweep/ledger.jsonl")
MAX_SKIPS = 8          # english-probing works burned through per run, max
JUDGE_SAMPLE = 6

# scripts whose survival in "English" output means the block wasn't translated
_FOREIGN_CHARS = re.compile(r"[Ͱ-Ͽἀ-῿Ѐ-ӿ֐-׿؀-ۿ܀-ݏ]")


def call(path, body=None, timeout=900):
    req = urllib.request.Request(APP + path, headers={"Cookie": COOKIE})
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(body).encode()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def qwen(system, user, max_tokens=220):
    req = urllib.request.Request(QWEN, headers={"Content-Type": "application/json"})
    req.data = json.dumps({"model": "qwen3-30b", "temperature": 0,
                           "max_tokens": max_tokens,
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}).encode()
    with urllib.request.urlopen(req, timeout=300) as r:
        txt = json.load(r)["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", txt, re.S)
    return json.loads(m.group(0)) if m else {}


class PText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks, self.cur, self.inp = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag == "p":
            self.inp += 1

    def handle_endtag(self, tag):
        if tag == "p" and self.inp:
            self.inp -= 1
            if not self.inp:
                t = "".join(self.cur).strip()
                if len(t) > 1:
                    self.blocks.append(t[:4000])
                self.cur = []

    def handle_data(self, data):
        if self.inp:
            self.cur.append(data)


def ledger_done():
    if not LEDGER.exists():
        return set()
    done = set()
    for line in LEDGER.read_text().splitlines():
        try:
            r = json.loads(line)
            done.add((r["source_key"], r["slug"]))
        except Exception:
            pass
    return done


def record(row):
    row["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    with LEDGER.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def pick_candidates():
    d = call("/api/library/data")
    works = []
    for g in d["traditions"]:
        for fa in g.get("fathers", []):
            for w in fa.get("works", []):
                if w.get("foreign"):
                    works.append(w)
    works.sort(key=lambda w: w.get("n_chunks") or 0)   # smallest first
    done = ledger_done()
    return [w for w in works if (w["source_key"], w["slug"]) not in done]


def translate_all(base, blocks, lang):
    missing = list(range(len(blocks)))
    for attempt in (1, 2, 3):
        still = []
        for i in range(0, len(missing), 14):
            idx = missing[i:i + 14]
            en = call(base + "/translate",
                      {"lang": lang, "blocks": [blocks[j] for j in idx]})["en"]
            still += [j for j, e in zip(idx, en) if not e]
        missing = still
        if not missing:
            break
    return missing


def fetch_translations(base, blocks, lang):
    out = []
    for i in range(0, len(blocks), 14):
        out += call(base + "/translate",
                    {"lang": lang, "blocks": blocks[i:i + 14]})["en"]
    return out


def qc(blocks, en, lang):
    """Mechanical checks on every pair + LLM faithfulness judge on a sample."""
    issues = []
    for i, (src, dst) in enumerate(zip(blocks, en)):
        if not dst:
            issues.append({"i": i, "check": "missing"})
            continue
        letters = [c for c in dst if c.isalpha()]
        if letters and len(_FOREIGN_CHARS.findall(dst)) / len(letters) > 0.2:
            issues.append({"i": i, "check": "untranslated_script"})
        r = len(dst) / max(1, len(src))
        if not (0.25 <= r <= 4.0):
            issues.append({"i": i, "check": "length_ratio", "ratio": round(r, 2)})
    ok_idx = [i for i, e in enumerate(en) if e and not any(x["i"] == i for x in issues)]
    judged, unfaithful = 0, []
    for i in random.Random(7).sample(ok_idx, min(JUDGE_SAMPLE, len(ok_idx))):
        try:
            v = qwen('/no_think Output ONLY {"faithful":true,"issue":"..."} (faithful '
                     "false if major omissions, additions or mistranslations). Judge "
                     "whether ENGLISH faithfully translates ORIGINAL; style variance "
                     "and minor compression are fine.",
                     f"ORIGINAL ({lang}):\n{blocks[i][:1800]}\n\nENGLISH:\n{en[i][:1800]}")
            judged += 1
            if v.get("faithful") is False:
                unfaithful.append({"i": i, "issue": str(v.get("issue"))[:200]})
        except Exception as e:
            issues.append({"i": i, "check": "judge_error", "err": str(e)[:80]})
    return issues, judged, unfaithful


def main():
    cands = pick_candidates()
    print(f"remaining foreign works: {len(cands)}", flush=True)
    if not cands:
        print("SWEEP_COMPLETE")
        return
    skips = 0
    for w in cands:
        key, slug = w["source_key"], w["slug"]
        base = f"/api/library/work/{key}/{slug}"
        t0 = time.time()
        view = call(base + "/view")
        p = PText()
        p.feed(view.get("html") or "")
        blocks = p.blocks
        if not blocks:
            record({"source_key": key, "slug": slug, "status": "no_text"})
            continue
        probe = call(base + "/translate",
                     {"probe": " ".join(" ".join(blocks).split())[:700]})
        if not probe.get("needed"):
            record({"source_key": key, "slug": slug, "status": "skipped_english",
                    "probe_lang": probe.get("lang")})
            skips += 1
            if skips >= MAX_SKIPS:
                print("skip budget reached", flush=True)
                return
            continue
        lang = probe["lang"]
        print(f"translating {key}/{slug} lang={lang} blocks={len(blocks)} "
              f"(catalog language: {w.get('language')})", flush=True)
        missing = translate_all(base, blocks, lang)
        en = fetch_translations(base, blocks, lang)
        issues, judged, unfaithful = qc(blocks, en, lang)
        n_ok = sum(1 for e in en if e)
        status = "ok" if not missing and not unfaithful and \
            not any(x["check"] != "length_ratio" for x in issues) else "flagged"
        row = {"source_key": key, "slug": slug, "status": status, "lang": lang,
               "blocks": len(blocks), "translated": n_ok,
               "missing": len(missing), "mech_issues": issues[:20],
               "judged": judged, "unfaithful": unfaithful,
               "secs": int(time.time() - t0)}
        record(row)
        print("RESULT " + json.dumps(row, ensure_ascii=False), flush=True)
        return
    print("SWEEP_COMPLETE")


if __name__ == "__main__":
    main()
