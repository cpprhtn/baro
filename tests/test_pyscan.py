"""번들 안 Python 쪽 검사(.pth 처리, sdist 전용 패키지, 앱 코드의 표준 모듈 import)."""
from pathlib import Path

from baro import pyscan, runtime
from baro.install import sdist_only_packages


def test_scan_pth_paths_imports_and_rejects(tmp_path):
    sp = tmp_path / "site-packages"
    for d in ("win32/lib", "pythonwin"):
        (sp / d).mkdir(parents=True)
    (sp / "pywin32.pth").write_text(
        "# comment\nwin32\nwin32\\lib\npythonwin\n\nimport pywin32_bootstrap\n", encoding="utf-8")
    (sp / "bad.pth").write_text("..\\..\\outside\nmissing_dir\nC:\\Windows\n", encoding="utf-8")
    r = pyscan.scan_pth(sp)
    assert r["paths"] == ["win32", "win32/lib", "pythonwin"]
    assert r["imports"] == [{"file": "pywin32.pth", "line": "import pywin32_bootstrap"}]
    assert {x["line"] for x in r["rejected"]} == {"..\\..\\outside", "missing_dir", "C:\\Windows"}


def test_write_pth_never_enables_site(tmp_path):
    runtime.write_pth(tmp_path, "314", ["win32", "win32/lib"])
    lines = (tmp_path / "python314._pth").read_text(encoding="utf-8").splitlines()
    assert lines == ["python314.zip", ".", "..\\site-packages", "..\\app",
                     "..\\site-packages\\win32", "..\\site-packages\\win32\\lib"]
    assert not any(l.startswith("import") for l in lines)  # 사용자 site 차단


def test_sdist_only_packages(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text('''version = 1
[[package]]
name = "app"
version = "1.0.0"
source = { editable = "." }

[[package]]
name = "docopt"
version = "0.6.2"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://x/docopt-0.6.2.tar.gz", hash = "sha256:00" }

[[package]]
name = "six"
version = "1.17.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://x/six.tar.gz", hash = "sha256:00" }
wheels = [{ url = "https://x/six-1.17.0-py2.py3-none-any.whl", hash = "sha256:00" }]
''', encoding="utf-8")
    assert sdist_only_packages(lock) == ["docopt==0.6.2"]


def test_imported_top_modules(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("import os.path\nfrom tkinter import ttk\nfrom . import x\n\ndef f():\n    import venv\n", encoding="utf-8")
    found = pyscan.imported_top_modules([f])
    assert set(found) == {"os", "tkinter", "venv"}
