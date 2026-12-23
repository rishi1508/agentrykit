# tally

A tiny personal expense ledger. Python 3.11+, standard library only.

    python3 -m tally add -12.50 food "lunch" --day 2026-11-03
    python3 -m tally list
    python3 -m tally report 2026-11
    python3 -m tally alias groceries food

Data lives in `$TALLY_HOME` (default `~/.tally`) as JSON. Amounts are integer cents.

Tests: `python3 -m unittest discover -s tests -t .`
