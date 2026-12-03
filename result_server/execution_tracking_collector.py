"""Independent tracking process: no CX app, database or encryption-key imports."""
from collector.execution_tracking import main

if __name__ == '__main__':
    raise SystemExit(main())
