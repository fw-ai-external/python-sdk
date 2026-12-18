"""Text boundaries shared by Kimi training, sampling and rendering."""

from collections.abc import Iterator


def iter_chunks(text: str) -> Iterator[str]:
    for offset in range(0, len(text), 400_000):
        block = text[offset : offset + 400_000]
        start, count = 0, 0
        was_space = block[0].isspace() if block else False
        for index, char in enumerate(block):
            is_space = char.isspace()
            count = count + 1 if is_space == was_space else 1
            was_space = is_space
            if count > 25_000:
                yield block[start:index]
                start, count = index, 1
        yield block[start:]
