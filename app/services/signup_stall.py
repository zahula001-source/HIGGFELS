"""Track stalled signup screens and give each screen one reload."""


class SignupStallTracker:
    def __init__(self, timeout=120):
        self.timeout = timeout
        self.stage = None
        self.since = 0
        self.retried = set()

    def check(self, stage, now):
        if stage != self.stage:
            self.stage = stage
            self.since = now
            return None
        if now - self.since < self.timeout:
            return None
        self.since = now
        if stage in self.retried:
            return "stop"
        self.retried.add(stage)
        return "reload"

    def retry(self, stage):
        if stage in self.retried:
            return False
        self.retried.add(stage)
        return True
