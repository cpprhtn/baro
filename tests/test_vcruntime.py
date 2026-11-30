"""VC++ app-local 번들 규칙과 경로 길이·설정 검증."""
import shutil
import sys
from pathlib import Path

import pytest

from baro import vcruntime
from baro.config import load_config
from baro.errors import BaroError

SYS32 = Path(r"C:\Windows\System32")
needs_vc = pytest.mark.skipif(sys.platform != "win32" or not (SYS32 / "msvcp140.dll").exists(),
                              reason="Windows + 빌드 PC VC++ 재배포 필요")


def _fake_runtime(tmp_path: Path, vcrt_src: Path) -> Path:
    b = tmp_path / "bundle"
    (b / "runtime").mkdir(parents=True)
    for n in ("vcruntime140.dll", "vcruntime140_1.dll"):
        shutil.copy2(vcrt_src, b / "runtime" / n)
    return b


@needs_vc
def test_bundles_core_set_and_aligns_vcruntime(tmp_path):
    # 아주 오래된 vcruntime을 흉내 낼 수 없으니, System32 것을 그대로 두면 "교체 없음"이어야 한다
    b = _fake_runtime(tmp_path, SYS32 / "vcruntime140.dll")
    r = vcruntime.bundle_vc_runtime(b, {"msvcp140.dll": {"importers": 1, "sample": ["x.dll"]}})
    names = {c["file"] for c in r["copied"]}
    assert {"msvcp140.dll", "msvcp140_atomic_wait.dll", "vcruntime140_threads.dll"} <= names
    assert r["replaced_vcruntime"] is False
    assert all(c["signer"] in vcruntime.SIGNERS for c in r["copied"])
    assert all((b / "runtime" / c["file"]).exists() for c in r["copied"])


@needs_vc
def test_replaces_older_vcruntime(tmp_path, monkeypatch):
    b = _fake_runtime(tmp_path, SYS32 / "vcruntime140.dll")
    real = vcruntime.file_version
    monkeypatch.setattr(vcruntime, "file_version",
                        lambda p: (14, 0, 0, 0) if Path(p).parent.name == "runtime" and Path(p).name.startswith("vcruntime") else real(p))
    r = vcruntime.bundle_vc_runtime(b, {"msvcp140.dll": {}})
    assert r["replaced_vcruntime"] is True and r["vcruntime_before"] == "14.0.0.0"
    assert {"vcruntime140.dll", "vcruntime140_1.dll"} <= {c["file"] for c in r["copied"]}


@needs_vc
def test_missing_on_build_pc_is_error(tmp_path):
    b = _fake_runtime(tmp_path, SYS32 / "vcruntime140.dll")
    with pytest.raises(BaroError) as e:
        vcruntime.bundle_vc_runtime(b, {"vcomp140_nonexistent.dll": {}})
    assert e.value.kind == "deps"


def test_config_vc_runtime(tmp_path):
    base = '[project]\nname="demo"\nversion="1.0.0"\n[tool.baro]\npython="3.14.10"\nentry="demo:main"\nprofile="job"\n'
    (tmp_path / "pyproject.toml").write_text(base, encoding="utf-8")
    assert load_config(tmp_path).vc_runtime == "bundle"
    (tmp_path / "pyproject.toml").write_text(base + 'vc_runtime="system"\n', encoding="utf-8")
    assert load_config(tmp_path).vc_runtime == "system"
    (tmp_path / "pyproject.toml").write_text(base + 'vc_runtime="maybe"\n', encoding="utf-8")
    with pytest.raises(BaroError):
        load_config(tmp_path)
