"""Read a projection of the existing gzip JSON archive without loading its document."""
import json
import re
from concurrent.futures import CancelledError


_SPACE = re.compile(r"[ \n\r\t]*")
_CHUNK = 128 * 1024
_DELIMITERS = " \n\r\t,]}"
_ESCAPE = r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})'
_PLAIN = r'[^"\\\x00-\x1f]'
_STRING = r'"' + _PLAIN + r'*(?:' + _ESCAPE + _PLAIN + r'*)*"'
_STRING_PART = re.compile(_PLAIN + r'+|' + _ESCAPE + r'|"')
_PRIMITIVE = r'(?:null|true|false|NaN|-?Infinity|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)'
_SKIP_TOKEN = re.compile(_STRING + "|" + _PRIMITIVE + r'(?=[ \t\r\n,\]}]|\Z)')


def _small_containers():
    """Match common short subtrees in one scan. Deeper values use the full grammar."""
    space = _SPACE.pattern
    scalar = "(?:" + _STRING + "|" + _PRIMITIVE + ")"
    value = scalar
    for _ in range(3):
        member = _STRING + space + ":" + space + value
        array = r"\[" + space + "(?:" + value + "(?:" + space + "," + space + value + ")*)?" + space + r"\]"
        obj = r"\{" + space + "(?:" + member + "(?:" + space + "," + space + member + ")*)?" + space + r"\}"
        container = "(?:" + obj + "|" + array + ")"
        value = "(?:" + scalar + "|" + container + ")"
    return re.compile(container)


_SKIP_SMALL_CONTAINER = _small_containers()
_VALUES = {'"': (), "scalar": (), "{": ("object_first",), "[": ("array_first",)}
_MEMBER = ("object_next", "value", ":")
_SKIP_RULES = {
    "value": _VALUES,
    "array_first": {**{token: ("array_next",) + states for token, states in _VALUES.items()}, "]": ()},
    "array_next": {"]": (), ",": ("array_next", "value")},
    "object_first": {'"': _MEMBER, "}": ()},
    "object_key": {'"': _MEMBER},
    "object_next": {"}": (), ",": ("object_key",)},
    ":": {":": ()},
}


class ReplayArchiveReader:
    def __init__(self, stream, should_cancel=None):
        self.stream = stream
        self.should_cancel = should_cancel
        self.buffer = ""
        self.offset = 0
        self.eof = False
        self.decode = json.JSONDecoder().raw_decode

    def _fill(self, size=_CHUNK):
        if self.should_cancel and self.should_cancel():
            raise CancelledError()
        chunk = self.stream.read(size)
        self.buffer = self.buffer[self.offset:] + chunk
        self.offset = 0
        self.eof = not chunk

    def peek(self):
        while True:
            self.offset = _SPACE.match(self.buffer, self.offset).end()
            if self.offset < len(self.buffer):
                return self.buffer[self.offset]
            if self.eof:
                return ""
            self._fill()

    def _expect(self, token):
        if self.peek() != token:
            raise ValueError("回放档案应包含 {!r}".format(token))
        self.offset += 1

    def value(self):
        self.peek()
        size = _CHUNK
        while True:
            try:
                value, end = self.decode(self.buffer, self.offset)
            except json.JSONDecodeError as exc:
                # Incomplete strings and literals may start just before a chunk boundary.
                if self.eof or (not exc.msg.startswith("Unterminated string") and len(self.buffer) - exc.pos > 9):
                    raise
            else:
                if end < len(self.buffer):
                    if self.buffer[end] in _DELIMITERS or self.buffer[self.offset] == '"':
                        self.offset = end
                        return value
                    # A number may run into the next chunk after its decimal point or exponent.
                    if self.eof or len(self.buffer) - end > 9:
                        raise ValueError("回放档案 JSON 值分隔符无效")
                elif self.eof:
                    self.offset = end
                    return value
            self._fill(size)
            size *= 2

    def _contents(self, opening, closing):
        self._expect(opening)
        if self.peek() != closing:
            while True:
                yield
                if self.peek() == closing:
                    break
                self._expect(",")
        self.offset += 1

    def members(self):
        for _ in self._contents("{", "}"):
            self._expect('"')
            self.offset -= 1
            key = self.value()
            self._expect(":")
            yield key

    def elements(self, read=None):
        for _ in self._contents("[", "]"):
            yield self.value() if read is None else read(self)

    def _skip_string(self):
        self.offset += 1
        while True:
            part = _STRING_PART.match(self.buffer, self.offset)
            if part is not None:
                closed = self.buffer[self.offset] == '"'
                self.offset = part.end()
                if closed:
                    return
            elif self.eof or len(self.buffer) - self.offset >= 6:
                raise ValueError("回放档案 JSON 字符串无效")
            else:
                self._fill()

    def discard(self, depth=2):
        # Validate skipped values without materializing their objects or strings.
        pending = ["value"]
        while pending:
            initial = self.peek()
            rule = _SKIP_RULES[pending.pop()]
            if initial in ("{", "[") and initial in rule:
                small = _SKIP_SMALL_CONTAINER.match(self.buffer, self.offset,
                                                    min(len(self.buffer), self.offset + 4096))
                if small is not None:
                    self.offset = small.end()
                    pending.extend(rule["scalar"])
                    continue
            if initial in ('{', '}', '[', ']', ':', ','):
                token = initial
                self.offset += 1
            elif initial == '"':
                token = initial
                match = _SKIP_TOKEN.match(self.buffer, self.offset)
                if match is None:
                    self._skip_string()
                else:
                    self.offset = match.end()
            elif initial and initial in "-0123456789tfnNI":
                token = "scalar"
                match = _SKIP_TOKEN.match(self.buffer, self.offset)
                if match is None or (match.end() == len(self.buffer) and not self.eof):
                    # A scalar straddling a boundary may need another chunk.
                    self.value()
                else:
                    self.offset = match.end()
            else:
                raise ValueError("回放档案 JSON 值无效")
            states = rule.get(token)
            if states is None:
                raise ValueError("回放档案 JSON 容器格式无效")
            pending.extend(states)

    def select(self, fields):
        if self.peek() != "{":
            return self.value()
        output = {}
        for key in self.members():
            if key not in fields:
                self.discard()
                continue
            take = fields[key]
            if isinstance(take, dict):
                output[key] = self.select(take)
            elif take is None:
                output[key] = self.value()
            else:
                output[key] = take(self)
        return output
