import json

from p3d.web import server


def _job(tmp_path, monkeypatch, model):
    lib = tmp_path / "models"
    (lib / "scad").mkdir(parents=True)
    jobs = tmp_path / "jobs"
    (jobs / "j1").mkdir(parents=True)
    monkeypatch.setenv("P3D_MODELS_LIB", str(lib))
    monkeypatch.setenv("P3D_JOBS", str(jobs))
    (jobs / "j1" / "job.json").write_text(json.dumps({"model": str(model(lib, tmp_path))}))
    return lib


def test_scad_maps_to_stl(tmp_path, monkeypatch):
    lib = _job(tmp_path, monkeypatch, lambda lib, t: lib / "scad" / "cup.scad")
    (lib / "scad" / "cup.stl").write_bytes(b"solid")
    assert server.job_model("j1") == (lib / "scad" / "cup.stl").resolve()


def test_outside_library_refused(tmp_path, monkeypatch):
    _job(tmp_path, monkeypatch, lambda lib, t: t / "secret.stl")
    (tmp_path / "secret.stl").write_bytes(b"solid")
    assert server.job_model("j1") is None


def test_bad_ids(tmp_path, monkeypatch):
    _job(tmp_path, monkeypatch, lambda lib, t: lib / "scad" / "cup.stl")
    for jid in ("", "..", "nope", "../j1/../../x"):
        assert server.job_model(jid) is None
