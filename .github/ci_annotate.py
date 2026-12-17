"""pytest JUnit XML의 실패를 GitHub Actions 오류 주석(::error)으로 내보낸다.

주석은 공개 API(check-runs/<id>/annotations)로 로그인 없이도 읽을 수 있다.
"""
import sys
import xml.etree.ElementTree as ET


def esc(s: str) -> str:
    return s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


# 러너(영어 Windows)는 파이프 출력이 cp1252라 한글 실패 메시지에서 죽는다 → UTF-8로(Actions 로그는 UTF-8로 읽음)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
root = ET.parse(sys.argv[1]).getroot()
n = 0
for case in root.iter("testcase"):
    for bad in list(case.findall("failure")) + list(case.findall("error")):
        name = f"{case.get('classname')}::{case.get('name')}"
        text = (bad.get("message") or "") + "\n" + (bad.text or "")
        title = esc(name).replace(":", "%3A").replace(",", "%2C")   # 속성 값은 : , 도 이스케이프
        print(f"::error title={title}::{esc(text[-3500:])}")
        n += 1
print(f"실패 {n}건")
