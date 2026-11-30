"""VC++ app-local 번들 규칙과 설정 검증.

빌드 PC의 System32에 기대지 않도록 가짜 System32·버전·서명으로 시험한다
(CI 러너마다 VC++ 구성이 다르다). 실제 DLL 검증은 torch·TensorFlow 번들로 따로 했다.
"""
from pathlib import Path

import pytest

from baro import authenticode, vcruntime
from baro.config import load_config
from baro.errors import BaroError


def _setup(tmp_path, monkeypatch, versions: dict, signer="Microsoft Corporation"):
    """versions: {"sys/<name>" | "rt/<name>": (a,b,c,d)}. 해당 파일을 만들고 버전·서명을 흉내 낸다."""
    sys32 = tmp_path / "System32"
    rt = tmp_path / "bundle" / "runtime"
    sys32.mkdir()
    rt.mkdir(parents=True)
    table = {}
    for key, v in versions.items():
        where, name = key.split("/")
        p = (sys32 if where == "sys" else rt) / name
        p.write_bytes(f"{key}".encode())
        table[str(p).lower()] = v
    monkeypatch.setattr(vcruntime, "file_version", lambda p: table[str(p).lower()])
    monkeypatch.setattr(authenticode, "check",
                        lambda paths: {Path(p): authenticode.Signature("Valid", signer) for p in paths})
    return sys32, tmp_path / "bundle"


NEW, OLD = (14, 50, 0, 0), (14, 42, 0, 0)
CORE_NEW = {f"sys/{n}": NEW for n in vcruntime.CORE}


def test_copies_core_set_without_replacing_newer_bundle_vcruntime(tmp_path, monkeypatch):
    sys32, b = _setup(tmp_path, monkeypatch, {**CORE_NEW, "sys/vcruntime140.dll": NEW, "sys/vcruntime140_1.dll": NEW,
                                              "rt/vcruntime140.dll": (14, 51, 0, 0)})
    r = vcruntime.bundle_vc_runtime(b, {"msvcp140.dll": {}}, sys32=sys32)
    assert {c["file"] for c in r["copied"]} == set(vcruntime.CORE)
    assert r["replaced_vcruntime"] is False
    assert all((b / "runtime" / n).exists() for n in vcruntime.CORE)   # msvcp140_atomic_wait처럼 동적 로드 DLL 포함


def test_replaces_older_bundle_vcruntime(tmp_path, monkeypatch):
    sys32, b = _setup(tmp_path, monkeypatch, {**CORE_NEW, "sys/vcruntime140.dll": NEW, "sys/vcruntime140_1.dll": NEW,
                                              "rt/vcruntime140.dll": OLD})
    r = vcruntime.bundle_vc_runtime(b, {"msvcp140.dll": {}}, sys32=sys32)
    assert r["replaced_vcruntime"] is True
    assert (r["vcruntime_before"], r["vcruntime_after"]) == ("14.42.0.0", "14.50.0.0")
    assert {"vcruntime140.dll", "vcruntime140_1.dll"} <= {c["file"] for c in r["copied"]}


def test_msvcp_newer_than_final_vcruntime_is_error(tmp_path, monkeypatch):
    # System32의 vcruntime이 msvcp보다 오래된(섞인) 빌드 PC → 버전이 섞인 번들을 만들지 않는다
    sys32, b = _setup(tmp_path, monkeypatch, {**CORE_NEW, "sys/vcruntime140.dll": OLD, "rt/vcruntime140.dll": OLD})
    with pytest.raises(BaroError) as e:
        vcruntime.bundle_vc_runtime(b, {"msvcp140.dll": {}}, sys32=sys32)
    assert e.value.kind == "deps"


def test_missing_on_build_pc_is_error(tmp_path, monkeypatch):
    sys32, b = _setup(tmp_path, monkeypatch, {**CORE_NEW, "rt/vcruntime140.dll": NEW})
    with pytest.raises(BaroError) as e:
        vcruntime.bundle_vc_runtime(b, {"mfc140u.dll": {}}, sys32=sys32)
    assert "mfc140u.dll" in e.value.message


def test_non_microsoft_signature_is_error(tmp_path, monkeypatch):
    sys32, b = _setup(tmp_path, monkeypatch, {**CORE_NEW, "rt/vcruntime140.dll": NEW}, signer="Evil Corp")
    with pytest.raises(BaroError) as e:
        vcruntime.bundle_vc_runtime(b, {"msvcp140.dll": {}}, sys32=sys32)
    assert "서명" in e.value.message
    assert not (b / "runtime" / "msvcp140.dll").exists()


def test_config_vc_runtime(tmp_path):
    base = '[project]\nname="demo"\nversion="1.0.0"\n[tool.baro]\npython="3.14.10"\nentry="demo:main"\nprofile="job"\n'
    (tmp_path / "pyproject.toml").write_text(base, encoding="utf-8")
    assert load_config(tmp_path).vc_runtime == "bundle"
    (tmp_path / "pyproject.toml").write_text(base + 'vc_runtime="system"\n', encoding="utf-8")
    assert load_config(tmp_path).vc_runtime == "system"
    (tmp_path / "pyproject.toml").write_text(base + 'vc_runtime="maybe"\n', encoding="utf-8")
    with pytest.raises(BaroError):
        load_config(tmp_path)
