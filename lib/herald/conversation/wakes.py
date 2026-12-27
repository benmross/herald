"""Timeline boundaries from the event that actually resumed work. Never include logs.

Only for a session that had stopped. What reaches one that is working
(`think.asleep` is False) is read in passing and gets no boundary."""
from pathlib import Path


def waits(con, rows):
    for row in rows:
        kind, target = row["kind"], row["target"]
        what = f"{kind.capitalize()} {target}"
        if kind == "job":
            job = con.execute("SELECT name,machine FROM device_jobs WHERE id=?", (target,)).fetchone()
            what = f"{job['name']} on {job['machine']}" if job else "Machine job"
        elif kind in ("time", "usage"):
            yield {"text": f"Usage warning: {target[:120]}" if kind == "usage" else "The time has come"}
            continue
        elif kind == "secret":
            stored = (row["outcome"] or "").startswith("the user stored")
            yield {"text": f"Secret stored: {row['file']}" if stored else f"Secret link expired: {row['file']}"}
            continue
        elif kind == "line":
            what = f"Log match in {Path(row['file']).name}"
        if (row["outcome"] or "").startswith("the time given"):
            status = "Wait timed out"
        elif row["exit_code"] not in (None, 0):
            status = f"Failed (exit {row['exit_code']})"
        elif row["bad"]:
            status = "Wait failed"
        elif kind == "line":
            status = "Found"
        elif (row["outcome"] or "").startswith("cancelled"):
            status = "Cancelled"
        else:
            status = "Finished"
        yield {"text": f"{status}: {what[:140]}"}


def reports(rows):
    for row in rows:
        status = "reported" if row["state"] == "done" else row["state"]
        yield {"text": f"{row['name'][:120]} {status}", "agent": "managed-" + row["id"]}


def emit(view, meta):
    if view is None:
        return
    if meta.get("recover"):
        view.emit("wake", text="Resumed after interruption")
    for key, text in (("run", "Run check-in"), ("limit_resume", "Usage limit reset or account changed"),
                      ("approval_session", "Approval answered"), ("question_answer", "Question answered")):
        if meta.get(key):
            view.emit("wake", text=text, step=view._steps)
    for cause in meta.get("causes", ()):
        view.emit("wake", **cause, **({"step": view._steps} if view._steps else {}))
