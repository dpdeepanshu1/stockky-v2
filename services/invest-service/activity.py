"""What the Invest Guide is doing right now: one job made of stages (price scan, deep analysis, advice), each with done / total,
a time estimate, and a short log. The page polls `snapshot()`. In memory only: a restart starts with an empty log."""
import threading
import time

from messages import M, say

STAGE_DEFAULT_SECONDS = {"prices": 0.9, "deep": 4.0, "advice": 25.0}  # per item, used until a real run has been timed
LOG_KEEP = 80  # newest events kept for the page


def clock_text(seconds):
    s = int(max(0, round(seconds)))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


class Pipeline:
    def __init__(self, timings=None, remember=None, now=time.time):
        self.lock = threading.RLock()
        self.now = now
        self.timings = dict(timings or {})  # stage key -> seconds per item, from earlier runs
        self.remember = remember or (lambda t: None)  # called with the timings when a stage ends
        self.events = []
        self.job = None

    # ----- writing
    def begin(self, job, stages):
        """stages: [(key, total_items)]. Returns False when another job is already running."""
        with self.lock:
            if self.job and self.job["running"]:
                return False
            self.job = {"name": job, "running": True, "started": self.now(), "ended": None, "ok": None, "error": "", "err_logged": False,
                        "stages": [{"key": k, "total": max(1, int(n)), "done": 0, "status": "wait", "started": None, "ended": None, "current": ""} for k, n in stages]}
            return True

    def running(self):
        with self.lock:
            return bool(self.job and self.job["running"])

    def _stage(self, key):
        return next((s for s in self.job["stages"] if s["key"] == key), None) if self.job else None

    def start(self, key, total=None):
        with self.lock:
            s = self._stage(key)
            if s:
                s.update(status="run", started=self.now(), ended=None, done=0, current="")
                if total:
                    s["total"] = max(1, int(total))

    def step(self, key, current="", n=1):
        with self.lock:
            s = self._stage(key)
            if s:
                s["done"] = min(s["total"], s["done"] + n)
                s["current"] = current

    def finish(self, key):
        with self.lock:
            s = self._stage(key)
            if s and s["status"] != "done":
                s.update(status="done", ended=self.now(), done=s["total"], current="")
                if s["started"] is not None:
                    per_item = (s["ended"] - s["started"]) / s["total"]
                    old = self.timings.get(key)
                    self.timings[key] = round(per_item if old is None else 0.5 * old + 0.5 * per_item, 3)
                    self.remember(dict(self.timings))

    def fail(self, key, error=""):
        with self.lock:
            s = self._stage(key)
            if s:
                s.update(status="fail", ended=self.now(), current="")
            if self.job:
                self.job["error"] = error

    def end(self, ok=True, error=""):
        with self.lock:
            if not (self.job and self.job["running"]):
                return
            self.job.update(running=False, ended=self.now(), ok=ok, error=error or self.job["error"])
            for s in self.job["stages"]:
                if s["status"] == "wait":
                    s["status"] = "skip" if ok else "wait"  # a finished job never leaves a stage looking like it is still coming
                elif s["status"] == "run":
                    s["status"] = "done" if ok else "fail"
                    s["ended"] = self.now()
            took = clock_text(self.job["ended"] - self.job["started"])
            if ok:
                self.log("log_finished", "ok", took=took)
            elif not self.job["err_logged"]:
                self.log("log_error", "err", error=(self.job["error"] or "?")[:150])

    def log(self, code, tone="info", **values):
        with self.lock:
            self.events.append({"ts": self.now(), "tone": tone, **say(code, **values)})
            del self.events[:-LOG_KEEP]
            if tone == "err" and self.job:
                self.job["err_logged"] = True

    # ----- estimates
    def _per_item(self, key):
        return max(0.001, self.timings.get(key, STAGE_DEFAULT_SECONDS.get(key, 2.0)))  # a stage that ran instantly must not zero the weights

    def _pace(self, s, now):
        """Seconds per item for a stage: what this run has shown so far, else the remembered pace, else the default."""
        if s["status"] == "run" and s["done"] > 0 and s["started"] is not None:
            return max(0.001, (now - s["started"]) / s["done"])
        return self._per_item(s["key"])

    # ----- reading
    def snapshot(self):
        with self.lock:
            now = self.now()
            j = self.job
            base = {"running": False, "job": "", "label": None, "started": None, "elapsed_s": 0, "percent": 0, "eta_s": None, "finish_at": None,
                    "stages": [], "error": "", "ok": None, "log": [dict(e) for e in self.events], "now": now}
            if not j:
                return base
            stages, weight, got, eta = [], 0.0, 0.0, 0.0
            for s in j["stages"]:
                pace = self._pace(s, now)
                frac = 1.0 if s["status"] in ("done", "skip") else s["done"] / s["total"]
                w = s["total"] * self._per_item(s["key"])
                weight += w
                got += w * (1.0 if s["status"] == "done" else 0.0 if s["status"] == "skip" else frac)
                if j["running"] and s["status"] in ("wait", "run"):
                    left = round((s["total"] - s["done"]) * pace)
                    eta += left
                else:
                    left = None
                took = round(s["ended"] - s["started"], 1) if s["status"] == "done" and s["started"] is not None and s["ended"] is not None else None
                stages.append({"key": s["key"], "label": say("stage_" + s["key"]) if "stage_" + s["key"] in M else {"en": s["key"], "hi": s["key"]},
                               "status": s["status"], "done": s["done"], "total": s["total"], "percent": int(round(100 * s["done"] / s["total"])),
                               "current": s["current"], "eta_s": left, "took_s": took})
            percent = 100 if j["ok"] is True else int(round(100 * got / weight)) if weight else 0
            percent = max(0, min(99 if j["running"] else 100, percent))
            end = j["ended"] if j["ended"] is not None else now
            return {**base, "running": j["running"], "job": j["name"], "label": say("job_" + j["name"]) if "job_" + j["name"] in M else None,
                    "started": j["started"], "elapsed_s": round(end - j["started"]), "percent": percent,
                    "eta_s": int(round(eta)) if j["running"] else None, "finish_at": now + int(round(eta)) if j["running"] else None,
                    "stages": stages, "error": j["error"], "ok": j["ok"]}
