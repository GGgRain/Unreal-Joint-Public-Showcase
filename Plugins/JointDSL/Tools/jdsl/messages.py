"""Places in the sources, errors and the messages of a compile."""


class Loc:
    __slots__ = ("file", "line", "col", "end")

    def __init__(self, file, line, col):
        self.file, self.line, self.col = file, line, col
        self.end = None  # (line, col) just after the token, when known

    def __str__(self):
        return "%s:%d:%d" % (self.file, self.line, self.col)


class DslError(Exception):
    def __init__(self, loc, message, code=None, data=None):
        super().__init__(message)
        self.loc, self.message, self.code, self.data = loc, message, code, data


class Messages:
    def __init__(self):
        self.items = []

    def add(self, severity, loc, message, code=None, data=None):
        """severity: error, warning or info. code and data: what an editor needs to offer a fix."""
        item = {"severity": severity, "file": loc.file if loc else "", "line": loc.line if loc else 0,
                "col": loc.col if loc else 0, "message": message}
        if loc is not None and loc.end is not None:
            item["endLine"], item["endCol"] = loc.end
        if code is not None:
            item["code"] = code
        if data is not None:
            item["data"] = data
        if item not in self.items:  # the same problem reached twice (ex, a vocabulary imported by two files) is told once
            self.items.append(item)

    def error(self, loc, message, code=None, data=None):
        self.add("error", loc, message, code, data)

    def warning(self, loc, message, code=None, data=None):
        self.add("warning", loc, message, code, data)

    def info(self, loc, message, code=None, data=None):
        self.add("info", loc, message, code, data)

    def report(self, error):
        self.error(error.loc, error.message, error.code, error.data)

    @property
    def error_count(self):
        return sum(1 for item in self.items if item["severity"] == "error")

    def format(self):
        lines = []
        for item in self.items:
            where = "%s:%d:%d" % (item["file"], item["line"], item["col"]) if item["file"] else "dsl"
            lines.append("%s: %s: %s" % (where, item["severity"], item["message"]))
        return "\n".join(lines)
