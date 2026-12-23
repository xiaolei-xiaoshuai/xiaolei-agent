#!/usr/bin/env python3
"""Python re-implementation of /app/src/program.cbl (PROGRAM-ID. BOOKFORUM).

Mirrors GnuCOBOL 3 fixed-length sequential file semantics exactly:
  ACCOUNTS.DAT     record = 34 bytes: ID X(4) + NAME X(20) + BALANCE 9(10)
  BOOKS.DAT        record = 28 bytes: ID X(4) + TITLE X(20) + OWNER X(4)
  TRANSACTIONS.DAT record = 22 bytes: BOOK X(4) + AMOUNT 9(10) + SELLER X(4) + BUYER X(4)
  INPUT.DAT        record = 22 bytes: BUYER X(4) + SELLER X(4) + BOOK X(4) + AMOUNT 9(10)

Behaviour (same as MAIN-PARA in program.cbl):
  1. READ one record from src/INPUT.DAT; if the file has no full record,
     print the error message and stop (exit status 0, like COBOL STOP RUN).
  2. VALIDATE: buyer & seller exist in ACCOUNTS, book exists in BOOKS,
     and the book's owner equals the seller.
  3. PROCESS: buyer balance -= amount, seller balance += amount (a record
     that is both buyer and seller is rewritten with the net result),
     book owner := buyer, and one transaction record is appended.
  4. Otherwise: print the failure message and stop, files untouched.

All files are written back as bare record concatenation (no newlines),
byte-identical to what GnuCOBOL 3 sequential I/O produces.
"""
import sys
from pathlib import Path

APP = Path("/app")
ACCT_LEN = 34
BOOK_LEN = 28
TRANS_LEN = 22
INPUT_LEN = 22


def read_records(path: Path, rec_len: int):
    data = path.read_bytes()
    return [data[i * rec_len:(i + 1) * rec_len] for i in range(len(data) // rec_len)]


def main() -> int:
    inp = (APP / "src" / "INPUT.DAT").read_bytes()
    if len(inp) < INPUT_LEN:
        print("Error: Input file is empty")
        return 0

    r = inp[:INPUT_LEN]
    buyer = r[0:4]
    seller = r[4:8]
    book = r[8:12]
    amount = int(r[12:22].decode("ascii"))

    accounts = read_records(APP / "data" / "ACCOUNTS.DAT", ACCT_LEN)
    books = read_records(APP / "data" / "BOOKS.DAT", BOOK_LEN)

    # VALIDATE-USERS-AND-BOOK
    buyer_found = any(a[:4] == buyer for a in accounts)
    seller_found = any(a[:4] == seller for a in accounts)
    book_found = any(b[:4] == book for b in books)
    valid_owner = any(b[:4] == book and b[24:28] == seller for b in books)

    if not (buyer_found and seller_found and book_found and valid_owner):
        print("Transaction failed due to validation errors")
        return 0

    # PROCESS-TRANSACTION
    for i, a in enumerate(accounts):
        bal = int(a[24:34].decode("ascii"))
        if a[:4] == buyer:
            bal -= amount
        if a[:4] == seller:
            bal += amount
        accounts[i] = a[:24] + format(bal % 10**10, "010d").encode("ascii")

    for i, b in enumerate(books):
        if b[:4] == book:
            books[i] = b[:24] + buyer

    transactions = (APP / "data" / "TRANSACTIONS.DAT").read_bytes()
    transactions += book + format(amount, "010d").encode("ascii") + seller + buyer

    (APP / "data" / "ACCOUNTS.DAT").write_bytes(b"".join(accounts))
    (APP / "data" / "BOOKS.DAT").write_bytes(b"".join(books))
    (APP / "data" / "TRANSACTIONS.DAT").write_bytes(transactions)

    print("Transaction completed successfully")
    return 0


if __name__ == "__main__":
    sys.exit(main())
