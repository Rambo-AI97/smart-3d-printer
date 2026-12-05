"""A second Start tap while the first queued print is heating answers 'already started', never 'Print NOT started'."""
from p3d import config, runner


def test_second_tap_is_not_an_error(monkeypatch):
    sent = []
    monkeypatch.setattr(config, "notify", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(config, "print_cancellable", lambda: True)
    runner.mark_start("phone3_case_v8")
    assert runner.queue_next(notify=False).startswith("already started: phone3_case_v8")
    assert sent == []


def test_old_start_still_refuses(monkeypatch):
    monkeypatch.setattr(config, "print_cancellable", lambda: True)
    monkeypatch.setattr(runner, "recent_start", lambda: "")
    try:
        runner.queue_next(notify=False)
    except runner.Refuse as e:
        assert "running or heating" in str(e) or "queue is empty" in str(e)
    else:
        raise AssertionError("should refuse")
