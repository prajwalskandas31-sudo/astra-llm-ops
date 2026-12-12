"""Print an OPS_PASSWORD_HASH for the console login (reads the password without echoing it)."""
import getpass
import hashlib
import secrets
import sys

pw = sys.stdin.readline().rstrip("\n") if not sys.stdin.isatty() else getpass.getpass("Password: ")
salt = secrets.token_hex(16)
it = 310_000
print(f"pbkdf2_sha256${it}${salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), it).hex()}")
