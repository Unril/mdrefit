"""Allow invoking mdrefit with `python -m mdrefit`."""

from .cli.commands import main

raise SystemExit(main())
