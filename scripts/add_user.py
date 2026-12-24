"""Create or update a local user.  python -m scripts.add_user <username> [--role admin|reviewer]"""
import argparse
import getpass
import json
import os
import secrets

from app.auth import USERS_FILE, hash_password


def main():
    p = argparse.ArgumentParser()
    p.add_argument("username")
    p.add_argument("--role", default="reviewer", choices=["admin", "reviewer"])
    args = p.parse_args()

    pw = getpass.getpass("Password (min 12 chars): ")
    if len(pw) < 12:
        raise SystemExit("Password too short.")
    if pw != getpass.getpass("Confirm: "):
        raise SystemExit("Passwords do not match.")

    users = json.loads(USERS_FILE.read_text()) if USERS_FILE.exists() else {}
    salt = secrets.token_bytes(16)
    users[args.username] = {"salt": salt.hex(), "hash": hash_password(pw, salt), "role": args.role}
    USERS_FILE.write_text(json.dumps(users, indent=2))
    os.chmod(USERS_FILE, 0o600)
    print(f"Saved user '{args.username}' ({args.role}).")


if __name__ == "__main__":
    main()
