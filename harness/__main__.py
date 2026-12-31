import sys


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "resurrectio":
        from agy_orchestrator.resurrectio.cli import main as resurrectio_main

        return resurrectio_main(argv[1:])

    from harness.cli import main as historical_main

    return historical_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
