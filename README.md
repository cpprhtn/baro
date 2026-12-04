# baro

**폐쇄망·내부망 Windows PC에 Python 앱을 폴더 하나로 넣고, 서명된 패키지로 업데이트·롤백하는 도구.**

인터넷도 Python도 없는 현장 PC(공장 장비, 검사 PC, 내부망 업무 PC)에 Python 앱을 배포하면 문제가 반복됩니다. 개발 PC에서는 되는데 현장에서는 DLL이 없다고 뜨고, 보안팀은 서명 없는 실행 파일 수천 개를 승인해야 하며, 반입 중에 파일이 바뀌어도 알 방법이 없습니다. baro는 `pyproject.toml`과 `uv.lock`에서 **검증된 폴더 번들**을 만들어 이 문제를 빌드 단계에서 막습니다.

> **상태: v0.1.3 (pre-alpha).** 빌드, 업데이트 패키지, 장비 쪽 설치·적용·롤백이 있습니다. API와 출력 형식은 바뀔 수 있습니다. 빌드 PC와 현장 PC 모두 Windows 10/11 x64입니다.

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
# health = "my_app.health:check"  # 장비 적용 전 헬스체크(None·True·0 반환 시 통과). 기본: 진입 모듈 import, "none"이면 생략
# data_schema = 1             # 데이터 형식이 바뀌면 올린다(낮아지는 롤백은 장비에서 막힘)
# vc_runtime = "bundle"       # 번들 밖 VC++ 의존이 있으면 빌드 PC의 VC++ 런타임을 번들에 넣음. "system"이면 대상 PC 설치에 맡김
```

`[project] version`은 `1.2.3`처럼 숫자와 점만 씁니다. 장비에서 버전 순서를 비교하기 때문입니다.

빌드 PC:

```powershell
baro keygen --out C:\keys                                   # 릴리스 서명 키 (개인키는 사람이 보관)
baro apply-kit --pubkey C:\keys\baro-release.pub.pem --out C:\baro-kit   # 장비용 키트 (한 번)

uv lock
baro build . --sign-key C:\keys\baro-release.key.pem         # 번들 + 서명
baro pack dist\baro\my-app-1.0.0                             # 업데이트 패키지 my-app-1.0.0.zip
```

현장 PC (키트는 한 번 들여놓고, 이후에는 zip만 반입):

```powershell
C:\baro-kit\baro-apply.cmd install  -Root C:\apps\my-app -Package E:\my-app-1.0.0.zip
C:\apps\my-app\launch.cmd
C:\baro-kit\baro-apply.cmd apply    -Root C:\apps\my-app -Package E:\my-app-1.1.0.zip
C:\baro-kit\baro-apply.cmd rollback -Root C:\apps\my-app
```

예제는 [`examples/vision-hmi`](https://github.com/cpprhtn/baro/tree/main/examples/vision-hmi)에 있습니다(numpy + OpenCV + PySide6).

## `baro build`가 하는 일

각 단계는 Windows 현장 PC에서 실제로 재현한 문제에 대응합니다.

| 단계 | 내용 | 막는 문제 |
| --- | --- | --- |
| 서명된 런타임 | python.org Windows embeddable을 받아 모든 PE의 Authenticode 서명(PSF·Microsoft)을 검증 | 미서명 인터프리터는 허용 목록 게시자 규칙을 못 씀 |
| 잠긴 의존성 | `uv.lock`을 `pylock.toml`(휠별 정확한 URL·해시)로 내보내 휠만 설치. PyTorch CUDA처럼 별도 인덱스 패키지도 그대로. 프로젝트는 wheel로 설치 | 빌드마다 다른 패키지, 변조된 휠 |
| 격리 | `._pth`로 `sys.path` 고정. `import site`는 켜지 않고 의존성의 `.pth`는 baro가 직접 처리(경로 줄은 `._pth`로, import 줄은 진입점에서) | `PYTHONPATH`·`PYTHONHOME`·작업 폴더·사용자 site(`%APPDATA%\Python`)를 통한 오염. pywin32처럼 `.pth`에 기대는 패키지 |
| 정리 | `site-packages/bin`(entry-point exe)과 패키지 내부 `tests` 제거 | 옮기면 깨지는 exe, 불필요한 허용 목록 항목 |
| 불변 번들 | `.pyc`를 unchecked-hash로, 빌드 경로를 지워 컴파일 | 반입 중 mtime이 바뀌면 번들에 다시 써서 무결성 검증이 깨짐 |
| 번들 밖 DLL 검사 | 모든 PE의 import를 분석해 VC++ 런타임 누락·드라이버 의존·미해결 DLL 보고 | "개발 PC에선 되는데 현장에선 DLL이 없음" |
| VC++ 런타임 app-local | torch·TensorFlow처럼 VC++를 시스템에서 찾는 패키지가 있으면 빌드 PC의 VC++ 세트(Microsoft 서명 확인)를 한 버전으로 맞춰 `runtime\`에 넣음 | VC++ 재배포가 없는 현장 PC에서 `import torch` 실패 |
| 경로 길이 | 가장 긴 파일 경로로 장비 앱 루트 경로 한도를 계산해 100자 미만이면 경고 | 장비에서 MAX_PATH(259자)에 걸려 설치 거부 |
| 스모크 테스트 | 번들의 python으로 진입 모듈을 import하고, 그 사이 번들에 쓰기가 생기는지 감지. 앱 코드가 embeddable에 없는 표준 모듈(tkinter 등)을 쓰면 경고 | 빌드는 됐는데 실행이 안 되는 번들 |
| 매니페스트·서명 | 파일별 sha256 + ECDSA P-256 서명(Windows CNG로 검증 가능한 P1363 형식) | 반입 경로(USB·공유 폴더)에서의 변조 |
| 허용 목록 목록 | PE마다 sha256·서명자를 적고 "게시자 규칙 가능 / 해시 규칙 필요"로 분류 | 보안팀 승인 자료를 손으로 만드는 일 |

## 출력

```
dist/baro/<app_id>-<version>/         번들 — baro pack의 입력 (폴더째 복사해 바로 실행해도 됨)
  runtime/                            python.org embeddable (서명 검증됨)
  site-packages/                      잠긴 의존성 + 프로젝트
  app/__baro_main__.py                생성된 진입점 (캐시 경로를 번들 밖 data/로 돌림)
  launch.cmd                          실행 (gui 프로파일은 pythonw)
  manifest.json, manifest.sig         파일 해시와 서명
dist/baro/<app_id>-<version>.zip      업데이트 패키지 (baro pack) — 현장으로 반입하는 것은 이것
dist/baro/<app_id>-<version>.baro/    부속물 — 반입 대상 아님
  build-report.json                   단계별 결과, DLL 의존, 경고
  allowlist/pe_files.csv, summary.txt 허용 목록 제출용
```

`baro` 명령은 모두 `--json`을 지원합니다. 종료 코드는 고정입니다.

| 코드 | 의미 | 코드 | 의미 |
| --- | --- | --- | --- |
| 0 | 성공 | 6 | 번들 밖 DLL 의존 (`--strict-deps`) |
| 2 | `[tool.baro]` 설정 | 7 | 스모크 테스트 실패 |
| 3 | `uv.lock` 없음·오래됨 | 10 | 무결성 불일치 |
| 4 | 런타임 다운로드·서명 | 11 | 서명 검증 실패 |
| 5 | 의존성 설치 | 20 | 입출력 |

## 장비 쪽: `baro-apply`

`baro apply-kit`이 만드는 키트(`baro-apply.ps1`, `baro-apply.cmd`, 이 장비가 믿을 공개키 `baro-pubkey.b64`)를 현장 PC에 **한 번** 들여놓습니다. 키트는 업데이트 패키지에 넣지 않습니다. 패키지가 자기 검증기를 바꿀 수 있으면 서명이 의미가 없기 때문입니다. 스크립트는 PowerShell 5.1 약 800줄(주석 포함)이라 보안팀이 직접 읽고 승인할 수 있습니다.

| 명령 | 하는 일 |
| --- | --- |
| `install` | 첫 설치. 앱 루트, `launch.cmd`, `data\`, `logs\`를 만든다 |
| `apply` | 서명 → zip 항목 → 파일 해시 → 버전·앱 ID·데이터 스키마 → **새 버전 폴더에서 헬스체크** → 포인터 전환. 헬스체크가 실패하면 적용하지 않는다 |
| `rollback [-Version]` | 장비에 남아 있는 이전 버전으로. 대상의 서명·해시를 다시 검사하고, 데이터 스키마가 낮아지면 `-Force` 없이는 거부 |
| `trust -Package <문서>` | 신뢰 키 변경 문서를 적용(아래 "서명 키 교체") |
| `recover` | 전환 중 끊긴 상태 복구(`launch.cmd`가 실행 전에 자동으로 호출) |
| `status`, `verify` | 현재 상태 / 현재 버전의 서명·파일 해시 검사 |

앱 루트 구조:

```
C:\apps\my-app\
  releases\1.0.0\  releases\1.1.0\   버전별 번들 (최근 3개 보관, -Keep으로 조정)
  current.txt                        현재 버전 포인터 (flush 후 ReplaceFile로 원자적 교체)
  launch.cmd                         현재 버전 실행
  baro\                              키트 사본 (launch.cmd의 복구용), trust.json (이 장비가 믿는 서명 키 목록)
  data\  logs\baro-apply.log         업데이트해도 유지 / 누가·언제·무엇을 했는지 JSON 줄 기록
```

- 같은 앱 루트에 두 작업이 동시에 돌면 뒤의 것은 거부합니다(30).
- 적용 도중 프로세스가 죽거나 전원이 끊겨도, 다음 실행 때 이전 버전 또는 새 버전 중 하나의 온전한 상태로 돌아옵니다.
- 실행 중인 앱은 이전 버전 폴더에서 계속 돕니다. 재시작하면 새 버전으로 바뀝니다.
- **`apply`·`rollback`에 `-Restart`**: 실행 중인 GUI 앱 창에 종료를 요청(WM_CLOSE)하고, 끝나면 **원래 실행 인자 그대로** 새 버전을 띄웁니다. 강제 종료는 하지 않습니다. 창이 없는 프로세스, 다른 사용자 세션의 앱, `-RestartTimeoutSec`(기본 30초) 안에 끝나지 않는 앱은 그대로 두고 경고만 남깁니다. 실행 중이 아니었으면 새로 띄우지 않습니다. 앱은 창 닫기(종료 요청)에서 작업을 저장하고 끝나도록 만들어 두세요.
- 모든 명령에 `-Json`을 붙이면 UTF-8 JSON으로 결과를 냅니다.

종료 코드: 0 성공, 2 인자, 10 해시, 11 서명, 12 다운그레이드, 13 헬스체크 실패(적용 안 함), 14 위험한 zip 항목, 15 다른 앱, 16 데이터 스키마 하향, 17 설치 상태, 18 신뢰 키 변경 거부, 20 입출력, 30 다른 작업 실행 중, 40 PowerShell 언어 모드.

### 서명 키 교체

장비는 신뢰 키 목록(`<앱 루트>aro	rust.json`)에 있는 키 중 하나로 서명된 패키지만 받습니다. 목록은 **지금 믿는 키로 서명한 "신뢰 키 변경 문서"로만** 바뀝니다. 장비에서 파일을 직접 고치지 않습니다.

```powershell
# 처음부터 예비 키를 함께 믿게 해 두기(권장): 평소 키 + 오프라인 보관 예비 키
baro apply-kit --pubkey release.pub.pem --pubkey backup.pub.pem --out kit

# 정기 교체: 새 키를 만들고, 지금 키로 "새 키 추가·옛 키 폐기" 문서에 서명
baro keygen --name release-2027 --out keys
baro trust --sign-key release.key.pem --add keyselease-2027.pub.pem --revoke release.pub.pem --out rotate-2027.trust.json

# 장비에 적용: 따로 적용하거나, 새 키로 서명한 다음 업데이트에 넣어 한 번에
baro-apply.cmd trust -Root C:pps\my-app -Package rotate-2027.trust.json
baro pack distaro\my-app-1.3.0 --trust rotate-2027.trust.json
```

- 문서마다 순번(`--seq`, 기본은 현재 시각)이 있고, 장비는 이미 적용한 순번 이하의 문서를 거부합니다(재전송 방지). 같은 문서를 다시 적용하면 아무것도 바뀌지 않습니다.
- 폐기한 키는 다시 추가할 수 없고, 모든 키를 폐기하는 문서는 거부합니다.
- 폐기한 키로 서명된 패키지는 받지 않고, 그 키로 서명된 버전으로는 롤백하지 않습니다.
- **키가 유출되면**: 남은 키(예비 키)로 "유출된 키 폐기 + 새 키 추가" 문서에 서명해 배포합니다. 예비 키가 없으면 장비에 키트를 다시 들여놓아야 합니다.
- `baro keygen`·`apply-kit`·`status`가 키 ID(공개키 sha256 앞 16자)를 보여 줍니다.

**허용 목록(WDAC·AppLocker)·그룹 정책 환경**: PowerShell이 Constrained Language Mode면 스크립트가 바로 종료합니다(40). 실행 정책이 그룹 정책으로 `AllSigned`로 강제되면 `-ExecutionPolicy Bypass`가 통하지 않습니다. 두 경우 모두 `baro apply-kit --cert-thumbprint <코드 서명 인증서 지문>`으로 스크립트에 서명하고, 그 서명자를 허용 목록에서 허용해야 합니다.

## 설계 원칙 (요약)

- **현장 PC에 전역 설치 없음.** Python, 패키지, VC++ 런타임이 모두 번들 안에 있습니다.
- **번들은 baro 없이도 실행됩니다.** 평범한 폴더와 `python.exe`입니다.
- **기본으로 네트워크 접속 없음.** 런타임·패키지 다운로드는 빌드 PC에서만 합니다.
- **표준 그대로.** `pyproject.toml`과 `uv.lock`을 씁니다. 새 설정 언어는 없습니다.
- **릴리스 서명 키는 사람이 보관합니다.** 빌드·검증은 자동화해도, 출고 서명은 사람이 합니다.

## 알아 둘 제약

- **휠만 설치합니다.** 소스(sdist)만 있는 패키지가 `uv.lock`에 있으면 빌드 시작 시점에 목록을 보여 주고 멈춥니다.
- **GPU 드라이버는 대상 PC 전제조건입니다.** CUDA 라이브러리(cuDNN·cuBLAS 등)는 휠과 함께 번들에 들어가지만, `nvcuda.dll`은 NVIDIA 드라이버 구성요소라 넣지 않습니다. 쓰는 CUDA 버전을 지원하는 드라이버가 필요합니다.
- **tkinter가 없습니다.** python.org embeddable 런타임에는 tkinter·venv·ensurepip·idlelib가 들어 있지 않습니다. GUI는 PySide6처럼 휠로 설치되는 툴킷을 쓰세요.
- **`.pth`의 import 줄**(예: pywin32의 `import pywin32_bootstrap`)은 baro 진입점과 multiprocessing 자식에서 실행됩니다. 앱이 `sys.executable`로 직접 띄우는 하위 프로세스에서는 실행되지 않으므로, pywin32라면 거기서 `pywintypes`를 먼저 import하세요. 빌드 경고로 알려 줍니다.

## 아직 안 되는 것

- 서명된 런처 exe (지금은 `launch.cmd`)
- 차분 업데이트 패키지 (지금은 전체 패키지)
- 허용 목록 제품별 import 형식 (AhnLab EPS, TXOne, WDAC 등)
- 서비스 프로파일 등록, 창 없는 앱(job·service)의 자동 재시작
- 리눅스 장비, Windows 외 빌드 호스트

## 라이선스

[MIT](https://github.com/cpprhtn/baro/blob/main/LICENSE)
