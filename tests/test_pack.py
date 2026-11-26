import io
import json
import tarfile

import pytest

from snapshotkit.pack import PackError, build_pack, matches, parse_config
from snapshotkit.tarball import Entry, write_normalized_targz

CONFIG = b"include:\n  - docs/support/\n  - api/openapi.yaml\n  - runbooks/*.md\n"
CDX = {"bomFormat": "CycloneDX", "specVersion": "1.5", "components": []}


def _source(tmp_path, files: dict[str, bytes], links: dict[str, str] | None = None):
    entries = [Entry(p, 0o644, d) for p, d in files.items()]
    entries += [Entry(p, 0o755, None, t) for p, t in (links or {}).items()]
    out = tmp_path / "source.tar.gz"
    write_normalized_targz(entries, out)
    return out


def _names(path):
    with tarfile.open(path, "r:gz") as t:
        return sorted(m.name for m in t)


def _repo(**extra):
    files = {
        "support-pack.yml": CONFIG,
        "src/app.py": b"print(1)\n",
        "docs/support/errors.md": b"# Errors\n",
        "docs/support/config/reference.yaml": b"timeout: 30\n",
        "docs/design.md": b"not listed\n",
        "api/openapi.yaml": b"openapi: 3.1.0\n",
        "runbooks/restart.md": b"restart it\n",
        "runbooks/notes.txt": b"not matched by *.md\n",
    }
    files.update(extra)
    return files


def test_selects_only_listed_documents(tmp_path):
    out = tmp_path / "pack.tar.gz"
    stats = build_pack(_source(tmp_path, _repo()), out)
    expected = [
        "api/openapi.yaml",
        "docs/support/config/reference.yaml",
        "docs/support/errors.md",
        "runbooks/restart.md",
    ]
    assert _names(out) == expected and stats.files == expected and not stats.sbom


def test_source_code_never_selected_even_by_a_broad_glob(tmp_path):
    files = _repo(**{"support-pack.yml": b"include:\n  - '*'\n"})
    with pytest.raises(PackError) as e:
        build_pack(_source(tmp_path, files), tmp_path / "p.tar.gz")
    assert e.value.reason == "not-a-document" and "src/app.py" in str(e.value)
    assert not (tmp_path / "p.tar.gz").exists()


@pytest.mark.parametrize(
    "path,data",
    [
        ("docs/support/handler.py", b"x = 1\n"),
        ("docs/support/Main.JAVA", b"class A {}\n"),
        ("docs/support/image.json", b"{\x00}"),
        ("docs/support/latin1.txt", "café".encode("latin-1")),
    ],
)
def test_refuses_non_documents(tmp_path, path, data):
    with pytest.raises(PackError) as e:
        build_pack(_source(tmp_path, _repo(**{path: data})), tmp_path / "p.tar.gz")
    assert e.value.reason == "not-a-document"


def test_refuses_symlinks(tmp_path):
    src = _source(tmp_path, _repo(), links={"docs/support/link.md": "../../src/app.py"})
    with pytest.raises(PackError, match="link"):
        build_pack(src, tmp_path / "p.tar.gz")


def test_refuses_oversized_documents(tmp_path, monkeypatch):
    monkeypatch.setattr("snapshotkit.pack.MAX_FILE_BYTES", 4)
    with pytest.raises(PackError, match="larger"):
        build_pack(_source(tmp_path, _repo()), tmp_path / "p.tar.gz")


def test_missing_config(tmp_path):
    files = _repo()
    del files["support-pack.yml"]
    with pytest.raises(PackError) as e:
        build_pack(_source(tmp_path, files), tmp_path / "p.tar.gz")
    assert e.value.reason == "no-config"


def test_yaml_extension_config_accepted(tmp_path):
    files = _repo()
    files["support-pack.yaml"] = files.pop("support-pack.yml")
    assert build_pack(_source(tmp_path, files), tmp_path / "p.tar.gz").files


def test_empty_match(tmp_path):
    files = _repo(**{"support-pack.yml": b"include:\n  - nothing/\n"})
    with pytest.raises(PackError) as e:
        build_pack(_source(tmp_path, files), tmp_path / "p.tar.gz")
    assert e.value.reason == "empty"


@pytest.mark.parametrize(
    "text",
    [
        b"include: docs/\n",
        b"include: []\n",
        b"include:\n  - docs/\nextra: 1\n",
        b"- docs/\n",
        b"include:\n  - /etc/\n",
        b"include:\n  - ../other/\n",
        b"include:\n  - 3\n",
        b"include: [\n",
    ],
)
def test_bad_config(text):
    with pytest.raises(PackError) as e:
        parse_config(text)
    assert e.value.reason == "bad-config"


def test_matches():
    pats = ["docs/support/", "api/openapi.yaml", "runbooks/*.md", "guides"]
    assert matches("docs/support/a/b.md", pats)
    assert matches("api/openapi.yaml", pats)
    assert matches("runbooks/x/y.md", pats)  # * crosses folders
    assert matches("guides/intro.md", pats)  # a folder named without the slash
    assert not matches("docs/supportx/a.md", pats)
    assert not matches("guidesx.md", pats)


def test_sbom_added(tmp_path):
    sbom = tmp_path / "bom.json"
    sbom.write_text(json.dumps(CDX))
    out = tmp_path / "p.tar.gz"
    stats = build_pack(_source(tmp_path, _repo()), out, sbom)
    assert stats.sbom and "sbom.json" in _names(out)
    with tarfile.open(out, "r:gz") as t:
        assert json.load(io.BytesIO(t.extractfile("sbom.json").read())) == CDX


def test_spdx_sbom_accepted(tmp_path):
    sbom = tmp_path / "bom.json"
    sbom.write_text(json.dumps({"spdxVersion": "SPDX-2.3"}))
    assert build_pack(_source(tmp_path, _repo()), tmp_path / "p.tar.gz", sbom).sbom


@pytest.mark.parametrize("body", ["not json", "[]", '{"name": "x"}'])
def test_bad_sbom(tmp_path, body):
    sbom = tmp_path / "bom.json"
    sbom.write_text(body)
    with pytest.raises(PackError) as e:
        build_pack(_source(tmp_path, _repo()), tmp_path / "p.tar.gz", sbom)
    assert e.value.reason == "bad-sbom"


def test_sbom_name_reserved(tmp_path):
    files = _repo(**{"support-pack.yml": b"include:\n  - sbom.json\n", "sbom.json": b"{}"})
    sbom = tmp_path / "bom.json"
    sbom.write_text(json.dumps(CDX))
    with pytest.raises(PackError, match="reserved"):
        build_pack(_source(tmp_path, files), tmp_path / "p.tar.gz", sbom)
