"""Make the fixed code of the review sign-in, and the two settings that turn it on.

    cd backend && python3 -m scripts.review_code <address>

A code cannot be chosen: this makes one, prints it once and keeps no copy. Lost,
it is replaced by running this again. Needs no database and none of the server's
settings (services/review_setting.py).
"""

import argparse
import sys

from core import typed_codes
from services import review_setting


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m scripts.review_code", description="Make the fixed code of the review sign-in."
    )
    parser.add_argument("address", help='the address the code signs in, with "review" before the @')
    typed = parser.parse_args(argv).address
    try:
        address = review_setting.usable_address(typed)
    except review_setting.Unusable as why:
        print(why, file=sys.stderr)
        return 1
    code = typed_codes.make(review_setting.CODE_LETTERS)
    print(f"""The code, shown this once and stored nowhere:

{typed_codes.shown(code)}

For backend/.env on the server, which reads them when it starts:

{review_setting.EMAIL}={address}
{review_setting.CODE_HASH}={review_setting.code_hash(address, code)}""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
