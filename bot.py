import asyncio
import importlib
import logging
from pathlib import Path
import sys
from typing import Callable, Coroutine, cast


def find_pybot_root(start_dir: Path | None = None) -> Path:
    search_root = (start_dir or Path(__file__).resolve().parent).resolve()
    direct_candidate = search_root / 'pybot' / 'bot_app.py'
    if direct_candidate.is_file():
        return search_root

    candidates = sorted(
        (
            path.parent.parent
            for path in search_root.rglob('bot_app.py')
            if path.parent.name == 'pybot'
        ),
        key=lambda path: (len(path.parts), str(path).lower()),
    )
    if candidates:
        return candidates[0]

    raise FileNotFoundError(
        f"Could not find pybot/bot_app.py under {search_root}. "
        "Make sure the pybot folder was uploaded with bot.py."
    )


def load_run_bot() -> Callable[[], Coroutine[object, object, None]]:
    pybot_root = find_pybot_root()
    root_str = str(pybot_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)

    module = importlib.import_module('pybot.bot_app')
    return cast(Callable[[], Coroutine[object, object, None]], module.run_bot)


def main() -> int:
    try:
        asyncio.run(load_run_bot()())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logging.exception("Fatal application exception caused process exit", exc_info=exc)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())