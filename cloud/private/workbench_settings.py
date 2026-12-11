"""Account-scoped provider defaults. Only ciphertext is stored for a key."""

from cloud.db import transaction
from cloud.private import report_jobs

PROVIDERS = {"openrouter": "OpenRouter", "openai": "OpenAI"}


def status(conn, account_id):
    result = {provider: {"configured": False, "model": ""} for provider in PROVIDERS}
    for row in conn.execute(
        "SELECT provider, credential IS NOT NULL AS configured, model "
        "FROM private_workbench_settings WHERE account_id = ?", (account_id,),
    ):
        result[row["provider"]] = {"configured": bool(row["configured"]), "model": row["model"]}
    return result


def _item_id(provider):
    return f"workbench-settings:{provider}"


def credential(conn, cipher, account_id, provider):
    row = conn.execute(
        "SELECT credential FROM private_workbench_settings WHERE account_id = ? AND provider = ?",
        (account_id, provider),
    ).fetchone()
    if row is not None and row["credential"] is not None:
        return report_jobs.unseal(cipher, account_id, _item_id(provider), row["credential"])
    return ""


def update(conn, cipher, account_id, provider, changes):
    with transaction(conn):
        conn.execute(
            "INSERT INTO private_workbench_settings (account_id, provider) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (account_id, provider),
        )
        if "key" in changes:
            key = changes["key"]
            encrypted = report_jobs.seal(cipher, account_id, _item_id(provider), key) if key else None
            conn.execute(
                "UPDATE private_workbench_settings SET credential = ? WHERE account_id = ? AND provider = ?",
                (encrypted, account_id, provider),
            )
        if "model" in changes:
            conn.execute(
                "UPDATE private_workbench_settings SET model = ? WHERE account_id = ? AND provider = ?",
                (changes["model"], account_id, provider),
            )
    return status(conn, account_id)
