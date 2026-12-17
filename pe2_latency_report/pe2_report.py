#!/usr/bin/env python3
import sys

from pe2_report.cli import main

if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('Report verification or execution failed: ' + type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        sys.exit(3)
