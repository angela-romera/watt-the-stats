"""Insert PostgreSQL invoices/details, checking existing data in the same transaction."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext

import psycopg
from loguru import logger
from psycopg import sql

from src.config import DatabaseSettings
from src.process_data import COST_QUANTUM, COST_TOLERANCE, Invoice


class UploadConflict(ValueError):
    """Existing records cannot be matched safely; the upload is rolled back."""

    def __init__(self, message: str, diagnostics: dict | None = None) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics or {}


@dataclass
class UploadResult:
    invoices_inserted: int = 0
    details_inserted: int = 0
    invoices_skipped: int = 0


def _sample_rows(counter: Counter) -> list[list[str]]:
    return [[str(value) for value in row] for row, _ in counter.most_common(5)]


def _cost_matches(stored_cost: Decimal, source_cost: Decimal) -> bool:
    """Allow legacy portal float noise in stored costs, within the transform tolerance."""
    if not stored_cost.is_finite() or not source_cost.is_finite():
        return stored_cost == source_cost
    with localcontext() as context:
        context.prec = 60
        return abs(stored_cost - source_cost) <= abs(source_cost) * COST_TOLERANCE + COST_QUANTUM


def missing_details(invoice: Invoice, existing: list[tuple]) -> list[tuple]:
    """Match rows as multisets so repeated DST hours retain their multiplicity.

    Date, hour, consumption, and price must match exactly. ``cost_per_hour`` may
    differ only by float noise: rows stored before cost recomputation keep the
    portal's verbatim float cost, while new rows store the exact derived cost.
    """
    source_rows = [detail.insert_values(1)[:-1] for detail in invoice.details]
    stored_rows = [tuple(row) for row in existing]
    stored_by_key: dict[tuple, list[int]] = {}
    for index, row in enumerate(stored_rows):
        stored_by_key.setdefault(row[:4], []).append(index)
    matched_stored: set[int] = set()
    missing: list[tuple] = []
    for row in source_rows:
        candidates = [
            index for index in stored_by_key.get(row[:4], []) if index not in matched_stored
        ]
        match = next((index for index in candidates if stored_rows[index][4] == row[4]), None)
        if match is None:
            match = next(
                (index for index in candidates if _cost_matches(stored_rows[index][4], row[4])),
                None,
            )
        if match is None:
            missing.append(row)
        else:
            matched_stored.add(match)
    stored_only = Counter(
        row for index, row in enumerate(stored_rows) if index not in matched_stored
    )
    csv_only = Counter(missing)
    if stored_only:
        raise UploadConflict(
            "Stored details differ from the CSV; no data was overwritten",
            {
                "stored_only": sum(stored_only.values()),
                "csv_only": sum(csv_only.values()),
                "stored_only_sample": _sample_rows(stored_only),
                "csv_only_sample": _sample_rows(csv_only),
            },
        )
    return missing


def upload_invoices(
    invoices: list[Invoice],
    settings: DatabaseSettings,
    username: str | list[str] | None,
) -> UploadResult:
    """Commit the entire batch or roll back; never write login or client records."""
    if not username:
        raise ValueError("USER_ENERGIAXXI_LIST must list existing login.username values")
    usernames = [username] if isinstance(username, str) else username
    result = UploadResult()
    if not invoices:
        return result
    tables = {
        name: sql.Identifier(settings.schema, name)
        for name in ("login", "client", "invoice", "detail")
    }
    with psycopg.connect(
        host=settings.host,
        dbname=settings.dbname,
        user=settings.user,
        password=settings.password,
        port=settings.port,
        sslmode=settings.sslmode,
        connect_timeout=10,
    ) as connection:
        # Each query after waiting for the locks must see the latest committed records.
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '30s'")
            # Serialize check+insert, including databases without a unique invoice index.
            # Ordinary SELECTs remain possible; other invoice/detail writers must wait.
            cursor.execute(
                sql.SQL("LOCK TABLE {invoice}, {detail} IN SHARE ROW EXCLUSIVE MODE").format(
                    **tables
                )
            )
            for invoice in invoices:
                cursor.execute(
                    sql.SQL(
                        "SELECT c.id FROM {client} c JOIN {login} l ON l.id = c.id_login "
                        "WHERE c.cups = %s AND l.username = ANY(%s) FOR SHARE OF c, l"
                    ).format(**tables),
                    (invoice.cups, usernames),
                )
                clients = cursor.fetchall()
                if not clients:
                    logger.warning(
                        "Client not found in the database for CUPS {} and the configured "
                        "usernames. Add the client record before importing. "
                        "Upload aborted; this batch will be rolled back.",
                        invoice.cups,
                    )
                if len(clients) != 1:
                    raise UploadConflict(
                        "Expected exactly one existing client for CUPS and configured usernames"
                    )
                client_id = clients[0][0]
                cursor.execute(
                    sql.SQL(
                        "SELECT id, tariff FROM {invoice} "
                        "WHERE id_client = %s AND initial_date = %s AND final_date = %s"
                    ).format(**tables),
                    (client_id, invoice.initial_date, invoice.final_date),
                )
                matches = cursor.fetchall()
                if len(matches) > 1:
                    raise UploadConflict(
                        "Multiple invoices already exist for this client and period"
                    )
                if matches:
                    invoice_id, tariff = matches[0]
                    if tariff != invoice.tariff:
                        raise UploadConflict("Existing invoice tariff differs from the CSV")
                    cursor.execute(
                        sql.SQL(
                            "SELECT date, hour, consumption, price, cost_per_hour "
                            "FROM {detail} WHERE id_invoice = %s"
                        ).format(**tables),
                        (invoice_id,),
                    )
                    missing = missing_details(invoice, cursor.fetchall())
                    if not missing:
                        result.invoices_skipped += 1
                        continue
                else:
                    cursor.execute(
                        sql.SQL(
                            "INSERT INTO {invoice} (initial_date, final_date, tariff, id_client) "
                            "VALUES (%s, %s, %s, %s) RETURNING id"
                        ).format(**tables),
                        invoice.insert_values(client_id),
                    )
                    invoice_id = cursor.fetchone()[0]
                    result.invoices_inserted += 1
                    missing = missing_details(invoice, [])
                cursor.executemany(
                    sql.SQL(
                        "INSERT INTO {detail} "
                        "(date, hour, consumption, price, cost_per_hour, id_invoice) "
                        "VALUES (%s, %s, %s, %s, %s, %s)"
                    ).format(**tables),
                    [(*row, invoice_id) for row in missing],
                )
                result.details_inserted += len(missing)
    return result
