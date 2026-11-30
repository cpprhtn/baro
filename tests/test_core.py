"""빌드 전체(네트워크·Windows 필요) 없이 돌릴 수 있는 단위 테스트."""
import json
from pathlib import Path

import pytest

from baro import manifest, signing
from baro.config import load_config
from baro.errors import BaroError

GOOD = """
[project]
name = "demo"
version = "1.2.3"
[tool.baro]
python = "3.14.10"
entry = "demo.app:main"
profile = "job"
"""


def write(tmp: Path, text: str) -> Path:
    (tmp / "pyproject.toml").write_text(text, encoding="utf-8")
    return tmp


def test_config_ok(tmp_path):
    c = load_config(write(tmp_path, GOOD))
    assert (c.app_id, c.python_tag, c.entry_module, c.entry_func) == ("demo", "314", "demo.app", "main")


@pytest.mark.parametrize("bad, kind_word", [
    (GOOD.replace('python = "3.14.10"', 'python = "3.14"'), "python"),
    (GOOD.replace('profile = "job"', 'profile = "auto"'), "profile"),
    (GOOD.replace('entry = "demo.app:main"', 'entry = "demo app"'), "entry"),
    (GOOD.split("[tool.baro]")[0], "[tool.baro]"),
])
def test_config_errors_have_hints(tmp_path, bad, kind_word):
    with pytest.raises(BaroError) as e:
        load_config(write(tmp_path, bad))
    assert e.value.kind == "config" and e.value.exit_code == 2
    assert kind_word in e.value.message and e.value.hint


def test_sign_verify_roundtrip_and_tamper(tmp_path):
    keys = signing.keygen(tmp_path)
    data = b'{"version": "1.0.0"}'
    sig = signing.sign(data, Path(keys["private_key"]))
    assert signing.verify(data, sig, Path(keys["public_pem"]))
    assert not signing.verify(data + b" ", sig, Path(keys["public_pem"]))
    with pytest.raises(BaroError):
        signing.keygen(tmp_path)  # 기존 키를 덮어쓰지 않는다


def test_cng_blob_format(tmp_path):
    import base64
    keys = signing.keygen(tmp_path)
    blob = base64.b64decode(Path(keys["public_cng_blob"]).read_text())
    assert blob[:4] == b"ECS1" and int.from_bytes(blob[4:8], "little") == 32 and len(blob) == 72


def test_verify_bundle_detects_changes(tmp_path):
    b = tmp_path / "bundle"
    (b / "app").mkdir(parents=True)
    (b / "app" / "a.py").write_text("x = 1\n")
    (b / "runtime.bin").write_bytes(b"\x00" * 10)
    m = {"app_id": "demo", "version": "1", "files": {k: v["sha256"] for k, v in manifest.collect_files(b).items()}}
    manifest.write_manifest(b, m)
    assert manifest.verify_bundle(b)["ok"]
    (b / "app" / "a.py").write_text("x = 2\n")
    (b / "app" / "__pycache__").mkdir()
    (b / "app" / "__pycache__" / "a.pyc").write_bytes(b"1")
    (b / "runtime.bin").unlink()
    r = manifest.verify_bundle(b)
    assert r["changed"] == ["app/a.py"] and r["missing"] == ["runtime.bin"]
    assert r["extra"] == ["app/__pycache__/a.pyc"] and not r["ok"]


def test_manifest_is_compatible_with_ps_apply_script(tmp_path):
    """PowerShell apply 스크립트는 manifest.json의 files를 {경로: sha256}로 읽는다."""
    b = tmp_path / "bundle"
    b.mkdir()
    (b / "f.txt").write_text("hi")
    data = manifest.manifest_bytes({"version": "1.0.0", "files": {"f.txt": "ab"}})
    assert json.loads(data)["files"] == {"f.txt": "ab"}
