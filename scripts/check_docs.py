#!/usr/bin/env python3
"""Lint the living docs so each fact keeps one home (map: AGENTS.md).

Checks: paths and links exist, no old submission target, no measurements copied
into the guide docs, no held/discarded results feeding the paper, and STATUS.md
is at least as recent as the newest PHASES.md entry. History files (PHASES,
REPORT, docs/) are not checked. Exit 1 on any finding.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUIDES = ["AGENTS.md", "README.md", "ARCHITECTURE.md", "STATUS.md"]
LIVING = [*GUIDES, "paper_v5/README.md", "paper_v5/DRAFTING.md"]
# Scripts that turn result files into numbers or figures in the manuscript.
PAPER_INPUTS = ["experiments/build_tmc_v5_dataset.py", "paper_v5/figures/paper/*.py"]
MEASUREMENT = re.compile(r"\d(?:\.\d+)?\s*(?:ms\b|tok/s|[kK]i?B/token)")
OLD_TARGET = re.compile(r"(?:타깃|투고처|제출처|target)[^.\n]*(?:IoT-?J|Internet of Things|TII)", re.I)
PATH = re.compile(r"\]\(([^)#\s]+)[^)]*\)|`([\w./-]+/[\w./-]+|[\w-]+\.(?:md|py|sh))`")


def missing_paths(doc: Path, text: str, root: Path) -> list[str]:
    bad = []
    for m in PATH.finditer(re.sub(r"```.*?```", "", text, flags=re.S)):
        p = m.group(1) or m.group(2)
        if p.startswith(("http", "/", "./")) or (m.group(2) and p[0].isupper() and "/" in p):
            continue
        if any((b / p).exists() for b in (doc.parent, root, root / "paper_v5")):
            continue
        # A bare file name is fine if it exists anywhere in the source folders.
        if "/" not in p and any(any((root / d).rglob(p)) for d in ("radp", "experiments", "scripts")):
            continue
        # Extension-less words with a slash (e.g. `P/Q`) are prose, not paths.
        if m.group(2) and "/" in p and not (root / p.split("/")[0]).exists():
            continue
        bad.append(p)
    return bad


def held_results(manifest: str) -> set[str]:
    """Result files whose whole row is 보류/폐기 (rows naming a subset are skipped)."""
    held = set()
    for line in manifest.splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) >= 3 and re.match(r"\*\*(보류|폐기)", cells[2]) and "행" not in cells[0]:
            head = re.search(r"`([\w]+)/", cells[0])
            for name in re.findall(r"`([^`]+)`", cells[0]):
                held.add(name if "/" in name else f"{head.group(1)}/{name}" if head else name)
    return held


def check(root: Path) -> list[str]:
    out = []
    for name in LIVING:
        doc = root / name
        if not doc.exists():
            continue  # private docs are absent from a public clone
        text = doc.read_text()
        out += [f"{name}: missing path {p}" for p in missing_paths(doc, text, root)]
        for n, line in enumerate(text.splitlines(), 1):
            if OLD_TARGET.search(line):
                out.append(f"{name}:{n}: old submission target")
            if name in GUIDES and MEASUREMENT.search(line):
                out.append(f"{name}:{n}: measurement copied here; link to RESULTS_MANIFEST.md")
    manifest = root / "experiments/results/RESULTS_MANIFEST.md"
    if manifest.exists():
        held = [h.split("/") for h in sorted(held_results(manifest.read_text())) if "/" in h]
        for pattern in PAPER_INPUTS:
            for f in root.glob(pattern):
                src = f.read_text()
                out += [f"{f.relative_to(root)}: reads held result {d}/{name}"
                        for d, name in held if d in src and re.split(r"[.{*]", name)[0] in src]
    status, phases = root / "STATUS.md", root / "PHASES.md"
    if status.exists():
        m = re.search(r"^갱신: (\d{4}-\d\d-\d\d)", status.read_text(), re.M)
        heads = [h for h in phases.read_text().splitlines() if h.startswith("## Phase")]
        latest = max(re.findall(r"20\d\d-\d\d-\d\d", "\n".join(heads)))
        if not m or m.group(1) < latest:
            out.append(f"STATUS.md: updated {m and m.group(1)}, but PHASES.md has {latest}")
    return out


if __name__ == "__main__":
    findings = check(ROOT)
    print("\n".join(findings) or "docs OK")
    sys.exit(bool(findings))
