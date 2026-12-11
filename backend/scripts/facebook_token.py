"""Facebook Page token helper.

    # 1. check the configured Page token (validity, expiry, scopes)
    python -m scripts.facebook_token check

    # 2. get a non-expiring Page token from a short-lived USER token
    #    (Graph API Explorer: select your app, request pages_manage_posts +
    #     pages_read_engagement, "Generate Access Token", copy it)
    python -m scripts.facebook_token page-token --user-token <SHORT_LIVED_USER_TOKEN>

Put the printed Page id/token into backend/.env as FACEBOOK_PAGE_ID and
FACEBOOK_PAGE_ACCESS_TOKEN. Tokens are printed to your terminal only.
"""

from __future__ import annotations

import argparse
import json

from app.config import get_settings
from app.publishing.base import PublishError
from app.publishing.facebook import FacebookPublisher


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    pt = sub.add_parser("page-token")
    pt.add_argument("--user-token", required=True)
    a = p.parse_args()
    fb = FacebookPublisher(get_settings())
    try:
        if a.cmd == "check":
            print(json.dumps(fb.debug_token(), indent=2))
        else:
            long_user = fb.exchange_long_lived_user_token(a.user_token)["access_token"]
            for page in fb.page_tokens(long_user):
                print(f"{page['name']}: FACEBOOK_PAGE_ID={page['id']}")
                print(f"    FACEBOOK_PAGE_ACCESS_TOKEN={page['access_token']}")
                print(f"    tasks={page.get('tasks')}  (needs CREATE_CONTENT)")
    except PublishError as exc:
        raise SystemExit(f"error: {exc}")


if __name__ == "__main__":
    main()
