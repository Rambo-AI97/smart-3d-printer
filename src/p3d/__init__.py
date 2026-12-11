"""p3d: design, check, slice, print and track any 3D printer from the command line."""
__version__ = "2.0.0"

import sys as _sys

if _sys.platform == "win32":
    # Windows opens text files as cp1252 by default; every p3d file (config, G-code, CSV, JSON) is UTF-8.
    # Default to UTF-8 for text-mode open() / Path.read_text / write_text / open, and \n line endings for write_text.
    import builtins as _b
    import pathlib as _pl

    _open = _b.open

    def _utf8_open(file, mode="r", buffering=-1, encoding=None, *a, **kw):
        if encoding is None and "b" not in mode:
            encoding = "utf-8"
        return _open(file, mode, buffering, encoding, *a, **kw)

    _b.open = _utf8_open
    _read_text, _write_text, _path_open = _pl.Path.read_text, _pl.Path.write_text, _pl.Path.open

    def _rt(self, encoding=None, errors=None):
        return _read_text(self, encoding or "utf-8", errors)

    def _wt(self, data, encoding=None, errors=None, newline="\n"):
        return _write_text(self, data, encoding or "utf-8", errors, newline)

    def _po(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if encoding is None and "b" not in mode:
            encoding = "utf-8"
        return _path_open(self, mode, buffering, encoding, errors, newline)

    _pl.Path.read_text, _pl.Path.write_text, _pl.Path.open = _rt, _wt, _po

    import os as _os
    import subprocess as _sp

    _os.environ.setdefault("PYTHONUTF8", "1")   # child Pythons (p3d level, CAD helpers) too
    _popen_init = _sp.Popen.__init__

    def _popen(self, *a, **kw):
        if (kw.get("text") or kw.get("universal_newlines")) and kw.get("encoding") is None and kw.get("errors") is None:
            kw["encoding"], kw["errors"] = "utf-8", "replace"
        _popen_init(self, *a, **kw)

    _sp.Popen.__init__ = _popen
    for _s in (_sys.stdout, _sys.stderr):   # arrows/degree signs in messages must not crash a cp1252 console
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
