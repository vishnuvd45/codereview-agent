"""Background jobs for payouts."""


def send_transfers(payout_id: int) -> None:
    """Queue the bank transfers of an approved payout."""
    raise NotImplementedError
