# baro

**폐쇄망·내부망 Windows PC에 Python 앱을 폴더 하나로 넣고, 서명된 패키지로 업데이트·롤백하는 도구.**

인터넷도 Python도 없는 현장 PC(공장 장비, 검사 PC, 내부망 업무 PC)에 Python 앱을 배포하면 문제가 반복됩니다. 개발 PC에서는 되는데 현장에서는 DLL이 없다고 뜨고, 보안팀은 서명 없는 실행 파일 수천 개를 승인해야 하며, 반입 중에 파일이 바뀌어도 알 방법이 없습니다. baro는 `pyproject.toml`과 `uv.lock`에서 **검증된 폴더 번들**을 만들어 이 문제를 빌드 단계에서 막습니다.

> **상태: v0.2.3 (pre-alpha).** 빌드, 업데이트 패키지, 장비 쪽 설치·적용·롤백, 서버 모드(서비스·예약 작업), GUI 툴킷(Qt·tkinter) 지원이 있습니다. API와 출력 형식은 바뀔 수 있습니다. 빌드 PC와 현장 PC 모두 Windows 10/11 x64입니다.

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
# tkinter = "auto"            # 앱이 tkinter를 쓰면 python.org 정식 배포본에서 넣음. true = 항상, false = 안 넣음
# utf8_mode = false           # true면 번들 python을 항상 UTF-8 모드(-X utf8)로 실행. 아래 "알 수 없는 인코딩 오류" 참고
# args = ["myapi.app:app", "--port", "8000"]  # entry 실행 인자 앞에 붙는 고정 인자
```

`[project.scripts]`에 정의한 명령은 장비에서 `run.cmd <명령>`으로 실행됩니다(예: Django `run.cmd mysite-manage migrate`). 서버 앱은 아래 [서버 모드](#서버-모드-서비스예약-작업)를 보세요.

`[project] version`은 `1.2.3`처럼 숫자와 점만 씁니다. 장비에서 버전 순서를 비교하기 때문입니다.

빌드 PC:

```powershell
baro keygen --out C:\keys --password                        # 릴리스 서명 키 (개인키는 암호로 보호해 사람이 보관)
baro apply-kit --pubkey C:\keys\baro-release.pub.pem --out C:\baro-kit   # 장비용 키트 (한 번)

uv lock
baro build . --sign-key C:\keys\baro-release.key.pem         # 번들 + 서명
baro pack dist\baro\my-app-1.0.0                             # 업데이트 패키지 my-app-1.0.0.zip
```

현장 PC(관리자 PowerShell). 키트는 관리자만 쓸 수 있는 곳에 한 번 들여놓고, 이후에는 zip만 반입합니다.

```powershell
$kit = "C:\Program Files\baro-kit"
& "$kit\baro-apply.cmd" install  -Root C:\ProgramData\my-app -Package E:\my-app-1.0.0.zip   # 출력된 신뢰 키 ID를 키트 README와 맞춰 본다
C:\ProgramData\my-app\launch.cmd
& "$kit\baro-apply.cmd" apply    -Root C:\ProgramData\my-app -Package E:\my-app-1.1.0.zip
& "$kit\baro-apply.cmd" rollback -Root C:\ProgramData\my-app
```

예제는 [`examples/vision-hmi`](https://github.com/cpprhtn/baro/tree/main/examples/vision-hmi)에 있습니다(numpy + OpenCV + PySide6).

## `baro build`가 하는 일

각 단계는 Windows 현장 PC에서 실제로 재현한 문제에 대응합니다.

| 단계 | 내용 | 막는 문제 |
| --- | --- | --- |
| 서명된 런타임 | python.org Windows embeddable을 받아 zip 전체를 python.org 공개 SHA-256과 대조(표준 라이브러리 zip까지)하고, 모든 PE의 Authenticode 서명(PSF·Microsoft)을 검증. 오프라인이면 대조하지 못했다고 경고 | 미서명 인터프리터는 허용 목록 게시자 규칙을 못 씀 |
| 잠긴 의존성 | `uv.lock`을 `pylock.toml`(휠별 정확한 URL·해시)로 내보내 휠만 설치. PyTorch CUDA처럼 별도 인덱스 패키지도 그대로. 프로젝트는 wheel로 설치 | 빌드마다 다른 패키지, 변조된 휠 |
| 격리 | `._pth`로 `sys.path` 고정. `import site`는 켜지 않고 의존성의 `.pth`는 baro가 직접 처리(경로 줄은 `._pth`로, import 줄은 진입점에서) | `PYTHONPATH`·`PYTHONHOME`·작업 폴더·사용자 site(`%APPDATA%\Python`)를 통한 오염. pywin32처럼 `.pth`에 기대는 패키지 |
| 정리 | `site-packages/bin`(entry-point exe)과 패키지 내부 `tests` 제거 | 옮기면 깨지는 exe, 불필요한 허용 목록 항목 |
| 불변 번들 | `.pyc`를 unchecked-hash로, 빌드 경로를 지워 컴파일 | 반입 중 mtime이 바뀌면 번들에 다시 써서 무결성 검증이 깨짐 |
| 번들 밖 DLL 검사 | 모든 PE의 import를 분석해 VC++ 런타임 누락·드라이버 의존·미해결 DLL 보고 | "개발 PC에선 되는데 현장에선 DLL이 없음" |
| VC++ 런타임 app-local | torch·TensorFlow처럼 VC++를 시스템에서 찾는 패키지가 있으면 빌드 PC의 VC++ 세트(Microsoft 서명 확인)를 한 버전으로 맞춰 `runtime\`에 넣음 | VC++ 재배포가 없는 현장 PC에서 `import torch` 실패 |
| tkinter | 앱 코드가 tkinter를 import하거나 진입 모듈 import 중에 필요하면(customtkinter 등) 같은 버전의 python.org 정식 배포 zip에서 `_tkinter`·Tcl/Tk(PSF 서명 확인)만 `runtime\`에 넣음 | embeddable 런타임에는 tkinter가 없음 |
| 경로 길이 | 가장 긴 파일 경로로 장비 앱 루트 경로 한도를 계산해 100자 미만이면 경고 | 장비에서 MAX_PATH(259자)에 걸려 설치 거부 |
| 스모크 테스트 | 번들의 python으로 진입 모듈을 import하고, 그 사이 번들에 쓰기가 생기는지 감지. 앱 코드가 embeddable에 없는 표준 모듈(venv 등)을 쓰면 경고 | 빌드는 됐는데 실행이 안 되는 번들 |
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
| `apply` | 서명 → zip 항목 → 파일 해시 → 버전·앱 ID·데이터 스키마 → **새 버전 폴더에서 헬스체크** → 포인터 전환. 헬스체크가 실패하면 적용하지 않는다. 헬스체크는 관리자 권한으로 돌기 때문에 다른 계정이 쓸 수 있는 `data\` 대신 빈 데이터 폴더(`BARO_DATA_DIR`)로 돈다(`BARO_HEALTHCHECK=1`). 데이터가 없어도 import·health 함수가 통과하게 만드세요 |
| `rollback [-Version]` | 장비에 남아 있는 이전 버전으로. 대상의 서명·해시를 다시 검사하고, 데이터 스키마가 낮아지면 `-Force` 없이는 거부 |
| `trust -Package <문서>` | 신뢰 키 변경 문서를 적용(아래 "서명 키 교체") |
| `recover` | 전환 중 끊긴 상태 복구(`launch.cmd`가 실행 전에 자동으로 호출) |
| `status`, `verify` | 현재 상태 / 현재 버전의 서명·파일 해시 검사. 매니페스트에 없는 파일이 있어도 실패(예: 끼워 넣은 `.pth`·DLL) |

앱 루트 구조:

```
C:\ProgramData\my-app\
  releases\1.0.0\  releases\1.1.0\   버전별 번들 (최근 3개 보관, -Keep으로 조정)
  current.txt                        현재 버전 포인터 (flush 후 ReplaceFile로 원자적 교체)
  launch.cmd                         현재 버전 실행
  baro\                              키트 사본 (launch.cmd의 복구용), trust.json (이 장비가 믿는 서명 키 목록)
  data\  logs\baro-apply.log         업데이트해도 유지 / 누가·언제·무엇을 했는지 JSON 줄 기록
```

- 같은 앱 루트에 두 작업이 동시에 돌면 뒤의 것은 거부합니다(30).
- 적용 도중 프로세스가 죽거나 전원이 끊겨도, 다음 실행 때 이전 버전 또는 새 버전 중 하나의 온전한 상태로 돌아옵니다.
- 실행 중인 앱은 이전 버전 폴더에서 계속 돕니다. 재시작하면 새 버전으로 바뀝니다. 오래된 버전을 정리할 때 그 버전으로 앱이 떠 있으면 지우지 않고 다음 apply로 미룹니다.
- **`apply`·`rollback`에 `-Restart`**: 실행 중인 GUI 앱 창에 종료를 요청(WM_CLOSE)하고, 끝나면 **원래 실행 인자 그대로** 새 버전을 띄웁니다. 새 버전은 그 앱을 실행하던 사용자 권한으로 뜹니다. 관리자 PowerShell에서 실행해도 관리자 권한으로 띄우지 않고, 그 사용자의 일회용 예약 작업(제한된 권한)으로 띄웁니다. cmd를 거치지 않으므로 인자에 `&` 같은 문자가 있어도 명령으로 해석되지 않습니다. 강제 종료는 하지 않습니다. 창이 없는 프로세스, 다른 사용자 세션의 앱, `-RestartTimeoutSec`(기본 30초) 안에 끝나지 않는 앱은 그대로 두고 경고만 남깁니다. 실행 중이 아니었으면 새로 띄우지 않습니다. 앱은 창 닫기(종료 요청)에서 작업을 저장하고 끝나도록 만들어 두세요.
- 모든 명령에 `-Json`을 붙이면 UTF-8 JSON으로 결과를 냅니다.
- **폴더 권한**: 관리자가 실행하는 스크립트와 그 스크립트가 검증·실행하는 파일을 일반 사용자가 바꿀 수 있으면 권한 상승 통로가 됩니다. `C:\` 바로 아래 새 폴더는 Windows 기본값으로 일반 사용자(Authenticated Users)가 수정할 수 있습니다.
  - 관리자 PowerShell에서 `install`·`apply`·`rollback`을 실행하면, 앱 루트를 관리자·SYSTEM만 쓸 수 있게 바꿉니다. 일반 사용자는 읽기·실행만 되고, `data\`만 수정할 수 있습니다. `logs\`·`run\`은 관리자·SYSTEM이 쓰므로 일반 사용자가 쓸 수 있으면 junction으로 그 쓰기를 다른 파일로 돌릴 수 있어 읽기만 둡니다. 그 뒤의 업데이트는 관리자 권한이 필요합니다.
  - 관리자가 아니면 바꾸지 않고, 루트를 다른 계정이 수정할 수 있다고 경고합니다. 사용자 프로필 아래 루트는 그 사용자의 앱으로 보고 건드리지 않습니다.
  - 키트 폴더를 다른 계정이 수정할 수 있으면 관리자 실행 때 경고합니다. 키트는 관리자만 쓸 수 있는 곳(예: `C:\Program Files\baro-kit`)에 두세요. USB(FAT·exFAT)처럼 권한이 없는 드라이브도 "누구나 수정 가능"으로 경고합니다. 멈추지는 않습니다. 대신 `install` 결과에 이 장비가 믿게 된 신뢰 키 ID가 나오니, 빌드 PC에서 만든 키트 README의 ID와 맞춰 보세요.
  - 권한을 강화하기 전 상태는 믿지 않습니다. 이미 설치된 루트의 권한을 이번에 처음 막았다면 다음을 합니다.
    - 모든 버전 폴더의 서명·해시·추가 파일을 검사하고, 다르면 멈춥니다(10).
    - `trust.json`에 키트에 없는 신뢰 키가 있으면 멈춥니다(18). 정상적인 키 교체로 추가한 키라면 `-Force`로 계속합니다.
    - 루트의 cmd와 키트 사본을 다시 씁니다.
  - 서비스가 등록된 것으로 보이는 루트를 다른 계정이 수정할 수 있으면 멈춥니다. `service install`을 다시 실행해 권한을 강화하세요.
  - 다른 사용자 프로필 아래의 루트를 관리자가 다루면 경고합니다.
  - 권한을 강화할 루트 안(루트 자신, 바로 아래, `data\` 바로 아래)에 junction·심볼릭 링크가 있으면 멈춥니다(20). 권한 설정이 링크 대상까지 바꾸기 때문입니다. 링크를 지우고(`rmdir`, 대상은 남음) 다시 실행하세요.
  - 앱 루트의 상위 폴더를 다른 계정이 이름 바꾸거나 지울 수 있으면(권한을 바꿀 수 있는 경우 포함) 경고합니다. `C:\` 바로 아래 새 폴더(예: `C:\apps`)가 그렇습니다. 그 폴더 이름을 바꾸고 같은 경로에 가짜 앱 폴더를 만들면 관리자가 그 파일을 실행하게 됩니다. 앱 루트는 `C:\ProgramData\<앱>`이나 `C:\Program Files\<앱>`에 두세요. 서비스·예약 작업·자동 업데이트 등록은 이 경우 거부합니다.
- `current.txt`·`pending.json`의 값은 경로가 되므로 버전 형식만 받습니다. 형식이 아니면 PowerShell 명령과 루트의 cmd(`launch.cmd`·`run.cmd` 등) 모두 실행하지 않고 17로 끝납니다.
- 버전은 뒤의 0을 무시하고 비교합니다(`1.2` = `1.2.0`). 표기만 다른 같은 버전은 apply가 거부합니다.

종료 코드: 0 성공, 2 인자, 10 해시, 11 서명, 12 다운그레이드, 13 헬스체크 실패(적용 안 함), 14 위험한 zip 항목, 15 다른 앱, 16 데이터 스키마 하향, 17 설치 상태, 18 신뢰 키 변경 거부, 19 서비스 시작·상태 확인 실패(가능하면 이전 버전으로 되돌림), 20 입출력, 30 다른 작업 실행 중, 40 PowerShell 언어 모드.

### 서명 키 교체

장비는 신뢰 키 목록(`<앱 루트>\baro\trust.json`)에 있는 키 중 하나로 서명된 패키지만 받습니다. 목록은 **지금 믿는 키로 서명한 "신뢰 키 변경 문서"로만** 바뀝니다. 장비에서 파일을 직접 고치지 않습니다.

```powershell
# 처음부터 예비 키를 함께 믿게 해 두기(권장): 평소 키 + 오프라인 보관 예비 키
baro apply-kit --pubkey release.pub.pem --pubkey backup.pub.pem --out kit

# 정기 교체: 새 키를 만들고, 지금 키로 "새 키 추가·옛 키 폐기" 문서에 서명
baro keygen --name release-2027 --out keys
baro trust --sign-key release.key.pem --add keys\release-2027.pub.pem --revoke release.pub.pem --out rotate-2027.trust.json

# 장비에 적용: 따로 적용하거나, 새 키로 서명한 다음 업데이트에 넣어 한 번에
baro-apply.cmd trust -Root C:\ProgramData\my-app -Package rotate-2027.trust.json
baro pack dist\baro\my-app-1.3.0 --trust rotate-2027.trust.json
```

- 문서마다 순번(`--seq`, 기본은 현재 시각)이 있고, 장비는 이미 적용한 순번 이하의 문서를 거부합니다(재전송 방지). 같은 문서를 다시 적용하면 아무것도 바뀌지 않습니다.
- 폐기한 키는 다시 추가할 수 없고, 모든 키를 폐기하는 문서는 거부합니다.
- 폐기한 키로 서명된 패키지는 받지 않고, 그 키로 서명된 버전으로는 롤백하지 않습니다.
- **정기 교체라면 폐기를 미루세요.** 새 키 추가 문서만 먼저 배포하고, 옛 키로 서명된 버전이 장비에서 정리된 뒤(기본 최근 3개 보관) 폐기 문서를 배포하면 그 사이 롤백 대상이 사라지지 않습니다. 위 예시처럼 추가와 폐기를 한 문서에 넣는 것은 유출됐을 때의 방법입니다.
- 업데이트 패키지에 넣은 키 변경 문서는 패키지 검증보다 먼저 적용되고, 그 패키지가 다운그레이드·헬스체크 실패 등으로 거부돼도 **적용된 채로 남습니다**. 문서 자체가 지금 믿는 키로 서명된 유효한 변경이기 때문입니다.
- **키가 유출되면**: 남은 키(예비 키)로 "유출된 키 폐기 + 새 키 추가" 문서에 서명해 배포합니다. 예비 키가 없으면 장비에 키트를 다시 들여놓아야 합니다.
- `baro keygen`·`apply-kit`·`status`가 키 ID(공개키 sha256 앞 16자)를 보여 줍니다.

**허용 목록(WDAC·AppLocker)·그룹 정책 환경**: PowerShell이 Constrained Language Mode면 스크립트가 바로 종료합니다(40). 실행 정책이 그룹 정책으로 `AllSigned`로 강제되면 `-ExecutionPolicy Bypass`가 통하지 않습니다. 두 경우 모두 `baro apply-kit --cert-thumbprint <코드 서명 인증서 지문>`으로 스크립트에 서명하고, 그 서명자를 허용 목록에서 허용해야 합니다.

## 서버 모드: 서비스·예약 작업

FastAPI·Django 같은 서버를 Windows PC·서버에 **부팅 때 자동으로 띄우고, 죽으면 다시 살리고, 업데이트 때 정상 종료 후 새 버전으로 재시작**합니다. 추가 실행 파일 없이 Windows 작업 스케줄러와 번들 안의 감독기(표준 라이브러리 Python)를 씁니다. 주기 학습 같은 예약 작업도 같은 방식입니다.

```toml
# FastAPI(uvicorn)
[tool.baro]
python = "3.14.10"
entry = "uvicorn.main:main"
args = ["myapi.app:app", "--host", "0.0.0.0", "--port", "8000"]
profile = "service"                       # 예약 작업은 "job"

[tool.baro.service]
health_url = "http://127.0.0.1:8000/health"   # 업데이트 뒤 이 주소가 200~399면 성공, 아니면 이전 버전으로 되돌림
# health_timeout = 60      health_status = [200, 399]
# stop_timeout = 20        # 정상 종료를 기다리는 시간. 넘으면 프로세스 트리를 끝냄
# restart = "always"       # "on-failure"면 종료 코드 0일 때 다시 띄우지 않음
# pre_start = ["mysite-manage", "migrate", "--noinput"]   # 시작 전(업데이트 땐 포인터 전환 전) 실행
# log_days = 14  log_part_mb = 20  log_day_mb = 200
```

장비(관리자 PowerShell):

```powershell
baro-apply.cmd install -Root C:\ProgramData\myapi -Package E:\myapi-1.0.0.zip
baro-apply.cmd service install -Root C:\ProgramData\myapi -FirewallPort 8000      # 등록 + 시작 + health 확인
baro-apply.cmd service status  -Root C:\ProgramData\myapi                         # 상태·최근 로그
baro-apply.cmd apply -Root C:\ProgramData\myapi -Package E:\myapi-1.1.0.zip       # 정지 → 전환 → 시작 → health
baro-apply.cmd schedule install -Root C:\ProgramData\train -Daily 02:00           # 예약 작업(profile = "job")
```

- **실행 계정**: 기본 `NetworkService`(네트워크에는 이 PC의 컴퓨터 계정으로 접근). `-Account LocalService | SYSTEM | <로컬 사용자>`(암호는 대화형 입력). 관리자 권한이 없으면 `-Account Interactive`(로그인한 사용자로, 로그인해 있는 동안만).
- **폴더 권한 강화**: 서비스 계정으로 등록하면 앱 루트를 관리자·SYSTEM만 쓸 수 있게 바꿉니다. 서비스 계정은 `data\`·`logs\`·`run\`만 쓸 수 있고, 일반 사용자는 이 세 폴더에 접근할 수 없습니다. 사용자 프로필 아래 루트는 거부합니다. 상위 폴더를 다른 계정이 이름 바꾸거나 지울 수 있어도 거부합니다(같은 경로에 가짜 앱 폴더를 만들 수 있음). `C:\ProgramData\<앱>`이나 `C:\Program Files\<앱>`에 두세요. 관리 명령(`run.cmd`)도 관리자 권한으로 실행하세요.
- **감시**: 부팅 시 + 5분마다 확인해서 감독기가 없으면 띄웁니다. 감독기는 서버가 죽으면 1초에서 60초까지 늘려 가며 다시 띄웁니다.
- **로그**: 서버의 stdout·stderr를 `logs\service-YYYYMMDD.NNNN.log`에 남깁니다. 하루 총량 상한을 넘으면 가장 오래된 조각부터 지웁니다. 앱 로그는 stdout으로 내보내세요(Windows에서 `TimedRotatingFileHandler`는 파일 이름 바꾸기에서 충돌합니다).
- **`pre_start`의 권한**: `pre_start`(예: `migrate`)는 실제 `data\`를 다뤄야 해서 관리자 권한으로 서비스 계정이 쓴 데이터를 읽습니다. 서비스 계정이 장악되면 그 데이터로 `pre_start`를 공격할 수 있다는 뜻이니, `pre_start`는 신뢰할 수 없는 입력을 다루는 코드로 보고 짧게 유지하세요.
- **업데이트**: 서비스가 등록된 루트에서는 apply·rollback이 정지 → `pre_start` → 전환 → 시작 → `health_url` 확인까지 합니다. 실패하면 이전 버전으로 되돌리고 19로 끝납니다. 데이터 스키마가 올라가는 업데이트는 DB가 이미 바뀌었을 수 있어 자동으로 되돌리지 않습니다. `-NoRestart`면 서비스를 건드리지 않습니다.
- **정상 종료**: 감독기가 서버의 메인 스레드에 SIGINT를 보냅니다. uvicorn·waitress는 1초 안팎에 정상 종료됩니다. 서비스에서는 `--reload`, `--workers 2` 이상, Django `runserver`를 쓰지 마세요(빌드 경고).
- **Django**: DB·`MEDIA_ROOT`는 `BARO_DATA_DIR` 아래로, 서버는 waitress로(예: 앱에 `serve()`를 두고 `waitress.serve(application, ...)`), `ALLOWED_HOSTS`에 `127.0.0.1`, 정적 파일은 빌드 전에 `collectstatic`해서 whitenoise로 서빙, `migrate`는 `pre_start`로.
- **보안 제품**: 시작 시 실행되는 예약 작업은 EDR이 지속성 기법으로 경보할 수 있습니다. 보안팀에 작업 이름(`\baro\<앱>-<해시>`)을 알려 두세요.

## 자동 업데이트: 사내 공유 폴더(채널)

PC마다 USB로 패키지를 들고 가는 대신, 사내 공유 폴더에 **게시**하면 각 PC가 정해진 시간에 스스로 받아 적용합니다. 원격 명령이나 정책 배포 같은 MDM 기능은 없습니다. 공장 PC에 밖에서 들어오는 제어 통로를 열지 않습니다.

빌드 PC:

```powershell
baro pack dist\baro\my-app-1.2.0
baro publish dist\baro\my-app-1.2.0.zip --channel \\nas\baro\my-app\all --sign-key C:\keys\baro-release.key.pem
```

장비(관리자 PowerShell, 한 번):

```powershell
& "$kit\baro-apply.cmd" update install -Root C:\ProgramData\my-app -Channel \\nas\baro\my-app\all -Daily 02:00 -Window 02:00-05:00 [-ReportTo \\nas\baro\status]
& "$kit\baro-apply.cmd" update run    -Root C:\ProgramData\my-app   # 지금 확인
& "$kit\baro-apply.cmd" update status -Root C:\ProgramData\my-app   # pause | resume | uninstall
```

- **채널 인덱스만 따릅니다.**
  - `baro publish`는 패키지를 채널 폴더에 올린 뒤, 서명된 인덱스(`<앱>.channel.json`: 버전, 파일, sha256, 크기, 순번)를 씁니다.
  - 장비는 이 장비가 믿는 키로 인덱스 서명을 확인하고, 인덱스가 가리키는 파일만 받습니다. 받은 파일은 sha256과 크기를 대조하고, 적용 때 패키지 서명을 다시 검사합니다. 그래서 공유 폴더 자체는 믿지 않아도 됩니다.
  - 공유에 zip만 올려서는 배포되지 않습니다.
  - 이미 본 순번보다 낮은 인덱스는 무시합니다. 그래서 철회한 옛 버전을 누가 다시 올려 둬도 받지 않습니다. 같은 순번인데 다른 패키지를 가리키는 인덱스는 받지 않고 실패(15)로 알립니다.
  - 인덱스에는 채널 이름(채널 폴더 이름, 예: `all`)이 서명돼 들어갑니다. 장비는 자기 채널 폴더 이름과 다르면 받지 않습니다(15). 그래서 `pilot` 인덱스를 `all` 폴더로 복사해 운영 PC 전체에 내보낼 수 없습니다. 링마다 채널 폴더 이름을 다르게 두세요.
  - 채널의 기존 인덱스가 깨져 있으면 `baro publish`는 덮어쓰지 않고 멈춥니다(더 큰 순번이 있었다면 장비가 새 인덱스를 무시하게 되므로).
- **링(시범 → 전체)**: 채널 폴더를 나눕니다(예: `...\my-app\pilot`, `...\my-app\all`). 시범 PC만 `pilot`을 구독하게 하고, 문제가 없으면 같은 패키지를 `all`에 publish합니다.
- **언제 적용하나**
  - `-Daily`·`-EveryMinutes`로 확인 주기를 정합니다. 여러 PC가 NAS에 한꺼번에 몰리지 않게 최대 10분까지 무작위로 늦춥니다.
  - `-Window HH:mm-HH:mm` 밖에서는 내려받기만 하고 적용은 그 시간대에 합니다. 서비스 루트는 업데이트 때 서비스를 재시작하므로 라인 비가동 시간대를 지정하세요.
  - 적용 자체는 `apply`와 같습니다. 서명, 해시, 버전, 헬스체크를 거치고, 서비스 루트는 재시작 후 `health_url`까지 확인합니다. 실패하면 이전 버전으로 되돌립니다.
- **사람이 처리하게 남기는 것**
  - 패키지에 신뢰 키 변경 문서가 들어 있으면 무인 적용하지 않습니다(18). 키 하나가 유출됐을 때 공장 전체의 신뢰 키가 한 번에 바뀌지 않게 하기 위해서입니다. `update install -AllowTrustChange`로 허용할 수 있습니다.
  - 데이터 스키마가 올라가는 업데이트도 무인 적용하지 않습니다(16). `-AllowSchemaUp`으로 허용할 수 있습니다.
  - 두 경우 모두 `update status`와 상태 보고에 "수동 조치 필요"로 표시합니다.
- **실패와 보류**
  - 서명이 틀렸거나 다운그레이드인 패키지는 같은 순번으로는 다시 시도하지 않습니다.
  - 헬스체크 실패(13)나 서비스 상태 확인 실패(19)는 30분, 1시간, 2시간 간격으로 3회까지 다시 시도합니다. 그 뒤로는 새로 publish하거나 사람이 `apply`할 때까지 기다립니다.
  - 받기 실패, 받은 파일의 해시 불일치, 디스크 공간 부족처럼 환경 때문인 실패는 횟수 제한 없이 간격을 늘려(최대 24시간) 계속 시도합니다. 공유가 잠시 끊겼다고 업데이트가 멈추지 않게 하기 위해서입니다.
  - 사람이 `rollback`하면 되돌린 버전은 보류해서 다시 올리지 않습니다. 더 높은 버전이 게시되면 그것을 받습니다.
- **실행 계정**: SYSTEM입니다. 작업은 원래 키트 폴더가 아니라 강화된 앱 루트 안의 키트 사본을 실행합니다.
  - 루트가 강화되지 않았거나, 상위 폴더를 다른 계정이 이름 바꿀 수 있으면 등록을 거부합니다.
  - 키트(검증기) 자체는 자동으로 바뀌지 않습니다. 새 키트는 사람이 들여놓고, 그 키트로 `apply`나 `update install`을 하면 루트 사본이 갱신됩니다.
- **공유 폴더 접근**
  - 도메인 환경에서는 SYSTEM이 그 PC의 컴퓨터 계정으로 접근합니다. 공유에 컴퓨터 계정(또는 그 그룹)의 읽기 권한을 주세요.
  - 워크그룹 NAS면 `-SourceCredential`로 계정을 입력합니다. 이 계정 정보는 처음부터 이 PC의 관리자·SYSTEM만 읽을 수 있게 만든 파일에 암호화해 두고, 확인할 때만 연결했다가 끊습니다. 최신 Windows는 게스트·익명 공유 접근을 기본으로 막으므로 이 방법을 쓰세요.
  - 같은 계정으로 `-ReportTo` 공유에도 연결합니다. 그 계정에는 채널 폴더 읽기와 보고 폴더 쓰기 권한만 주세요.
- **GUI 앱**: SYSTEM 작업은 사용자 화면의 앱을 재시작할 수 없습니다. 새 버전은 다음 실행부터 적용되고, 상태 보고에 "재시작 대기"로 나옵니다.
- **상태 보기**: `-ReportTo` 폴더에 PC마다 상태 파일이 쌓입니다.
  - 빌드 PC에서 `baro fleet \\nas\baro\status --channel \\nas\baro\my-app\all --pubkey release.pub.pem`을 실행하면, PC별 버전과 함께 다음 표시를 볼 수 있습니다: 실패, 수동 조치, 채널보다 뒤처짐, 오래됨(보고 없음), 재시작 대기.
  - 보고는 정보용입니다. 위조돼도 장비 동작에는 영향이 없고, "뒤처짐"은 보고끼리가 아니라 서명된 채널 인덱스를 기준으로 판단합니다. `--pubkey`(장비 키트와 같은 공개키)를 주지 않으면 인덱스 안의 서명 키로만 확인하므로, 공유에 쓸 수 있는 사람이 자기 키로 만든 인덱스로 이 판단을 흐릴 수 있습니다(경고가 나옵니다).

## 설계 원칙 (요약)

- **현장 PC에 전역 설치 없음.** Python, 패키지, VC++ 런타임이 모두 번들 안에 있습니다.
- **번들은 baro 없이도 실행됩니다.** 평범한 폴더와 `python.exe`입니다.
- **기본으로 네트워크 접속 없음.** 런타임·패키지 다운로드는 빌드 PC에서만 합니다.
- **표준 그대로.** `pyproject.toml`과 `uv.lock`을 씁니다. 새 설정 언어는 없습니다.
- **릴리스 서명 키는 사람이 보관합니다.** 빌드·검증은 자동화해도, 출고 서명은 사람이 합니다.

## 알아 둘 제약

- **휠만 설치합니다.** 소스(sdist)만 있는 패키지가 `uv.lock`에 있으면 빌드 시작 시점에 목록을 보여 주고 멈춥니다.
- **GPU 드라이버는 대상 PC 전제조건입니다.** CUDA 라이브러리(cuDNN·cuBLAS 등)는 휠과 함께 번들에 들어가지만, `nvcuda.dll`은 NVIDIA 드라이버 구성요소라 넣지 않습니다. 쓰는 CUDA 버전을 지원하는 드라이버가 필요합니다.
- **GUI 툴킷.** PySide6·PyQt6·PyQt5·tkinter·customtkinter를 확인했습니다(창 표시, 한글 렌더링, 이미지 플러그인, 한글·공백 경로로 옮긴 번들). 툴킷마다 알아 둘 것:
  - **PyQt5**: 최신 `PyQt5-Qt5`에는 Windows 휠이 없습니다(5.15.2가 마지막). `uv.lock`은 모든 OS에 같은 버전을 고르므로 `pyproject.toml`에 아래를 넣고 `uv lock`을 하세요. 빠뜨리면 빌드가 이 해결책을 알려 주고 멈춥니다.
    ```toml
    [tool.uv]
    required-environments = ["sys_platform == 'win32' and platform_machine == 'AMD64'"]
    ```
  - **PySide6 크기**: `PySide6`는 WebEngine 등 부가 모듈까지 받아 번들이 약 680MB입니다. 위젯만 쓰면 `PySide6-Essentials`로 바꾸세요.
  - **Qt 5(PyQt5·PySide2)를 한글 경로에 두면** Qt가 자기 위치를 깨뜨려 "no Qt platform plugin" 오류 창에서 멈춥니다. baro 진입점이 그럴 때만 `QT_PLUGIN_PATH`를 지정해 피합니다. Qt 6은 해당하지 않습니다. PyQt5는 GPL 또는 유료 상용 라이선스이니, 사내 배포가 아니면 LGPL인 PySide6를 검토하세요.
  - **tkinter**는 embeddable 런타임에 없어서 필요할 때 python.org 정식 배포 zip(`python-<버전>-amd64.zip`, 약 33MB, 캐시)에서 가져옵니다. 번들은 3~8MB 커집니다. 오프라인 빌드는 그 zip을 `--python-full-zip`으로 지정하세요. Matplotlib의 TkAgg처럼 실행 중에 고르는 경우는 감지하지 못하니 `tkinter = true`로 두세요.
- **embeddable에 없는 표준 모듈**: venv·ensurepip·idlelib는 넣지 않습니다.
- **알 수 없는 인코딩 오류(`UnicodeDecodeError: 'cp949'`)**: 인코딩을 지정하지 않고 파일을 여는 패키지는 한국어 Windows에서 cp949로 읽다가 깨집니다(예: Airflow는 `import`부터 실패). `[tool.baro] utf8_mode = true`로 두면 baro가 번들 python을 실행하는 모든 곳(launch.cmd, 장비의 run.cmd, 서비스·예약 작업, 헬스체크, `pre_start`)에서 UTF-8 모드로 실행합니다. 빌드의 스모크 테스트도 같은 조건으로 돌고, 이 오류로 실패하면 이 설정을 알려 줍니다. multiprocessing 자식에는 자동으로 이어지지만, 앱이 `sys.executable`로 직접 띄우는 하위 프로세스에는 `-X utf8`을 직접 넘겨야 합니다. Python 3.15부터는 UTF-8 모드가 기본값입니다.
- **`.pth`의 import 줄**(예: pywin32의 `import pywin32_bootstrap`)은 baro 진입점과 multiprocessing 자식에서 실행됩니다. 앱이 `sys.executable`로 직접 띄우는 하위 프로세스에서는 실행되지 않으므로, pywin32라면 거기서 `pywintypes`를 먼저 import하세요. 빌드 경고로 알려 줍니다.

## 아직 안 되는 것

- 서명된 런처 exe (지금은 `launch.cmd`)
- 차분 업데이트 패키지 (지금은 전체 패키지)
- 허용 목록 제품별 import 형식 (AhnLab EPS, TXOne, WDAC 등)
- Windows 서비스 관리자(services.msc)에 보이는 진짜 서비스 (지금은 작업 스케줄러 + 감독기)
- 리눅스 장비, Windows 외 빌드 호스트

## 라이선스

[MIT](https://github.com/cpprhtn/baro/blob/main/LICENSE)
