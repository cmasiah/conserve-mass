"""discord.py's routine trouble reads as one line in the Logs tab, and the alert checks run
off the event loop so they can't stall the bot's heartbeat."""
import asyncio
import inspect
import logging

from app.logbuffer import _QuietDiscord


def _record(msg, exc=None, level=logging.ERROR, name="discord.client"):
    exc_info = (type(exc), exc, None) if exc else None
    return logging.LogRecord(name, level, __file__, 1, msg, (), exc_info)


def test_a_reconnect_is_a_one_line_warning_naming_the_cause():
    r = _record("Attempting a reconnect in %.2fs", asyncio.CancelledError())
    r.args = (0.27,)
    assert _QuietDiscord().filter(r)
    assert r.levelname == "WARNING" and r.exc_info is None
    assert r.getMessage() == "Discord: attempting a reconnect in 0.27s (CancelledError)"


def test_a_stalled_heartbeat_keeps_one_line_and_where_it_was_stuck():
    msg = ("Shard ID None heartbeat blocked for more than 10 seconds.\nLoop thread traceback (most recent call last):\n"
           '  File "/usr/local/bin/uvicorn", line 8, in <module>\n'
           '  File "/app/app/services/alerts.py", line 145, in cherry_alerts\n'
           '  File "/app/app/services/cherry.py", line 486, in parts\n    hulls = ...\n')
    r = _record(msg, level=logging.WARNING, name="discord.gateway")
    _QuietDiscord().filter(r)
    assert r.getMessage() == "Shard ID None heartbeat blocked for more than 10 seconds. (stuck in app/services/cherry.py:486)"


def test_the_alert_jobs_run_in_a_worker_thread():
    from app.services import alerts, industry
    for fn in (alerts.run, industry.check_job_alerts):
        assert "asyncio.to_thread(" in inspect.getsource(fn)
