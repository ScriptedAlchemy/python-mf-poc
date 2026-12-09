from dataclasses import dataclass


@dataclass(frozen=True)
class Queue:
    site: str
    pickers: int
    lines: tuple[int, ...]

    def __post_init__(self):
        if not self.site or type(self.pickers) is not int or self.pickers < 1:
            raise ValueError("A warehouse queue needs a site and at least one picker")
        if any(type(count) is not int or count < 1 for count in self.lines):
            raise ValueError("Each queued order needs a positive line count")
