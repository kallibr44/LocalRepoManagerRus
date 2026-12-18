"""Чтение вывода команд. Строки режем и по \\n, и по \\r: прогресс dnf и aptly рисуется одной строкой."""

from app.services.procs import note


def _first_break(text: str) -> int:
    positions = [item for item in (text.find("\n"), text.find("\r")) if item >= 0]
    return min(positions) if positions else -1


async def drain(process, chunks: list[str]) -> None:
    """Читает stdout чанками и отдаёт строки по одной, зовя note(). Хвост без перевода строки не теряем."""
    buffer = ""
    while True:
        chunk = await process.stdout.read(8192)
        if not chunk:
            break
        buffer += chunk.decode(errors="replace")
        while True:
            cut = _first_break(buffer)
            if cut < 0:
                break
            line = buffer[:cut]
            buffer = buffer[cut + 1:]
            chunks.append(line + "\n")
            note(line)
    if buffer:
        chunks.append(buffer)
        note(buffer)
