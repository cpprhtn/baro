"""허용 목록(화이트리스트) 제품에 넘길 실행 파일 목록.

허용 목록 제품은 주로 PE(.exe/.dll/.pyd)를 통제한다. 각 PE에 대해 서명 상태를 붙여
  - 게시자 규칙으로 처리 가능한 것(유효한 Authenticode 서명)
  - 해시 규칙이 필요한 것(미서명)
을 나눈다. 제품별 import 형식(AhnLab EPS, TXOne, WDAC 등)은 이후 어댑터로 추가한다.
"""
from __future__ import annotations

import csv
from pathlib import Path

from . import authenticode
from .util import is_pe, sha256_file


def export(bundle: Path, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    pes = sorted(p for p in bundle.rglob("*") if p.is_file() and is_pe(p))
    sigs = authenticode.check(pes)
    rows = []
    for p in pes:
        s = sigs[p]
        rows.append({"path": p.relative_to(bundle).as_posix(), "sha256": sha256_file(p).upper(),
                     "size": p.stat().st_size, "authenticode": s.status, "signer": s.signer,
                     "rule": "publisher" if s.valid else "hash"})
    with open(out_dir / "pe_files.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["path"])
        w.writeheader()
        w.writerows(rows)
    by_signer: dict[str, int] = {}
    for r in rows:
        if r["rule"] == "publisher":
            by_signer[r["signer"]] = by_signer.get(r["signer"], 0) + 1
    summary = {"pe_files": len(rows), "publisher_rule": sum(r["rule"] == "publisher" for r in rows),
               "hash_rule": sum(r["rule"] == "hash" for r in rows), "publishers": by_signer,
               "csv": str(out_dir / "pe_files.csv")}
    lines = [f"PE 파일 {summary['pe_files']}개",
             f"  게시자 규칙 가능(유효 서명): {summary['publisher_rule']}",
             *[f"    - {k}: {v}" for k, v in sorted(by_signer.items(), key=lambda x: -x[1])],
             f"  해시 규칙 필요(미서명): {summary['hash_rule']}",
             "상세: pe_files.csv (path, sha256, size, authenticode, signer, rule)"]
    (out_dir / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return summary
