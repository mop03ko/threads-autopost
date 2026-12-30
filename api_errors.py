"""Sanitized Threads response classification, no raw error bodies or URLs."""
class ThreadsAPIError(RuntimeError):
    def __init__(self, code, http_status=None, meta_code=None, meta_subcode=None,
                 retry_after=None):
        self.code = code
        self.http_status = http_status if type(http_status) is int else None
        self.meta_code = meta_code if type(meta_code) is int else None
        self.meta_subcode = meta_subcode if type(meta_subcode) is int else None
        self.retry_after = retry_after if isinstance(retry_after, (int, float)) else None
        super().__init__(f"Threads API {code} (HTTP {self.http_status}, код {self.meta_code})")

    @property
    def auth_error(self):
        return self.http_status in (401, 403) or self.meta_code in (10, 102, 190, 200)

    @property
    def transient(self):
        return not self.auth_error and (self.code == "network" or self.http_status in (
            408, 429, 500, 502, 503, 504
        ))

    def fields(self):
        return {
            "error_code": self.code,
            "error_http_status": self.http_status,
            "error_meta_code": self.meta_code,
            "error_meta_subcode": self.meta_subcode,
        }
