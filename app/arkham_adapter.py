import httpx
from typing import Any
from urllib.parse import quote
from app.config import settings

ARKHAM_BASE_URL = "https://api.arkm.com"


class ArkhamAdapter:
    """Arkham API adapter for Solana transfers and transaction detail."""

    def __init__(self):
        if not settings.arkham_api_key:
            raise ValueError("Arkham API key is missing.")
        self.headers = {"API-Key": settings.arkham_api_key}

    @staticmethod
    def get_address(value):
        if isinstance(value, dict):
            return value.get("address")
        return value if isinstance(value, str) else None

    @staticmethod
    def _owner_details(value):
        if not isinstance(value, dict):
            if isinstance(value, str):
                return {"address": value, "name": None, "type": None}
            return {"address": None, "name": None, "type": None}

        label = value.get("arkhamLabel") or value.get("label") or {}
        if not label and isinstance(value.get("ownerAddress"), dict):
            label = value["ownerAddress"].get("arkhamLabel") or {}
        entity = value.get("arkhamEntity") or value.get("entity") or {}
        return {
            "address": value.get("address"),
            "name": label.get("name") or entity.get("name") or value.get("name"),
            "type": entity.get("type") or value.get("type"),
        }

    def _get_paginated(self, endpoint, result_key, base_params, limit, max_records):
        records, offset = [], 0
        while len(records) < max_records:
            page_limit = min(limit, max_records - len(records))
            params = {**base_params, "limit": page_limit, "offset": offset}
            response = httpx.get(
                f"{ARKHAM_BASE_URL}/{endpoint}",
                headers=self.headers,
                params=params,
                timeout=60,
            )
            response.raise_for_status()
            page = response.json().get(result_key, [])
            if not page:
                break
            records.extend(page)
            if len(page) < page_limit:
                break
            offset += len(page)
        return records[:max_records]

    def get_transfers(
        self, wallet: str, limit: int = 50, time_last: str = "30d",
        flow: str = "out", max_records: int = 50, sort_dir: str = "asc",
    ) -> list[dict[str, Any]]:
        sort_dir = str(sort_dir).lower()
        if sort_dir not in {"asc", "desc"}:
            raise ValueError("sort_dir must be 'asc' or 'desc'")
        return self._get_paginated(
            "transfers", "transfers",
            {
                "base": wallet, "chains": "solana", "flow": flow,
                "timeLast": time_last, "sortKey": "time", "sortDir": sort_dir,
            },
            limit, max_records,
        )

    def get_transfers_page(
        self, wallet: str, flow: str, time_last: str, limit: int, offset: int,
        sort_dir: str = "desc",
    ) -> list[dict[str, Any]]:
        """One single page of transfers (one API request)."""
        response = httpx.get(
            f"{ARKHAM_BASE_URL}/transfers", headers=self.headers,
            params={
                "base": wallet, "chains": "solana", "flow": flow,
                "timeLast": time_last, "sortKey": "time", "sortDir": sort_dir,
                "limit": limit, "offset": offset,
            },
            timeout=120,
        )
        response.raise_for_status()
        return response.json().get("transfers", []) or []

    def get_transfer_count(self, wallet: str, time_last: str = "30d", flow: str = "all") -> int | None:
        """Total number of transfers for a wallet (one small request).
        Used to recognise very busy addresses (services, vaults, exchanges)."""
        params = {"base": wallet, "chains": "solana", "timeLast": time_last, "limit": 1}
        if flow in ("in", "out"):
            params["flow"] = flow
        response = httpx.get(
            f"{ARKHAM_BASE_URL}/transfers", headers=self.headers,
            params=params, timeout=60,
        )
        response.raise_for_status()
        count = response.json().get("count")
        try:
            return int(count)
        except (TypeError, ValueError):
            return None

    def get_transaction(self, tx_hash: str) -> dict[str, Any]:
        safe_hash = quote(str(tx_hash), safe="")
        response = httpx.get(
            f"{ARKHAM_BASE_URL}/tx/{safe_hash}",
            headers=self.headers,
            timeout=60,
        )
        response.raise_for_status()
        return response.json()

    @classmethod
    def normalize_transfer(cls, transfer):
        sender_account = cls.get_address(transfer.get("fromAddress"))
        receiver_account = cls.get_address(transfer.get("toAddress"))
        sender_owner = cls._owner_details(transfer.get("fromAddressOwner"))
        receiver_owner = cls._owner_details(transfer.get("toAddressOwner"))

        sender_wallet = sender_owner["address"] or sender_account
        receiver_wallet = receiver_owner["address"] or receiver_account
        symbol = transfer.get("tokenSymbol")
        token_address = cls.get_address(transfer.get("tokenAddress"))
        if not token_address and str(symbol or "").upper() == "SOL":
            token_address = "SOL_NATIVE"

        return {
            "transaction_hash": transfer.get("transactionHash"),
            "timestamp": transfer.get("blockTimestamp"),
            "sender": sender_account,
            "receiver": receiver_account,
            "sender_account": sender_account,
            "receiver_account": receiver_account,
            "sender_owner": sender_owner["address"],
            "receiver_owner": receiver_owner["address"],
            "sender_owner_name": sender_owner["name"],
            "receiver_owner_name": receiver_owner["name"],
            "sender_owner_type": sender_owner["type"],
            "receiver_owner_type": receiver_owner["type"],
            "sender_wallet": sender_wallet,
            "receiver_wallet": receiver_wallet,
            "sender_identity_basis": (
                "arkham_association" if sender_owner["address"] else "account_fallback"
            ),
            "receiver_identity_basis": (
                "arkham_association" if receiver_owner["address"] else "account_fallback"
            ),
            "token_name": transfer.get("tokenName"),
            "token_id": transfer.get("tokenId"),
            "token_symbol": symbol,
            "token_address": token_address,
            "amount": transfer.get("unitValue"),
            "historical_usd": transfer.get("historicalUSD"),
            "transfer_type": transfer.get("type"),
            "program": cls.get_address(transfer.get("program")),
            "instruction_index": transfer.get("instructionIndex"),
            "parent_instruction_index": transfer.get("parentInstructionIndex"),
            "transfer_id": transfer.get("id"),
            "sequence": transfer.get("seq"),
            "chain": transfer.get("chain"),
            "raw": transfer,
        }
