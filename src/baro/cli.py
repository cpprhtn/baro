"""baro CLI. 모든 명령은 --json(기계용 출력)과 고정 종료 코드를 지원한다."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, manifest, signing
from .errors import EXIT_CODES, BaroError


def _out(args, data: dict, human: list[str]) -> None:
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
    else:
        print("\n".join(human))


def cmd_build(args) -> int:
    from .build import build
    log = (lambda *_: None) if args.json else (lambda s: print(s, flush=True))
    r = build(Path(args.project), out_dir=Path(args.out) if args.out else None,
              python_zip=Path(args.python_zip) if args.python_zip else None,
              python_full_zip=Path(args.python_full_zip) if args.python_full_zip else None,
              sign_key=Path(args.sign_key) if args.sign_key else None,
              allow_unsigned_runtime=args.allow_unsigned_runtime, strict_deps=args.strict_deps,
              skip_allowlist=args.no_allowlist, log=log)
    human = ["", f"완료: {r['bundle']}",
             f"  파일 {r['files']}개, {r['size_mb']}MB, {r['elapsed_sec']}초, 서명 {'있음' if r['signed'] else '없음(개발용)'}",
             f"  런타임 서명: {r['runtime']['signed_valid']}/{r['runtime']['pe_files']} 유효 {r['runtime']['signers']}",
             f"  정리: {r['pruned']}",
             f"  번들 밖 DLL: {r['deps']['counts']}",
             f"  장비 앱 루트 경로 한도: {r['apply_root_max_len']}자 (가장 긴 파일 경로 {r['longest_path']}자)"]
    if r.get("vc_runtime"):
        vc = r["vc_runtime"]
        human.append(f"  VC++ 런타임 app-local: {', '.join(c['file'] for c in vc['copied'])} ({vc['vcruntime_after']})"
                     + (f", vcruntime {vc['vcruntime_before']} → {vc['vcruntime_after']} 교체" if vc["replaced_vcruntime"] else ""))
    if r.get("tkinter"):
        t = r["tkinter"]
        human.append(f"  tkinter: {t['tcl_version']} 포함({t['reason']}), 파일 {t['files']}개, {t['size_mb']}MB")
    if r["allowlist"]:
        a = r["allowlist"]
        human.append(f"  허용 목록: PE {a['pe_files']}개 = 게시자 규칙 {a['publisher_rule']} + 해시 규칙 {a['hash_rule']}  ({a['csv']})")
    for w in r["warnings"]:
        human.append(f"  경고[{w['kind']}]: {w['message']}")
        if w.get("detail"):
            human.append("      " + str(w["detail"]).replace("\n", "\n      "))
        if w.get("hint"):
            human.append(f"      해결: {w['hint']}")
    human.append(f"  리포트: {Path(r['sidecar']) / 'build-report.json'}")
    _out(args, r, human)
    return 0


def cmd_verify(args) -> int:
    b = Path(args.bundle).resolve()
    if not (b / "manifest.json").exists():
        raise BaroError("verify", f"manifest.json이 없습니다: {b}")
    r = manifest.verify_bundle(b)
    code = 0 if r["ok"] else EXIT_CODES["verify"]
    sig_path = b / "manifest.sig"
    if args.pubkey:
        if not sig_path.exists():
            r["signature"] = "missing"
            code = code or EXIT_CODES["signature"]
        else:
            ok = signing.verify((b / "manifest.json").read_bytes(), sig_path.read_text(encoding="ascii"), Path(args.pubkey))
            r["signature"] = "valid" if ok else "invalid"
            if not ok:
                code = code or EXIT_CODES["signature"]
    else:
        r["signature"] = "not_checked" if sig_path.exists() else "unsigned"
    r["exit_code"] = code
    human = [f"verify {r['app_id']} {r['version']}: {'OK' if code == 0 else 'FAIL'} (파일 {r['files']}개, 서명 {r['signature']})"]
    for k in ("missing", "changed", "extra"):
        if r[k]:
            human.append(f"  {k} {len(r[k])}: " + ", ".join(r[k][:10]) + (" ..." if len(r[k]) > 10 else ""))
    _out(args, r, human)
    return code


def cmd_pack(args) -> int:
    from .pack import pack
    r = pack(Path(args.bundle), Path(args.out) if args.out else None, Path(args.pubkey) if args.pubkey else None,
             trust_file=Path(args.trust) if args.trust else None)
    human = [f"패키지: {r['package']}", f"  {r['app_id']} {r['version']}, 파일 {r['files']}개, {r['size_mb']}MB",
             f"  sha256 {r['sha256']}"]
    if r["trust"]:
        t = r["trust"]
        human.append(f"  신뢰 키 변경 문서 포함: seq {t['seq']}, 서명 {t['signer']}, 추가 {t['add']}, 폐기 {t['revoke']}")
    _out(args, r, human)
    return 0


def cmd_apply_kit(args) -> int:
    from .applykit import make_kit
    r = make_kit([Path(p) for p in args.pubkey], Path(args.out), cert_thumbprint=args.cert_thumbprint,
                 timestamp_url=args.timestamp_url)
    _out(args, r, [f"apply 키트: {r['kit']}", f"  파일: {', '.join(r['files'])}",
                   f"  신뢰 키 ID: {', '.join(r['key_ids'])}", f"  스크립트 서명: {r['script_signature']}",
                   "  이 폴더를 장비의 신뢰할 수 있는 위치에 한 번 복사하세요. 사용법은 README.txt."])
    return 0


def cmd_keygen(args) -> int:
    r = signing.keygen(Path(args.out), args.name, password=args.password)
    _out(args, r, [f"개인키: {r['private_key']}" + (" (암호로 보호됨)" if r["encrypted"] else " (암호 없음: --password 권장)")
                   + "  ← 사람이 보관(하드웨어 토큰 권장). 저장소·AI 도구에 넣지 마세요.",
                   f"공개키(PEM): {r['public_pem']}", f"공개키(CNG blob, PowerShell apply용): {r['public_cng_blob']}",
                   f"키 ID: {r['key_id']}"])
    return 0


def cmd_trust(args) -> int:
    from .trust import make_statement
    r = make_statement(Path(args.sign_key), Path(args.out), add=[Path(p) for p in args.add or []],
                       revoke=args.revoke or [], app_id=args.app_id, seq=args.seq, note=args.note or "")
    _out(args, r, [f"신뢰 키 변경 문서: {r['file']}",
                   f"  서명 키 {r['signer']}, seq {r['seq']}, 대상 앱 {r['app_id']}",
                   f"  추가 {r['add'] or '-'} / 폐기 {r['revoke'] or '-'}",
                   "  장비 적용: baro-apply.cmd trust -Root <앱 루트> -Package <이 파일>",
                   "  또는 다음 업데이트에 넣기: baro pack <번들> --trust <이 파일>"])
    return 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="baro", description="폐쇄망·내부망 Windows PC용 Python 앱 번들 도구")
    ap.add_argument("--version", action="version", version=f"baro {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="pyproject.toml + uv.lock → 폴더 번들")
    b.add_argument("project", nargs="?", default=".")
    b.add_argument("--out", help="출력 폴더(기본: <project>/dist/baro)")
    b.add_argument("--python-zip", help="미리 받은 python.org embeddable zip(오프라인 빌드)")
    b.add_argument("--python-full-zip", help="미리 받은 python.org 정식 배포 zip(python-<버전>-amd64.zip). tkinter를 넣을 때 오프라인 빌드용")
    b.add_argument("--sign-key", help="ECDSA P-256 개인키(PEM). 없으면 서명 없는 개발용 빌드")
    b.add_argument("--allow-unsigned-runtime", action="store_true", help="런타임 서명 검증 실패를 무시")
    b.add_argument("--strict-deps", action="store_true", help="VC++ 런타임 누락을 오류로 처리")
    b.add_argument("--no-allowlist", action="store_true", help="허용 목록 목록 생성 생략")
    b.set_defaults(func=cmd_build)

    v = sub.add_parser("verify", help="번들이 매니페스트와 일치하는지(무결성·서명)")
    v.add_argument("bundle")
    v.add_argument("--pubkey", help="공개키 PEM. 주면 manifest.sig도 검증")
    v.set_defaults(func=cmd_verify)

    pk = sub.add_parser("pack", help="서명된 번들 → 업데이트 패키지(zip)")
    pk.add_argument("bundle")
    pk.add_argument("--out", help="출력 폴더(기본: 번들 옆)")
    pk.add_argument("--pubkey", help="공개키 PEM. 주면 서명이 맞는지 먼저 확인")
    pk.add_argument("--trust", help="함께 넣을 신뢰 키 변경 문서(baro trust 결과). 장비가 apply 때 먼저 적용")
    pk.set_defaults(func=cmd_pack)

    ak = sub.add_parser("apply-kit", help="장비에 한 번 설치할 apply 키트(스크립트 + 공개키) 생성")
    ak.add_argument("--pubkey", required=True, action="append",
                    help="장비가 믿을 공개키 PEM(baro keygen의 .pub.pem). 여러 번 지정 가능(평소 키 + 오프라인 예비 키 권장)")
    ak.add_argument("--out", required=True, help="출력 폴더(비어 있어야 함)")
    ak.add_argument("--cert-thumbprint", help="apply 스크립트에 Authenticode 서명할 코드 서명 인증서 지문")
    ak.add_argument("--timestamp-url", help="Authenticode 타임스탬프 서버 URL")
    ak.set_defaults(func=cmd_apply_kit)

    k = sub.add_parser("keygen", help="릴리스 서명 키 쌍 생성(ECDSA P-256)")
    k.add_argument("--out", default=".")
    k.add_argument("--name", default="baro-release")
    k.add_argument("--password", action="store_true",
                   help="개인키를 암호로 보호(입력 프롬프트, 자동화는 환경변수 BARO_KEY_PASSWORD). 서명할 때 암호를 묻는다")
    k.set_defaults(func=cmd_keygen)

    t = sub.add_parser("trust", help="신뢰 키 변경 문서(키 추가·폐기) 생성. 장비가 지금 믿는 키로 서명")
    t.add_argument("--sign-key", required=True, help="장비가 지금 믿는 키의 개인키 PEM")
    t.add_argument("--add", action="append", help="추가할 공개키 .pub.pem (여러 번 가능)")
    t.add_argument("--revoke", action="append", help="폐기할 키: .pub.pem 경로 또는 16자리 키 ID (여러 번 가능)")
    t.add_argument("--app-id", default="*", help="적용 대상 앱 ID(기본 *: 이 키를 믿는 모든 앱 루트)")
    t.add_argument("--seq", type=int, help="순번(장비에 적용된 값보다 커야 함). 기본: 현재 Unix 시각")
    t.add_argument("--note", help="사람이 읽을 메모(예: 2027 정기 교체)")
    t.add_argument("--out", required=True, help="출력 파일(.trust.json)")
    t.set_defaults(func=cmd_trust)

    for p in (b, v, pk, ak, k, t):
        p.add_argument("--json", action="store_true", help="기계가 읽는 JSON 출력")
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except BaroError as e:
        if getattr(args, "json", False):
            print(json.dumps(e.to_dict(), ensure_ascii=False, indent=1))
        else:
            print(f"오류[{e.kind}]: {e.message}", file=sys.stderr)
            if e.hint:
                print(f"  해결: {e.hint}", file=sys.stderr)
            if e.detail:
                print("  상세:\n    " + e.detail.strip().replace("\n", "\n    "), file=sys.stderr)
        return e.exit_code


if __name__ == "__main__":
    sys.exit(main())
