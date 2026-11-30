# baro

**폐쇄망·내부망 Windows PC에 Python 앱을 폴더 하나로 넣기 위한 빌드 도구.**

인터넷도 Python도 없는 현장 PC(공장 장비, 검사 PC, 내부망 업무 PC)에 Python 앱을 배포하면 문제가 반복됩니다. 개발 PC에서는 되는데 현장에서는 DLL이 없다고 뜨고, 보안팀은 서명 없는 실행 파일 수천 개를 승인해야 하며, 반입 중에 파일이 바뀌어도 알 방법이 없습니다. baro는 `pyproject.toml`과 `uv.lock`에서 **검증된 폴더 번들**을 만들어 이 문제를 빌드 단계에서 막습니다.

> **상태: v0.1 (pre-alpha).** 빌드 쪽 골격만 있습니다. API와 출력 형식은 바뀔 수 있습니다. Windows 10/11 x64 빌드 PC가 필요합니다.

## 설치

```powershell
uv tool install baro        # 또는: pip install baro
```

빌드 PC에 [uv](https://docs.astral.sh/uv/)가 있어야 합니다. 대상(현장) PC에는 아무것도 설치하지 않습니다.

## 빠른 시작

`pyproject.toml`에 `[tool.baro]`를 추가합니다.

```toml
[tool.baro]
python = "3.14.10"            # 패치 버전까지 고정 (재현 빌드)
entry = "vision_hmi.app:main" # "모듈:함수" 또는 "모듈"
profile = "gui"               # gui | service | job (자동 감지하지 않음)
# app_id = "vision-hmi"       # 기본값: [project].name
# prune_tests = true          # 패키지 내부 tests 폴더 제거
# exclude = ["PySide6/qml/*"] # site-packages 기준 glob으로 제외
```

```powershell
uv lock
baro keygen --out C:\keys                                  # 릴리스 서명 키 (개인키는 사람이 보관)
baro build . --sign-key C:\keys\baro-release.key.pem
baro verify dist\baro\my-app-1.0.0 --pubkey C:\keys\baro-release.pub.pem
dist\baro\my-app-1.0.0\launch.cmd                          # 현장 PC에서 실행
```

예제는 [`examples/vision-hmi`](https://github.com/cpprhtn/baro/tree/main/examples/vision-hmi)에 있습니다(numpy + OpenCV + PySide6).

## `baro build`가 하는 일

각 단계는 Windows 현장 PC에서 실제로 재현한 문제에 대응합니다.

| 단계 | 내용 | 막는 문제 |
| --- | --- | --- |
| 서명된 런타임 | python.org Windows embeddable을 받아 모든 PE의 Authenticode 서명(PSF·Microsoft)을 검증 | 미서명 인터프리터는 허용 목록 게시자 규칙을 못 씀 |
| 잠긴 의존성 | `uv.lock`에서 해시 포함으로 내보내 휠만 `--require-hashes`로 설치. 프로젝트는 wheel로 설치 | 빌드마다 다른 패키지, 변조된 휠 |
| 격리 | `._pth`로 `sys.path` 고정 | `PYTHONPATH`·`PYTHONHOME`·작업 폴더를 통한 오염 |
| 정리 | `site-packages/bin`(entry-point exe)과 패키지 내부 `tests` 제거 | 옮기면 깨지는 exe, 불필요한 허용 목록 항목 |
| 불변 번들 | `.pyc`를 unchecked-hash로, 빌드 경로를 지워 컴파일 | 반입 중 mtime이 바뀌면 번들에 다시 써서 무결성 검증이 깨짐 |
| 번들 밖 DLL 검사 | 모든 PE의 import를 분석해 VC++ 런타임 누락·드라이버 의존·미해결 DLL 보고 | "개발 PC에선 되는데 현장에선 DLL이 없음" |
| 스모크 테스트 | 번들의 python으로 진입 모듈을 import하고, 그 사이 번들에 쓰기가 생기는지 감지 | 빌드는 됐는데 실행이 안 되는 번들 |
| 매니페스트·서명 | 파일별 sha256 + ECDSA P-256 서명(Windows CNG로 검증 가능한 P1363 형식) | 반입 경로(USB·공유 폴더)에서의 변조 |
| 허용 목록 목록 | PE마다 sha256·서명자를 적고 "게시자 규칙 가능 / 해시 규칙 필요"로 분류 | 보안팀 승인 자료를 손으로 만드는 일 |

## 출력

```
dist/baro/<app_id>-<version>/         번들 — 이 폴더만 현장 PC로 반입
  runtime/                            python.org embeddable (서명 검증됨)
  site-packages/                      잠긴 의존성 + 프로젝트
  app/__baro_main__.py                생성된 진입점 (캐시 경로를 번들 밖 data/로 돌림)
  launch.cmd                          실행 (gui 프로파일은 pythonw)
  manifest.json, manifest.sig         파일 해시와 서명
dist/baro/<app_id>-<version>.baro/    부속물 — 반입 대상 아님
  build-report.json                   단계별 결과, DLL 의존, 경고
  allowlist/pe_files.csv, summary.txt 허용 목록 제출용
```

모든 명령은 `--json`을 지원합니다. 종료 코드는 고정입니다.

| 코드 | 의미 | 코드 | 의미 |
| --- | --- | --- | --- |
| 0 | 성공 | 6 | 번들 밖 DLL 의존 (`--strict-deps`) |
| 2 | `[tool.baro]` 설정 | 7 | 스모크 테스트 실패 |
| 3 | `uv.lock` 없음·오래됨 | 10 | 무결성 불일치 |
| 4 | 런타임 다운로드·서명 | 11 | 서명 검증 실패 |
| 5 | 의존성 설치 | 20 | 입출력 |

## 설계 원칙 (요약)

- **현장 PC에 전역 설치 없음.** Python, 패키지, VC++ 런타임이 모두 번들 안에 있습니다.
- **번들은 baro 없이도 실행됩니다.** 평범한 폴더와 `python.exe`입니다.
- **기본으로 네트워크 접속 없음.** 런타임·패키지 다운로드는 빌드 PC에서만 합니다.
- **표준 그대로.** `pyproject.toml`과 `uv.lock`을 씁니다. 새 설정 언어는 없습니다.
- **릴리스 서명 키는 사람이 보관합니다.** 빌드·검증은 자동화해도, 출고 서명은 사람이 합니다.

## 아직 안 되는 것

- 서명된 런처 exe (지금은 `launch.cmd`)
- 업데이트 패키지 생성과 장비 쪽 적용(apply)·롤백
- 허용 목록 제품별 import 형식 (AhnLab EPS, TXOne, WDAC 등)
- 서비스 프로파일 등록, Windows 외 빌드 호스트

## 라이선스

[MIT](https://github.com/cpprhtn/baro/blob/main/LICENSE)
