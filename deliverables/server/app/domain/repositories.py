from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional, Tuple

from app.domain.entities import (
    PROVIDER_NEQUI,
    AuditLog,
    DepositNotice,
    DepositTransaction,
    NequiAccount,
    ServerSettings,
    User,
)


class IUserRepository(ABC):
    @abstractmethod
    def count_users(self) -> int: ...

    @abstractmethod
    def get_by_username(self, username: str) -> Optional[User]: ...

    @abstractmethod
    def get_by_id(self, user_id: int) -> Optional[User]: ...

    @abstractmethod
    def list_all(self) -> List[User]: ...

    @abstractmethod
    def create(self, user: User) -> User: ...

    @abstractmethod
    def set_active(self, user_id: int, is_active: bool) -> Optional[User]: ...

    @abstractmethod
    def is_last_active_admin(self, user_id: int) -> bool: ...

    @abstractmethod
    def update_password(self, user_id: int, password_hash: str) -> Optional[User]: ...


class IAccountRepository(ABC):
    @abstractmethod
    def get_by_id(self, account_id: int) -> Optional[NequiAccount]: ...

    @abstractmethod
    def get_by_alias(self, alias: str) -> Optional[NequiAccount]: ...

    @abstractmethod
    def list_all(self) -> List[NequiAccount]: ...

    @abstractmethod
    def create(self, account: NequiAccount) -> NequiAccount: ...

    @abstractmethod
    def set_active(self, account_id: int, is_active: bool) -> Optional[NequiAccount]: ...


class ITransactionRepository(ABC):
    @abstractmethod
    def notice_exists(self, notice_hash: str) -> bool:
        """El aviso ya se recibió, como pago propio o vinculado a otro."""

    @abstractmethod
    def find_by_reference(
        self,
        account_id: int,
        amount_cop: Decimal,
        reference_code: str,
        start_utc: datetime,
        end_utc: datetime,
        provider: str = PROVIDER_NEQUI,
    ) -> Optional[DepositTransaction]: ...

    @abstractmethod
    def list_candidates_for_dedup(
        self,
        account_id: int,
        amount_cop: Decimal,
        start_utc: datetime,
        end_utc: datetime,
        without_reference: bool = False,
        provider: str = PROVIDER_NEQUI,
    ) -> List[DepositTransaction]: ...

    @abstractmethod
    def register_deposit(
        self, tx: DepositTransaction, notice: DepositNotice, audit: AuditLog
    ) -> DepositTransaction:
        """Guarda pago, aviso y auditoría juntos, o nada."""

    @abstractmethod
    def link_notice(self, tx_id: int, notice: DepositNotice, audit: AuditLog) -> None:
        """Vincula otro aviso a un pago ya guardado, junto con su auditoría."""

    @abstractmethod
    def set_audio_filename(self, tx_id: int, audio_filename: str) -> Optional[DepositTransaction]: ...

    @abstractmethod
    def list_for_date(self, target_date: date, limit: Optional[int] = None) -> List[DepositTransaction]: ...

    @abstractmethod
    def list_by_range(
        self,
        start_date: date,
        end_date: date,
        account_id: Optional[int] = None,
    ) -> List[DepositTransaction]: ...

    @abstractmethod
    def get_daily_summary(self, target_date: date) -> Tuple[int, str]: ...


class IAuditRepository(ABC):
    @abstractmethod
    def record(self, log: AuditLog) -> AuditLog: ...

    @abstractmethod
    def list_recent(self, limit: int = 100) -> List[AuditLog]: ...


class IConfigRepository(ABC):
    @abstractmethod
    def get_settings(self) -> ServerSettings: ...

    @abstractmethod
    def save_settings(self, settings: ServerSettings) -> ServerSettings: ...

    @abstractmethod
    def advance_email_cursor(self, read_with: ServerSettings, new_uid: int, uidvalidity: str) -> bool:
        """Avanza el cursor solo si el buzón sigue siendo el mismo que se leyó."""


class ITtsService(ABC):
    @abstractmethod
    async def synthesize_deposit_phrase(
        self,
        phrase: str,
        tx_hash: str,
        voice: Optional[str] = None,
    ) -> Optional[str]:
        """Generates an audio file (.mp3 or .wav) and returns the relative filename."""
        ...
