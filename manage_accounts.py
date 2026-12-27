"""One-time local bootstrap for the first AccessPT administrator."""
import getpass
import sys

import access_auth


def main():
    if len(sys.argv) != 2 or sys.argv[1] != "create-admin":
        print("Usage: python manage_accounts.py create-admin")
        return 2
    access_auth.init_auth_db()
    username = input("Administrator username: ").strip()
    password = getpass.getpass("Password (12+ characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        print("Passwords did not match.")
        return 1
    try:
        access_auth.create_initial_administrator(username, password)
    except (ValueError, OSError) as exc:
        print(str(exc))
        return 1
    print("Administrator account created. Sign in through AccessPT.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
