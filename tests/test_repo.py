"""저장소 텍스트 위생: 셸·파이썬 문자열 이스케이프 사고로 경로의 \\b \\a \\t 등이 제어 문자가 된 적이 있다."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEXT = (".md", ".py", ".ps1", ".toml", ".yml", ".yaml", ".cmd", ".txt")


def test_no_control_characters_in_tracked_text():
    files = subprocess.run(["git", "ls-files"], capture_output=True, text=True, cwd=ROOT).stdout.split()
    bad = []
    for f in files:
        if not f.endswith(TEXT):
            continue
        p = ROOT / f
        if not p.exists():
            continue
        raw = p.read_bytes()
        if b"\r\r\n" in raw:
            bad.append(f"{f}: \\r\\r\\n 줄 끝")
        for i, line in enumerate(raw.decode("utf-8").splitlines(), 1):
            ctrl = [hex(ord(c)) for c in line if ord(c) < 32 and c != "\t"]
            if ctrl or "\t" in line.lstrip("\t"):
                bad.append(f"{f}:{i}: {ctrl or 'TAB'}")
    assert not bad, "\n".join(bad)
